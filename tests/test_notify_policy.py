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

DAY_1 = datetime(2026, 12, 13, 0, 17, tzinfo=UTC)
DAY_1_LATER = datetime(2026, 12, 13, 12, 17, tzinfo=UTC)
DAY_2 = datetime(2026, 12, 14, 6, 17, tzinfo=UTC)

OK = {"status": "ok", "success": True}
SLOW = {"status": "slow", "success": True}
FAIL = {"status": "fail", "success": False, "failure_stage": "entry_point"}
TIMED_OUT = {"status": "slow", "success": False, "timed_out": True}
NEVER_STARTED = {"status": "slow", "timed_out": True}


def test_slow_run_that_started_is_quiet_like_ok() -> None:
    state = {"last_ok_post_date": "2026-12-13"}
    assert notify_slack.decide_post(SLOW, state, DAY_1_LATER) == (False, None)


def test_slow_run_can_be_the_heartbeat_or_the_recovery() -> None:
    _, heartbeat = notify_slack.decide_post(SLOW, {}, DAY_1)
    _, recovery = notify_slack.decide_post(SLOW, {"unsuccessful_runs": 1}, DAY_1)
    assert heartbeat.startswith("*Daily heartbeat:*")
    assert recovery.startswith("*Recovered:*")


@pytest.mark.parametrize("result", [FAIL, TIMED_OUT, NEVER_STARTED, None])
def test_unsuccessful_runs_are_always_posted(result) -> None:
    quiet_day = {"last_ok_post_date": "2026-12-13"}
    assert notify_slack.decide_post(result, quiet_day, DAY_1_LATER) == (True, None)


def test_first_ok_of_the_day_is_a_heartbeat() -> None:
    state = {"last_ok_post_date": "2026-12-12", "quiet_ok_runs": 2}
    post, note = notify_slack.decide_post(OK, state, DAY_1)

    assert post
    assert note.startswith("*Daily heartbeat:*")
    assert "2 other successful runs since the last message" in note


def test_ok_with_no_history_is_a_heartbeat() -> None:
    post, note = notify_slack.decide_post(OK, {}, DAY_1)
    assert post
    assert "0 other successful runs" in note


def test_later_ok_on_the_same_day_is_quiet() -> None:
    state = {"last_ok_post_date": "2026-12-13"}
    assert notify_slack.decide_post(OK, state, DAY_1_LATER) == (False, None)


def test_manual_ok_run_is_always_posted() -> None:
    state = {"last_ok_post_date": "2026-12-13"}
    post, _ = notify_slack.decide_post(OK, state, DAY_1_LATER, manual=True)
    assert post


def test_ok_after_unsuccessful_runs_is_a_recovery() -> None:
    state = {
        "last_ok_post_date": "2026-12-13",
        "unsuccessful_runs": 2,
        "unsuccessful_since": "2026-12-13T00:17:00+00:00",
    }
    post, note = notify_slack.decide_post(OK, state, DAY_1_LATER)

    assert post
    assert note == (
        "*Recovered:* first successful run after 2 unsuccessful runs, "
        "since 2026-12-13 00:17 UTC."
    )


def test_recovery_note_survives_a_bad_timestamp() -> None:
    state = {"unsuccessful_runs": 1, "unsuccessful_since": "garbage"}
    _, note = notify_slack.decide_post(OK, state, DAY_1)
    assert note == "*Recovered:* first successful run after 1 unsuccessful run."


def test_quiet_ok_is_counted() -> None:
    state = {"last_ok_post_date": "2026-12-13", "quiet_ok_runs": 1}
    new = notify_slack.next_state(OK, state, DAY_1_LATER, attempted=False, posted=False)
    assert new["quiet_ok_runs"] == 2
    assert new["last_ok_post_date"] == "2026-12-13"


def test_posted_ok_records_the_day_and_clears_counters() -> None:
    state = {"quiet_ok_runs": 3, "unsuccessful_runs": 2, "unsuccessful_since": "x"}
    new = notify_slack.next_state(OK, state, DAY_1, attempted=True, posted=True)
    assert new == {
        "last_ok_post_date": "2026-12-13",
        "quiet_ok_runs": 0,
        "quiet_runs": [],
        "unsuccessful_runs": 0,
        "unsuccessful_since": None,
    }


def test_ok_whose_message_failed_is_retried_next_run() -> None:
    state = {"last_ok_post_date": "2026-12-12", "quiet_ok_runs": 1}
    new = notify_slack.next_state(OK, state, DAY_1, attempted=True, posted=False)
    assert new["last_ok_post_date"] == "2026-12-12"
    assert new["quiet_ok_runs"] == 1


def test_failures_count_from_the_first_one() -> None:
    first = notify_slack.next_state(FAIL, {}, DAY_1, attempted=True, posted=True)
    second = notify_slack.next_state(
        None, first, DAY_1_LATER, attempted=True, posted=False
    )
    assert first["unsuccessful_runs"] == 1
    assert second["unsuccessful_runs"] == 2
    assert second["unsuccessful_since"] == "2026-12-13T00:17:00+00:00"


def test_posted_failure_resets_the_quiet_count() -> None:
    state = {"quiet_ok_runs": 2}
    new = notify_slack.next_state(FAIL, state, DAY_1, attempted=True, posted=True)
    assert new["quiet_ok_runs"] == 0


@pytest.mark.parametrize("result", [TIMED_OUT, NEVER_STARTED])
def test_startup_that_never_finished_counts_as_unsuccessful(result) -> None:
    new = notify_slack.next_state(result, {}, DAY_1, attempted=True, posted=True)
    assert new["unsuccessful_runs"] == 1
    assert new["last_ok_post_date"] is None


def test_posted_slow_run_ends_the_streak_and_counts_as_the_daily_message() -> None:
    state = {"unsuccessful_runs": 1, "unsuccessful_since": "x"}
    new = notify_slack.next_state(SLOW, state, DAY_1, attempted=True, posted=True)
    assert new["unsuccessful_runs"] == 0
    assert new["last_ok_post_date"] == "2026-12-13"


def test_quiet_slow_run_is_counted() -> None:
    state = {"last_ok_post_date": "2026-12-13"}
    new = notify_slack.next_state(SLOW, state, DAY_1, attempted=False, posted=False)
    assert new["quiet_ok_runs"] == 1


@pytest.mark.parametrize("content", ["", "not json", "[1, 2]", '{"quiet_ok_runs": -4}'])
def test_unreadable_state_is_treated_as_empty(tmp_path, content) -> None:
    path = tmp_path / "state.json"
    path.write_text(content)
    state = notify_slack.load_state(path)
    assert notify_slack._count(state, "quiet_ok_runs") == 0


class _Run:
    """Drives main() against a fake webhook, one monitor run per call."""

    def __init__(self, tmp_path: Path, monkeypatch, state: bool = True) -> None:
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.sent: list[dict] = []
        self.count = 0
        self.state_path = tmp_path / "state" / "slack.json"
        monkeypatch.setattr(notify_slack, "OUTPUT_DIR", tmp_path / "output")
        monkeypatch.setattr(
            notify_slack, "send_via_webhook", lambda _url, payload: self._send(payload)
        )
        monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.example/x")
        monkeypatch.setenv("SLACK_MENTION_USER_ID", "U123")
        monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
        monkeypatch.delenv("SLACK_CHANNEL_ID", raising=False)
        monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
        if state:
            monkeypatch.setenv("SLACK_NOTIFY_STATE_FILE", str(self.state_path))
        else:
            monkeypatch.delenv("SLACK_NOTIFY_STATE_FILE", raising=False)
        self.fail_next_send = False

    def _send(self, payload: dict) -> None:
        if self.fail_next_send:
            self.fail_next_send -= 1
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
        return self.sent[-1]["blocks"][0]["text"]["text"]


def test_main_posts_failures_recoveries_and_one_ok_a_day(tmp_path, monkeypatch) -> None:
    run = _Run(tmp_path, monkeypatch)

    heartbeat = run(OK, DAY_1)
    assert "Daily heartbeat" in heartbeat
    assert "1 successful run since the last message" in heartbeat
    assert run(OK, DAY_1_LATER) is None

    failure = run(FAIL, DAY_1_LATER)
    assert failure.startswith("<@U123>")
    assert run(None, DAY_1_LATER).startswith("<@U123>")

    recovery = run(OK, DAY_1_LATER)
    assert "*Recovered:* first successful run after 2 unsuccessful" in recovery
    assert "<@U123>" not in recovery

    assert run(OK, DAY_1_LATER) is None
    assert run(OK, DAY_1_LATER) is None
    next_day = run(OK, DAY_2)
    assert "3 successful runs since the last message" in next_day

    assert run(SLOW, DAY_2) is None
    timed_out = run(TIMED_OUT, DAY_2)
    assert ":warning:" in timed_out and "<@U123>" not in timed_out
    assert "*Recovered:*" in run(SLOW, DAY_2)
    assert run(OK, DAY_2) is None
    assert len(run.sent) == 7


def test_main_retries_an_ok_message_that_did_not_go_out(tmp_path, monkeypatch) -> None:
    run = _Run(tmp_path, monkeypatch)
    run.fail_next_send = 2  # the table and the text fallback

    assert run(OK, DAY_1) is None
    assert "Daily heartbeat" in run(OK, DAY_1_LATER)


def test_main_keeps_recovery_after_an_unsent_failure(tmp_path, monkeypatch) -> None:
    run = _Run(tmp_path, monkeypatch)
    run(OK, DAY_1)
    run.fail_next_send = True

    assert run(FAIL, DAY_1_LATER) is None
    assert "*Recovered:*" in run(OK, DAY_1_LATER)


def test_main_posts_a_manual_ok_run(tmp_path, monkeypatch) -> None:
    run = _Run(tmp_path, monkeypatch)
    run(OK, DAY_1)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")

    assert run(OK, DAY_1_LATER) is not None


def test_main_without_state_file_posts_every_run(tmp_path, monkeypatch) -> None:
    run = _Run(tmp_path, monkeypatch, state=False)

    first = run(OK, DAY_1)
    second = run(OK, DAY_1_LATER)

    assert first is not None and second is not None
    assert "heartbeat" not in first
    assert not run.state_path.exists()


def test_main_without_destination_leaves_state_alone(tmp_path, monkeypatch) -> None:
    run = _Run(tmp_path, monkeypatch)
    monkeypatch.delenv("SLACK_WEBHOOK_URL")

    assert run(OK, DAY_1) is None
    assert not run.state_path.exists()


def _ok_at(when: str, seconds: float, status: str = "ok") -> dict:
    return {
        "status": status,
        "success": True,
        "timestamp": when,
        "startup_seconds": seconds,
        "environment": "https://usegalaxy.org",
        "tool_id": "physicell/1.0",
    }


def test_quiet_runs_are_remembered_for_the_table() -> None:
    state = {"last_ok_post_date": "2026-12-13"}
    run = _ok_at("2026-12-13T12:17:30+00:00", 156.04, "slow")
    new = notify_slack.next_state(
        run, state, DAY_1_LATER, attempted=False, posted=False
    )
    assert new["quiet_runs"] == [
        {"at": "2026-12-13T12:17:30+00:00", "status": "slow", "seconds": 156.04}
    ]
    cleared = notify_slack.next_state(OK, new, DAY_2, attempted=True, posted=True)
    assert cleared["quiet_runs"] == []


def test_quiet_runs_are_capped() -> None:
    state = {"last_ok_post_date": "2026-12-13"}
    for _ in range(25):
        state = notify_slack.next_state(
            OK, state, DAY_1_LATER, attempted=False, posted=False
        )
    assert state["quiet_ok_runs"] == 25
    assert len(state["quiet_runs"]) == notify_slack._MAX_TABLE_RUNS


def test_heartbeat_text_is_a_table_ending_with_this_run() -> None:
    state = {
        "quiet_ok_runs": 2,
        "quiet_runs": [
            {"at": "2026-12-13T00:17:40+00:00", "status": "ok", "seconds": 12.3},
            {"at": "2026-12-13T12:17:30+00:00", "status": "slow", "seconds": 156.04},
        ],
    }
    text = notify_slack.heartbeat_text(
        _ok_at("2026-12-14T06:17:50+00:00", 11.8), state, DAY_2, "https://run/3"
    )

    assert text.splitlines()[0].endswith(
        "*PhysiCell Startup Monitor — Daily heartbeat*"
    )
    assert text.splitlines()[1] == (
        "3 successful runs since the last message (only one a day is posted):"
    )
    table = text.split("```")[1].strip().splitlines()
    assert table == [
        "Time (UTC)        Status   Startup",
        "2026-12-13 00:17  OK         12.3s",
        "2026-12-13 12:17  SLOW      156.0s",
        "2026-12-14 06:17  OK         11.8s",
    ]
    assert "*Tool:* `physicell/1.0`" in text
    assert text.endswith("<https://run/3|View GitHub run>")
    assert "not shown" not in text


def test_heartbeat_text_says_how_many_rows_were_dropped() -> None:
    state = {"quiet_ok_runs": 23, "quiet_runs": [{"at": "x", "status": "ok"}] * 20}
    text = notify_slack.heartbeat_text(OK, state, DAY_2, None)
    assert "_3 earlier runs not shown._" in text
    assert "unknown           OK             -" in text


def test_bot_heartbeat_is_a_plain_message(tmp_path, monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(
        notify_slack, "send_text_via_bot", lambda *a: calls.append(("text", a[2]))
    )
    monkeypatch.setattr(
        notify_slack, "send_via_bot", lambda *a, **k: calls.append(("upload", a))
    )
    monkeypatch.setattr(notify_slack, "OUTPUT_DIR", tmp_path / "output")
    run_dir = tmp_path / "output" / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "result.json").write_text(json.dumps(OK))
    (run_dir / "connected.png").write_bytes(b"x")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb")
    monkeypatch.setenv("SLACK_CHANNEL_ID", "C1")
    monkeypatch.setenv("SLACK_NOTIFY_STATE_FILE", str(tmp_path / "s.json"))
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.setattr(notify_slack, "_now", lambda: DAY_1)

    notify_slack.main()
    (tmp_path / "s.json").write_text(json.dumps({"unsuccessful_runs": 1}))
    notify_slack.main()

    assert [kind for kind, _ in calls] == ["text", "upload"]
    assert "```" in calls[0][1]


def test_heartbeat_blocks_use_a_native_table() -> None:
    state = {
        "quiet_ok_runs": 1,
        "quiet_runs": [{"at": "2026-12-13T12:17:30+00:00", "status": "slow"}],
    }
    blocks = notify_slack.heartbeat_blocks(
        _ok_at("2026-12-14T06:17:50+00:00", 11.84), state, DAY_2, "https://run/3"
    )

    intro, table, footer = blocks
    assert "Daily heartbeat" in intro["text"]["text"]
    assert "2 successful runs since the last message" in intro["text"]["text"]
    assert table["type"] == "table"
    assert table["column_settings"] == [{}, {}, {"align": "right"}]
    assert table["rows"] == [
        [
            {"type": "raw_text", "text": "Time (UTC)"},
            {"type": "raw_text", "text": "Status"},
            {"type": "raw_text", "text": "Startup"},
        ],
        [
            {"type": "raw_text", "text": "2026-12-13 12:17"},
            {"type": "raw_text", "text": "SLOW"},
            {"type": "raw_text", "text": "-"},
        ],
        [
            {"type": "raw_text", "text": "2026-12-14 06:17"},
            {"type": "raw_text", "text": "OK"},
            {"type": "raw_number", "value": 11.8, "text": "11.8s"},
        ],
    ]
    assert footer["text"]["text"].endswith("<https://run/3|View GitHub run>")


def _heartbeat_run(tmp_path, monkeypatch, send) -> None:
    monkeypatch.setattr(notify_slack, "send_via_webhook", send)
    monkeypatch.setattr(notify_slack, "OUTPUT_DIR", tmp_path / "output")
    run_dir = tmp_path / "output" / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "result.json").write_text(json.dumps(OK))
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.example/x")
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.setenv("SLACK_NOTIFY_STATE_FILE", str(tmp_path / "s.json"))
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.setattr(notify_slack, "_now", lambda: DAY_1)
    notify_slack.main()


def test_webhook_heartbeat_sends_table_with_text_preview(tmp_path, monkeypatch) -> None:
    sent = []
    _heartbeat_run(tmp_path, monkeypatch, lambda _url, payload: sent.append(payload))

    assert len(sent) == 1
    assert [block["type"] for block in sent[0]["blocks"]] == [
        "section",
        "table",
        "section",
    ]
    assert "```" in sent[0]["text"]


def test_refused_table_falls_back_to_text(tmp_path, monkeypatch, capsys) -> None:
    sent = []

    def send(_url, payload):
        if "blocks" in payload:
            raise OSError("HTTP Error 400: invalid_blocks")
        sent.append(payload)

    _heartbeat_run(tmp_path, monkeypatch, send)

    assert len(sent) == 1 and "```" in sent[0]["text"]
    assert "Slack heartbeat sent (text)" in capsys.readouterr().out
    state = json.loads((tmp_path / "s.json").read_text())
    assert state["last_ok_post_date"] == "2026-12-13"
