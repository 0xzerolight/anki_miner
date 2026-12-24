"""Subtitle retiming orchestrator: clean → align → validate → commit.

One episode's retime is a pipeline, not a single tool call:

1. **Reference** — :mod:`anki_miner.services.retime_reference` picks what to
   align against (embedded dialogue track preferred, extracted audio fallback,
   raw video as last resort), unless the caller names a subtitle file already
   timed to the video.
2. **Clean** — :mod:`anki_miner.services.subtitle_cleaner` strips non-dialogue
   cues (signs, songs, ♪ markers, HoH annotations) from the input into a copy
   the aligners can read; aligners see dialogue only. A format no engine reads
   (WebVTT: alass takes SubRip/SSA/VobSub only) is transcoded to SRT here, and
   step 4 puts the result back onto the original in its own format.
3. **Align** — engines are tried in order until one produces a candidate that
   survives validation: ffsubsync in split mode (in-process, has its own
   quality gate), then alass in split mode, then alass with a single global
   offset, then ffsubsync with a single global offset. A missing alass binary
   (macOS) skips straight from ffsubsync split mode to ffsubsync single-offset,
   so alignment still gets two attempts, not one.
4. **Map back** — the winning candidate's timings are applied to the untouched
   original, so every line and all ASS styling survive.
5. **Validate** — :mod:`anki_miner.services.sync_validator` rejects the failure
   signatures aligners produce when they lock onto a wrong optimum. A rejected
   candidate is discarded; the chain moves on.
6. **Commit** — only a validated candidate replaces *out_sub*, atomically.
   *out_sub* must be a path of its own (callers derive it from the input's name
   with a ``_retimed`` suffix), so committing never touches the input.

The guarantee callers build UX on: **a bad sync never overwrites a usable
subtitle** — when every engine fails validation the original files are left
exactly as they were and the outcome says why.
"""

from __future__ import annotations

import collections
import contextlib
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import QCoreApplication

from anki_miner.exceptions.subtitle import AlassNotFoundError
from anki_miner.languages.registry import config_language, get_profile
from anki_miner.services.retime_reference import ReferenceOverride, resolve_reference, subtitle_file_reference
from anki_miner.services.subtitle_cleaner import (
    clean_for_alignment,
    has_no_lines,
    map_deltas_back,
    transcode_for_alignment,
)
from anki_miner.services.sync_engines import SyncResult
from anki_miner.services.sync_engines.alass_engine import sync_with_alass
from anki_miner.services.sync_engines.ffsubsync_engine import sync_with_ffsubsync
from anki_miner.services.sync_validator import validate_candidate
from anki_miner.utils.audio_track_detector import get_media_duration_seconds, has_no_audio
from anki_miner.utils.ffmpeg_resolver import resolve_ffprobe
from anki_miner.utils.file_utils import bounded_output_name
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.logging_ext import log_summary
from anki_miner.utils.subtitle_encoding import script_check_kwarg

logger = logging.getLogger(__name__)

__all__ = ["RetimeOutcome", "no_fit_reason", "retime_subtitle"]

#: Subdirectory of ``out_sub.parent`` where working files are written. Keeping
#: them out of the pairing folder itself means a crash-orphaned temp can never
#: be picked up as a subtitle by ``FilePairMatcher`` (its folder scan is
#: non-recursive) — the temp keeps a real ``.srt``/``.ass`` suffix, which the
#: sync engines need to infer the output format, while staying invisible to
#: the episode matcher. Same filesystem as *out_sub*, so ``_commit``'s
#: ``os.replace`` cannot hit EXDEV.
TMP_SUBDIR_NAME = ".anki-miner-retime-tmp"

#: Retimes of this process now inside each working folder, keyed on the
#: folder's resolved path so two spellings of one folder share one count. The
#: folder is removed only when its last user leaves: Utilities -> Retime runs
#: several files at once, and the first to finish used to remove the folder
#: while another was still about to write into it. Guarded by
#: ``_TMP_DIR_LOCK``, a leaf lock held only around the count and the
#: ``mkdir``/``rmdir`` (no callback runs under it).
_TMP_DIR_USERS: collections.Counter[Path] = collections.Counter()
_TMP_DIR_LOCK = threading.Lock()

#: Formats every alignment engine can read and write. alass v2.0.0 accepts only
#: SubRip, SubStationAlpha and VobSub -- handed a .vtt it prints "unknown
#: subtitle format", exits 1 and writes nothing, costing the chain two of its
#: four engines. ffsubsync does read and write WebVTT, but the alignment temps
#: are normalized unconditionally so every engine sees one format.
_ALIGNER_FORMATS: frozenset[str] = frozenset({".srt", ".ass", ".ssa"})


def _alignment_suffix(in_sub: Path) -> str:
    """Suffix the alignment temps carry: the input's own, or .srt when no engine reads it.

    Internal to the pipeline. The committed output keeps the user's format --
    the retimed original :func:`map_deltas_back` returns is saved under
    *out_sub*'s extension, which decides what pysubs2 emits.
    """
    suffix = in_sub.suffix.lower()
    return suffix if suffix in _ALIGNER_FORMATS else ".srt"


@dataclass(frozen=True)
class RetimeOutcome:
    """What one episode's retime pipeline did.

    Truthy exactly when a validated result was written. ``attempts`` holds one
    human-readable line per engine tried — the forensic trail the old pipeline
    never kept. The shift fields are the winning engine's :class:`SyncResult`
    figures: ffsubsync's offset and framerate scale, alass's per-block shifts.
    """

    ok: bool
    engine: str | None = None
    reference_label: str | None = None
    attempts: tuple[str, ...] = ()
    reason: str = ""
    cancelled: bool = False
    offset_seconds: float | None = None
    framerate_scale: float | None = None
    block_shifts_seconds: tuple[float, ...] = ()

    def __bool__(self) -> bool:
        return self.ok


def no_fit_reason() -> str:
    """The :attr:`RetimeOutcome.reason` when every engine was tried and none fitted."""
    return QCoreApplication.translate(
        "SubtitleRetimer", "This subtitle could not be matched to the video. It may be for another episode or cut."
    )


def no_audio_reason() -> str:
    """The :attr:`RetimeOutcome.reason` when the video offers neither a subtitle track nor audio to align against."""
    return QCoreApplication.translate("SubtitleRetimer", "This video has no audio track.")


def no_lines_reason() -> str:
    """The :attr:`RetimeOutcome.reason` when the subtitle to retime is empty."""
    return QCoreApplication.translate("SubtitleRetimer", "The subtitle file has no lines.")


def retime_subtitle(
    config,
    video: Path,
    in_sub: Path,
    out_sub: Path,
    *,
    reference_override: ReferenceOverride | None = None,
    reference_subtitle: Path | None = None,
    fix_framerate: bool = True,
    cancel_event: threading.Event | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> RetimeOutcome:
    """Retime *in_sub* to *video*, writing a validated result to *out_sub*.

    Engine order, validation, and the keep-original guarantee are described in
    the module docstring. Never raises for content or tool reasons; every
    failure path comes back as a falsy :class:`RetimeOutcome` with the original
    files untouched.

    Args:
        config: Application config (used to resolve tool paths and temp dirs).
        video:  The video the subtitle should be matched against.
        in_sub: The off-timed subtitle file to correct.
        out_sub: Destination path, distinct from *in_sub* — the caller owns that
            guarantee (the GUI worker derives the name with a ``_retimed``
            suffix). Passing *in_sub* here overwrites it with no copy kept.
        reference_override: Explicit user pick of the reference track; None
            auto-selects (embedded subtitle preferred, audio fallback).
        reference_subtitle: A subtitle file already timed to *video* (the
            API's ``reference_subtitle``), aligned against instead of the
            video's own tracks and audio; *reference_override* is then not
            consulted. One that keeps no dialogue line fails the retime.
        fix_framerate: Let ffsubsync correct a framerate mismatch. False for a
            subtitle timed against this very stream (fetched captions), where
            no ratio can be right; alass never guesses one.
        cancel_event: Checked between pipeline steps; alass runs are killed
            mid-flight, an in-process ffsubsync run finishes first.
        log_cb: Called with human-readable progress/decision lines.
    """
    logger.info("retime: %s <- %s (out %s)", video.name, in_sub.name, out_sub.name)
    # The user's subtitle is decoded with the mining language's ladder, not
    # the built-in Japanese one: the original map_deltas_back reads is what
    # gets saved, so a Chinese file that lost its gb18030/big5 legs is
    # mojibake on disk.
    profile = get_profile(config_language(config))
    if has_no_lines(
        in_sub,
        encodings=profile.import_encodings,
        **script_check_kwarg(profile.import_encodings, profile.script),
    ):
        return RetimeOutcome(ok=False, reason=no_lines_reason())
    tmp_dir = out_sub.parent / TMP_SUBDIR_NAME
    tmp_key = tmp_dir.resolve()
    temps: list[Path] = []
    reference = None
    try:
        with _TMP_DIR_LOCK:
            _TMP_DIR_USERS[tmp_key] += 1
            tmp_dir.mkdir(exist_ok=True)
        duration_s = get_media_duration_seconds(video, resolve_ffprobe(config))
        if reference_subtitle is not None:
            reference = subtitle_file_reference(reference_subtitle, _work_path(tmp_dir, out_sub, ".retime-ref.srt"))
            if reference is None:
                return RetimeOutcome(
                    ok=False,
                    reason=QCoreApplication.translate(
                        "SubtitleRetimer", "the reference subtitle has no dialogue lines"
                    ),
                )
        else:
            reference = resolve_reference(
                config,
                video,
                override=reference_override,
                video_duration_seconds=duration_s,
                cancel_event=cancel_event,
                log_cb=log_cb,
            )
        if _cancelled(cancel_event):
            return RetimeOutcome(ok=False, cancelled=True, reason="cancelled")
        if reference is None and has_no_audio(video, resolve_ffprobe(config)):
            return RetimeOutcome(ok=False, reason=no_audio_reason())

        reference_label = reference.label if reference is not None else "raw video"
        reference_path = reference.path if reference is not None else video
        sub_reference = reference is not None and reference.kind == "subtitle"

        align_suffix = _alignment_suffix(in_sub)
        cleaned = clean_for_alignment(
            in_sub,
            _work_path(tmp_dir, out_sub, ".retime-clean" + align_suffix),
            encodings=profile.import_encodings,
            **script_check_kwarg(profile.import_encodings, profile.script),
        )
        if cleaned is None:
            # Cleaning declined. Keep every representable cue rather than
            # dropping non-dialogue (the cue floor is already unmet, so there
            # is nothing to spare), but still align a copy: no engine reads
            # some formats (WebVTT) as-is, and an engine's output is never
            # committed directly -- ffsubsync's writer sorts cues and caps
            # their length at 10 s, which only the map-back undoes.
            cleaned = transcode_for_alignment(
                in_sub,
                _work_path(tmp_dir, out_sub, ".retime-clean" + align_suffix),
                encodings=profile.import_encodings,
                **script_check_kwarg(profile.import_encodings, profile.script),
            )
        if cleaned is not None:
            temps.append(cleaned.path)
            if cleaned.dropped:
                _log(
                    log_cb,
                    tr_format(
                        QCoreApplication.translate(
                            "SubtitleRetimer", "Ignoring %1 non-dialogue lines during alignment."
                        ),
                        cleaned.dropped,
                    ),
                )
        align_input = cleaned.path if cleaned is not None else in_sub

        attempts: list[str] = []
        alass_missing = False
        for label, runner in _engine_chain(
            config, sub_reference=sub_reference, fix_framerate=fix_framerate, cancel_event=cancel_event
        ):
            if _cancelled(cancel_event):
                return RetimeOutcome(
                    ok=False,
                    cancelled=True,
                    reference_label=reference_label,
                    attempts=tuple(attempts),
                    reason="cancelled",
                )
            if alass_missing and label.startswith("alass"):
                continue

            # From align_input, not out_sub: the engine infers its output format
            # from this suffix, and _commit is a bare os.replace with no
            # transcode -- a candidate in a format the engine was not given
            # would be committed under the wrong extension. Identical to
            # out_sub.suffix for every format the engines read natively.
            candidate = _work_path(tmp_dir, out_sub, f".retime-cand-{len(attempts)}{align_input.suffix}")
            temps.append(candidate)
            try:
                result = runner(reference_path, align_input, candidate, log_cb)
            except AlassNotFoundError as exc:
                alass_missing = True
                # The user-facing line says only "alass is not installed"; the
                # resolver's message names the path it looked for, which is the
                # half that tells a bundled install from a missing one.
                log_summary(
                    logger,
                    "Retime engine skipped",
                    level=logging.WARNING,
                    engine=label,
                    reason="not_found",
                    detail=str(exc),
                )
                attempts.append(f"{label}: binary not installed")
                _log(
                    log_cb,
                    QCoreApplication.translate("SubtitleRetimer", "alass is not installed; skipping alass attempts."),
                )
                continue

            mapped_subs = None
            if result.ok and cleaned is not None:
                mapped_subs = map_deltas_back(
                    in_sub,
                    candidate,
                    cleaned.kept_indices,
                    scale=result.framerate_scale or 1.0,
                    encodings=profile.import_encodings,
                    **script_check_kwarg(profile.import_encodings, profile.script),
                )
                if mapped_subs is None:
                    attempts.append(f"{label}: aligner changed the cue count; discarded")
                    continue

            # The mapped cues are judged as mapped, in the original's order, and
            # saved only once accepted: pysubs2's WebVTT writer sorts by start.
            verdict = validate_candidate(
                in_sub,
                candidate,
                result,
                candidate_events=mapped_subs.events if mapped_subs is not None else None,
                kept_indices=cleaned.kept_indices if cleaned is not None else None,
                video_duration_seconds=duration_s,
            )
            if verdict.ok:
                final_candidate = candidate
                if mapped_subs is not None:
                    final_candidate = _work_path(tmp_dir, out_sub, f".retime-map-{len(attempts)}{out_sub.suffix}")
                    temps.append(final_candidate)
                    try:
                        mapped_subs.save(str(final_candidate), encoding="utf-8")
                    except Exception:  # noqa: BLE001 — an unwritable result is an unusable candidate
                        logger.warning("retime: could not write %s", final_candidate, exc_info=True)
                        attempts.append(f"{label}: could not write the result")
                        continue
                attempts.append(f"{label}: accepted")
                _commit(final_candidate, out_sub)
                summary = _success_summary(result)
                logger.info(
                    "retime: %s accepted for %s (reference %s)%s",
                    label,
                    video.name,
                    reference_label,
                    summary,
                )
                _log(log_cb, _success_message(label, result))
                return RetimeOutcome(
                    ok=True,
                    engine=result.engine,
                    reference_label=reference_label,
                    attempts=tuple(attempts),
                    offset_seconds=result.offset_seconds,
                    framerate_scale=result.framerate_scale,
                    block_shifts_seconds=result.block_shifts_seconds,
                )

            reason = "; ".join(verdict.reasons) or "rejected"
            attempts.append(f"{label}: {reason}")
            _log(
                log_cb,
                tr_format(QCoreApplication.translate("SubtitleRetimer", "%1 result rejected: %2"), label, reason),
            )

        if _cancelled(cancel_event):
            # The cancel landed during the last engine: killed, it reported a failed run, not a misfit.
            return RetimeOutcome(
                ok=False,
                cancelled=True,
                reference_label=reference_label,
                attempts=tuple(attempts),
                reason="cancelled",
            )
        # No reassurance clause: the original can never be the file written
        # (the output always carries the _retimed suffix), so "original left
        # untouched" answered a question the code never raised.
        logger.warning(
            "retime: kept original for %s (reference %s). Attempts: %s",
            video.name,
            reference_label,
            " | ".join(attempts) or "none",
        )
        return RetimeOutcome(
            ok=False,
            reference_label=reference_label,
            attempts=tuple(attempts),
            reason=no_fit_reason(),
        )
    finally:
        for temp in temps:
            _unlink_quiet(temp)
        if reference is not None and reference.temp is not None:
            _unlink_quiet(reference.temp)
        # Only the last retime of this process in the folder removes it (the
        # count covers this process; one app instance runs per data folder,
        # instance.lock). Under the lock, so a retime starting now cannot have
        # its fresh folder removed under it. Still guarded: a retime of another
        # process may have files in it, and rmdir on a non-empty or already
        # gone directory raises OSError; either way there is nothing to do.
        with _TMP_DIR_LOCK:
            _TMP_DIR_USERS[tmp_key] -= 1
            if not _TMP_DIR_USERS[tmp_key]:
                del _TMP_DIR_USERS[tmp_key]
                with contextlib.suppress(OSError):
                    tmp_dir.rmdir()


def _engine_chain(config, *, sub_reference: bool, fix_framerate: bool, cancel_event: threading.Event | None):
    """Yield ``(label, runner)`` pairs in the order they should be tried."""

    def run_ffsubsync(reference: Path, in_sub: Path, out: Path, log_cb) -> SyncResult:
        return sync_with_ffsubsync(
            config, reference, in_sub, out, fix_framerate=fix_framerate, cancel_event=cancel_event, log_cb=log_cb
        )

    def run_ffsubsync_offset(reference: Path, in_sub: Path, out: Path, log_cb) -> SyncResult:
        return sync_with_ffsubsync(
            config,
            reference,
            in_sub,
            out,
            split_mode=False,
            fix_framerate=fix_framerate,
            cancel_event=cancel_event,
            log_cb=log_cb,
        )

    def run_alass_split(reference: Path, in_sub: Path, out: Path, log_cb) -> SyncResult:
        return sync_with_alass(
            config,
            reference,
            in_sub,
            out,
            sub_reference=sub_reference,
            no_split=False,
            cancel_event=cancel_event,
            log_cb=log_cb,
        )

    def run_alass_offset(reference: Path, in_sub: Path, out: Path, log_cb) -> SyncResult:
        return sync_with_alass(
            config,
            reference,
            in_sub,
            out,
            sub_reference=sub_reference,
            no_split=True,
            cancel_event=cancel_event,
            log_cb=log_cb,
        )

    yield "ffsubsync", run_ffsubsync
    yield "alass", run_alass_split
    yield "alass (single offset)", run_alass_offset
    yield "ffsubsync (single offset)", run_ffsubsync_offset


def _work_path(tmp_dir: Path, out_sub: Path, fixed: str) -> Path:
    """A working file named after *out_sub*'s stem, shortened to fit: the
    output's own name may already be at the file system's limit."""
    return tmp_dir / bounded_output_name(out_sub.stem, fixed, tmp_dir)


def _commit(candidate: Path, out_sub: Path) -> None:
    """Atomically place *candidate* at *out_sub*.

    No copy is kept aside: callers write to a name derived from the input
    (``<stem>_retimed<ext>``), so anything already at *out_sub* is a previous
    retime of the same pair — reproducible by running again. The user's own
    subtitle is never the file being replaced.
    """
    os.replace(candidate, out_sub)


def _success_summary(result: SyncResult) -> str:
    if result.offset_seconds is not None:
        return f" (offset {result.offset_seconds:+.2f}s)"
    if result.block_shifts_seconds:
        shifts = result.block_shifts_seconds
        if len(shifts) == 1:
            return f" (offset {shifts[0]:+.2f}s)"
        return f" ({len(shifts)} blocks, shifts {min(shifts):+.2f}s..{max(shifts):+.2f}s)"
    return ""


def _success_message(label: str, result: SyncResult) -> str:
    """User-facing counterpart of :func:`_success_summary` — same numbers, translated."""
    if result.offset_seconds is not None:
        return tr_format(
            QCoreApplication.translate("SubtitleRetimer", "Retimed with %1 (offset %2)."),
            label,
            f"{result.offset_seconds:+.2f}s",
        )
    if result.block_shifts_seconds:
        shifts = result.block_shifts_seconds
        if len(shifts) == 1:
            return tr_format(
                QCoreApplication.translate("SubtitleRetimer", "Retimed with %1 (offset %2)."),
                label,
                f"{shifts[0]:+.2f}s",
            )
        return tr_format(
            QCoreApplication.translate("SubtitleRetimer", "Retimed with %1 (%2 blocks, shifts %3..%4)."),
            label,
            len(shifts),
            f"{min(shifts):+.2f}s",
            f"{max(shifts):+.2f}s",
        )
    return tr_format(QCoreApplication.translate("SubtitleRetimer", "Retimed with %1."), label)


def _cancelled(cancel_event: threading.Event | None) -> bool:
    return cancel_event is not None and cancel_event.is_set()


def _log(log_cb: Callable[[str], None] | None, message: str) -> None:
    logger.info("retime: %s", message)
    if log_cb is not None:
        log_cb(message)


def _unlink_quiet(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
