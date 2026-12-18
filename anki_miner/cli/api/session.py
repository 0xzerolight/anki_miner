"""Serial card commands over stdin. The caller owns the process and closes the pipe to end it."""

from __future__ import annotations

import contextlib
import functools
import json
import os
import threading
from collections.abc import Callable, Iterator
from typing import BinaryIO

from anki_miner.cli import api
from anki_miner.cli.api.contract import BAD_ARGUMENTS, ApiError
from anki_miner.cli.entry import _cancel_on_signals

# Explicit opt-in: never admit setup, settings-import or a new command by accident.
_ALLOWED = frozenset({"version", "profiles", "check", "settings-export", "mine", "render", "media"})
_MAX_LINE = 64 * 1024


def _requests(stream: BinaryIO) -> Iterator[list[str] | None]:
    """A bad or truncated line cannot dispatch a write, including the tail of an oversized line."""
    while line := stream.readline(_MAX_LINE + 1):
        if len(line) > _MAX_LINE or not line.endswith(b"\n"):
            while line and not line.endswith(b"\n"):
                line = stream.readline(_MAX_LINE + 1)
            yield None
            continue
        try:
            argv = json.loads(line.decode("utf-8-sig"))
        except (ValueError, RecursionError):
            argv = None
        if isinstance(argv, list) and argv and all(isinstance(arg, str) for arg in argv) and argv[0] in _ALLOWED:
            yield argv
        else:
            yield None


def serve(write: Callable[[bytes], None]) -> None:
    """A windowed Windows build can have fd 0 even when sys.stdin is None."""
    with os.fdopen(0, "rb", closefd=False) as stream:
        _serve(stream, write)
        api._ignore_cancel_signals()  # A late cancel during interpreter shutdown must leave exit 0.


def _serve(stream: BinaryIO, write: Callable[[bytes], None]) -> None:
    # Bootstrap lazily inside the usual verdict boundary. A failed boot
    # produces INTERNAL and is not cached, so a later request can retry.
    prepare = functools.cache(api._prepare_process)
    parser = api.build_parser()
    with contextlib.ExitStack() as handlers:
        for argv in _requests(stream):
            # Keep the previous call's handler until the next line arrives.
            # A late cancel belongs to the finished call, never to its successor.
            handlers.close()
            cancel = threading.Event()
            if argv and argv[0] in api._CANCELLABLE:
                handlers.enter_context(_cancel_on_signals(cancel))
            if argv is None:
                verdict = api._failed(None, ApiError(BAD_ARGUMENTS, "Expected a card command and its arguments."))
            else:
                verdict = api._verdict(argv, cancel, prepared_parser=parser, prepare=prepare)
            write((json.dumps(verdict, ensure_ascii=True) + "\n").encode("ascii"))
