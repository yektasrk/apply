"""
scraper.py — LinkedIn scraping logic (shared by main.py and add_job.py)
"""

import logging
import re
import time
from dataclasses import dataclass

import pandas as pd
from jobspy import scrape_jobs

from . import config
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
    detail_requests: int = 0
    detail_429s: int = 0
    missing_descriptions: int = 0

    @property
    def all_failed(self) -> bool:
        return all(search.status == "failed" for search in self.searches)

    def summary(self) -> str:
        cards = sum(search.count for search in self.searches)
        limited = sum("429" in search.error for search in self.searches)
        return (
            f"LinkedIn {config.LOCATION}: cards={cards} unique={cards - self.duplicates} "
            f"duplicates={self.duplicates} known={self.known} new={len(self.jobs)} "
            f"detail_requests={self.detail_requests} missing_descriptions={self.missing_descriptions} "
            f"search_429s={limited} detail_429s={self.detail_429s}"
        )


# JobSpy spaces pagination, but successive searches and individual details
# are separate calls. Pause between them, including after a throttled term.
REQUEST_GAP = 3
RATE_LIMIT_PAUSE = 60


def _scrape_one_term(term: str) -> pd.DataFrame:
    return scrape_jobs(
        site_name=["linkedin"],
        search_term=term,
        location=config.LOCATION,
        results_wanted=config.RESULTS_WANTED,
        hours_old=config.HOURS_OLD,
        is_remote=config.REMOTE_ONLY,
        job_type=config.JOB_TYPE,
        proxies=config.PROXIES or None,
        fetch_description=False,
    )


def scrape_all_terms(known_urls: set[str]) -> ScrapeResult:
    """Discover first. Only request details for the first occurrence of a new ID."""
    searches = []
    listings = {}
    delay = 0
    for term in config.SEARCH_TERMS:
        if delay:
            time.sleep(delay)
        try:
            frame = _scrape_one_term(term)
        except Exception as exc:
            log.exception("Search failed for %s", term)
            outcome = SearchOutcome(term, 0, str(exc) or type(exc).__name__)
        else:
            # Pagination can fail after several good pages. Read metadata
            # before merging and retain every card that did arrive.
            error = frame.attrs.get("errors", {}).get("linkedin", "")
            outcome = SearchOutcome(term, len(frame), error)
            for row in frame.to_dict("records"):
                url = linkedin.canonical_url(row["job_url"])
                if url not in listings:
                    listings[url] = {**row, "job_url": url, "search_term": term}
        searches.append(outcome)
        delay = RATE_LIMIT_PAUSE if "429" in outcome.error else REQUEST_GAP
        log.log(
            logging.WARNING if outcome.error else logging.INFO,
            "Search %s: %s (%d cards) %s",
            term, outcome.status, outcome.count, outcome.error,
        )

    known = {linkedin.canonical_url(url) for url in known_urls}
    new = [row for url, row in listings.items() if url not in known]
    result = ScrapeResult(
        jobs=pd.DataFrame(),
        searches=searches,
        duplicates=sum(s.count for s in searches) - len(listings),
        known=len(listings) - len(new),
    )
    if new and config.FETCH_DESCRIPTION:
        with linkedin.detail_client() as client:
            for row in new:
                time.sleep(delay)
                delay = REQUEST_GAP
                result.detail_requests += 1
                try:
                    row.update(linkedin.fetch_details(client, row["job_url"]))
                except linkedin.DetailError as exc:
                    log.warning("Detail unavailable for %s: %s", row["job_url"], exc)
                    if exc.status == 429:
                        result.detail_429s += 1
                        delay = max(RATE_LIMIT_PAUSE, retry_after_seconds(exc.retry_after) or 0)
                if not row.get("description"):
                    result.missing_descriptions += 1

    result.jobs = mark_title_mismatches(pd.DataFrame(new))
    return result


def scrape_single_url(url: str) -> pd.Series:
    """Fetch one specific posting without running a keyword search."""
    with linkedin.detail_client() as client:
        job = linkedin.fetch_details(client, url, manual=True)
    return mark_title_mismatches(pd.DataFrame([job])).iloc[0]
