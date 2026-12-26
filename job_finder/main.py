"""
main.py — Scrape LinkedIn jobs → Google Sheets + Telegram
Run: python -m job_finder.main
"""

import asyncio
import argparse
import datetime
import logging
import os
import sys
import time
from functools import partial

from . import config, linkedin_state
from . import scraper
from . import sheets
from . import telegram_bot

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


def configure_country(country: str) -> None:
    country = country.lower()
    if country not in config.SEARCH_COUNTRIES:
        available = ", ".join(config.SEARCH_COUNTRIES)
        raise SystemExit(f"Unsupported search country '{country}'. Available: {available}")

    country_config = config.COUNTRIES[country]
    config.LOCATION = country_config["location"]
    config.GOOGLE_SHEET_TAB = country_config["sheet_tab"]


def _job_message_entry(job, number: int) -> str:
    title = job.get("title", "N/A")
    url = job.get("job_url", "")
    company = job.get("company", "")
    location = job.get("location", "")
    flag = telegram_bot.location_flag(str(location))
    title_text = telegram_bot.text_link(title, url)

    if company:
        title_text = f"{title_text} at {telegram_bot.escape(company)}"

    star = "⭐ " if job.get("job_status") == config.ULTRA_SUITABLE_VALUE else ""
    lines = [f"{number}. {flag} {star}{title_text}"]
    return "\n".join(lines)


def _message_page(
    entries: list[str],
    rows_written: int,
    page: int,
    total_pages: int,
    source_label: str = "",
) -> str:
    now = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M UTC")
    country = telegram_bot.escape(config.LOCATION)
    flag = telegram_bot.location_flag(config.LOCATION)
    page_label = f" ({page}/{total_pages})" if total_pages > 1 else ""
    source = f" · {telegram_bot.escape(source_label)}" if source_label else ""
    sheet_url = f"https://docs.google.com/spreadsheets/d/{config.GOOGLE_SHEET_ID}"

    return "\n".join(
        [
            f"<b>{flag} {country}</b>{source}{page_label}",
            f"<b>{rows_written} new jobs</b> — {now}",
            "",
            f"<blockquote expandable>{chr(10).join(entries)}</blockquote>",
            "",
            f"📊 {telegram_bot.text_link('Open Sheet', sheet_url)}",
        ]
    )


def build_messages(jobs, rows_written: int, source_label: str = "") -> list[str]:
    if rows_written == 0 or jobs.empty:
        return []

    entries = [
        _job_message_entry(job, number)
        for number, (_, job) in enumerate(jobs.iterrows(), start=1)
    ]
    pages: list[list[str]] = []
    current: list[str] = []

    for entry in entries:
        candidate = current + [entry]
        preview = _message_page(candidate, rows_written, 999, 999, source_label)
        if current and len(preview) > telegram_bot.MESSAGE_LIMIT:
            pages.append(current)
            current = [entry]
        else:
            current = candidate
    if current:
        pages.append(current)

    total_pages = len(pages)
    return [
        _message_page(page_entries, rows_written, page, total_pages, source_label)
        for page, page_entries in enumerate(pages, start=1)
    ]


def validate_configs() -> None:
    missing = []
    if config.GOOGLE_SHEET_ID in ("", "YOUR_SHEET_ID"):
        missing.append("GOOGLE_SHEET_ID")
    if config.TELEGRAM_BOT_TOKEN in ("", "YOUR_BOT_TOKEN"):
        missing.append("TELEGRAM_BOT_TOKEN")
    if config.TELEGRAM_CHANNEL_ID in ("", "@your_channel"):
        missing.append("TELEGRAM_CHANNEL_ID")
    if missing:
        print(f"❌ Missing or unconfigured secrets: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)


def report_searches(result: scraper.ScrapeResult) -> None:
    summary = result.summary()
    log.info(summary)
    lines = [summary, ""]
    for search in result.searches:
        label = f"{search.term}: {search.status} ({search.count} cards)"
        if search.offset:
            label += f" starting at offset {search.offset}"
        if search.error.startswith("HTTP "):
            label += f" {search.error}"
        elif search.capped:
            label += " — search limit reached, coverage may be incomplete"
        lines.append(f"- {label}")
        if (search.error or search.capped) and os.getenv("GITHUB_ACTIONS"):
            print(f"::warning::{label}")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            print("\n".join(lines), file=out)


def report(message: str) -> None:
    log.info(message)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            print(message, file=out)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--country", required=True, choices=(*config.SEARCH_COUNTRIES, "all"))
    parser.add_argument("--mode", choices=("discover", "supplement", "details"), default="discover")
    args = parser.parse_args()
    if args.mode != "details":
        validate_configs()
    if min(config.HOURS_OLD, config.LINKEDIN_MAX_PAGES, config.RESULTS_WANTED) < 1:
        parser.error("Search hours, pages and result limit must be positive")
    if not config.SEARCH_TERMS or config.LINKEDIN_DETAILS_PER_RUN < 0:
        parser.error("Provide search terms and a nonnegative description budget")

    countries = list(config.SEARCH_COUNTRIES) if args.country == "all" else [args.country]
    book = sheets.get_spreadsheet()
    store, state = linkedin_state.load(book)
    save = partial(linkedin_state.save, store, state)
    if args.mode == "discover" and os.getenv("GITHUB_EVENT_NAME") == "schedule" and not state.paused:
        # Long availability checks can leave several half-hour runs queued.
        now = time.time()
        if now - state.last_scheduled < 15 * 60:
            report("Skipped a delayed schedule because discovery ran within the last 15 minutes.")
            return
        state.last_scheduled = now
        save()
    if len(countries) > 1 and not state.paused:
        field = {"discover": "next_country", "supplement": "next_supplement_country",
                 "details": "next_details_country"}[args.mode]
        first = getattr(state, field)
        if first in countries:
            countries.remove(first)
            countries.insert(0, first)
        setattr(state, field, countries[1])

    failed = []
    remaining = config.LINKEDIN_DETAILS_PER_RUN
    supplement = args.mode == "supplement"
    for index, country in enumerate(countries):
        if state.paused:
            break
        configure_country(country)
        if supplement and not scraper.due_terms(state, time.time()):
            report(f"{config.LOCATION}: all individual searches up to date.")
            continue
        ws = book.worksheet(config.GOOGLE_SHEET_TAB)
        if args.mode == "details":
            slots = len(countries) - index
            allowance = (remaining + slots - 1) // slots
            before = state.used
            report(scraper.enrich(ws, state, save, allowance))
            remaining -= max(0, state.used - before)
            continue

        if index:
            time.sleep(scraper.REQUEST_GAP)
        known = sheets.get_known_urls(ws)
        result = scraper.scrape_all_terms(known, state, supplement=supplement)
        if state.paused:
            save()
        report_searches(result)
        if result.all_failed:
            failed.append(country)
            if supplement:
                state.sweeps.update(result.sweeps)
                save()
            continue
        if not result.jobs.empty:
            written, skipped, jobs = sheets.push_jobs(result.jobs)
            log.info("Written: %d  |  Skipped (dupes): %d", written, skipped)
        state.completed.update(result.checkpoints)
        state.sweeps.update(result.sweeps)
        save()
        if not result.jobs.empty:
            messages = build_messages(jobs, written)
            if messages:
                await telegram_bot.send(messages)

    if state.paused:
        until = datetime.datetime.fromtimestamp(state.cooldown_until, datetime.UTC)
        report(f"LinkedIn paused until {until.isoformat()}. Remaining requests deferred.")
    if failed:
        raise SystemExit(f"All LinkedIn searches failed for {', '.join(failed)}.")


if __name__ == "__main__":
    asyncio.run(main())
