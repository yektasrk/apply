"""Use the installed JobSpy parser with local responses, never live LinkedIn."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from jobspy.linkedin.constant import empty_page
from jobspy.util import RequestsRotating

from job_finder import add_job, archive, config, main, scraper, sheets
from job_finder import linkedin_client as linkedin


URL = "https://www.linkedin.com/jobs/view/"
DETAIL = """
    <h1 class="top-card-layout__title">Site Reliability Engineer</h1>
    <a class="topcard__org-name-link">Example</a>
    <span class="topcard__flavor--bullet">Berlin, Germany</span>
    <div class="show-more-less-html__markup"><p>Operate Kubernetes</p></div>
    <h3 class="description__job-criteria-subheader">Employment type</h3>
    <span class="description__job-criteria-text">Full-time</span>
    <div class="compensation__salary">€75,000.00/yr - €95,000.00/yr</div>
"""


def cards(*ids):
    return "".join(f"""
        <div class="base-search-card" data-entity-urn="urn:li:jobPosting:{i}">
          <h3 class="base-search-card__title">Platform Engineer</h3>
          <h4 class="base-search-card__subtitle"><a href="/org">Example</a></h4>
          <span class="job-search-card__location">Berlin, Germany</span>
          <time datetime="2026-12-26"></time>
        </div>""" for i in ids)


def response(text, code=200, url="", **headers):
    return SimpleNamespace(text=text, status_code=code, url=url, headers=headers)


@pytest.fixture
def http(monkeypatch):
    get = Mock()
    monkeypatch.setattr(RequestsRotating, "get", get)
    monkeypatch.setattr(scraper.time, "sleep", Mock())
    monkeypatch.setattr(config, "SEARCH_TERMS", ["SRE", "Platform"])
    monkeypatch.setattr(config, "LOCATION", "Germany")
    monkeypatch.setattr(config, "GOOGLE_SHEET_TAB", "Germany")
    monkeypatch.setattr(config, "FETCH_DESCRIPTION", True)
    monkeypatch.setattr(config, "RESULTS_WANTED", 50)
    return get


def test_discover_before_details_and_skip_both_sheets(http, monkeypatch):
    http.side_effect = [
        response(cards(101, 102, 103)),
        response(cards(103, 101)),
        response(DETAIL, url=URL + "103"),
    ]
    ws = Mock(title="Germany")
    monkeypatch.setattr(sheets, "get_existing_urls", lambda ws: {URL + "101/?trk=foo"})
    archived = Mock(return_value={"https://de.linkedin.com/jobs/view/platform-102"})
    monkeypatch.setattr(archive, "get_archived_urls", archived)
    result = scraper.scrape_all_terms(sheets.get_known_urls(ws))
    archived.assert_called_once_with(tab_title="Germany")
    assert [c.kwargs.get("params", {}).get("keywords") for c in http.call_args_list] == [
        "SRE", "Platform", None
    ]
    assert http.call_args_list[-1] == call(URL + "103")
    assert (result.duplicates, result.known, result.detail_requests) == (2, 2, 1)
    assert result.jobs.job_url.tolist() == [URL + "103"]
    row = sheets._prepare_df(result.jobs).iloc[0]
    assert row.title == "Platform Engineer"
    assert row.company == "Example"
    assert row.job_level == ""
    assert row.job_type == "fulltime"
    assert row.currency == "EUR"
    assert float(row.min_amount) == 75000
    assert row.description == "Operate Kubernetes"


def test_failed_empty_and_partial_searches_are_distinct(http, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, "SEARCH_TERMS", ["SRE", "Platform", "DevOps"])
    monkeypatch.setattr(config, "FETCH_DESCRIPTION", False)
    http.side_effect = [
        response("", 429), response(empty_page), response(cards(*range(10))), response("", 429)
    ]
    result = scraper.scrape_all_terms(set())
    assert [s.status for s in result.searches] == ["failed", "empty", "partial"]
    assert not result.all_failed
    assert len(result.jobs) == 10
    assert result.detail_requests == 0
    assert "search_429s=2" in result.summary()
    assert http.call_count == 4
    path = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    main.report_searches(result)
    assert "Platform: empty" in path.read_text()
    assert "DevOps: partial (10 cards) HTTP 429" in path.read_text()
    assert capsys.readouterr().out.count("::warning::") == 2


def test_all_searches_failed_exits_without_writes(http, monkeypatch):
    http.side_effect = [response("", 429), response("", 503)]
    monkeypatch.setattr("sys.argv", ["main", "--country", "germany"])
    monkeypatch.setattr(main, "validate_configs", Mock())
    monkeypatch.setattr(sheets, "get_worksheet", Mock())
    monkeypatch.setattr(sheets, "get_known_urls", Mock(return_value=set()))
    push = Mock()
    monkeypatch.setattr(sheets, "push_jobs", push)
    with pytest.raises(SystemExit, match="All LinkedIn searches failed"):
        asyncio.run(main.main())
    push.assert_not_called()


def test_detail_rate_limit_retains_card_and_honors_retry_after(http):
    http.side_effect = [
        response(cards(1)), response(cards(1, 2)),
        response("", 429, URL + "1", **{"Retry-After": "123"}),
        response(DETAIL, url=URL + "2"),
    ]
    result = scraper.scrape_all_terms(set())
    assert result.jobs.job_url.tolist() == [URL + "1", URL + "2"]
    assert result.detail_requests == 2
    assert result.detail_429s == result.missing_descriptions == 1
    assert result.jobs.iloc[1].description == "Operate Kubernetes"
    scraper.time.sleep.assert_called_with(123)


def test_partial_run_writes_only_new_jobs_and_notifies(http, monkeypatch):
    http.side_effect = [response("", 429), response(cards(1, 2)), response(DETAIL, url=URL + "2")]
    monkeypatch.setattr("sys.argv", ["main", "--country", "germany"])
    monkeypatch.setattr(main, "validate_configs", Mock())
    monkeypatch.setattr(sheets, "get_worksheet", Mock())
    monkeypatch.setattr(sheets, "get_known_urls", Mock(return_value={URL + "1"}))
    push = Mock(side_effect=lambda jobs: (len(jobs), 0, jobs))
    monkeypatch.setattr(sheets, "push_jobs", push)
    send = AsyncMock()
    monkeypatch.setattr(main.telegram_bot, "send", send)
    asyncio.run(main.main())
    assert push.call_args.args[0].job_url.tolist() == [URL + "2"]
    send.assert_awaited_once()


def test_unsupported_keyword_replaced_by_exact_manual_lookup(http):
    http.return_value = response(DETAIL, url=URL + "101")
    row = scraper.scrape_single_url("https://de.linkedin.com/jobs/view/sre-101?trk=xyz")
    http.assert_called_once_with(URL + "101")
    assert row.title == "Site Reliability Engineer"
    assert row.location == "Berlin, Germany"
    assert row.company == "Example"
    assert row.job_url == URL + "101"


def test_manual_duplicate_skips_network(http, monkeypatch):
    monkeypatch.setattr("sys.argv", ["add_job", "--country", "germany", URL + "101"])
    monkeypatch.setattr(sheets, "get_worksheet", Mock())
    monkeypatch.setattr(sheets, "get_known_urls", Mock(return_value={URL + "101/"}))
    add_job.main()
    http.assert_not_called()


def test_manual_rejects_non_linkedin_or_wrong_job(http):
    with pytest.raises(ValueError):
        scraper.scrape_single_url("https://notlinkedin.com/jobs/view/101")
    http.assert_not_called()
    http.return_value = response(DETAIL, url=URL + "102")
    with pytest.raises(linkedin.DetailError):
        scraper.scrape_single_url(URL + "101")


def test_archive_unavailable_stops_before_requests(http, monkeypatch):
    monkeypatch.setattr("sys.argv", ["main", "--country", "germany"])
    monkeypatch.setattr(main, "validate_configs", Mock())
    monkeypatch.setattr(sheets, "get_worksheet", Mock())
    monkeypatch.setattr(sheets, "get_existing_urls", Mock(return_value=set()))
    monkeypatch.setattr(archive, "get_archived_urls", Mock(side_effect=RuntimeError("archive down")))
    with pytest.raises(RuntimeError, match="archive down"):
        asyncio.run(main.main())
    http.assert_not_called()
