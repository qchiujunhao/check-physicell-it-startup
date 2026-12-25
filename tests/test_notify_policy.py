import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "notify_slack_policy",
    Path(__file__).resolve().parent.parent / "scripts" / "notify_slack.py",
)
notify_slack = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(notify_slack)

Decision = notify_slack.Decision
decide = notify_slack.decide

DAY_1 = datetime(2026, 12, 13, 0, 17, tzinfo=UTC)
DAY_1_LATER = datetime(2026, 12, 13, 12, 17, tzinfo=UTC)
DAY_2 = datetime(2026, 12, 14, 6, 17, tzinfo=UTC)

OK = {"status": "ok", "success": True}
SLOW = {"status": "slow", "success": True}
FAIL = {"status": "fail", "success": False, "failure_stage": "job_timeout"}
TIMED_OUT = {"status": "slow", "success": False, "timed_out": True}
POSTED_TODAY = {"last_ok_post_date": "2026-12-13"}


# --- decide -----------------------------------------------------------------


@pytest.mark.parametrize("result", [FAIL, TIMED_OUT, None])
def test_first_unsuccessful_run_is_quiet(result) -> None:
    assert decide(result, POSTED_TODAY, DAY_1_LATER) == Decision("quiet")


@pytest.mark.parametrize("result", [FAIL, TIMED_OUT, None])
def test_second_unsuccessful_run_in_a_row_alerts(result) -> None:
    state = {"unsuccessful_runs": 1, "unsuccessful_since": "2026-12-13T00:17:00+00:00"}
    decision = decide(result, state, DAY_1_LATER)
    assert decision == Decision(
        "alert", "*Failing:* 2 unsuccessful runs in a row, since 2026-12-13 00:17 UTC."
    )


def test_alert_threshold_is_configurable() -> None:
    assert decide(FAIL, {}, DAY_1, alert_after=1).kind == "alert"
    assert decide(FAIL, {"unsuccessful_runs": 1}, DAY_1, alert_after=3).kind == "quiet"


def test_ongoing_streak_reminds_once_a_day() -> None:
    state = {
        "unsuccessful_runs": 3,
        "unsuccessful_since": "2026-12-13T00:17:00+00:00",
        "alerted": True,
        "last_alert_date": "2026-12-13",
    }
    assert decide(FAIL, state, DAY_1_LATER).kind == "quiet"
    reminder = decide(FAIL, state, DAY_2)
    assert reminder.kind == "reminder"
    assert reminder.note.startswith("*Still failing:* 4 unsuccessful runs in a row")


def test_success_after_an_alert_is_a_recovery() -> None:
    state = {
        "unsuccessful_runs": 2,
        "unsuccessful_since": "2026-12-13T00:17:00+00:00",
        "alerted": True,
        **POSTED_TODAY,
    }
    assert decide(SLOW, state, DAY_1_LATER) == Decision(
        "recovery",
        "*Recovered:* first successful run after 2 unsuccessful runs, "
        "since 2026-12-13 00:17 UTC.",
    )


def test_success_after_an_unreported_failure_is_quiet() -> None:
    state = {"unsuccessful_runs": 1, **POSTED_TODAY}
    assert decide(OK, state, DAY_1_LATER).kind == "quiet"


@pytest.mark.parametrize("result", [OK, SLOW])
def test_first_success_of_the_day_is_the_summary(result) -> None:
    assert (
        decide(result, {"last_ok_post_date": "2026-12-12"}, DAY_1).kind == "heartbeat"
    )
    assert decide(result, {}, DAY_1).kind == "heartbeat"
    assert decide(result, POSTED_TODAY, DAY_1_LATER).kind == "quiet"


@pytest.mark.parametrize("result", [OK, FAIL, None])
def test_manual_runs_are_always_posted(result) -> None:
    assert decide(result, POSTED_TODAY, DAY_1_LATER, manual=True).kind == "manual"


def test_alert_wins_over_manual() -> None:
    state = {"unsuccessful_runs": 1}
    assert decide(FAIL, state, DAY_1, manual=True).kind == "alert"


@pytest.mark.parametrize(("raw", "expected"), [("", 2), ("3", 3), ("0", 1), ("x", 2)])
def test_alert_after_reads_the_environment(monkeypatch, raw, expected) -> None:
    monkeypatch.setenv("SLACK_ALERT_AFTER_FAILURES", raw)
    assert notify_slack._alert_after() == expected


# --- next_state ---------------------------------------------------------------


def _next(result, state, now, kind, posted=None):
    decision = Decision(kind)
    if posted is None:
        posted = decision.post
    return notify_slack.next_state(result, state, now, decision=decision, posted=posted)


def test_quiet_failure_is_remembered_for_the_summary() -> None:
    result = FAIL | {"timestamp": "2026-12-13T12:17:30+00:00", "startup_seconds": 602.1}
    new = _next(result, POSTED_TODAY, DAY_1_LATER, "quiet")
    assert new["unsuccessful_runs"] == 1
    assert new["unsuccessful_since"] == "2026-12-13T12:17:00+00:00"
    assert new["quiet_runs"] == [
        {
            "at": "2026-12-13T12:17:30+00:00",
            "status": "fail",
            "seconds": 602.1,
            "stage": "job_timeout",
        }
    ]
    assert new["quiet_ok_runs"] == 1


def test_missing_result_is_remembered_as_no_result() -> None:
    new = _next(None, {}, DAY_1, "quiet")
    assert new["quiet_runs"][0]["stage"] == "no_result"


def test_unreported_streak_ends_with_the_next_success() -> None:
    state = {"unsuccessful_runs": 1, "unsuccessful_since": "x", **POSTED_TODAY}
    new = _next(OK, state, DAY_1_LATER, "quiet")
    assert new["unsuccessful_runs"] == 0
    assert new["unsuccessful_since"] is None
    assert new["quiet_ok_runs"] == 1


def test_posted_alert_marks_the_streak() -> None:
    state = {"unsuccessful_runs": 1, "quiet_ok_runs": 2, "quiet_runs": [{"at": "x"}]}
    new = _next(FAIL, state, DAY_1, "alert")
    assert new["alerted"] is True
    assert new["last_alert_date"] == "2026-12-13"
    assert new["unsuccessful_runs"] == 2
    assert new["quiet_ok_runs"] == 0 and new["quiet_runs"] == []


def test_unsent_alert_is_retried() -> None:
    new = _next(FAIL, {"unsuccessful_runs": 1}, DAY_1, "alert", posted=False)
    assert new["alerted"] is False
    assert decide(FAIL, new, DAY_1_LATER).kind == "alert"


def test_posted_recovery_clears_the_streak() -> None:
    state = {"unsuccessful_runs": 2, "alerted": True, "last_alert_date": "2026-12-13"}
    new = _next(OK, state, DAY_1_LATER, "recovery")
    assert new["unsuccessful_runs"] == 0
    assert new["alerted"] is False
    assert new["last_ok_post_date"] == "2026-12-13"


def test_unsent_recovery_is_retried() -> None:
    state = {"unsuccessful_runs": 2, "alerted": True}
    new = _next(OK, state, DAY_1_LATER, "recovery", posted=False)
    assert decide(OK, new, DAY_1_LATER).kind == "recovery"


def test_unsent_summary_is_retried() -> None:
    new = _next(OK, {"last_ok_post_date": "2026-12-12"}, DAY_1, "heartbeat", False)
    assert decide(OK, new, DAY_1_LATER).kind == "heartbeat"


def test_quiet_runs_are_capped() -> None:
    state = dict(POSTED_TODAY)
    for _ in range(25):
        state = _next(OK, state, DAY_1_LATER, "quiet")
    assert state["quiet_ok_runs"] == 25
    assert len(state["quiet_runs"]) == notify_slack._MAX_TABLE_RUNS


@pytest.mark.parametrize("content", ["", "not json", "[1, 2]", '{"quiet_ok_runs": -4}'])
def test_unreadable_state_is_treated_as_empty(tmp_path, content) -> None:
    path = tmp_path / "state.json"
    path.write_text(content)
    state = notify_slack.load_state(path)
    assert notify_slack._count(state, "quiet_ok_runs") == 0
    assert decide(OK, state, DAY_1).kind == "heartbeat"


# --- daily summary --------------------------------------------------------------


def _ok_at(when: str, seconds: float, status: str = "ok") -> dict:
    return {
        "status": status,
        "success": True,
        "timestamp": when,
        "startup_seconds": seconds,
        "environment": "https://usegalaxy.org",
        "tool_id": "physicell/1.0",
    }


SUMMARY_STATE = {
    "quiet_ok_runs": 2,
    "quiet_runs": [
        {
            "at": "2026-12-13T12:17:30+00:00",
            "status": "fail",
            "seconds": 602.1,
            "stage": "job_timeout",
        },
        {"at": "2026-12-13T18:17:30+00:00", "status": "slow", "seconds": 156.04},
    ],
}


def test_summary_text_is_a_table_ending_with_this_run() -> None:
    text = notify_slack.heartbeat_text(
        _ok_at("2026-12-14T06:17:50+00:00", 11.8), SUMMARY_STATE, DAY_2, "https://run/3"
    )
    lines = text.splitlines()

    assert lines[0].endswith("*PhysiCell Startup Monitor — Daily summary*")
    assert lines[1] == (
        "3 runs since the last message, 1 unsuccessful but cleared up by the next run:"
    )
    assert text.split("```")[1].strip().splitlines() == [
        "Time (UTC)        Status   Startup  Note",
        "2026-12-13 12:17  FAIL      602.1s  job_timeout",
        "2026-12-13 18:17  SLOW      156.0s",
        "2026-12-14 06:17  OK         11.8s",
    ]
    assert "*Tool:* `physicell/1.0`" in text
    assert text.endswith("<https://run/3|View GitHub run>")


def test_summary_says_how_many_rows_were_dropped() -> None:
    state = {"quiet_ok_runs": 23, "quiet_runs": [{"at": "x", "status": "ok"}] * 20}
    text = notify_slack.heartbeat_text(OK, state, DAY_2, None)
    assert "24 runs since the last message:" in text
    assert "_3 earlier runs not shown._" in text
    assert "unknown           OK             -" in text


def test_summary_blocks_use_a_native_table() -> None:
    intro, table, footer = notify_slack.heartbeat_blocks(
        _ok_at("2026-12-14T06:17:50+00:00", 11.84), SUMMARY_STATE, DAY_2, "https://r/3"
    )

    assert "Daily summary" in intro["text"]["text"]
    assert table["type"] == "table"
    assert table["column_settings"] == [{}, {}, {"align": "right"}, {}]
    assert [[cell["text"] for cell in row] for row in table["rows"]] == [
        ["Time (UTC)", "Status", "Startup", "Note"],
        ["2026-12-13 12:17", "FAIL", "602.1s", "job_timeout"],
        ["2026-12-13 18:17", "SLOW", "156.0s", " "],
        ["2026-12-14 06:17", "OK", "11.8s", " "],
    ]
    assert table["rows"][3][2] == {"type": "raw_number", "value": 11.8, "text": "11.8s"}
    assert footer["text"]["text"].endswith("<https://r/3|View GitHub run>")


# --- sending --------------------------------------------------------------------


class _FakeClient:
    def __init__(self, calls: list, fail_upload: bool = False) -> None:
        self.calls = calls
        self.fail_upload = fail_upload

    def chat_postMessage(self, **kwargs):  # noqa: N802 - Slack SDK name
        self.calls.append(("message", kwargs))
        return {"ok": True, "ts": "1700000000.000100"}

    def files_upload_v2(self, **kwargs):
        if self.fail_upload:
            raise RuntimeError("missing files:write")
        self.calls.append(("upload", kwargs))


def _fake_slack(monkeypatch, calls: list, fail_upload: bool = False) -> None:
    import slack_sdk

    monkeypatch.setattr(
        slack_sdk, "WebClient", lambda token: _FakeClient(calls, fail_upload)
    )


def test_bot_posts_the_screenshot_in_the_thread(tmp_path, monkeypatch) -> None:
    calls: list = []
    _fake_slack(monkeypatch, calls)
    (tmp_path / "failure.png").write_bytes(b"png")

    notify_slack.send_via_bot("xoxb", "C1", (tmp_path, FAIL), None, "*Failing:* x")

    (kind, message), (upload_kind, upload) = calls
    assert kind == "message" and upload_kind == "upload"
    assert message["unfurl_links"] is False and message["unfurl_media"] is False
    assert "*Failing:* x" in message["text"]
    assert upload["thread_ts"] == "1700000000.000100"
    assert upload["file"].endswith("failure.png")
    assert "initial_comment" not in upload


def test_screenshot_failure_does_not_fail_the_message(
    tmp_path, monkeypatch, capsys
) -> None:
    calls: list = []
    _fake_slack(monkeypatch, calls, fail_upload=True)
    (tmp_path / "connected.png").write_bytes(b"png")

    notify_slack.send_via_bot("xoxb", "C1", (tmp_path, OK), None)

    assert [kind for kind, _ in calls] == ["message"]
    assert "Could not add the screenshot" in capsys.readouterr().out


def test_reminder_does_not_mention(monkeypatch) -> None:
    monkeypatch.setenv("SLACK_MENTION_USER_ID", "U123")
    assert "<@U123>" in notify_slack.summary_text(FAIL, None)
    assert "<@U123>" not in notify_slack.summary_text(FAIL, None, mention=False)
    assert "<@U123>" not in notify_slack.missing_result_text(None, mention=False)


def test_webhook_payloads_do_not_unfurl() -> None:
    for payload in (
        notify_slack.build_slack_payload(OK, None),
        notify_slack.build_missing_result_payload(None),
    ):
        assert payload["unfurl_links"] is False and payload["unfurl_media"] is False


# --- main -----------------------------------------------------------------------


class _Run:
    """Drives main() against a fake webhook, one monitor run per call."""

    def __init__(self, tmp_path: Path, monkeypatch, state: bool = True) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.sent: list[dict] = []
        self.count = 0
        self.fail_sends = 0
        self.state_path = tmp_path / "state" / "slack.json"
        monkeypatch.setattr(notify_slack, "OUTPUT_DIR", tmp_path / "output")
        monkeypatch.setattr(
            notify_slack, "send_via_webhook", lambda _url, payload: self._send(payload)
        )
        monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.example/x")
        monkeypatch.setenv("SLACK_MENTION_USER_ID", "U123")
        for name in (
            "SLACK_BOT_TOKEN",
            "SLACK_CHANNEL_ID",
            "GITHUB_EVENT_NAME",
            "SLACK_ALERT_AFTER_FAILURES",
        ):
            monkeypatch.delenv(name, raising=False)
        if state:
            monkeypatch.setenv("SLACK_NOTIFY_STATE_FILE", str(self.state_path))
        else:
            monkeypatch.delenv("SLACK_NOTIFY_STATE_FILE", raising=False)

    def _send(self, payload: dict) -> None:
        if self.fail_sends:
            self.fail_sends -= 1
            raise OSError("slack is down")
        self.sent.append(payload)

    def __call__(self, result: dict | None, now: datetime) -> str | None:
        self.count += 1
        output = self.tmp_path / "output"
        for old in output.glob("*/result.json"):
            old.unlink()
        if result is not None:
            run_dir = output / f"run-{self.count:03d}"
            run_dir.mkdir(parents=True)
            (run_dir / "result.json").write_text(json.dumps(result))
        self.monkeypatch.setattr(notify_slack, "_now", lambda: now)
        before = len(self.sent)
        assert notify_slack.main() == 0
        if len(self.sent) == before:
            return None
        payload = self.sent[-1]
        if payload.get("blocks"):
            return payload["blocks"][0]["text"]["text"] + "\n" + payload["text"]
        return payload["text"]


def test_main_keeps_one_off_failures_out_of_the_channel(tmp_path, monkeypatch) -> None:
    run = _Run(tmp_path, monkeypatch)

    assert "Daily summary" in run(OK, DAY_1)
    assert run(FAIL, DAY_1_LATER) is None
    assert run(OK, DAY_1_LATER) is None

    summary = run(OK, DAY_2)
    assert "3 runs since the last message, 1 unsuccessful" in summary
    assert "job_timeout" in summary
    assert "<@U123>" not in summary
    assert len(run.sent) == 2


def test_main_alerts_reminds_and_recovers(tmp_path, monkeypatch) -> None:
    run = _Run(tmp_path, monkeypatch)
    run(OK, DAY_1)

    assert run(FAIL, DAY_1) is None
    alert = run(None, DAY_1_LATER)
    assert alert.startswith("<@U123>") and "*Failing:* 2 unsuccessful runs" in alert
    assert run(FAIL, DAY_1_LATER) is None

    reminder = run(FAIL, DAY_2)
    assert "*Still failing:* 4 unsuccessful runs" in reminder
    assert "<@U123>" not in reminder

    recovery = run(OK, DAY_2)
    assert "*Recovered:* first successful run after 4 unsuccessful runs" in recovery
    assert run(OK, DAY_2) is None
    assert len(run.sent) == 4


def test_main_falls_back_to_text_when_the_table_is_refused(
    tmp_path, monkeypatch, capsys
) -> None:
    run = _Run(tmp_path, monkeypatch)
    run.fail_sends = 1

    text = run(OK, DAY_1)

    assert "```" in text
    assert "Slack daily summary sent (text)" in capsys.readouterr().out


def test_main_retries_a_summary_that_did_not_go_out(tmp_path, monkeypatch) -> None:
    run = _Run(tmp_path, monkeypatch)
    run.fail_sends = 2  # the table and the text fallback

    assert run(OK, DAY_1) is None
    assert "Daily summary" in run(OK, DAY_1_LATER)


def test_main_posts_a_manual_run(tmp_path, monkeypatch) -> None:
    run = _Run(tmp_path, monkeypatch)
    run(OK, DAY_1)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")

    assert run(FAIL, DAY_1_LATER).startswith("<@U123>")
    assert run(OK, DAY_1_LATER) is not None


def test_main_without_state_file_posts_every_run(tmp_path, monkeypatch) -> None:
    run = _Run(tmp_path, monkeypatch, state=False)

    assert run(FAIL, DAY_1).startswith("<@U123>")
    assert run(OK, DAY_1_LATER) is not None
    assert not run.state_path.exists()


def test_main_without_destination_leaves_state_alone(tmp_path, monkeypatch) -> None:
    run = _Run(tmp_path, monkeypatch)
    monkeypatch.delenv("SLACK_WEBHOOK_URL")

    assert run(OK, DAY_1) is None
    assert not run.state_path.exists()
