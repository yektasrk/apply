import unittest
import urllib.error
from argparse import Namespace
from unittest import mock

from job_finder.linkedin_state import State
from job_finder.check_availability import (
    Availability,
    LINKEDIN_CONFIRMED_CLOSED_REASON,
    LINKEDIN_EMPTY_ACTION_REASON,
    _check_worksheet,
    _classify_response,
    check_job_url,
)


LINKEDIN_URL = "https://www.linkedin.com/jobs/view/4374108909/"
LINKEDIN_API_URL = (
    "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4374108909"
)


def _linkedin_page(cta: str) -> str:
    return f"""
        <div data-semaphore-content-type="job"
             data-semaphore-content-urn="urn:li:jobposting:4374108909">
          <div class="top-card-layout__cta-container">
            {cta}
          </div>
        </div>
    """


class ClassifyResponseTests(unittest.TestCase):
    def test_single_empty_linkedin_action_area_is_unknown(self) -> None:
        availability = _classify_response(
            200,
            LINKEDIN_API_URL,
            _linkedin_page(""),
            LINKEDIN_URL,
        )

        self.assertEqual(availability.state, "unknown")
        self.assertEqual(availability.reason, LINKEDIN_EMPTY_ACTION_REASON)

    def test_any_linkedin_action_control_keeps_job_active(self) -> None:
        availability = _classify_response(
            200,
            LINKEDIN_API_URL,
            _linkedin_page(
                '<button class="new-linkedin-action-class">Apply</button>'
            ),
            LINKEDIN_URL,
        )

        self.assertEqual(availability.state, "active")


class CheckJobUrlTests(unittest.TestCase):
    @mock.patch("job_finder.check_availability._request_url")
    def test_empty_action_area_on_both_responses_is_closed(self, request_url) -> None:
        request_url.side_effect = [
            (200, LINKEDIN_API_URL, _linkedin_page("")),
            (200, LINKEDIN_URL, _linkedin_page("")),
        ]

        availability = check_job_url(LINKEDIN_URL, timeout=15)

        self.assertEqual(availability.state, "closed")
        self.assertEqual(availability.reason, LINKEDIN_CONFIRMED_CLOSED_REASON)

    @mock.patch("job_finder.check_availability._request_url")
    def test_one_empty_response_and_one_failure_is_unknown(self, request_url) -> None:
        request_url.side_effect = [
            (200, LINKEDIN_API_URL, _linkedin_page("")),
            urllib.error.URLError("temporary failure"),
        ]

        availability = check_job_url(LINKEDIN_URL, timeout=15)

        self.assertEqual(availability.state, "unknown")

    def test_non_linkedin_page_without_apply_action_is_active(self) -> None:
        availability = _classify_response(
            200,
            "https://example.com/jobs/4374108909",
            _linkedin_page(""),
            "https://example.com/jobs/4374108909",
        )

        self.assertEqual(availability.state, "active")


class FakeWorksheet:
    title = "United Kingdom"

    def __init__(self, values: list[list[str]]) -> None:
        self.values = values
        self.batch_updates: list[list[dict]] = []

    def get_all_values(self) -> list[list[str]]:
        return self.values

    def batch_update(self, updates: list[dict], value_input_option: str) -> None:
        self.assert_raw(value_input_option)
        self.batch_updates.append([dict(update) for update in updates])

    @staticmethod
    def assert_raw(value_input_option: str) -> None:
        if value_input_option != "RAW":
            raise AssertionError(f"unexpected value input option: {value_input_option}")


def _worksheet_args(*, dry_run: bool, write_batch_size: int) -> Namespace:
    return Namespace(
        closed_value="Closed",
        dry_run=dry_run,
        force=False,
        limit=0,
        rate_limit_cooldown=60,
        sleep=0,
        timeout=15,
        write_batch_size=write_batch_size,
    )


class CheckWorksheetTests(unittest.TestCase):
    @mock.patch("job_finder.check_availability.linkedin_state.save")
    @mock.patch("job_finder.check_availability.check_job_url")
    def test_share_first_linkedin_429_and_continue_other_hosts(self, check_url, save):
        check_url.side_effect = [Availability("unknown", "HTTP 429", True, 7200),
                                 Availability("active", "OK")]
        ws = FakeWorksheet([["job_status", "job_url"], ["Suitable", LINKEDIN_URL],
                            ["Suitable", LINKEDIN_URL + "?foo"], ["Suitable", "https://example.com/job"]])
        args = _worksheet_args(dry_run=False, write_batch_size=10)
        state = State()
        args.linkedin_checkpoint = (mock.Mock(), state)
        counts = _check_worksheet(ws, args)
        self.assertTrue(state.paused)
        self.assertEqual(counts["deferred"], 2)
        self.assertEqual(counts["active"], 1)
        self.assertEqual(check_url.call_count, 2)
        save.assert_called_once_with(*args.linkedin_checkpoint)

    @mock.patch("job_finder.check_availability.check_job_url")
    def test_writes_pending_updates_after_each_checked_batch(self, check_url) -> None:
        check_url.return_value = Availability("closed", "test closure")
        worksheet = FakeWorksheet(
            [["job_status", "title", "job_url"]]
            + [
                ["Suitable", f"Job {number}", f"https://example.com/{number}"]
                for number in range(1, 6)
            ]
        )

        counts = _check_worksheet(
            worksheet,
            _worksheet_args(dry_run=False, write_batch_size=2),
        )

        self.assertEqual([len(batch) for batch in worksheet.batch_updates], [2, 2, 1])
        self.assertEqual(
            [[update["range"] for update in batch] for batch in worksheet.batch_updates],
            [["A2", "A3"], ["A4", "A5"], ["A6"]],
        )
        self.assertEqual(counts["checked"], 5)
        self.assertEqual(counts["updated"], 5)

    @mock.patch("job_finder.check_availability.check_job_url")
    def test_dry_run_counts_batches_without_writing(self, check_url) -> None:
        check_url.return_value = Availability("closed", "test closure")
        worksheet = FakeWorksheet(
            [
                ["job_status", "title", "job_url"],
                ["Suitable", "Job 1", "https://example.com/1"],
                ["Suitable", "Job 2", "https://example.com/2"],
                ["Suitable", "Job 3", "https://example.com/3"],
            ]
        )

        counts = _check_worksheet(
            worksheet,
            _worksheet_args(dry_run=True, write_batch_size=2),
        )

        self.assertEqual(worksheet.batch_updates, [])
        self.assertEqual(counts["updated"], 3)

    @mock.patch("job_finder.check_availability.check_job_url")
    def test_applied_rows_are_skipped_even_with_force(self, check_url) -> None:
        check_url.return_value = Availability("closed", "test closure")
        worksheet = FakeWorksheet(
            [
                ["job_status", "title", "job_url"],
                ["Applied", "Already submitted", "https://example.com/applied"],
                ["Suitable", "Still eligible", "https://example.com/suitable"],
            ]
        )

        args = _worksheet_args(dry_run=False, write_batch_size=100)
        args.force = True
        counts = _check_worksheet(worksheet, args)

        self.assertEqual(
            [[update["range"] for update in batch] for batch in worksheet.batch_updates],
            [["A3"]],
        )
        self.assertEqual(counts["checked"], 1)
        self.assertEqual(counts["updated"], 1)
        self.assertEqual(counts["protected"], 1)

    @mock.patch("job_finder.check_availability.check_job_url")
    def test_untriaged_and_suitable_rows_are_checked(self, check_url) -> None:
        check_url.return_value = Availability("closed", "test closure")
        worksheet = FakeWorksheet(
            [
                ["job_status", "title", "job_url"],
                ["", "Untriaged", "https://example.com/untriaged"],
                ["Not Suitable", "Rejected", "https://example.com/rejected"],
                ["Suitable", "Worth applying", "https://example.com/suitable"],
            ]
        )

        counts = _check_worksheet(
            worksheet,
            _worksheet_args(dry_run=False, write_batch_size=100),
        )

        self.assertEqual(counts["checked"], 2)
        self.assertEqual(counts["protected"], 1)
        self.assertEqual(
            [[update["range"] for update in batch] for batch in worksheet.batch_updates],
            [["A2", "A4"]],
        )

    @mock.patch("job_finder.check_availability.check_job_url")
    def test_rows_with_application_evidence_are_skipped(self, check_url) -> None:
        check_url.return_value = Availability("closed", "test closure")
        worksheet = FakeWorksheet(
            [
                ["job_status", "application_result", "applied_at", "title", "job_url"],
                ["Suitable", "Resume Reject", "", "Outcome recorded", "https://example.com/1"],
                ["Suitable", "", "2026-07-24 15:30 Asia/Tehran", "Submitted", "https://example.com/2"],
                ["Suitable", "", "", "Still open", "https://example.com/3"],
            ]
        )

        counts = _check_worksheet(
            worksheet,
            _worksheet_args(dry_run=False, write_batch_size=100),
        )

        self.assertEqual(counts["checked"], 1)
        self.assertEqual(counts["protected"], 2)
        self.assertEqual(
            [[update["range"] for update in batch] for batch in worksheet.batch_updates],
            [["A4"]],
        )

    @mock.patch("job_finder.check_availability.check_job_url")
    def test_application_evidence_survives_force(self, check_url) -> None:
        check_url.return_value = Availability("closed", "test closure")
        worksheet = FakeWorksheet(
            [
                ["job_status", "application_result", "applied_at", "title", "job_url"],
                ["Suitable", "Resume Send", "", "Outcome recorded", "https://example.com/1"],
                ["", "", "2026-07-24 15:30 Asia/Tehran", "Submitted", "https://example.com/2"],
            ]
        )

        args = _worksheet_args(dry_run=False, write_batch_size=100)
        args.force = True
        counts = _check_worksheet(worksheet, args)

        self.assertEqual(counts["checked"], 0)
        self.assertEqual(counts["protected"], 2)
        self.assertEqual(worksheet.batch_updates, [])


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        self.args = _worksheet_args(dry_run=False, write_batch_size=100)
        self.ws = FakeWorksheet([
            ["job_status", "job_url"],
            ["Suitable", LINKEDIN_URL],
            ["Suitable", "https://de.linkedin.com/jobs/view/123"],
            ["Suitable", "https://example.com/42"],
        ])

    @mock.patch("job_finder.check_availability._request_url")
    def test_numeric_employer_url_does_not_contact_linkedin(self, request):
        url = "https://example.com/42"
        request.return_value = (200, url, "ok")
        check_job_url(url, 15)
        request.assert_called_once_with(url, 15)

    @mock.patch("job_finder.check_availability._request_url")
    def test_rate_limit_overrides_tentative_closure(self, request):
        request.side_effect = [(404, LINKEDIN_API_URL, ""),
                               urllib.error.HTTPError(LINKEDIN_URL, 429, "", {"Retry-After": "7200"}, None)]
        result = check_job_url(LINKEDIN_URL, 15)
        self.assertTrue(result.rate_limited)
        self.assertFalse(result.is_closed)
        self.assertEqual(result.retry_after, 7200)

    @mock.patch("job_finder.check_availability.random.uniform", return_value=0)
    @mock.patch("job_finder.check_availability.time.sleep")
    @mock.patch("job_finder.check_availability.time.time")
    @mock.patch("job_finder.check_availability.check_job_url")
    def test_other_host_progress_and_bounded_backoff(self, check, now, sleep, jitter):
        now.return_value = 1000
        def advance(seconds):
            now.return_value += seconds
        sleep.side_effect = advance
        limited = Availability("unknown", "429", True)
        check.side_effect = [limited, Availability("active", "200"), limited, limited]
        counts = _check_worksheet(self.ws, self.args)
        self.assertEqual([c.args[0] for c in check.call_args_list],
                         [LINKEDIN_URL, "https://example.com/42", LINKEDIN_URL, LINKEDIN_URL])
        self.assertEqual(sleep.call_args_list, [mock.call(60), mock.call(120)])
        self.assertEqual(counts["eligible"], 3)
        self.assertEqual(counts["checked"], 2)
        self.assertEqual(counts["verified"], 1)
        self.assertEqual(counts["deferred"], 2)
        self.assertEqual(counts["failed"], 0)
        self.assertEqual(self.ws.batch_updates, [])

    @mock.patch("job_finder.check_availability.check_job_url")
    def test_resume_by_url_after_reorder_and_long_retry_after(self, check):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as tmp:
            self.args.state_file = Path(tmp) / "state.json"
            check.side_effect = [Availability("unknown", "429", True, 7200), Availability("active", "200")]
            counts = _check_worksheet(self.ws, self.args)
            self.assertEqual(counts["deferred"], 2)
            self.assertNotIn("linkedin.com", self.args.state_file.read_text())
            self.ws.values.insert(1, self.ws.values.pop())
            check.reset_mock()
            check.side_effect = None
            check.return_value = Availability("active", "200")
            self.assertEqual(_check_worksheet(self.ws, self.args)["deferred"], 2)
            with mock.patch("job_finder.check_availability.time.time", return_value=10**10):
                self.assertEqual(_check_worksheet(self.ws, self.args)["verified"], 3)
            self.assertEqual(check.call_args_list[1].args[0], LINKEDIN_URL)

    @mock.patch("job_finder.check_availability.check_job_url")
    def test_changed_rows_are_not_overwritten(self, check):
        check.return_value = Availability("closed", "404")
        self.ws.get_all_values = mock.Mock(side_effect=[self.ws.values, [self.ws.values[0]]])
        self.assertEqual(_check_worksheet(self.ws, self.args)["updated"], 0)
        self.assertFalse(self.ws.batch_updates)

    @mock.patch("job_finder.check_availability.time.sleep")
    @mock.patch("job_finder.check_availability.time.time")
    @mock.patch("job_finder.check_availability.check_job_url")
    def test_retry_after_recovery_counts_row_once(self, check, now, sleep):
        self.ws.values = self.ws.values[:2]
        now.return_value = 100
        sleep.side_effect = lambda seconds: setattr(now, "return_value", 100 + seconds)
        check.side_effect = [Availability("unknown", "429", True, 90), Availability("active", "200")]
        counts = _check_worksheet(self.ws, self.args)
        sleep.assert_called_once()
        self.assertTrue(90 <= sleep.call_args.args[0] <= 96)
        self.assertEqual(counts["attempts"], 2)
        self.assertEqual(counts["checked"], 1)
        self.assertEqual(counts["verified"], 1)
        self.assertEqual(counts["unknown"], 0)


if __name__ == "__main__":
    unittest.main()


def test_rolling_persists_across_reordering_and_retries_unknown(tmp_path, monkeypatch):
    from job_finder import check_availability as checks

    ws = FakeWorksheet([["job_status", "job_url"], ["", "https://example.org/1"],
                        ["Suitable", "https://example.org/2"], ["", "https://example.org/3"]])
    args = _worksheet_args(dry_run=False, write_batch_size=10)
    args.state_file, args.limit, args.rolling = tmp_path / "checks.json", 2, True
    now = mock.Mock(return_value=10000)
    monkeypatch.setattr(checks.time, "time", now)
    check = mock.Mock(side_effect=[Availability("active", "OK"), Availability("unknown", "timeout"),
                                  Availability("active", "OK"), Availability("closed", "gone")])
    monkeypatch.setattr(checks, "check_job_url", check)
    assert _check_worksheet(ws, args)["deferred"] == 1
    ws.values.insert(1, ws.values.pop())
    assert _check_worksheet(ws, args)["checked"] == 1
    assert _check_worksheet(ws, args)["checked"] == 0
    now.return_value += 3601
    assert _check_worksheet(ws, args)["closed"] == 1
    assert [c.args[0][-1] for c in check.call_args_list] == ["1", "2", "3", "2"]
    assert ws.batch_updates == [[{"range": "A4", "values": [["Closed"]]}]]
    assert "example.org" not in args.state_file.read_text()


def test_rolling_reuses_verified_job_description_and_preserves_case(tmp_path, monkeypatch):
    from job_finder import check_availability as checks

    ws = FakeWorksheet([["job_status", "title", "job_url", "description"],
                        ["", "Engineer", LINKEDIN_URL, ""]])
    args = _worksheet_args(dry_run=False, write_batch_size=10)
    args.state_file, args.limit, args.rolling = tmp_path / "checks.json", 1, True
    html = checks._decode_page(b'<div class="show-more-less-html__markup"><p>Use Go and SQL</p></div>')
    request = mock.Mock(return_value=(200, LINKEDIN_API_URL, html))
    monkeypatch.setattr(checks, "_request_url", request)
    assert _check_worksheet(ws, args)["descriptions"] == 1
    assert ws.batch_updates == [[{"range": "D2", "values": [["Use Go and SQL"]]}]]
    request.assert_called_once()
    assert checks._posting_description(html, LINKEDIN_URL, LINKEDIN_API_URL + "9") == ""


def test_employer_description_requires_a_single_matching_posting():
    from job_finder.check_availability import _posting_description

    url = "https://example.org/1"
    body = ('<script type="application/ld+json">{"@type":"JobPosting",'
            '"description":"<p>Build APIs</p>"}</script>')
    assert _posting_description(body, url, url) == "Build APIs"
    assert not _posting_description(body + body, url, url)
    assert not _posting_description(body, url, url + "/jobs")


def test_guest_404_followed_by_timeout_does_not_close_a_job(monkeypatch):
    from job_finder import check_availability as checks

    monkeypatch.setattr(checks, "_request_url", mock.Mock(side_effect=[
        (404, LINKEDIN_API_URL, ""), TimeoutError()
    ]))
    assert check_job_url(LINKEDIN_URL, timeout=5).state == "unknown"
