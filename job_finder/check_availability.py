"""
check_availability.py - Mark closed job rows in Google Sheets.

Check untriaged and suitable jobs, preserving submitted and rejected rows.
Rolling checks persist per-URL deadlines across small, scheduled batches.

Usage:
  python -m job_finder.check_availability
  python -m job_finder.check_availability --country denmark
  python -m job_finder.check_availability --tab Denmark --dry-run
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import html
import json
import math
import os
import random
from pathlib import Path
import logging
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable

import gspread
from bs4 import BeautifulSoup
from gspread.utils import rowcol_to_a1

from . import config
from . import sheets, linkedin_state
from .retries import retry_after_seconds

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

STATUS_COLUMN = "job_status"
URL_COLUMN = "job_url"
CLOSED_VALUE = "Closed"
APPLIED_VALUE = "Applied"
# Any one of these being nonblank means an application exists for the row, even
# when job_status has not caught up: the submit skill writes the timestamp and
# the result together, and the Gmail reconcile skill can record an outcome on
# its own. Writing Closed over such a row would bury a real application.
APPLICATION_EVIDENCE_COLUMNS = ("application_result", "applied_at")
DEFAULT_RATE_LIMIT_COOLDOWN = 300
MAX_RATE_LIMIT_COOLDOWN = 1800
DEFAULT_WRITE_BATCH_SIZE = 100

CHECKABLE_STATUSES = {"", "suitable", config.ULTRA_SUITABLE_VALUE.lower()}

CLOSED_PHRASES = (
    "no longer accepting applications",
    "this job is no longer available",
    "job is no longer available",
    "job no longer available",
    "job posting is no longer active",
    "job posting has expired",
    "this job has expired",
    "job has expired",
    "position has been filled",
    "posting has expired",
    "application deadline has passed",
    "closed for applications",
)

LINKEDIN_JOB_PATH_RE = re.compile(r"/jobs/(?:view|collections/.+?/jobs)/([^/?#]+)")
LINKEDIN_JOB_PAGE_MARKER = 'data-semaphore-content-type="job"'
LINKEDIN_CTA_CONTAINER_RE = re.compile(
    r'<div\b[^>]*\bclass="[^"]*top-card-layout__cta-container[^"]*"[^>]*>'
    r"(.*?)</div>",
    re.DOTALL,
)
LINKEDIN_EMPTY_ACTION_REASON = "LinkedIn posting has an empty action area"
LINKEDIN_CONFIRMED_CLOSED_REASON = (
    "LinkedIn posting has an empty action area in both public responses"
)
SHEET_ID_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9_-]+)")
SHEET_GID_RE = re.compile(r"[?&#]gid=(\d+)")

try:
    import certifi
except ImportError:
    HTTPS_CONTEXT = ssl.create_default_context()
else:
    HTTPS_CONTEXT = ssl.create_default_context(cafile=certifi.where())


@dataclasses.dataclass(frozen=True)
class Availability:
    state: str
    reason: str
    rate_limited: bool = False
    retry_after: float | None = None
    description: str = ""

    @property
    def is_closed(self) -> bool:
        return self.state == "closed"


def _normalise_status(value: str) -> str:
    return value.strip().lower()


def _decode_page(raw: bytes) -> str:
    return raw.decode("utf-8", errors="ignore")


def _contains_closed_phrase(text: str) -> str | None:
    return next((phrase for phrase in CLOSED_PHRASES if phrase in text), None)


def _extract_linkedin_job_id(url: str) -> str | None:
    if _url_host(url) != "linkedin.com":
        return None
    match = LINKEDIN_JOB_PATH_RE.search(url)
    if match:
        id_match = re.search(r"(\d+)$", match.group(1).rstrip("/"))
        if id_match:
            return id_match.group(1)

    for part in reversed(url.rstrip("/").split("/")):
        clean = part.split("?")[0]
        if clean.isdigit():
            return clean
    return None


def _extract_sheet_id(value: str) -> str:
    match = SHEET_ID_RE.search(value)
    if match:
        return match.group(1)
    return value


def _extract_sheet_gid(value: str) -> int | None:
    match = SHEET_GID_RE.search(value)
    if match:
        return int(match.group(1))
    return None


def _linkedin_job_has_empty_action_area(
    body: str,
    original_url: str,
    final_url: str,
) -> bool:
    """Return whether LinkedIn rendered a verified job with no action controls."""
    original_host = urllib.parse.urlparse(original_url).hostname or ""
    final_host = urllib.parse.urlparse(final_url).hostname or ""
    if not (
        (original_host == "linkedin.com" or original_host.endswith(".linkedin.com"))
        and (final_host == "linkedin.com" or final_host.endswith(".linkedin.com"))
    ):
        return False

    original_job_id = _extract_linkedin_job_id(original_url)
    final_job_id = _extract_linkedin_job_id(final_url)
    if not original_job_id or final_job_id != original_job_id:
        return False

    job_marker = f'urn:li:jobposting:{original_job_id}'
    is_linkedin_job_page = (
        LINKEDIN_JOB_PAGE_MARKER in body
        and job_marker in body
    )
    if not is_linkedin_job_page:
        return False

    match = LINKEDIN_CTA_CONTAINER_RE.search(body)
    if not match:
        return False

    action_html = re.sub(r"<!--.*?-->", "", match.group(1), flags=re.DOTALL)
    return not action_html.strip()


def _url_host(url: str) -> str:
    host = urllib.parse.urlparse(url).hostname or ""
    return "linkedin.com" if host.endswith(".linkedin.com") else host


MAX_HOST_LIMITS = 3
MAX_WAIT_BUDGET = 1800


def _backoff(base: float, strikes: int, retry_after: float | None) -> float:
    delay = min(MAX_RATE_LIMIT_COOLDOWN, base * 2 ** (strikes - 1))
    # Never shorten a server's Retry-After, even beyond this run's wait budget.
    return max(delay, retry_after or 0) + random.uniform(0, delay * 0.1)


def _key(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _request_url(url: str, timeout: int) -> tuple[int, str, str]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout, context=HTTPS_CONTEXT) as response:
        body = response.read(500_000)
        final_url = response.geturl()
        return response.status, final_url, _decode_page(body)


def _classify_response(
    status: int,
    final_url: str,
    body: str,
    original_url: str,
) -> Availability:
    if status in {404, 410}:
        return Availability("closed", f"HTTP {status}")
    if status in {401, 403, 429, 999}:
        return Availability("unknown", f"HTTP {status}")

    body = html.unescape(body).lower()
    phrase = _contains_closed_phrase(body)
    if phrase:
        return Availability("closed", f"matched phrase: {phrase!r}")

    if _linkedin_job_has_empty_action_area(body, original_url, final_url):
        return Availability("unknown", LINKEDIN_EMPTY_ACTION_REASON)

    original_linkedin_id = _extract_linkedin_job_id(original_url)
    final_linkedin_id = _extract_linkedin_job_id(final_url)
    if (
        original_linkedin_id
        and final_linkedin_id
        and original_linkedin_id != final_linkedin_id
    ):
        return Availability("unknown", "redirected to a different LinkedIn job")

    if 200 <= status < 400:
        return Availability("active", f"HTTP {status}")
    return Availability("unknown", f"HTTP {status}")


def _posting_description(body: str, original_url: str, final_url: str) -> str:
    """Only reuse text identifiable as the exact posting, never a generic page."""
    posting = _extract_linkedin_job_id(original_url)
    if posting:
        if _extract_linkedin_job_id(final_url) != posting or "show-more-less-html__markup" not in body:
            return ""
        node = BeautifulSoup(body, "html.parser").select_one(".show-more-less-html__markup")
        return node.get_text("\n", strip=True) if node else ""
    if final_url != original_url or "JobPosting" not in body:
        return ""
    from .career_pages import _job_postings, html_to_text

    postings = []
    for script in BeautifulSoup(body, "html.parser").select('script[type="application/ld+json"]'):
        try:
            postings.extend(_job_postings(json.loads(script.get_text())))
        except json.JSONDecodeError:
            continue
    if len(postings) != 1 or (postings[0].get("url") or original_url) != original_url:
        return ""
    description = postings[0].get("description")
    return html_to_text(description) if isinstance(description, str) else ""


def check_job_url(
    url: str,
    timeout: int,
) -> Availability:
    linkedin_job_id = _extract_linkedin_job_id(url)
    urls_to_try = []
    if linkedin_job_id:
        urls_to_try.append(
            f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{linkedin_job_id}"
        )
    urls_to_try.append(url)

    last_closed: Availability | None = None
    last_unknown: Availability | None = None
    linkedin_empty_action_responses = 0
    for candidate_url in urls_to_try:
        try:
            status, final_url, body = _request_url(candidate_url, timeout)
        except urllib.error.HTTPError as error:
            try:
                body = _decode_page(error.read(500_000))
            except Exception:
                body = ""
            availability = _classify_response(error.code, error.url, body, url)
            if error.code == 429:
                wait = retry_after_seconds((error.headers or {}).get("Retry-After"))
                return Availability("unknown", "HTTP 429", True, wait)
        except urllib.error.URLError as error:
            availability = Availability("unknown", f"request failed: {error.reason}")
        except TimeoutError:
            availability = Availability("unknown", "request timed out")
        except OSError as error:
            availability = Availability("unknown", f"request failed: {error}")
        else:
            availability = _classify_response(status, final_url, body, url)

        if availability.state == "active":
            return dataclasses.replace(
                availability, description=_posting_description(body, url, final_url)
            )
        if availability.state == "closed":
            last_closed = availability
            continue
        if availability.reason == LINKEDIN_EMPTY_ACTION_REASON:
            linkedin_empty_action_responses += 1
        last_unknown = availability

    if (
        linkedin_job_id
        and len(urls_to_try) == 2
        and linkedin_empty_action_responses == len(urls_to_try)
    ):
        return Availability("closed", LINKEDIN_CONFIRMED_CLOSED_REASON)

    # A missing guest response alone is inconclusive if the public page
    # timed out or was blocked. Leave the live row eligible for another try.
    if linkedin_job_id and last_unknown and last_closed:
        return last_unknown
    return last_closed or last_unknown or Availability(
        "unknown",
        "no availability signal",
    )


def _sheet() -> gspread.Spreadsheet:
    return sheets.get_spreadsheet()


def _target_tabs(
    spreadsheet: gspread.Spreadsheet,
    args: argparse.Namespace,
) -> list[gspread.Worksheet]:
    if args.gid is not None:
        return [
            worksheet
            for worksheet in spreadsheet.worksheets()
            if worksheet.id == args.gid
        ]

    if args.tab:
        return [spreadsheet.worksheet(args.tab)]

    if args.country == "all":
        return [spreadsheet.worksheet(config.COUNTRIES[key]["sheet_tab"])
                for key in config.SEARCH_COUNTRIES]
    if args.country:
        try:
            tab_name = config.COUNTRIES[args.country.lower()]["sheet_tab"]
        except KeyError:
            available = ", ".join(sorted(config.COUNTRIES))
            raise SystemExit(f"Unknown country '{args.country}'. Available: {available}") from None
        return [spreadsheet.worksheet(tab_name)]

    configured_tabs = {
        country_config["sheet_tab"]
        for country_config in config.COUNTRIES.values()
    }
    return [
        worksheet
        for worksheet in spreadsheet.worksheets()
        if worksheet.title in configured_tabs
    ]


def _header_indexes(headers: Iterable[str]) -> dict[str, int]:
    return {
        str(header).strip(): index
        for index, header in enumerate(headers)
        if str(header).strip()
    }


def _is_checkable(status: str, force: bool) -> bool:
    if force:
        return True
    return _normalise_status(status) in CHECKABLE_STATUSES


def _flush_updates(
    ws: gspread.Worksheet,
    args: argparse.Namespace,
    updates: list[dict],
    counts: dict[str, int],
) -> None:
    if not updates:
        return

    batch_size = len(updates)
    if args.dry_run:
        log.info(
            "%s: dry run; would update %d row(s) in this batch",
            ws.title,
            batch_size,
        )
    else:
        # A long backoff can outlive a sort, an application or a sheet edit.
        fresh = ws.get_all_values()
        safe = []
        for update in updates:
            row_number, original, header = update.pop("_snapshot")
            if fresh and fresh[0] == header and row_number <= len(fresh) and fresh[row_number - 1] == original:
                safe.append(update)
        if len(safe) != batch_size:
            log.warning("Skipped %d changed rows before writing", batch_size - len(safe))
        batch_size = len(safe)
        if safe:
            ws.batch_update(safe, value_input_option="RAW")
        log.info(
            "%s: updated %d row(s) to %s in this batch",
            ws.title,
            batch_size,
            args.closed_value,
        )

    counts["updated"] += batch_size
    updates.clear()


def _check_worksheet(ws: gspread.Worksheet, args: argparse.Namespace) -> dict[str, int]:
    values = ws.get_all_values()
    if not values:
        log.warning("%s: empty worksheet; skipped", ws.title)
        return {
            "rows": 0,
            "checked": 0,
            "active": 0,
            "closed": 0,
            "updated": 0,
            "unknown": 0,
            "protected": 0,
            "blank_url": 0,
        }

    headers = _header_indexes(values[0])
    missing = [column for column in (STATUS_COLUMN, URL_COLUMN) if column not in headers]
    if missing:
        raise SystemExit(f"{ws.title}: missing required column(s): {', '.join(missing)}")

    status_col = headers[STATUS_COLUMN]
    url_col = headers[URL_COLUMN]
    evidence_cols = [
        headers[column]
        for column in APPLICATION_EVIDENCE_COLUMNS
        if column in headers
    ]
    updates = []
    eligible = []
    counts = {
        "rows": max(0, len(values) - 1),
        "checked": 0,
        "active": 0,
        "closed": 0,
        "updated": 0,
        "unknown": 0,
        "protected": 0,
        "blank_url": 0,
    }

    for sheet_row, row in enumerate(values[1:], start=2):
        status = row[status_col].strip() if len(row) > status_col else ""
        url = row[url_col].strip() if len(row) > url_col else ""
        if not url:
            counts["blank_url"] += 1
            continue
        if _normalise_status(status) == _normalise_status(args.closed_value):
            continue
        # An application has already been submitted. Never overwrite that
        # record with Closed, including when --force is used.
        if _normalise_status(status) == _normalise_status(APPLIED_VALUE):
            counts["protected"] += 1
            continue
        # An application exists even though job_status has not caught up.
        # Protected the same way as an Applied status, including under --force.
        if any(len(row) > index and row[index].strip() for index in evidence_cols):
            counts["protected"] += 1
            continue
        if not _is_checkable(status, args.force):
            counts["protected"] += 1
            continue

        eligible.append((sheet_row, url))

    state_path = getattr(args, "state_file", None)
    state = json.loads(state_path.read_text()) if state_path and state_path.exists() else {}
    pending = state.setdefault("pending", {})
    rolling = getattr(args, "rolling", False)
    active_count = len(eligible)
    if rolling:
        now = time.time()
        # Keep all active URLs in the rotation, even after sorting or inserting rows.
        history = state.setdefault("checks", {})
        old = history.get(ws.title, {})
        due = history[ws.title] = {_key(url): old.get(_key(url), now) for _, url in eligible}
        eligible = [item for item in eligible if due[_key(item[1])] <= now]
        eligible.sort(key=lambda item: due[_key(item[1])])
    else:
        previous = set(pending.get(ws.title, []))
        eligible.sort(key=lambda item: _key(item[1]) not in previous)
    descriptions = {}
    deadlines = state.setdefault("deadlines", {})
    strikes = {}
    attempted = set()
    counts.update(eligible=len(eligible), attempts=0, rate_limits=0, failed=0)
    shared = getattr(args, "linkedin_checkpoint", None)
    wait_budget = 0 if rolling else MAX_WAIT_BUDGET
    next_request = 0.0
    while eligible:
        earliest = math.inf
        for index, (sheet_row, url) in enumerate(eligible):
            host = _url_host(url)
            if shared and host == "linkedin.com" and shared[1].paused:
                continue
            if strikes.get(host, 0) >= MAX_HOST_LIMITS:
                continue
            if args.limit and len(attempted) >= args.limit and sheet_row not in attempted:
                continue
            remaining = deadlines.get(_key(host), 0) - time.time()
            if remaining <= 0:
                break
            earliest = min(earliest, remaining)
        else:
            if earliest > wait_budget:
                break
            _flush_updates(ws, args, updates, counts)
            time.sleep(earliest)
            wait_budget -= earliest
            continue

        delay = next_request - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        attempted.add(sheet_row)
        counts["attempts"] += 1
        availability = check_job_url(url, args.timeout)
        next_request = time.monotonic() + args.sleep
        if availability.rate_limited:
            if rolling:
                due[_key(url)] = time.time() + max(3600, availability.retry_after or 0)
            counts["rate_limits"] += 1
            strikes[host] = strikes.get(host, 0) + 1
            wait = _backoff(args.rate_limit_cooldown, strikes[host], availability.retry_after)
            deadlines[_key(host)] = time.time() + wait
            if shared and host == "linkedin.com":
                shared[1].pause(wait)
                linkedin_state.save(*shared)
            log.warning("%s HTTP 429 #%d, cooldown %.1fs%s", host, strikes[host], wait,
                        " (deferred until next run)" if strikes[host] >= MAX_HOST_LIMITS else "")
            continue

        eligible.pop(index)
        if rolling:
            # Closed rows disappear from the next eligible set. If a sheet edit
            # prevented the write, retry that URL soon instead of losing it.
            due[_key(url)] = time.time() + (86400 if availability.state == "active" else 3600)
            col = headers.get("description")
            row = values[sheet_row - 1]
            if (config.FETCH_DESCRIPTION and availability.description and col is not None
                    and (col >= len(row) or not row[col].strip())):
                descriptions[url] = {"description": availability.description}
        counts[availability.state] += 1
        log.info("%s row %d: %s (%s)", ws.title, sheet_row, availability.state, availability.reason)
        if availability.is_closed:
            updates.append({
                "range": rowcol_to_a1(sheet_row, status_col + 1),
                "values": [[args.closed_value]],
                "_snapshot": (sheet_row, values[sheet_row - 1], values[0]),
            })
        if counts["attempts"] % args.write_batch_size == 0:
            _flush_updates(ws, args, updates, counts)

    _flush_updates(ws, args, updates, counts)
    counts["descriptions"] = 0
    if descriptions and not args.dry_run:
        from . import linkedin_client, scraper
        counts["descriptions"] = scraper.fill_details(
            ws, {linkedin_client.canonical_url(url): fields for url, fields in descriptions.items()}
        )
    counts["checked"] = len(attempted)
    counts["verified"] = counts["active"] + counts["closed"]
    counts["failed"] = counts["unknown"]
    counts["deferred"] = len(eligible)
    counts["unknown"] += len(eligible)
    if state_path and not args.dry_run:
        pending[ws.title] = [_key(url) for _, url in eligible]
        state["deadlines"] = {k: v for k, v in deadlines.items() if v > time.time()}
        state_path.write_text(json.dumps(state))

    target = counts["eligible"]
    if rolling and args.limit:
        target = min(args.limit, target)
    rate = counts["verified"] / target if target else 1
    summary = (f"{ws.title}: verified={counts['verified']}/{target} ({rate:.1%}) "
               f"attempted_rows={counts['checked']} attempts={counts['attempts']} "
               f"deferred={counts['deferred']} failed={counts['failed']} "
               f"HTTP_429={counts['rate_limits']} active={counts['active']} closed={counts['closed']}")
    if rolling:
        summary += (f" due={counts['eligible']} total_eligible={active_count}"
                    f" descriptions_filled={counts['descriptions']}")
    log.info(summary)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            print(summary, file=out)
    if rate < 0.8:
        log.warning("Low verification coverage: %s", summary)
        if os.getenv("GITHUB_ACTIONS"):
            print(f"::warning::Low verification coverage: {summary}")
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Check job URLs and mark closed jobs in Google Sheets."
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--country", help="Configured country key, e.g. denmark")
    target.add_argument("--tab", help="Exact worksheet/tab name")
    target.add_argument(
        "--gid",
        type=int,
        help="Worksheet gid from the Google Sheets URL",
    )
    parser.add_argument(
        "--sheet",
        help="Spreadsheet ID or full Google Sheets URL; defaults to GOOGLE_SHEET_ID",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=15,
        help="HTTP timeout per request in seconds",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=0.5,
        help="Delay between checked rows",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Maximum rows to check per worksheet; 0 means no limit",
    )
    parser.add_argument(
        "--rate-limit-cooldown",
        type=float,
        default=DEFAULT_RATE_LIMIT_COOLDOWN,
        help="Cooldown per host after HTTP 429, in seconds",
    )
    parser.add_argument(
        "--write-batch-size",
        type=int,
        default=DEFAULT_WRITE_BATCH_SIZE,
        help="Flush pending sheet updates after this many checked jobs",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report rows that would be marked without editing",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Check every row regardless of job_status. "
            "Applied rows and rows with an application_result stay protected."
        ),
    )
    parser.add_argument(
        "--closed-value",
        default=CLOSED_VALUE,
        help="Value to write into job_status",
    )
    parser.add_argument("--rolling", action="store_true",
                        help="Check due URLs in batches. Requires --state-file and a positive --limit.")
    parser.add_argument("--share-linkedin-cooldown", action="store_true")
    parser.add_argument("--state-file", type=Path, help="Persist deferred URL hashes and cooldowns")
    args = parser.parse_args()
    if args.rolling and (not args.state_file or args.limit <= 0):
        parser.error("--rolling requires --state-file and a positive --limit")
    if args.rate_limit_cooldown <= 0 or args.sleep < 0 or args.limit < 0:
        parser.error("Require a positive cooldown and nonnegative sleep and limit")

    if args.write_batch_size < 1:
        parser.error("--write-batch-size must be at least 1")

    if args.sheet:
        config.GOOGLE_SHEET_ID = _extract_sheet_id(args.sheet)
        if args.gid is None and args.country is None and args.tab is None:
            args.gid = _extract_sheet_gid(args.sheet)

    if config.GOOGLE_SHEET_ID in {"", "YOUR_SHEET_ID"}:
        raise SystemExit("Set GOOGLE_SHEET_ID before running this script.")

    spreadsheet = _sheet()
    worksheets = _target_tabs(spreadsheet, args)
    if args.share_linkedin_cooldown and not args.dry_run:
        args.linkedin_checkpoint = linkedin_state.load(spreadsheet)
    if not worksheets:
        raise SystemExit("No matching worksheets found.")

    total = {
        "rows": 0,
        "checked": 0,
        "active": 0,
        "closed": 0,
        "updated": 0,
        "unknown": 0,
        "protected": 0,
        "blank_url": 0,
    }
    if args.rolling and len(worksheets) > 1:
        # Alternate first country even when the first request causes a shared pause.
        cache = json.loads(args.state_file.read_text()) if args.state_file.exists() else {}
        worksheets.sort(key=lambda ws: ws.title == cache.get("last_first"))
        if not args.dry_run:
            cache["last_first"] = worksheets[0].title
            args.state_file.write_text(json.dumps(cache))
    for ws in worksheets:
        counts = _check_worksheet(ws, args)
        for key, value in counts.items():
            total[key] = total.get(key, 0) + value

    log.info(
        "Done. rows=%d checked=%d active=%d closed=%d updated=%d unknown=%d protected=%d blank_url=%d",
        total["rows"],
        total["checked"],
        total["active"],
        total["closed"],
        total["updated"],
        total["unknown"],
        total["protected"],
        total["blank_url"],
    )


if __name__ == "__main__":
    main()
