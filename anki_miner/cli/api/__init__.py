"""``--api``: the mining API for other programs (API.md).

Each call writes one JSON verdict line to fd 1. A session accepts multiple
calls over stdin before exiting. ``mine`` (but not a dry run), ``settings-import`` and ``setup``
hold the run lock: ``mine`` runs beside an idle window; ``settings-import`` and
``setup`` refuse any window. ``render``, ``media``, ``check``, ``version``,
``profiles``, ``settings-export``, ``inspect`` and the job commands (``fetch``
and the others in ``jobs.py``) run at any time. The log goes to ``anki_miner.api.log``
(installed by ``cli.entry`` before this runs).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import threading
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import NoReturn

from anki_miner import __version__
from anki_miner.cli.api.contract import (
    API_SCHEMA,
    BAD_ARGUMENTS,
    BAD_RUN_FILE,
    BUSY,
    CANCELLED,
    COMMANDS,
    FEATURES,
    INTERNAL,
    JOB_COMMANDS,
    ApiError,
)
from anki_miner.cli.entry import _ignore_cancel_signals, _prepare_process, _private_stdout, _set_cancel_on_signals

logger = logging.getLogger(__name__)

#: ``setup --model``: model_manager.KNOWN_MODELS, named here so parsing a command line imports no ASR code.
SPEECH_MODELS = ("large-v3", "small")

#: The commands a signal cancels (API.md); a signal ends any other call without a verdict.
_CANCELLABLE = frozenset({"mine", "render", "setup", "inspect", *JOB_COMMANDS})


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _UsageError(message)


def build_parser() -> argparse.ArgumentParser:
    """The ``--api`` grammar (API.md, "Calling it")."""
    parser = _Parser(prog="AnkiMiner --api")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    commands.add_parser("mine").add_argument("run_file", type=Path)
    check = commands.add_parser("check")
    check.add_argument("--profile")
    check.add_argument("--language", required=True)
    check.add_argument("--mine-only", action="store_true")
    commands.add_parser("version")
    commands.add_parser("profiles")
    export = commands.add_parser("settings-export")
    export.add_argument("--profile")
    export.add_argument("--language", required=True)
    export.add_argument("--out", type=Path, required=True)
    export.add_argument("--no-keys", action="store_true")
    imported = commands.add_parser("settings-import")
    imported.add_argument("file", type=Path)
    imported.add_argument("--language", required=True)
    target = imported.add_mutually_exclusive_group(required=True)
    target.add_argument("--name")
    target.add_argument("--profile")
    commands.add_parser("render").add_argument("run_file", type=Path)
    commands.add_parser("media").add_argument("media_file", type=Path)
    setup = commands.add_parser("setup")
    setup.add_argument("--language", required=True)
    setup.add_argument("--progress", type=Path, required=True)
    setup.add_argument("--profile")
    setup.add_argument("--speech-model", action="store_true")
    setup.add_argument("--model", choices=SPEECH_MODELS)
    setup.add_argument("--ocr", action="store_true")
    for name in JOB_COMMANDS:
        commands.add_parser(name).add_argument("file", type=Path)
    commands.add_parser("inspect").add_argument("file", type=Path)
    return parser


def main(argv: Sequence[str]) -> int:
    """Run one command or serve a short-lived sequence on the caller's pipes."""
    argv = list(argv)
    if argv == ["session"]:
        from anki_miner.cli.api import session

        with _private_stdout() as write:
            session.serve(write)
        return 0

    cancel = threading.Event()
    cancellable = bool(argv[:1]) and argv[0] in _CANCELLABLE
    if cancellable:
        # Never restored: a signal that lands after the last run, even after the
        # verdict is written, leaves the result as it is and the exit code 0.
        _set_cancel_on_signals(cancel)
    with _private_stdout() as write:
        verdict = _verdict(argv, cancel)
        write((json.dumps(verdict, ensure_ascii=True) + "\n").encode("ascii"))
        if cancellable:
            _ignore_cancel_signals()  # nothing left to cancel, through interpreter shutdown too
    return 0


def _verdict(
    argv: list[str],
    cancel: threading.Event,
    *,
    prepared_parser: argparse.ArgumentParser | None = None,
    prepare: Callable[[], None] | None = None,
) -> dict[str, object]:
    command = argv[0] if argv and argv[0] in COMMANDS else None
    try:
        args = (prepared_parser or build_parser()).parse_args(argv)
    except _UsageError as exc:
        return _failed(command, ApiError(BAD_ARGUMENTS, str(exc)))
    except SystemExit:  # --help: printed to (redirected) stdout, i.e. stderr
        return _ok(command)
    try:
        (prepare or _prepare_process)()
        return _dispatch(args, cancel)
    except ApiError as exc:
        return _failed(args.command, exc)
    except Exception as exc:  # noqa: BLE001 — the caller always gets a verdict, never a traceback
        logger.exception("API %s failed", args.command)
        return _failed(args.command, ApiError(INTERNAL, f"{type(exc).__name__}: {exc}"))


def _dispatch(args: argparse.Namespace, cancel: threading.Event) -> dict[str, object]:
    if args.command == "version":
        return _ok(
            "version",
            result={"schema": API_SCHEMA, "app": __version__, "commands": list(COMMANDS), "features": list(FEATURES)},
        )

    from anki_miner.cli.api import commands

    if args.command == "profiles":
        return _ok("profiles", result=commands.profiles_result())
    if args.command == "check":
        return _ok("check", result=commands.check_result(args.profile, args.language, mine_only=args.mine_only))
    if args.command == "settings-export":
        commands.settings_export(args.profile, args.language, args.out, no_keys=args.no_keys)
        return _ok("settings-export")
    if args.command == "render":
        return _render(args, cancel)
    if args.command == "media":
        from anki_miner.cli.api import files, media

        verdicts = media.media_runs(files.parse_media_file(files.read_json_file(args.media_file)))
        return {**_ok("media", runs=verdicts), "ok": all(v["ok"] for v in verdicts)}
    if args.command == "settings-import":
        from anki_miner.cli.api import settings_write

        with _locked():
            result = settings_write.import_settings(args.file, args.language, name=args.name, profile_id=args.profile)
        return _ok("settings-import", result=result)
    if args.command == "setup":
        return _setup(args, cancel)
    if args.command == "inspect":
        return _inspect(args, cancel)
    if args.command in JOB_COMMANDS:
        return _job(args.command, args.file, cancel)
    return _run(args, cancel)


@contextlib.contextmanager
def _locked(*, beside_window: bool = False) -> Iterator[None]:
    """The run lock for one call; BUSY when a window or another run holds it (acquire_run_lock says which)."""
    from anki_miner.cli.entry import Busy, acquire_run_lock

    try:
        lock = acquire_run_lock(beside_window=beside_window)
    except Busy as exc:
        raise ApiError(BUSY, str(exc)) from exc
    try:
        yield
    finally:
        lock.unlock()


def _run(args: argparse.Namespace, cancel: threading.Event) -> dict[str, object]:
    """mine: the run file checked first, then the runs; a real mine under the run lock, a dry run without."""
    from anki_miner.cli.api import files, runs

    job = files.parse_run_file(files.read_json_file(args.run_file))
    with contextlib.ExitStack() as stack:
        # A dry run writes nothing shared (no Anki, known-words or stats DB): it runs beside the window and other runs.
        if not job.dry_run:
            stack.enter_context(_locked(beside_window=True))
        verdicts = runs.mine_runs(job, cancel, runs.Kind.DRY_RUN) if job.dry_run else runs.mine_runs(job, cancel)
    # With several runs the call is ok only if every run is; each run carries its own error.
    return {**_ok(args.command, runs=verdicts), "ok": all(v["ok"] for v in verdicts)}


def _render(args: argparse.Namespace, cancel: threading.Event) -> dict[str, object]:
    """render: the run file as for mine, no lock (nothing reaches Anki)."""
    from anki_miner.cli.api import files, runs

    job = files.parse_run_file(files.read_json_file(args.run_file))
    if job.dry_run:
        raise ApiError(BAD_RUN_FILE, "dry_run is for mine; render writes nothing to Anki already.")
    verdicts = runs.mine_runs(job, cancel, runs.Kind.RENDER)
    return {**_ok(args.command, runs=verdicts), "ok": all(v["ok"] for v in verdicts)}


def _setup(args: argparse.Namespace, cancel: threading.Event) -> dict[str, object]:
    """setup: under the run lock; SIGINT/SIGTERM or a ``cancel`` file beside ``--progress`` stop the item in
    flight (CANCELLED, that item not_attempted).

    A download cut short resumes on the next call (its resume_key); what finished stays installed and switched on.
    """
    from anki_miner.cli.api import setup

    if args.model is not None and not args.speech_model:
        raise ApiError(BAD_ARGUMENTS, "--model chooses the speech model: give it with --speech-model.")
    extras = setup.Extras(speech_model=args.speech_model, model=args.model, ocr=args.ocr)
    with _locked():
        outcome = setup.run_setup(args.language, args.profile, args.progress, cancel, extras)
    verdict = _ok(args.command, result=outcome.result)
    if outcome.cancelled:
        return {**verdict, "ok": False, "error": CANCELLED, "message": "Setup was cancelled."}
    return {**verdict, "ok": not outcome.failed}


def _inspect(args: argparse.Namespace, cancel: threading.Event) -> dict[str, object]:
    """inspect: no lock (it writes only the unit lists asked for); SIGINT/SIGTERM stop the call (CANCELLED)."""
    from anki_miner.cli.api import inspect

    return _ok(args.command, result=inspect.call(args.file, cancel))


def _job(command: str, file: Path, cancel: threading.Event) -> dict[str, object]:
    """A job command (``jobs.py``): no lock, as each writes only its run folders and the files it names;
    SIGINT/SIGTERM stop the current run and every later one."""
    verdicts = _job_call(command)(file, cancel)
    return {**_ok(command, runs=verdicts), "ok": all(v["ok"] for v in verdicts)}


def _job_call(command: str) -> Callable[[Path, threading.Event], list[dict[str, object]]]:
    """The command's ``call``. Static imports, one per command: the frozen app bundles only what its imports name."""
    if command == "fetch":
        from anki_miner.cli.api import fetch

        return fetch.call
    if command == "transcribe":
        from anki_miner.cli.api import transcribe

        return transcribe.call
    if command == "sync":
        from anki_miner.cli.api import sync

        return sync.call
    if command == "extract":
        from anki_miner.cli.api import extract

        return extract.call
    if command == "video-ocr":
        from anki_miner.cli.api import video_ocr

        return video_ocr.call
    if command == "retime":
        from anki_miner.cli.api import retime

        return retime.call
    if command == "ocr":
        from anki_miner.cli.api import ocr

        return ocr.call
    if command == "assess":
        from anki_miner.cli.api import assess

        return assess.call
    raise AssertionError(f"not a job command: {command}")


def _ok(command: str | None, **fields: object) -> dict[str, object]:
    return {"schema": API_SCHEMA, "command": command, "ok": True, "error": None, "message": None, **fields}


def _failed(command: str | None, error: ApiError) -> dict[str, object]:
    return {
        "schema": API_SCHEMA,
        "command": command,
        "ok": False,
        "error": error.code,
        "message": error.message,
        "runs": [],
    }
