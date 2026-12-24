"""ffsubsync as a sync engine (supervised child process, primary).

ffsubsync ships as a pure-Python library with a documented API
(``ffsubsync.run``), which sidesteps every problem the alass binary has: it
needs no per-platform binary (macOS gets retiming for the first time), reports
a machine-readable verdict (``sync_was_successful``, ``offset_seconds``,
``framerate_scale_factor``), and carries its own low-quality gate
(``--skip-sync-on-low-quality``).

Invocation notes:

* Args are built as an ffsubsync CLI argv and parsed in the child through
  ``make_parser().parse_args([...])``, so this module tracks the CLI contract
  exactly.
* ``--ffmpeg-path`` accepts a full ffmpeg binary path; ffprobe is resolved as
  its sibling.
* ``--split-penalty`` (0.5.x) enables alass-style piecewise sync; without it
  ffsubsync applies one offset + optional framerate scale.
* The library call happens **out of process**, under
  :func:`~anki_miner.utils.process_supervisor.run_supervised`. In-process, the
  API has no timeout and no cancellation, and it spawns its own untracked
  ffmpeg — a pathological audio reference pinned the retime worker with a
  grandchild nothing could kill. Supervision bounds the run and terminates the
  whole process tree on cancel or timeout.
* ffsubsync 0.5.1 has no ``__main__``, and a frozen bundle carries no
  interpreter, so the child is *this application* re-entered through
  ``gui/launch.py``'s ``--ffsubsync-child`` dispatch — see
  :mod:`~anki_miner.services.sync_engines._ffsubsync_child`, which prints the
  verdict as one JSON line because an exit code alone cannot carry it (a
  low-quality reject writes the original subtitles and exits 0).
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from anki_miner.services.subtitle_cleaner import _load
from anki_miner.services.sync_engines import SyncResult
from anki_miner.services.sync_engines._ffsubsync_child import CHILD_FLAG
from anki_miner.utils.ffmpeg_resolver import resolve_ffmpeg
from anki_miner.utils.logging_ext import log_summary, suppressed
from anki_miner.utils.process_supervisor import SupervisedState, run_supervised

logger = logging.getLogger(__name__)

__all__ = ["sync_with_ffsubsync"]

#: ffsubsync's own quality gate: reject syncs whose best offset exceeds this.
#: Deliberately tighter than the validator's five-minute bound — ffsubsync
#: scores against the whole reference, so a huge winning offset means the
#: score landscape is flat and untrustworthy.
_QUALITY_MAX_OFFSET_S = 120.0

#: Matches alass's bound: a retime that has run for an hour is stuck, not slow.
_FFSUBSYNC_TIMEOUT_S = 60 * 60

#: How much of the child's stdout an unparsable-verdict diagnostic carries. The
#: verdict is one short JSON line, so this is generous for the real case and
#: still bounded when the child spewed a traceback instead.
_VERDICT_LOG_CHARS = 200

#: Lines whose shifts differ by no more than this moved together: .ass stores
#: centiseconds, and a scaled start is rounded.
_ONE_SHIFT_SPREAD_MS = 50


def _child_command(argv: list[str]) -> list[str]:
    """The argv that re-enters this application as the ffsubsync child."""
    if getattr(sys, "frozen", False):
        return [sys.executable, CHILD_FLAG, *argv]
    return [sys.executable, "-m", "anki_miner", CHILD_FLAG, *argv]


def _parse_verdict(stdout: str) -> dict[str, Any] | None:
    """Return the child's verdict line, or ``None`` when it never printed one.

    A brace-led line that will not parse is the interesting failure: the child
    reached the point of printing its verdict and produced something this parser
    cannot read, which is otherwise indistinguishable from a child that crashed
    before printing anything. WARNING, not DEBUG, and with a bounded head of the
    child's stdout attached, because the caller only reports "ffsubsync failed".
    """
    for line in reversed(stdout.splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        payload: Any = None
        with suppressed(
            logger,
            f"parsing the ffsubsync verdict from {stdout[:_VERDICT_LOG_CHARS]!r}",
            level=logging.WARNING,
        ):
            payload = json.loads(candidate)
        if isinstance(payload, dict):
            return payload
    return None


def _number_or_none(value: object) -> float | None:
    """Keep :class:`SyncResult`'s float fields floats: the verdict crosses JSON."""
    return float(value) if isinstance(value, (int, float)) else None


def _moved_together(in_sub: Path, out: Path, scale: float) -> bool:
    """Whether every line of *out* took one shift (after *scale*).

    Split mode reports the median of its per-line shifts as the offset, which
    is the shift of no particular line when the blocks moved apart. A file that
    cannot be compared counts as one shift: the validator rejects it anyway.
    """
    try:
        before = sorted(event.start for event in _load(in_sub).events)
        after = sorted(event.start for event in _load(out).events)
    except Exception as e:  # noqa: BLE001 — an unreadable output is the validator's to reject
        logger.warning("ffsubsync line shifts not compared: %s: %s", type(e).__name__, e)
        return True
    if len(before) != len(after):
        return True
    # A line at 00:00 may have been clamped there, so its shift says nothing.
    shifts = [new - old * scale for old, new in zip(before, after, strict=True) if new > 0]
    return not shifts or max(shifts) - min(shifts) <= _ONE_SHIFT_SPREAD_MS


def sync_with_ffsubsync(
    config,
    reference: Path,
    in_sub: Path,
    out: Path,
    *,
    split_mode: bool = True,
    split_penalty: float = 8.0,
    fix_framerate: bool = True,
    reference_stream: str | None = None,
    cancel_event: threading.Event | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> SyncResult:
    """Run ffsubsync in a supervised child and write its output to *out*.

    ``ok`` requires both a clean return and ffsubsync's own
    ``sync_was_successful`` verdict (its internal quality gate is enabled), so
    a low-confidence sync comes back rejected rather than silently written.
    Never raises: a crashed, cancelled or timed-out child is a failed
    candidate, and the caller falls through to the next engine.

    ``fix_framerate=False`` pins the scale at 1.0 for a subtitle timed against
    this very stream. Left on, split mode scores every candidate ratio by raw
    speech overlap after the quality gate has run, so on dense captions the
    longest stretch (25/23.976) wins unchecked.
    """
    engine = "ffsubsync (single offset)" if not split_mode else "ffsubsync"

    if cancel_event is not None and cancel_event.is_set():
        return SyncResult(ok=False, engine=engine, detail="cancelled")

    argv = [
        str(reference),
        "-i",
        str(in_sub),
        "-o",
        str(out),
        "--ffmpeg-path",
        resolve_ffmpeg(config),
        "--skip-sync-on-low-quality",
        "--quality-max-offset-seconds",
        str(_QUALITY_MAX_OFFSET_S),
    ]
    if split_mode:
        argv += ["--split-penalty", str(split_penalty)]
    if not fix_framerate:
        # Both: the first drops the six fixed ratios, the second the one inferred from the two lengths.
        argv += ["--no-fix-framerate", "--skip-infer-framerate-ratio"]
    if reference_stream is not None:
        argv += ["--reference-stream", reference_stream]

    # Before the call, not after: an alignment that never returns (the hour-long
    # timeout, a kill) still leaves the pair it was working on in the log.
    log_summary(
        logger,
        "Subtitle sync",
        engine=engine,
        reference=reference,
        in_sub=in_sub,
        out=out,
        split_penalty=split_penalty if split_mode else None,
        no_split=not split_mode,
    )

    supervised = run_supervised(
        _child_command(argv),
        timeout_s=_FFSUBSYNC_TIMEOUT_S,
        cancel=cancel_event,
        retain_output=False,
        op="ffsubsync",
    )

    if supervised.state in {SupervisedState.CANCELLED, SupervisedState.TIMED_OUT}:
        _unlink_quiet(out)
        # INFO, not WARNING: a cancel is the user's own decision and a timeout
        # is already reported by the supervisor; neither is a surprise here.
        _log_outcome(engine, reference, in_sub, ok=False, detail=supervised.state.value)
        return SyncResult(ok=False, engine=engine, detail=supervised.state.value)

    result = _parse_verdict(supervised.stdout) if supervised.state is SupervisedState.COMPLETED else None
    if result is None:
        _unlink_quiet(out)
        tail = "\n".join(supervised.stderr.splitlines()[-50:])
        logger.warning(
            "ffsubsync failed on %s (%s, exit %s). Last output:\n%s",
            in_sub.name,
            supervised.state.value,
            supervised.returncode,
            tail,
        )
        detail = f"{supervised.state.value}, exit {supervised.returncode}"
        _log_outcome(engine, reference, in_sub, ok=False, detail=detail, level=logging.WARNING)
        return SyncResult(ok=False, engine=engine, detail=detail)

    successful = bool(result.get("sync_was_successful")) and result.get("retval", 1) == 0
    offset = _number_or_none(result.get("offset_seconds"))
    scale = _number_or_none(result.get("framerate_scale_factor"))
    if split_mode and successful and out.exists() and not _moved_together(in_sub, out, scale or 1.0):
        offset = None
    if log_cb is not None and offset is not None:
        log_cb(f"ffsubsync offset {offset:+.3f}s, framerate scale {scale or 1.0:.4f}")

    if not successful or not out.exists():
        _unlink_quiet(out)
        detail = "low-quality sync rejected" if result.get("retval", 1) == 0 else "ffsubsync error"
        _log_outcome(engine, reference, in_sub, ok=False, offset=offset, scale=scale, detail=detail)
        return SyncResult(
            ok=False,
            engine=engine,
            offset_seconds=offset,
            framerate_scale=scale,
            detail=detail,
        )

    _log_outcome(engine, reference, in_sub, ok=True, offset=offset, scale=scale)
    return SyncResult(
        ok=True,
        engine=engine,
        offset_seconds=offset,
        framerate_scale=scale,
    )


def _log_outcome(
    engine: str,
    reference: Path,
    in_sub: Path,
    *,
    ok: bool,
    offset: float | None = None,
    scale: float | None = None,
    detail: str = "",
    level: int = logging.INFO,
) -> None:
    """Emit the one receipt that says what this alignment actually did.

    ``block_shifts`` stays in the field list even though ffsubsync reports none:
    both engines share the anchor, so a reader greps one event name and gets the
    same columns whichever engine won.
    """
    log_summary(
        logger,
        "Subtitle sync done",
        level=level,
        engine=engine,
        ok=ok,
        offset=offset,
        scale=scale,
        block_shifts=None,
        warnings=None,
        detail=detail,
        reference=reference,
        in_sub=in_sub,
    )


def _unlink_quiet(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass
