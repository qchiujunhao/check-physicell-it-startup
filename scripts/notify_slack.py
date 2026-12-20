"""Post the monitor's status to Slack.

A run that failed, left no result, or never finished starting (``timed_out``)
is always posted. Successful runs -- ``ok``, or ``slow`` but started -- are kept
quiet when ``SLACK_NOTIFY_STATE_FILE`` is set: one is posted only when it is the
first successful message of the UTC day (a heartbeat showing that the monitor
itself still runs), when it follows unsuccessful runs (a recovery), or when the
run was started by hand. Without that variable every run is posted.

The heartbeat is a message without a screenshot: a Slack table block of the
successful runs since the last message, ending with this one. Its text, with the
table in a code block, is the notification preview and is sent on its own if
Slack refuses the table.

It is best-effort: a Slack problem is reported as a warning but does not fail
the job. ``evaluate_alert.py`` is a separate path that only pages after
repeated failures.

Two delivery modes, preferred in this order:

* Bot token (``SLACK_BOT_TOKEN`` + ``SLACK_CHANNEL_ID``): uploads the run
  screenshot (``connected.png`` on success, ``failure.png`` on failure) with the
  status text as the file comment. This is the only mode that can attach the
  image, since Incoming Webhooks cannot upload files.
* Incoming Webhook (``SLACK_WEBHOOK_URL``): posts the status text only.
"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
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


def summary_text(result: dict, run_url: str | None, note: str | None = None) -> str:
    prefix = _failure_mention() if _is_failure(result) else ""
    lines = _summary_lines(result, run_url)
    if note:
        lines.insert(1, note)
    return prefix + "\n".join(lines)


def missing_result_text(run_url: str | None) -> str:
    lines = [
        ":x: *PhysiCell Startup Monitor — NO RESULT*",
        "The monitor did not produce a result file; it may have crashed before "
        "writing one.",
    ]
    if run_url:
        lines.append(f"<{run_url}|View GitHub run>")
    return _failure_mention() + "\n".join(lines)


def _section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def build_slack_payload(
    result: dict, run_url: str | None, note: str | None = None
) -> dict:
    status = result.get("status") or ("ok" if result.get("success") else "fail")
    label = _LABEL.get(status, "FAIL")
    text = f"PhysiCell Startup Monitor: {label}"
    seconds = result.get("startup_seconds")
    if seconds is not None:
        text += f" ({seconds:.1f}s)"
    return {"text": text, "blocks": [_section(summary_text(result, run_url, note))]}


def build_missing_result_payload(run_url: str | None) -> dict:
    return {
        "text": "PhysiCell Startup Monitor: no result",
        "blocks": [_section(missing_result_text(run_url))],
    }


def send_text_via_bot(
    token: str, channel: str, text: str, blocks: list[dict] | None = None
) -> None:
    from slack_sdk import WebClient

    client = WebClient(token=token)
    if blocks:
        client.chat_postMessage(channel=channel, text=text, blocks=blocks)
    else:
        client.chat_postMessage(channel=channel, text=text)


def send_via_bot(
    token: str,
    channel: str,
    run: tuple[Path, dict] | None,
    run_url: str | None,
    note: str | None = None,
) -> None:
    from slack_sdk import WebClient

    client = WebClient(token=token)
    if run is None:
        client.chat_postMessage(channel=channel, text=missing_result_text(run_url))
        return

    run_dir, result = run
    comment = summary_text(result, run_url, note)
    screenshot = screenshot_for(run_dir, result)
    if screenshot is not None:
        client.files_upload_v2(
            channel=channel,
            file=str(screenshot),
            title=screenshot.name,
            initial_comment=comment,
        )
    else:
        client.chat_postMessage(channel=channel, text=comment)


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


def decide_post(
    result: dict | None, state: dict, now: datetime, manual: bool = False
) -> tuple[bool, str | None]:
    """Whether to post this run, and the line explaining why a successful run is posted.

    An unsuccessful run is always posted. A successful one (``ok``, or ``slow``
    but started) is posted when it ends a streak of unsuccessful runs, when no
    successful run has been posted yet on this UTC day, or when the run was
    started by hand.
    """
    if not _succeeded(result):
        return True, None

    unsuccessful = _count(state, "unsuccessful_runs")
    if unsuccessful:
        runs = _plural(unsuccessful, "unsuccessful run")
        note = f"*Recovered:* first successful run after {runs}"
        since = _since_text(state.get("unsuccessful_since"))
        if since:
            note += f", since {since}"
        return True, note + "."

    if heartbeat_due(result, state, now):
        quiet = _plural(_count(state, "quiet_ok_runs"), "other successful run")
        return True, (
            "*Daily heartbeat:* successful runs are posted once a day; "
            f"{quiet} since the last message."
        )

    return manual, None


def heartbeat_due(result: dict | None, state: dict, now: datetime) -> bool:
    """A successful run with no failure to report and no message yet today."""
    return (
        _succeeded(result)
        and not _count(state, "unsuccessful_runs")
        and state.get("last_ok_post_date") != now.date().isoformat()
    )


def _run_entry(result: dict, now: datetime) -> dict:
    seconds = result.get("startup_seconds")
    return {
        "at": str(result.get("timestamp") or now.isoformat(timespec="seconds")),
        "status": _status(result),
        "seconds": seconds if isinstance(seconds, int | float) else None,
    }


def _quiet_runs(state: dict) -> list[dict]:
    runs = state.get("quiet_runs")
    if not isinstance(runs, list):
        return []
    return [run for run in runs if isinstance(run, dict)][-_MAX_TABLE_RUNS:]


_TABLE_HEADER = ("Time (UTC)", "Status", "Startup")


def _row_values(run: dict) -> tuple[str, str, float | None, str]:
    try:
        moment = datetime.fromisoformat(str(run.get("at")))
        when = moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        when = "unknown"
    status = _LABEL.get(str(run.get("status")), str(run.get("status")).upper())
    seconds = run.get("seconds")
    if not isinstance(seconds, int | float):
        return when, status, None, "-"
    return when, status, round(float(seconds), 1), f"{seconds:.1f}s"


def _table_row(run: dict) -> str:
    when, status, _, startup = _row_values(run)
    return f"{when:<16}  {status:<6}  {startup:>8}"


def _heartbeat_runs(result: dict, state: dict, now: datetime) -> list[dict]:
    return _quiet_runs(state) + [_run_entry(result, now)]


def _heartbeat_intro(state: dict, shown: int) -> list[str]:
    total = _count(state, "quiet_ok_runs") + 1
    lines = [
        ":white_check_mark: *PhysiCell Startup Monitor — Daily heartbeat*",
        f"{_plural(total, 'successful run')} since the last message "
        "(only one a day is posted):",
    ]
    hidden = total - shown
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
    """The daily heartbeat as Block Kit, with a native Slack table."""
    runs = _heartbeat_runs(result, state, now)
    rows = [[{"type": "raw_text", "text": title} for title in _TABLE_HEADER]]
    for run in runs:
        when, status, seconds, startup = _row_values(run)
        if seconds is None:
            startup_cell = {"type": "raw_text", "text": startup}
        else:
            startup_cell = {"type": "raw_number", "value": seconds, "text": startup}
        rows.append(
            [
                {"type": "raw_text", "text": when},
                {"type": "raw_text", "text": status},
                startup_cell,
            ]
        )
    return [
        _section("\n".join(_heartbeat_intro(state, len(runs)))),
        {
            "type": "table",
            "column_settings": [{}, {}, {"align": "right"}],
            "rows": rows,
        },
        _section("\n".join(_heartbeat_footer(result, run_url))),
    ]


def heartbeat_text(
    result: dict, state: dict, now: datetime, run_url: str | None
) -> str:
    """The heartbeat as text, with the table in a code block.

    Used as the notification preview, and as the whole message if Slack
    refuses the table block.
    """
    runs = _heartbeat_runs(result, state, now)
    header = f"{_TABLE_HEADER[0]:<16}  {_TABLE_HEADER[1]:<6}  {_TABLE_HEADER[2]:>8}"
    table = [header] + [_table_row(run) for run in runs]
    lines = _heartbeat_intro(state, len(runs))
    lines.append("```\n" + "\n".join(table) + "\n```")
    lines += _heartbeat_footer(result, run_url)
    return "\n".join(lines)


def _since_text(value: object) -> str | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment.strftime("%Y-%m-%d %H:%M UTC")


def next_state(
    result: dict | None,
    state: dict,
    now: datetime,
    *,
    attempted: bool,
    posted: bool,
) -> dict:
    """What the next run needs to know about this one."""
    new = {
        "last_ok_post_date": state.get("last_ok_post_date"),
        "quiet_ok_runs": _count(state, "quiet_ok_runs"),
        "quiet_runs": _quiet_runs(state),
        "unsuccessful_runs": _count(state, "unsuccessful_runs"),
        "unsuccessful_since": state.get("unsuccessful_since"),
    }

    if not _succeeded(result):
        if not new["unsuccessful_runs"]:
            new["unsuccessful_since"] = now.isoformat(timespec="seconds")
        new["unsuccessful_runs"] += 1
        if posted:
            new["quiet_ok_runs"] = 0
            new["quiet_runs"] = []
    elif posted:
        new["unsuccessful_runs"] = 0
        new["unsuccessful_since"] = None
        new["quiet_ok_runs"] = 0
        new["quiet_runs"] = []
        new["last_ok_post_date"] = now.date().isoformat()
    elif not attempted:
        new["quiet_ok_runs"] += 1
        new["quiet_runs"] = (new["quiet_runs"] + [_run_entry(result, now)])[
            -_MAX_TABLE_RUNS:
        ]
    # A successful run whose message did not go out changes nothing, so the
    # next run makes the same decision and tries again.

    return new


def save_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2))
    except OSError as exc:
        print(f"::warning::Could not save Slack notification state: {exc}")


def main() -> int:
    run = find_latest_run()
    run_url = github_run_url()

    bot_token = os.getenv("SLACK_BOT_TOKEN", "").strip()
    channel = os.getenv("SLACK_CHANNEL_ID", "").strip()
    webhook_url = os.getenv("SLACK_WEBHOOK_URL", "").strip()
    use_bot = bool(bot_token and channel)

    if not use_bot and not webhook_url:
        print("No Slack destination configured; notification skipped.")
        return 0

    result = run[1] if run is not None else None
    now = _now()
    state_path = _state_file()
    state = load_state(state_path) if state_path is not None else {}

    if state_path is None:
        post, note = True, None
    else:
        post, note = decide_post(result, state, now, manual=_is_manual_run())
    heartbeat = (
        post
        and state_path is not None
        and note is not None
        and heartbeat_due(result, state, now)
    )

    posted = False
    if not post:
        quiet = _plural(_count(state, "quiet_ok_runs") + 1, "quiet successful run")
        print(
            "Slack notification skipped: successful run and today's message is already "
            f"posted ({quiet} since the last message)."
        )
    elif heartbeat:
        text = heartbeat_text(result, state, now, run_url)
        blocks = heartbeat_blocks(result, state, now, run_url)
        try:
            try:
                if use_bot:
                    send_text_via_bot(bot_token, channel, text, blocks)
                else:
                    send_via_webhook(webhook_url, {"text": text, "blocks": blocks})
                how = "table"
            except Exception as exc:
                print(
                    f"::warning::Slack refused the heartbeat table ({exc}); "
                    "sending it as text."
                )
                if use_bot:
                    send_text_via_bot(bot_token, channel, text)
                else:
                    send_via_webhook(webhook_url, {"text": text})
                how = "text"
            posted = True
            print(f"Slack heartbeat sent ({how}).")
        except Exception as exc:
            print(f"::warning::Slack heartbeat failed: {exc}")
    elif use_bot:
        try:
            send_via_bot(bot_token, channel, run, run_url, note)
            posted = True
            print("Slack notification sent (bot upload).")
        except Exception as exc:
            print(f"::warning::Slack bot notification failed: {exc}")
    else:
        if result is None:
            payload = build_missing_result_payload(run_url)
        else:
            payload = build_slack_payload(result, run_url, note)
        try:
            send_via_webhook(webhook_url, payload)
            posted = True
            print("Slack notification sent (webhook).")
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            print(f"::warning::Slack notification failed: {exc}")

    if state_path is not None:
        save_state(
            state_path,
            next_state(result, state, now, attempted=post, posted=posted),
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
