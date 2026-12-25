"""Post the monitor's status to Slack, keeping the channel quiet.

With ``SLACK_NOTIFY_STATE_FILE`` set (the scheduled workflow sets it):

* An unsuccessful run (``fail``, no result, or ``slow`` with ``timed_out``) is
  posted only once it is the ``SLACK_ALERT_AFTER_FAILURES``-th in a row
  (default 2), then at most once per UTC day while it lasts. A failure that
  clears up by the next run is not posted on its own.
* After an alert, the first successful run posts a recovery.
* Otherwise one daily summary is posted: a table of every run since the last
  message, failures that cleared up included. It shows the monitor itself still
  runs, so a day without any message means the schedule stopped.
* A run started by hand is always posted.

Without that variable every run is posted.

Messages never unfurl links. With the bot token, the run screenshot goes into
the message's thread instead of the channel; the daily summary has none.

It is best-effort: a Slack problem is reported as a warning but does not fail
the job. ``evaluate_alert.py`` is a separate, optional escalation path.

Two delivery modes, preferred in this order:

* Bot token (``SLACK_BOT_TOKEN`` + ``SLACK_CHANNEL_ID``): posts the message and
  uploads the screenshot (``connected.png`` on success, ``failure.png`` on
  failure) as a thread reply. Incoming Webhooks cannot upload files.
* Incoming Webhook (``SLACK_WEBHOOK_URL``): posts the text only.
"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from dotenv import load_dotenv

load_dotenv()

OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", "output"))

_EMOJI = {"ok": ":white_check_mark:", "slow": ":warning:", "fail": ":x:"}
_LABEL = {"ok": "OK", "slow": "SLOW", "fail": "FAIL"}


def find_latest_run() -> tuple[Path, dict] | None:
    for run_dir in sorted(OUTPUT_DIR.glob("*/"), reverse=True):
        result_path = run_dir / "result.json"
        if result_path.exists():
            return run_dir, json.loads(result_path.read_text())
    return None


def github_run_url() -> str | None:
    explicit = os.getenv("GITHUB_RUN_URL", "").strip()
    if explicit:
        return explicit

    server = os.getenv("GITHUB_SERVER_URL", "").strip()
    repo = os.getenv("GITHUB_REPOSITORY", "").strip()
    run_id = os.getenv("GITHUB_RUN_ID", "").strip()
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return None


def screenshot_for(run_dir: Path, result: dict) -> Path | None:
    name = "failure.png" if result.get("status") == "fail" else "connected.png"
    path = run_dir / name
    return path if path.exists() else None


def _summary_lines(result: dict, run_url: str | None) -> list[str]:
    status = result.get("status") or ("ok" if result.get("success") else "fail")
    emoji = _EMOJI.get(status, ":x:")
    label = _LABEL.get(status, "FAIL")
    seconds = result.get("startup_seconds")
    expected = result.get("expected_seconds")
    tool_id = result.get("tool_id") or result.get("configured_tool_id")
    policy = result.get("tool_version_policy")

    lines = [
        f"{emoji} *PhysiCell Startup Monitor — {label}*",
        f"*Environment:* `{result.get('environment', 'unknown')}`",
    ]

    if seconds is not None:
        timing = f"{seconds:.1f}s"
        if expected and seconds > expected:
            timing += f" (expected < {expected}s)"
        lines.append(f"*Startup:* {timing}")

    if tool_id:
        tool_line = f"*Tool:* `{tool_id}`"
        if policy:
            tool_line += f" ({policy})"
        lines.append(tool_line)

    if status == "fail":
        if result.get("failure_stage"):
            lines.append(f"*Failure stage:* `{result['failure_stage']}`")
        message = result.get("failure_message")
        if message:
            short = str(message)
            short = short[:300] + "..." if len(short) > 300 else short
            lines.append(f"*Error:* {short}")

    if run_url:
        lines.append(f"<{run_url}|View GitHub run>")

    return lines


def _failure_mention() -> str:
    """Slack mentions to prepend on failures, e.g. ``<@U123> <@U456>``.

    Set ``SLACK_MENTION_USER_ID`` to one or more member IDs (comma- or
    space-separated) to be pinged when a run fails.
    """
    raw = os.getenv("SLACK_MENTION_USER_ID", "")
    ids = [uid.strip() for uid in raw.replace(",", " ").split() if uid.strip()]
    if not ids:
        return ""
    return " ".join(f"<@{uid}>" for uid in ids) + "\n"


def _is_failure(result: dict) -> bool:
    status = result.get("status") or ("ok" if result.get("success") else "fail")
    return status == "fail"


def summary_text(
    result: dict,
    run_url: str | None,
    note: str | None = None,
    mention: bool | None = None,
) -> str:
    """The run's message; ``mention`` defaults to mentioning on failures."""
    if mention is None:
        mention = _is_failure(result)
    prefix = _failure_mention() if mention else ""
    lines = _summary_lines(result, run_url)
    if note:
        lines.insert(1, note)
    return prefix + "\n".join(lines)


def missing_result_text(
    run_url: str | None, note: str | None = None, mention: bool = True
) -> str:
    lines = [
        ":x: *PhysiCell Startup Monitor — NO RESULT*",
        "The monitor did not produce a result file; it may have crashed before "
        "writing one.",
    ]
    if note:
        lines.insert(1, note)
    if run_url:
        lines.append(f"<{run_url}|View GitHub run>")
    return (_failure_mention() if mention else "") + "\n".join(lines)


_NO_UNFURL = {"unfurl_links": False, "unfurl_media": False}


def _section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def build_slack_payload(
    result: dict,
    run_url: str | None,
    note: str | None = None,
    mention: bool | None = None,
) -> dict:
    status = result.get("status") or ("ok" if result.get("success") else "fail")
    label = _LABEL.get(status, "FAIL")
    text = f"PhysiCell Startup Monitor: {label}"
    seconds = result.get("startup_seconds")
    if seconds is not None:
        text += f" ({seconds:.1f}s)"
    blocks = [_section(summary_text(result, run_url, note, mention))]
    return {"text": text, "blocks": blocks, **_NO_UNFURL}


def build_missing_result_payload(
    run_url: str | None, note: str | None = None, mention: bool = True
) -> dict:
    return {
        "text": "PhysiCell Startup Monitor: no result",
        "blocks": [_section(missing_result_text(run_url, note, mention))],
        **_NO_UNFURL,
    }


def send_text_via_bot(
    token: str, channel: str, text: str, blocks: list[dict] | None = None
) -> None:
    from slack_sdk import WebClient

    kwargs = {"channel": channel, "text": text, **_NO_UNFURL}
    if blocks:
        kwargs["blocks"] = blocks
    WebClient(token=token).chat_postMessage(**kwargs)


def send_via_bot(
    token: str,
    channel: str,
    run: tuple[Path, dict] | None,
    run_url: str | None,
    note: str | None = None,
    mention: bool | None = None,
) -> None:
    """Post the run's message, then its screenshot as a reply in the thread."""
    from slack_sdk import WebClient

    client = WebClient(token=token)
    if run is None:
        text = missing_result_text(run_url, note, mention is not False)
        client.chat_postMessage(channel=channel, text=text, **_NO_UNFURL)
        return

    run_dir, result = run
    text = summary_text(result, run_url, note, mention)
    response = client.chat_postMessage(channel=channel, text=text, **_NO_UNFURL)
    screenshot = screenshot_for(run_dir, result)
    if screenshot is None:
        return
    try:
        client.files_upload_v2(
            channel=channel,
            file=str(screenshot),
            title=screenshot.name,
            thread_ts=response["ts"],
        )
    except Exception as exc:
        # The message itself is out; a missing screenshot is not worth a resend.
        print(f"::warning::Could not add the screenshot to the thread: {exc}")


def send_via_webhook(url: str, payload: dict) -> None:
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "physicell-startup-monitor/0.1",
        },
        method="POST",
    )
    with urlopen(request, timeout=20) as response:
        response.read()


def _now() -> datetime:
    return datetime.now(UTC)


def _state_file() -> Path | None:
    raw = os.getenv("SLACK_NOTIFY_STATE_FILE", "").strip()
    return Path(raw) if raw else None


def _is_manual_run() -> bool:
    return os.getenv("GITHUB_EVENT_NAME", "").strip() == "workflow_dispatch"


def load_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


_MAX_TABLE_RUNS = 20
_DEFAULT_ALERT_AFTER = 2


def _alert_after() -> int:
    """How many unsuccessful runs in a row it takes to post an alert."""
    raw = os.getenv("SLACK_ALERT_AFTER_FAILURES", "").strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return _DEFAULT_ALERT_AFTER


def _count(state: dict, key: str) -> int:
    value = state.get(key)
    return value if isinstance(value, int) and value > 0 else 0


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _status(result: dict | None) -> str:
    if result is None:
        return "fail"
    return result.get("status") or ("ok" if result.get("success") else "fail")


def _succeeded(result: dict | None) -> bool:
    """False for a failed run, a missing result, or a startup that never finished.

    True for ``ok`` and for a ``slow`` run whose tool did start.
    """
    if result is None or _status(result) not in ("ok", "slow"):
        return False
    return result.get("success") is not False and not result.get("timed_out")


class Decision(NamedTuple):
    """What to post for this run.

    ``kind`` is one of: ``quiet`` (nothing), ``alert`` (first message of a
    failure streak), ``reminder`` (the streak goes on, once a day),
    ``recovery``, ``heartbeat`` (the daily summary table), ``manual`` (a run
    started by hand) or ``always`` (no state file, so every run is posted).
    """

    kind: str
    note: str | None = None

    @property
    def post(self) -> bool:
        return self.kind != "quiet"


def _since_text(value: object) -> str | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment.strftime("%Y-%m-%d %H:%M UTC")


def _streak_note(label: str, runs: int, since: object) -> str:
    note = f"*{label}:* {_plural(runs, 'unsuccessful run')} in a row"
    since_text = _since_text(since)
    if since_text:
        note += f", since {since_text}"
    return note + "."


def decide(
    result: dict | None,
    state: dict,
    now: datetime,
    *,
    manual: bool = False,
    alert_after: int = _DEFAULT_ALERT_AFTER,
) -> Decision:
    """Pick what to post for this run.

    An unsuccessful run is posted once it is the ``alert_after``-th in a row,
    and after that at most once per UTC day while the streak lasts. A failure
    that clears up before then is not posted; it shows up in the next daily
    summary. A successful run is posted as the recovery after an alert, as
    the day's summary, or when the run was started by hand.
    """
    today = now.date().isoformat()
    unsuccessful = _count(state, "unsuccessful_runs")
    since = state.get("unsuccessful_since") or now.isoformat(timespec="seconds")

    if not _succeeded(result):
        runs = unsuccessful + 1
        if runs >= alert_after:
            if not state.get("alerted"):
                return Decision("alert", _streak_note("Failing", runs, since))
            if state.get("last_alert_date") != today:
                return Decision("reminder", _streak_note("Still failing", runs, since))
        return Decision("manual" if manual else "quiet")

    if unsuccessful and state.get("alerted"):
        note = (
            "*Recovered:* first successful run after "
            f"{_plural(unsuccessful, 'unsuccessful run')}"
        )
        since_text = _since_text(since)
        if since_text:
            note += f", since {since_text}"
        return Decision("recovery", note + ".")
    if manual:
        return Decision("manual")
    if state.get("last_ok_post_date") != today:
        return Decision("heartbeat")
    return Decision("quiet")


def _run_entry(result: dict | None, now: datetime) -> dict:
    if result is None:
        return {
            "at": now.isoformat(timespec="seconds"),
            "status": "fail",
            "seconds": None,
            "stage": "no_result",
        }
    seconds = result.get("startup_seconds")
    entry = {
        "at": str(result.get("timestamp") or now.isoformat(timespec="seconds")),
        "status": _status(result),
        "seconds": seconds if isinstance(seconds, int | float) else None,
    }
    if not _succeeded(result):
        entry["stage"] = str(result.get("failure_stage") or "unknown")
    return entry


def _quiet_runs(state: dict) -> list[dict]:
    runs = state.get("quiet_runs")
    if not isinstance(runs, list):
        return []
    return [run for run in runs if isinstance(run, dict)][-_MAX_TABLE_RUNS:]


_TABLE_HEADER = ("Time (UTC)", "Status", "Startup", "Note")


def _row_values(run: dict) -> tuple[str, str, float | None, str, str]:
    try:
        moment = datetime.fromisoformat(str(run.get("at")))
        when = moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        when = "unknown"
    status = _LABEL.get(str(run.get("status")), str(run.get("status")).upper())
    note = str(run.get("stage") or "")
    seconds = run.get("seconds")
    if not isinstance(seconds, int | float):
        return when, status, None, "-", note
    return when, status, round(float(seconds), 1), f"{seconds:.1f}s", note


def _table_row(run: dict) -> str:
    when, status, _, startup, note = _row_values(run)
    return f"{when:<16}  {status:<6}  {startup:>8}  {note}".rstrip()


def _heartbeat_runs(result: dict, state: dict, now: datetime) -> list[dict]:
    return _quiet_runs(state) + [_run_entry(result, now)]


def _heartbeat_intro(state: dict, runs: list[dict]) -> list[str]:
    total = _count(state, "quiet_ok_runs") + 1
    summary = f"{_plural(total, 'run')} since the last message"
    failed = sum(1 for run in runs if run.get("stage"))
    if failed:
        summary += f", {failed} unsuccessful but cleared up by the next run"
    lines = [
        ":white_check_mark: *PhysiCell Startup Monitor — Daily summary*",
        summary + ":",
    ]
    hidden = total - len(runs)
    if hidden > 0:
        lines.append(f"_{_plural(hidden, 'earlier run')} not shown._")
    return lines


def _heartbeat_footer(result: dict, run_url: str | None) -> list[str]:
    lines = [f"*Environment:* `{result.get('environment', 'unknown')}`"]
    tool_id = result.get("tool_id") or result.get("configured_tool_id")
    if tool_id:
        lines.append(f"*Tool:* `{tool_id}`")
    if run_url:
        lines.append(f"<{run_url}|View GitHub run>")
    return lines


def heartbeat_blocks(
    result: dict, state: dict, now: datetime, run_url: str | None
) -> list[dict]:
    """The daily summary as Block Kit, with a native Slack table."""
    runs = _heartbeat_runs(result, state, now)
    rows = [[{"type": "raw_text", "text": title} for title in _TABLE_HEADER]]
    for run in runs:
        when, status, seconds, startup, note = _row_values(run)
        if seconds is None:
            startup_cell = {"type": "raw_text", "text": startup}
        else:
            startup_cell = {"type": "raw_number", "value": seconds, "text": startup}
        rows.append(
            [
                {"type": "raw_text", "text": when},
                {"type": "raw_text", "text": status},
                startup_cell,
                {"type": "raw_text", "text": note or " "},
            ]
        )
    return [
        _section("\n".join(_heartbeat_intro(state, runs))),
        {
            "type": "table",
            "column_settings": [{}, {}, {"align": "right"}, {}],
            "rows": rows,
        },
        _section("\n".join(_heartbeat_footer(result, run_url))),
    ]


def heartbeat_text(
    result: dict, state: dict, now: datetime, run_url: str | None
) -> str:
    """The daily summary as text, with the table in a code block.

    Used as the notification preview, and as the whole message if Slack
    refuses the table block.
    """
    runs = _heartbeat_runs(result, state, now)
    title = (
        f"{_TABLE_HEADER[0]:<16}  {_TABLE_HEADER[1]:<6}  "
        f"{_TABLE_HEADER[2]:>8}  {_TABLE_HEADER[3]}"
    )
    table = [title] + [_table_row(run) for run in runs]
    lines = _heartbeat_intro(state, runs)
    lines.append("```\n" + "\n".join(table) + "\n```")
    lines += _heartbeat_footer(result, run_url)
    return "\n".join(lines)


def next_state(
    result: dict | None,
    state: dict,
    now: datetime,
    *,
    decision: Decision,
    posted: bool,
) -> dict:
    """What the next run needs to know about this one."""
    today = now.date().isoformat()
    new = {
        "last_ok_post_date": state.get("last_ok_post_date"),
        "last_alert_date": state.get("last_alert_date"),
        "alerted": bool(state.get("alerted")),
        # Runs not posted since the last message, for the daily summary.
        "quiet_ok_runs": _count(state, "quiet_ok_runs"),
        "quiet_runs": _quiet_runs(state),
        "unsuccessful_runs": _count(state, "unsuccessful_runs"),
        "unsuccessful_since": state.get("unsuccessful_since"),
    }

    if decision.kind == "quiet":
        new["quiet_ok_runs"] += 1
        new["quiet_runs"] = (new["quiet_runs"] + [_run_entry(result, now)])[
            -_MAX_TABLE_RUNS:
        ]
    elif posted:
        new["quiet_ok_runs"] = 0
        new["quiet_runs"] = []

    if not _succeeded(result):
        if not new["unsuccessful_runs"]:
            new["unsuccessful_since"] = now.isoformat(timespec="seconds")
        new["unsuccessful_runs"] += 1
        if posted and decision.kind in ("alert", "reminder"):
            new["alerted"] = True
            new["last_alert_date"] = today
    else:
        # A streak that was never alerted ends quietly; an alerted one ends
        # only once its recovery message is out, so a failed send is retried.
        if posted or not new["alerted"]:
            new["unsuccessful_runs"] = 0
            new["unsuccessful_since"] = None
            new["alerted"] = False
        if posted:
            new["last_ok_post_date"] = today

    return new


def save_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2))
    except OSError as exc:
        print(f"::warning::Could not save Slack notification state: {exc}")


def _send_heartbeat(
    result: dict,
    state: dict,
    now: datetime,
    run_url: str | None,
    bot: tuple[str, str] | None,
    webhook_url: str,
) -> str:
    text = heartbeat_text(result, state, now, run_url)
    blocks = heartbeat_blocks(result, state, now, run_url)
    try:
        if bot:
            send_text_via_bot(*bot, text, blocks)
        else:
            send_via_webhook(
                webhook_url, {"text": text, "blocks": blocks, **_NO_UNFURL}
            )
        return "table"
    except Exception as exc:
        print(
            f"::warning::Slack refused the summary table ({exc}); sending it as text."
        )
    if bot:
        send_text_via_bot(*bot, text)
    else:
        send_via_webhook(webhook_url, {"text": text, **_NO_UNFURL})
    return "text"


def main() -> int:
    run = find_latest_run()
    run_url = github_run_url()

    bot_token = os.getenv("SLACK_BOT_TOKEN", "").strip()
    channel = os.getenv("SLACK_CHANNEL_ID", "").strip()
    webhook_url = os.getenv("SLACK_WEBHOOK_URL", "").strip()
    bot = (bot_token, channel) if bot_token and channel else None

    if not bot and not webhook_url:
        print("No Slack destination configured; notification skipped.")
        return 0

    result = run[1] if run is not None else None
    now = _now()
    state_path = _state_file()
    state = load_state(state_path) if state_path is not None else {}

    if state_path is None:
        decision = Decision("always")
    else:
        decision = decide(
            result, state, now, manual=_is_manual_run(), alert_after=_alert_after()
        )
    mention = False if decision.kind == "reminder" else None

    posted = False
    if not decision.post:
        if _succeeded(result):
            why = "successful run, and today's summary is already posted"
        else:
            runs = _count(state, "unsuccessful_runs") + 1
            why = (
                f"unsuccessful run {runs} in a row; alerts start at "
                f"{_alert_after()} and repeat once a day"
            )
        print(f"Slack notification skipped: {why}. It will be in the next summary.")
    elif decision.kind == "heartbeat":
        try:
            how = _send_heartbeat(result, state, now, run_url, bot, webhook_url)
            posted = True
            print(f"Slack daily summary sent ({how}).")
        except Exception as exc:
            print(f"::warning::Slack daily summary failed: {exc}")
    elif bot:
        try:
            send_via_bot(*bot, run, run_url, decision.note, mention)
            posted = True
            print(f"Slack notification sent ({decision.kind}, bot).")
        except Exception as exc:
            print(f"::warning::Slack bot notification failed: {exc}")
    else:
        if result is None:
            payload = build_missing_result_payload(
                run_url, decision.note, mention is not False
            )
        else:
            payload = build_slack_payload(result, run_url, decision.note, mention)
        try:
            send_via_webhook(webhook_url, payload)
            posted = True
            print(f"Slack notification sent ({decision.kind}, webhook).")
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            print(f"::warning::Slack notification failed: {exc}")

    if state_path is not None:
        save_state(
            state_path,
            next_state(result, state, now, decision=decision, posted=posted),
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
