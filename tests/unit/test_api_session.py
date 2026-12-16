"""Opt-in serial transport. Normal command parsing, locks and signal scope still apply."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

from anki_miner.cli import api, entry
from anki_miner.cli.api import commands, files, runs, session


def test_session_stdout_is_one_verdict_per_call_and_eof_exits(tmp_path):
    home = tmp_path / "日本語"
    home.mkdir()
    data = (
        b'["version"]\n["check","--help"]\n["check"]\n'
        b'["mine","missing"]\n["settings-import","missing"]\n["profiles"]\n'
    )
    result = subprocess.run(
        [sys.executable, "-m", "anki_miner", "--api", "session"],
        input=data,
        capture_output=True,
        env={**os.environ, "ANKI_MINER_HOME": str(home), "QT_QPA_PLATFORM": "offscreen"},
        check=True,
        timeout=60,
    )
    version, help_reply, invalid, missing, refused, profiles = map(json.loads, result.stdout.splitlines())
    assert "card-session" in version["result"]["features"]
    assert help_reply["ok"] and help_reply["command"] == "check"
    assert invalid["error"] == refused["error"] == "BAD_ARGUMENTS"
    assert missing["error"] == "BAD_RUN_FILE"
    assert profiles["ok"] and profiles["result"]["profiles"][0]["id"] == "default"


def test_bad_frames_never_dispatch_or_swallow_the_next_request(monkeypatch):
    monkeypatch.setattr(api, "_prepare_process", lambda: None)
    dispatch = Mock(return_value={"ok": True})
    monkeypatch.setattr(api, "_dispatch", dispatch)
    stream = BytesIO(
        b'\xff\n[\n[]\n{}\n["mine",1]\n[["version"]]\n["session"]\n["setup"]\n'
        + b" " * (session._MAX_LINE + 1)
        + b'["mine","ignored"]\n["version"]\n["mine","truncated"]'
    )
    replies = []
    session._serve(stream, lambda line: replies.append(json.loads(line)))
    assert [v.get("error") for v in replies] == ["BAD_ARGUMENTS"] * 9 + [None, "BAD_ARGUMENTS"]
    dispatch.assert_called_once()
    assert dispatch.call_args.args[0].command == "version"


def test_one_boot_but_fresh_arguments_and_profile_lookup_per_call(monkeypatch):
    boot = Mock()
    monkeypatch.setattr(api, "_prepare_process", boot)
    check = Mock(side_effect=[{"ready": False}, {"ready": True}])
    monkeypatch.setattr(commands, "check_result", check)
    data = '["check","--language","ja","--profile","字幕"]\n["check","--language","zh"]\n'
    replies = []
    session._serve(BytesIO(data.encode()), lambda line: replies.append(json.loads(line)))
    boot.assert_called_once()
    assert [request.args for request in check.call_args_list] == [("字幕", "ja"), (None, "zh")]
    assert [v["result"]["ready"] for v in replies] == [False, True]


def test_mine_releases_each_lock_and_resets_cancellation_after_failure(monkeypatch):
    monkeypatch.setattr(api, "_prepare_process", lambda: None)
    monkeypatch.setattr(files, "read_json_file", lambda path: {})
    monkeypatch.setattr(files, "parse_run_file", lambda data: SimpleNamespace(dry_run=False))
    first, second = Mock(), Mock()
    acquire = Mock(side_effect=[entry.Busy("busy"), first, second])
    monkeypatch.setattr(entry, "acquire_run_lock", acquire)
    events = []

    def mine(job, cancel):
        assert not cancel.is_set()
        events.append(cancel)
        if len(events) == 1:
            cancel.set()
            raise RuntimeError("test failure")
        return [{"ok": True}]

    monkeypatch.setattr(runs, "mine_runs", mine)
    handlers = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    replies = []

    def collect(line):
        replies.append(json.loads(line))
        if len(replies) == 2:
            first.unlock.assert_called_once()

    session._serve(BytesIO(b'["mine","job"]\n' * 3), collect)
    assert [reply["error"] for reply in replies] == ["BUSY", "INTERNAL", None]
    assert all(request.kwargs == {"beside_window": True} for request in acquire.call_args_list)
    second.unlock.assert_called_once()
    assert events[0] is not events[1]
    assert all(signal.getsignal(s) == original for s, original in handlers.items())


def test_setup_failure_is_a_verdict_and_the_next_request_can_retry(monkeypatch):
    boot = Mock(side_effect=[OSError("pack path"), None])
    monkeypatch.setattr(api, "_prepare_process", boot)
    replies = []
    stream = BytesIO(b'\xef\xbb\xbf["version"]\r\n["version"]\n')
    session._serve(stream, lambda line: replies.append(json.loads(line)))
    assert replies[0]["error"] == "INTERNAL"
    assert replies[1]["ok"]
    assert boot.call_count == 2


def test_late_signal_while_waiting_does_not_cancel_the_next_call(monkeypatch):
    monkeypatch.setattr(api, "_prepare_process", lambda: None)
    events = []
    replies = []

    def dispatch(args, cancel):
        events.append(cancel)
        return {"ok": True}

    def requests(stream):
        yield ["mine", "one"]
        assert len(replies) == 1
        # Invoke the installed Python handler without signalling the test runner.
        handler = signal.getsignal(signal.SIGINT)
        assert callable(handler)
        handler(signal.SIGINT, None)
        yield ["mine", "two"]

    previous = signal.getsignal(signal.SIGINT)
    monkeypatch.setattr(api, "_dispatch", dispatch)
    monkeypatch.setattr(session, "_requests", requests)
    session._serve(BytesIO(), replies.append)
    assert len(replies) == 2
    assert events[0].is_set() and not events[1].is_set()
    assert signal.getsignal(signal.SIGINT) is previous
