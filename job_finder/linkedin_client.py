"""LinkedIn URL identity and single-page enrichment for JobSpy 1.5.0."""

import re
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
from jobspy.linkedin import LinkedIn
from jobspy.linkedin.constant import headers
from jobspy.linkedin.util import is_job_remote, parse_location
from jobspy.model import Country, JobPost, ScraperInput
from jobspy.util import RequestsRotating, create_session

from . import config


def job_id(url: str) -> str | None:
    """Match canonical, localized, slugged and tracked links by posting ID."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    host = parts.hostname or ""
    if host != "linkedin.com" and not host.endswith(".linkedin.com"):
        return None
    match = re.fullmatch(r"/jobs/view/(?:[^/]+-)?([0-9]+)/?", parts.path)
    if match:
        return match[1]
    current = parse_qs(parts.query).get("currentJobId", [""])[0]
    return current if parts.path.startswith("/jobs/") and current.isdigit() else None


def canonical_url(url: str) -> str:
    posting = job_id(url)
    return f"https://www.linkedin.com/jobs/view/{posting}" if posting else url.strip()


class _PageSession(RequestsRotating):
    """Keep the response for manual entry metadata without requesting it twice."""

    response = None

    def get(self, *args, **kwargs):
        self.response = super().get(*args, **kwargs)
        return self.response


class DetailError(RuntimeError):
    def __init__(self, reason: str, status: int | None = None, retry_after: str | None = None):
        super().__init__(reason)
        self.status = status
        self.retry_after = retry_after


@contextmanager
def detail_client():
    # JobSpy has no public fetch-by-ID API. Keep its private setup isolated
    # here, mirroring LinkedIn.scrape without issuing a new search.
    client = LinkedIn()
    options = ScraperInput(proxies=config.PROXIES)
    # JobSpy enables USD inference for its default USA setting.
    if config.LOCATION:
        options.country_indeed = Country(config.LOCATION.lower().replace("united kingdom", "uk"))
    client.scraper_input = options
    with _PageSession(options.proxies, clear_cookies=True) as session:
        client.session = create_session(session, options, headers)
        yield client


def fetch_details(client: LinkedIn, url: str, *, manual: bool = False) -> dict:
    posting = job_id(url)
    if not posting:
        raise ValueError(f"Expected a LinkedIn job URL: {url}")
    client.session.response = None
    client.warnings.clear()
    try:
        fields = client._fetch_details(posting)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise DetailError(f"Cannot parse details for job {posting}: {exc}") from exc
    response = client.session.response
    if not fields or response is None or job_id(response.url) != posting:
        status = response.status_code if response is not None else None
        retry = response.headers.get("Retry-After") if response is not None else None
        reason = client.warnings[-1] if client.warnings else "unexpected job page"
        raise DetailError(reason, status, retry)

    # Use JobSpy's own serializer for enum lists, nullable text and salary fields.
    row = JobPost(title="", job_url=url).model_copy(update=fields).model_dump()
    result = {key: row[key] for key in fields}
    if manual:
        soup = BeautifulSoup(response.text, "html.parser")
        title = soup.select_one("h1.top-card-layout__title, h1.topcard__title, h1")
        company = soup.select_one(".topcard__org-name-link, .topcard__flavor a, .topcard__flavor")
        location = soup.select_one(".topcard__flavor--bullet")
        if not title or not company:
            raise DetailError("Cannot identify the title and company on this job page")
        result.update(
            title=title.get_text(strip=True),
            company=company.get_text(strip=True),
            location=location.get_text(strip=True) if location else "",
            job_url=canonical_url(url),
        )
        result["is_remote"] = is_job_remote(result["title"], parse_location(result["location"]))
    return result
