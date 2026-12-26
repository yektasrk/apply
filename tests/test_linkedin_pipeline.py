"""Use the installed JobSpy parser with local responses, never live LinkedIn."""
import asyncio
import time
import json

import gspread
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from jobspy.linkedin.constant import empty_page
from jobspy.util import RequestsRotating

from job_finder import add_job, archive, config, main, scraper, sheets
from job_finder import linkedin_client as linkedin, linkedin_state
from job_finder.linkedin_state import State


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
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    get = Mock()
    monkeypatch.setattr(RequestsRotating, "get", get)
    monkeypatch.setattr(scraper.time, "sleep", Mock())
    monkeypatch.setattr(config, "SEARCH_TERMS", ["SRE", "Platform"])
    monkeypatch.setattr(config, "LOCATION", "Germany")
    monkeypatch.setattr(config, "GOOGLE_SHEET_TAB", "Germany")
    monkeypatch.setattr(config, "FETCH_DESCRIPTION", True)
    monkeypatch.setattr(config, "RESULTS_WANTED", 50)
    monkeypatch.setattr(config, "LINKEDIN_COMBINE_TERMS", False)
    return get


@pytest.fixture
def run(monkeypatch, http):
    state = State()
    state.rollover()
    book = Mock()
    monkeypatch.setattr(sheets, "get_spreadsheet", lambda: book)
    monkeypatch.setattr(linkedin_state, "load", lambda b: (Mock(), state))
    monkeypatch.setattr(linkedin_state, "save", Mock())
    monkeypatch.setattr("sys.argv", ["main", "--country", "germany"])
    monkeypatch.setattr(main, "validate_configs", Mock())
    monkeypatch.setattr(main.telegram_bot, "send", AsyncMock())
    return state


def queued(*ids):
    return [["job_url", "title", "job_status", "description", "job_type", "currency", "min_amount"],
            *[[URL + str(i), "Platform Engineer", "", "", "", "", ""] for i in ids]]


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
    result = scraper.scrape_all_terms(sheets.get_known_urls(ws), State())
    archived.assert_called_once_with(tab_title="Germany")
    assert http.call_count == 2
    ws.get_all_values.return_value = queued(103)
    scraper.enrich(ws, State(), Mock(), 4)
    assert [c.kwargs.get("params", {}).get("keywords") for c in http.call_args_list] == [
        "SRE", "Platform", None
    ]
    assert http.call_args_list[-1] == call(URL + "103")
    assert (result.duplicates, result.known) == (2, 2)
    assert result.jobs.job_url.tolist() == [URL + "103"]
    row = sheets._prepare_df(result.jobs).iloc[0]
    assert row.title == "Platform Engineer"
    assert row.company == "Example"
    assert row.description == ""
    updates = {u["range"]: u["values"][0][0] for u in ws.batch_update.call_args.args[0]}
    assert updates["D2"] == "Operate Kubernetes"
    assert updates["E2"] == "fulltime"
    assert updates["F2"] == "EUR"
    assert float(updates["G2"]) == 75000


def test_failed_empty_and_partial_searches_are_distinct(http, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, "SEARCH_TERMS", ["SRE", "Platform", "DevOps"])
    monkeypatch.setattr(config, "FETCH_DESCRIPTION", False)
    http.side_effect = [
        response("", 503), response(empty_page), response(cards(*range(10))), response("", 429)
    ]
    result = scraper.scrape_all_terms(set(), State())
    assert [s.status for s in result.searches] == ["failed", "empty", "partial"]
    assert not result.all_failed
    assert len(result.jobs) == 10
    assert all("params" in c.kwargs for c in http.call_args_list)
    assert "search_429s=1" in result.summary()
    assert http.call_count == 4
    path = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    main.report_searches(result)
    assert "Platform: empty" in path.read_text()
    assert "DevOps: partial (10 cards) HTTP 429" in path.read_text()
    assert capsys.readouterr().out.count("::warning::") == 2


def test_all_searches_failed_exits_without_writes(http, monkeypatch, run):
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
    assert http.call_count == 1 and run.paused
    assert not run.completed
    linkedin_state.save.assert_called_once()


def test_detail_rate_limit_retains_card_and_honors_retry_after(http):
    ws = Mock(title="Germany")
    ws.get_all_values.return_value = queued(1, 2)
    http.return_value = response("", 429, URL + "1", **{"Retry-After": "7200"})
    state = State()
    save = Mock()
    summary = scraper.enrich(ws, state, save, 4)
    assert "remaining=2" in summary
    assert state.used == 1 and state.cooldown_until > time.time() + 7190
    assert save.call_count == 2
    ws.batch_update.assert_not_called()
    scraper.enrich(ws, state, save, 4)
    http.assert_called_once_with(URL + "1")
    state.cooldown_until = 0
    http.return_value = response(DETAIL, url=URL + "2")
    scraper.enrich(ws, state, save, 1)
    http.assert_called_with(URL + "2")


def test_partial_run_writes_only_new_jobs_and_notifies(http, monkeypatch, run):
    http.side_effect = [response(cards(1, 2)), response("", 429, **{"Retry-After": "7300"})]
    monkeypatch.setattr(sheets, "get_known_urls", Mock(return_value={URL + "1"}))
    push = Mock(side_effect=lambda jobs: (len(jobs), 0, jobs))
    monkeypatch.setattr(sheets, "push_jobs", push)
    asyncio.run(main.main())
    assert push.call_args.args[0].job_url.tolist() == [URL + "2"]
    main.telegram_bot.send.assert_awaited_once()
    assert run.cooldown_until > time.time() + 7290
    assert list(run.completed) == ["Germany:SRE"]
    asyncio.run(main.main())
    assert http.call_count == 2
    push.assert_called_once()


def test_incremental_or_search_and_page_cap(http, monkeypatch):
    monkeypatch.setattr(config, "LINKEDIN_COMBINE_TERMS", True)
    state = State()
    key = "Germany:SRE OR Platform"
    state.completed[key] = time.time() - 1800
    http.side_effect = [response(cards(*range(10))), response(cards(*range(10, 20)))]
    result = scraper.scrape_all_terms(set(), state)
    params = http.call_args_list[0].kwargs["params"]
    assert params["keywords"] == "SRE OR Platform" and params["f_TPR"] == "r3600"
    assert len(result.jobs) == 20 and http.call_count == 2
    assert state.window(key, state.completed[key] + 3600) == 2
    assert state.window(key, state.completed[key] + 172800) == 36


def test_sheet_failure_does_not_advance_search(http, monkeypatch, run):
    monkeypatch.setattr(sheets, "get_known_urls", lambda ws: set())
    monkeypatch.setattr(sheets, "push_jobs", Mock(side_effect=RuntimeError("write failed")))
    http.return_value = response(cards(1))
    with pytest.raises(RuntimeError, match="write failed"):
        asyncio.run(main.main())
    assert not run.completed
    main.telegram_bot.send.assert_not_awaited()


def test_both_countries_run_before_details_and_rotate(http, monkeypatch, run):
    monkeypatch.setattr("sys.argv", ["main", "--country", "all"])
    monkeypatch.setattr(config, "LINKEDIN_COMBINE_TERMS", True)
    monkeypatch.setattr(sheets, "get_known_urls", lambda ws: set())
    monkeypatch.setattr(config, "FETCH_DESCRIPTION", False)
    http.return_value = response(empty_page)
    asyncio.run(main.main())
    asyncio.run(main.main())
    assert [c.kwargs["params"]["location"] for c in http.call_args_list] == [
        "Netherlands", "Germany", "Germany", "Netherlands"
    ]
    assert [c.kwargs["params"]["f_TPR"] for c in http.call_args_list] == [
        "r129600", "r129600", "r3600", "r3600"
    ]


def test_enrichment_rechecks_row_and_protects_existing_values(http):
    ws = Mock(title="Germany")
    initial = queued(1, 2, 3, 4, 5)
    initial[2][2] = "Not Suitable"
    initial[3][2] = "Applied"
    initial[4][3] = "manual"
    initial[5][2] = "Closed"
    moved = queued(2, 1)
    moved[2][4] = "manual"
    ws.get_all_values.side_effect = [initial, moved]
    http.return_value = response(DETAIL, url=URL + "1")
    scraper.enrich(ws, State(), Mock(), 4)
    http.assert_called_once_with(URL + "1")
    cells = {u["range"] for u in ws.batch_update.call_args.args[0]}
    assert "D3" in cells and "E3" not in cells and "D2" not in cells


def test_shared_daily_limit_and_adaptation(http):
    ws = Mock(title="Germany")
    ws.get_all_values.return_value = queued(1, 2)
    state = State()
    state.rollover()
    state.used = 39
    http.return_value = response(DETAIL, url=URL + "1")
    scraper.enrich(ws, state, Mock(), 4)
    scraper.enrich(ws, state, Mock(), 4)
    assert state.used == http.call_count + 39 == 40
    state.pause()
    state.day = "yesterday"
    state.rollover()
    assert state.limit == 20 and state.used == 0
    state.day, state.used = "yesterday", 1
    state.rollover()
    assert state.limit == 30


def test_persistent_state_roundtrip_and_bad_data():
    book = Mock()
    book.worksheet.side_effect = gspread.WorksheetNotFound
    ws = book.add_worksheet.return_value
    ws.get.return_value = [[linkedin_state.SCHEMA], ["{}"]]
    store, state = linkedin_state.load(book)
    ws.hide.assert_called_once()
    state.pause()
    linkedin_state.save(store, state)
    data = ws.update_cell.call_args.args[2]
    assert json.loads(data)["throttled"]
    book.worksheet.side_effect = None
    book.worksheet.return_value = ws
    ws.get.return_value = [[linkedin_state.SCHEMA], [data]]
    assert linkedin_state.load(book)[1].paused
    ws.get.return_value = [["unrelated"]]
    with pytest.raises(RuntimeError, match="Refusing"):
        linkedin_state.load(book)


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


def test_archive_unavailable_stops_before_requests(http, monkeypatch, run):
    monkeypatch.setattr("sys.argv", ["main", "--country", "germany"])
    monkeypatch.setattr(main, "validate_configs", Mock())
    monkeypatch.setattr(sheets, "get_worksheet", Mock())
    monkeypatch.setattr(sheets, "get_existing_urls", Mock(return_value=set()))
    monkeypatch.setattr(archive, "get_archived_urls", Mock(side_effect=RuntimeError("archive down")))
    with pytest.raises(RuntimeError, match="archive down"):
        asyncio.run(main.main())
    http.assert_not_called()

def test_delayed_scheduled_runs_do_not_burst(http, monkeypatch, run):
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setattr("sys.argv", ["main", "--country", "all"])
    monkeypatch.setattr(config, "LINKEDIN_COMBINE_TERMS", True)
    monkeypatch.setattr(config, "FETCH_DESCRIPTION", False)
    monkeypatch.setattr(sheets, "get_known_urls", lambda ws: set())
    http.return_value = response(empty_page)
    asyncio.run(main.main())
    asyncio.run(main.main())
    assert http.call_count == 2
    run.last_scheduled -= 1800
    asyncio.run(main.main())
    assert http.call_count == 4


def test_supplement_resumes_full_pages_and_rotates_terms(http, monkeypatch):
    monkeypatch.setattr(config, "LINKEDIN_COMBINE_TERMS", True)
    state = State()
    http.side_effect = [
        response(cards(*range(10))), response(cards(*range(10, 20))),
        response(empty_page), response(cards(20, 21)),
    ]
    first = scraper.scrape_all_terms(set(), state, supplement=True)
    assert not state.sweeps and not first.checkpoints
    state.sweeps.update(first.sweeps)
    assert state.sweeps["Germany:SRE"]["offset"] == 20
    second = scraper.scrape_all_terms(set(), state, supplement=True)
    state.sweeps.update(second.sweeps)
    third = scraper.scrape_all_terms({URL + "20"}, state, supplement=True)
    state.sweeps.update(third.sweeps)
    assert third.jobs.job_url.tolist() == [URL + "21"]
    assert not scraper.due_terms(state, time.time())
    tomorrow = time.time() + 86401
    # Platform finished first. SRE was attempted more recently to finish page 3.
    assert scraper.due_terms(state, tomorrow) == ["Platform"]
    state.sweeps["Germany:Platform"]["next_due"] = tomorrow + 86400
    assert scraper.due_terms(state, tomorrow) == ["SRE"]
    params = [c.kwargs["params"] for c in http.call_args_list]
    assert [p["keywords"] for p in params] == ["SRE", "SRE", "Platform", "SRE"]
    assert [p["start"] for p in params] == [0, 10, 0, 20]
    assert params[0]["f_TPR"] == "r86400"
    assert not state.completed


def test_supplement_partial_and_write_failure_keep_previous_offset(http, monkeypatch, run):
    monkeypatch.setattr("sys.argv", ["main", "--country", "germany", "--mode", "supplement"])
    monkeypatch.setattr(config, "SEARCH_TERMS", ["SRE"])
    monkeypatch.setattr(sheets, "get_known_urls", lambda ws: set())
    monkeypatch.setattr(sheets, "push_jobs", lambda jobs: (len(jobs), 0, jobs))
    run.sweeps["Germany:SRE"] = {"offset": 20}
    http.side_effect = [response(cards(*range(10))), response("", 429), response(cards(11))]
    asyncio.run(main.main())
    assert run.paused and run.sweeps["Germany:SRE"]["offset"] == 20
    assert "next_due" not in run.sweeps["Germany:SRE"]
    run.cooldown_until = 0
    monkeypatch.setattr(sheets, "push_jobs", Mock(side_effect=RuntimeError("write failed")))
    with pytest.raises(RuntimeError, match="write failed"):
        asyncio.run(main.main())
    assert run.sweeps["Germany:SRE"]["offset"] == 20


def test_details_mode_oldest_first_all_untriaged_no_discovery(http, monkeypatch, run):
    monkeypatch.setattr("sys.argv", ["main", "--country", "germany", "--mode", "details"])
    monkeypatch.setattr(main, "validate_configs", Mock(side_effect=AssertionError))
    monkeypatch.setattr(sheets, "get_known_urls", Mock(side_effect=AssertionError))
    ws = sheets.get_spreadsheet().worksheet.return_value
    ws.title = "Germany"
    rows = queued(1, 2, 3, 4)
    rows[0] += ["scraped_at", "applied_at"]
    rows[1][1] = "Cloud Automation Specialist"
    rows[2][1] = "AWS Engineer"
    rows[1] += ["2026-11-12", ""]
    rows[2] += ["2026-11-10", ""]
    rows[3] += ["2026-11-09", "2026-11-09"]
    rows[4][2] = "Not Suitable"
    ws.get_all_values.return_value = rows
    http.side_effect = [response("", 503), response(DETAIL, url=URL + "1")]
    asyncio.run(main.main())
    assert http.call_args_list == [call(URL + "2"), call(URL + "1")]
    assert "2" in run.retry_details
    rows[1][3] = "filled"
    asyncio.run(main.main())
    assert http.call_count == 2
    main.telegram_bot.send.assert_not_awaited()


def test_employer_backfill_only_exact_blank_live_urls():
    ws = Mock(title="Germany")
    url = "https://example.org/careers/1"
    ws.get_all_values.return_value = [
        ["job_url", "title", "job_status", "description"],
        [url, "Engineer", "", ""],
        [url + "2", "Engineer", "Applied", ""],
        [url + "3", "Engineer", "", "existing"],
    ]
    assert scraper.fill_details(ws, {url + suffix: {"description": "new"}
                                     for suffix in ("", "2", "3", "4")}) == 1
    ws.batch_update.assert_called_once_with([{"range": "D2", "values": [["new"]]}],
                                            value_input_option="RAW")
