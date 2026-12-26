"""
scraper.py — LinkedIn scraping logic (shared by main.py and add_job.py)
"""

import logging
import math
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pandas as pd
from gspread.utils import rowcol_to_a1

from . import config
from .linkedin_state import State
from . import linkedin_client as linkedin
from .retries import retry_after_seconds

log = logging.getLogger(__name__)


def _build_title_pattern(keywords: tuple[str, ...]) -> re.Pattern[str]:
    """Build a case-insensitive pattern for whole-word keyword/phrase matches."""
    alternatives = []
    for keyword in keywords:
        words = [re.escape(word) for word in keyword.split()]
        alternatives.append(r"\s+".join(words))
    return re.compile(
        rf"(?<!\w)(?:{'|'.join(alternatives)})(?!\w)",
        re.IGNORECASE,
    )


TITLE_MISMATCH_PATTERN = _build_title_pattern(config.TITLE_MISMATCH_KEYWORDS)


def mark_title_mismatches(jobs: pd.DataFrame) -> pd.DataFrame:
    """Pre-mark jobs whose title contains a configured disqualifying keyword."""
    if jobs.empty:
        return jobs.copy()

    marked = jobs.copy()
    marked["job_status"] = marked.get("job_status", "")
    marked["suitability_reason"] = marked.get("suitability_reason", "")

    if "title" not in marked.columns:
        return marked

    titles = marked["title"].fillna("").astype(str)
    mismatch = titles.str.contains(TITLE_MISMATCH_PATTERN, na=False)
    marked.loc[mismatch, "job_status"] = "Not Suitable"
    marked.loc[mismatch, "suitability_reason"] = config.TITLE_MISMATCH_REASON

    count = int(mismatch.sum())
    if count:
        log.info(
            "Pre-marked %d job(s) as Not Suitable: %s.",
            count,
            config.TITLE_MISMATCH_REASON,
        )
    return marked


@dataclass(frozen=True)
class SearchOutcome:
    term: str
    count: int
    error: str = ""
    capped: bool = False
    offset: int = 0

    @property
    def status(self) -> str:
        if self.error:
            return "partial" if self.count else "failed"
        return "ok" if self.count else "empty"


@dataclass
class ScrapeResult:
    jobs: pd.DataFrame
    searches: list[SearchOutcome]
    duplicates: int
    known: int
    checkpoints: dict[str, float]
    sweeps: dict[str, dict] = field(default_factory=dict)

    @property
    def all_failed(self) -> bool:
        return bool(self.searches) and all(search.status == "failed" for search in self.searches)

    def summary(self) -> str:
        cards = sum(search.count for search in self.searches)
        limited = sum("429" in search.error for search in self.searches)
        return (
            f"LinkedIn {config.LOCATION}: cards={cards} unique={cards - self.duplicates} "
            f"duplicates={self.duplicates} known={self.known} new={len(self.jobs)} "
            f"search_429s={limited}"
        )


REQUEST_GAP = 3


def due_terms(state: State, now: float) -> list[str]:
    """Take one batch per country, giving each overdue title a turn before retries."""
    def progress(term):
        return state.sweeps.get(f"{config.LOCATION}:{term}", {})

    due = [term for term in config.SEARCH_TERMS
           if progress(term).get("next_due", 0) <= now]
    return sorted(due, key=lambda term: progress(term).get("attempted", 0))[:1]


def scrape_all_terms(known_urls: set[str], state: State, *, supplement=False) -> ScrapeResult:
    """Stage search checkpoints and page cursors until the cards have been saved."""
    searches, listings, checkpoints, sweeps = [], {}, {}, {}
    terms = config.SEARCH_TERMS
    if supplement:
        terms = due_terms(state, time.time())
    elif config.LINKEDIN_COMBINE_TERMS:
        terms = [" OR ".join(terms)]
    for term in terms:
        if state.paused:
            break
        if searches:
            time.sleep(REQUEST_GAP)
        key = f"{config.LOCATION}:{term}"
        started = time.time()
        hours = state.window(key, started)
        offset = 0
        if supplement:
            progress = dict(state.sweeps.get(key, {}))
            offset = progress.get("offset", 0)
            anchor = progress.get("anchor", started)
            # Retain the lower time boundary while resuming a paginated sweep.
            lower = progress.get("lower", min(started - 86400, progress.get("completed", started) - 900))
            hours = max(24, math.ceil((started - lower) / 3600))
        rows, error, retry_after, more = linkedin.search_cards(term, hours, offset)
        outcome = SearchOutcome(term, len(rows), error, more is not None, offset)
        if supplement:
            progress.update(attempted=started, anchor=anchor, lower=lower)
            if not error:
                if more is None:
                    progress = {"attempted": started, "completed": anchor, "next_due": anchor + 86400}
                else:
                    progress["offset"] = more
            sweeps[key] = progress
        searches.append(outcome)
        for row in rows:
            url = linkedin.canonical_url(row["job_url"])
            listings.setdefault(url, {**row, "job_url": url, "search_term": term})
        log.log(logging.WARNING if error else logging.INFO,
                "Search %s (%dh): %s (%d cards) %s", term, hours, outcome.status, len(rows), error)
        if error in {"HTTP 429", "HTTP 403", "HTTP 999"}:
            state.pause(retry_after)
            break
        if not error and not supplement:
            checkpoints[key] = started

    known = {linkedin.canonical_url(url) for url in known_urls}
    new = [row for url, row in listings.items() if url not in known]
    return ScrapeResult(
        jobs=mark_title_mismatches(pd.DataFrame(new)),
        searches=searches,
        duplicates=sum(s.count for s in searches) - len(listings),
        known=len(listings) - len(new),
        checkpoints=checkpoints,
        sweeps=sweeps,
    )


# Blank descriptions are the durable queue. Never overwrite application data
# or re-enqueue archived rows. Re-resolve URLs after network calls and sorting.
DETAIL_COLUMNS = ("description", "job_level", "job_type", "company_industry",
                  "min_amount", "max_amount", "currency")


def pending_rows(ws, *, linkedin_only=True):
    values = ws.get_all_values()
    headers = values[0] if values else []
    required = {"job_url", "title", "job_status", "description"}
    if not required.issubset(headers):
        raise RuntimeError(f"Missing enrichment columns in {ws.title}")
    pending = {}
    for number, values_row in enumerate(values[1:], 2):
        row = dict(zip(headers, values_row))
        url = row.get("job_url", "")
        status = row.get("job_status", "").strip().casefold()
        if (row.get("description", "").strip() or row.get("applied_at") or row.get("application_result")
                or status not in ("", "suitable", config.ULTRA_SUITABLE_VALUE.casefold())
                or not url.strip() or (linkedin_only and not linkedin.job_id(url))):
            continue
        pending[linkedin.canonical_url(url)] = (number, row)
    return headers, pending


def fill_details(ws, completed: dict) -> int:
    if not completed:
        return 0
    headers, pending = pending_rows(ws, linkedin_only=False)
    updates = []
    filled = 0
    for url, fields in completed.items():
        if url not in pending:
            continue
        number, row = pending[url]
        if len(fields.get("description", "")) > 50000:
            log.warning("Description for row %d exceeds the Sheets cell limit. Left queued.", number)
            continue
        for name in DETAIL_COLUMNS:
            if name in headers and not row.get(name, "").strip() and fields.get(name) not in (None, ""):
                updates.append({"range": rowcol_to_a1(number, headers.index(name) + 1),
                                "values": [[str(fields[name])]]})
        filled += 1
    if updates:
        ws.batch_update(updates, value_input_option="RAW")
    return filled


def enrich(ws, state: State, save, allowance: int) -> str:
    """Attempt a bounded slice of the queue, rotating past unsuccessful jobs."""
    state.rollover()
    limit = min(allowance, state.limit - state.used)
    pending = pending_rows(ws)[1]
    now = time.time()
    # Keep a bounded retry history. Put failed lookups behind jobs already
    # waiting at the time, so repeatedly broken pages cannot consume each day.
    state.retry_details = {key: due for key, due in state.retry_details.items() if due > now - 7 * 86400}
    urls = sorted(pending, key=lambda url: pending[url][1].get("scraped_at", ""))
    oldest = pending[urls[0]][1].get("scraped_at", "unknown") if urls else "none"
    urls = [url for url in urls if state.retry_details.get(linkedin.job_id(url), 0) <= now]

    def ready_since(url):
        retry_at = state.retry_details.get(linkedin.job_id(url))
        if retry_at:
            return datetime.fromtimestamp(retry_at, UTC).strftime("%Y-%m-%d %H:%M UTC")
        return pending[url][1].get("scraped_at", "")

    urls.sort(key=ready_since)
    summary = f"{ws.title}: queued={len(pending)} ready={len(urls)} oldest={oldest}"
    if state.paused or not config.FETCH_DESCRIPTION or limit <= 0 or not urls:
        return f"{summary} details skipped, daily requests={state.used}/{state.limit}"
    completed = {}
    attempts = 0
    with linkedin.detail_client() as client:
        for url in urls[:limit]:
            time.sleep(REQUEST_GAP)
            state.rollover()
            if state.used >= state.limit:
                break
            state.used += 1
            posting = linkedin.job_id(url)
            # Unreadable/expired pages must not consume the whole queue every run.
            state.retry_details[posting] = time.time() + 6 * 3600
            save()  # Reserve before the request, even if the runner is interrupted.
            attempts += 1
            try:
                fields = linkedin.fetch_details(client, url)
            except linkedin.DetailError as exc:
                log.warning("Detail unavailable for %s: %s", url, exc)
                if exc.status in {429, 403, 999}:
                    state.pause(retry_after_seconds(exc.retry_after))
                    state.retry_details[posting] = state.cooldown_until
                    save()
                    break
            else:
                if (fields.get("description") or "").strip():
                    completed[url] = fields
                    state.retry_details.pop(posting, None)
    filled = fill_details(ws, completed)
    if not state.paused:
        save()
    return (f"{summary} detail_requests={attempts} filled={filled} "
            f"remaining={len(pending) - filled} daily requests={state.used}/{state.limit}")


def scrape_single_url(url: str) -> pd.Series:
    """Fetch one specific posting without running a keyword search."""
    with linkedin.detail_client() as client:
        job = linkedin.fetch_details(client, url, manual=True)
    return mark_title_mismatches(pd.DataFrame([job])).iloc[0]
