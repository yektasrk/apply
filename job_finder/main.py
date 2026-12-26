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

from . import config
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
        if "429" in search.error:
            label += " HTTP 429"
        lines.append(f"- {label}")
        if search.error and os.getenv("GITHUB_ACTIONS"):
            print(f"::warning::{label}")
    if result.missing_descriptions:
        message = f"{result.missing_descriptions} new listings lack descriptions"
        log.warning(message)
        if os.getenv("GITHUB_ACTIONS"):
            print(f"::warning::{message}")
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            print("\n".join(lines), file=out)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--country", required=True, help="Country key from config.COUNTRIES")
    args = parser.parse_args()
    configure_country(args.country)
    validate_configs()

    known = sheets.get_known_urls(sheets.get_worksheet())
    result = scraper.scrape_all_terms(known)
    report_searches(result)
    if result.all_failed:
        raise SystemExit("All LinkedIn searches failed. Check the per-term results.")
    if result.jobs.empty:
        log.info("No new listings from completed searches.")
        return

    # Recheck at write time in case the sheet changed during enrichment.
    rows_written, rows_skipped, new_jobs = sheets.push_jobs(result.jobs)
    log.info("Written: %d  |  Skipped (dupes): %d", rows_written, rows_skipped)

    messages = build_messages(new_jobs, rows_written)
    if messages:
        await telegram_bot.send(messages)
    log.info("Done ✓")


if __name__ == "__main__":
    asyncio.run(main())
