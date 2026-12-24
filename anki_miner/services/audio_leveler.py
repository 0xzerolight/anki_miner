"""Even out the volume of sentence audio on cards already in Anki (Utilities → Volume).

Two phases, both GUI-free and cancellable, mirroring ``card_backfiller``:

- :func:`scan_volume` (read-only) measures every distinct clip the notes'
  mapped sentence-audio field references and plans the ones whose level is off.
- :func:`apply_volume` re-encodes exactly those clips at their own format and
  stores each one under its own file name. No note is edited.

The target is mining's (:data:`LOUDNORM_FILTER`), the method is not. Mining's
single-pass loudnorm lands 2 to 5 LU short of its target on a sentence-length
clip, so running it again would re-encode the same clips on every run. Here
each clip is measured and gets one constant gain (:func:`gain_for`), and a
re-encoded clip is stored only once that same rule asks nothing more of it. A
second scan therefore finds nothing.
"""

from __future__ import annotations

import contextlib
import hashlib
import html
import json
import logging
import math
import re
import tempfile
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePath
from typing import TYPE_CHECKING

from anki_miner.exceptions import FfmpegNotFoundError, OperationCancelled, SetupError
from anki_miner.services.anki_note_builder import (
    field_mapping_error,
    field_target_collision_message,
    missing_note_type_message,
)
from anki_miner.services.card_backfiller import _chunks, _escape_anki_search, _field_value
from anki_miner.services.media_extractor import LOUDNESS_TARGET_LUFS, LOUDNORM_FILTER, TRUE_PEAK_CEILING_DBTP
from anki_miner.utils.ffmpeg_resolver import resolve_ffmpeg, resolve_ffprobe
from anki_miner.utils.logging_ext import log_summary
from anki_miner.utils.process_supervisor import SupervisedResult, SupervisedState, run_supervised
from anki_miner.utils.timing import timed_phase

if TYPE_CHECKING:
    from anki_miner.config import AnkiMinerConfig
    from anki_miner.services.anki_service import AnkiService

logger = logging.getLogger(__name__)

#: A clip is left alone when the gain it can take is within this many LU. Wider
#: than what an encoder shifts by itself: LAME alone lowers every clip ~0.45 dB.
MIN_GAIN_LU = 1.0

#: ``(codec, ffprobe format)`` -> ``(encoder arguments, muxer)``: the two formats
#: the app writes. Opus runs at a constant rate because the rate asked for is the
#: clip's measured one: libopus's default variable mode reads it as a nominal
#: quality and came out up to 20% off either way.
_FORMATS: dict[tuple[str, str], tuple[tuple[str, ...], str]] = {
    ("mp3", "mp3"): (("-c:a", "libmp3lame"), "mp3"),
    ("opus", "ogg"): (("-c:a", "libopus", "-vbr", "off"), "opus"),
}
#: File names those formats go by. Anything else (a ``.wav``, a video in a
#: ``[sound:]`` ref) is skipped without downloading it from Anki.
_SUFFIXES = frozenset({".mp3", ".opus", ".ogg", ".oga"})

_SOUND_RE = re.compile(r"\[sound:([^\]]+)\]")
_INTEGRATED_RE = re.compile(r'"input_i"\s*:\s*"([^"]+)"')
_TRUE_PEAK_RE = re.compile(r'"input_tp"\s*:\s*"([^"]+)"')

_NOTES_CHUNK = 500
#: Clips fetched, worked on and stored per round; at card bitrates a couple of MB.
_CLIPS_CHUNK = 24
_FFMPEG_TIMEOUT_S = 60.0
#: Encodes of one clip, each from the original with a corrected gain. The second
#: is for a very quiet clip, whose silences only count towards its loudness once
#: they are raised, so the first gain leaves it short.
_MAX_ENCODES = 3


class SkipReason(Enum):
    MISSING = "missing"  # the note names a file Anki does not have
    UNSUPPORTED = "unsupported"  # neither MP3 nor Ogg Opus
    UNMEASURABLE = "unmeasurable"  # under 0.4 s, or silent
    UNREADABLE = "unreadable"  # ffmpeg could not decode it


@dataclass(frozen=True)
class Loudness:
    integrated: float  # LUFS
    true_peak: float  # dBTP


@dataclass(frozen=True)
class ClipFormat:
    codec: str
    container: str
    sample_rate: int
    channels: int
    bitrate_kbps: int


@dataclass(frozen=True)
class ClipChange:
    """One media file Apply would re-encode, however many notes play it."""

    filename: str
    loudness: Loudness
    gain: float  # dB, already capped at the peak ceiling
    fmt: ClipFormat
    digest: str  # of the bytes measured; Apply leaves a file that changed since


@dataclass(frozen=True)
class VolumePlan:
    deck: str | None
    scanned: int  # notes
    clips: int  # distinct files
    changes: tuple[ClipChange, ...]
    skipped: tuple[tuple[str, SkipReason], ...]
    config_version: int

    def skip_count(self, reason: SkipReason) -> int:
        return sum(1 for _name, r in self.skipped if r is reason)


@dataclass(frozen=True)
class VolumeResult:
    replaced: int
    #: Clips changed or deleted in Anki since the scan; left as they are.
    stale: int
    failed: tuple[str, ...]


def gain_for(loudness: Loudness) -> float:
    """The dB of gain a clip needs, or 0.0 when it is close enough or has no headroom.

    A clip quieter than the target is raised only as far as the peak ceiling
    allows, and never turned down for peaks already above it.
    """
    gain = LOUDNESS_TARGET_LUFS - loudness.integrated
    if gain > 0:
        gain = min(gain, max(0.0, TRUE_PEAK_CEILING_DBTP - loudness.true_peak))
    return gain if abs(gain) > MIN_GAIN_LU else 0.0


class _ClipTools:
    """The three ffmpeg/ffprobe calls, bound to one run's binaries and cancel flag."""

    def __init__(self, config: AnkiMinerConfig, is_cancelled: Callable[[], bool] | None) -> None:
        self._ffmpeg = resolve_ffmpeg(config)
        self._ffprobe = resolve_ffprobe(config)
        self._cancel = is_cancelled

    def _run(self, command: list[str], op: str) -> SupervisedResult | None:
        """The finished run, or None when it failed (the supervisor logged why)."""
        result = run_supervised(command, timeout_s=_FFMPEG_TIMEOUT_S, cancel=self._cancel, op=op)
        if result.state is SupervisedState.CANCELLED:
            raise OperationCancelled
        if result.returncode is None and isinstance(result.error, OSError):
            raise FfmpegNotFoundError(f"ffmpeg could not be started: {result.error}")
        return result if result.state is SupervisedState.COMPLETED else None

    def measure(self, clip: Path) -> Loudness | SkipReason:
        """Integrated loudness and true peak of the whole clip."""
        command = [self._ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-i", str(clip), "-map", "0:a:0"]
        command += ["-af", f"{LOUDNORM_FILTER}:print_format=json", "-f", "null", "-"]
        result = self._run(command, "clip loudness")
        if result is None:
            return SkipReason.UNREADABLE
        integrated = _INTEGRATED_RE.findall(result.stderr)
        true_peak = _TRUE_PEAK_RE.findall(result.stderr)
        if not integrated or not true_peak:
            return SkipReason.UNREADABLE
        loudness = Loudness(float(integrated[-1]), float(true_peak[-1]))
        # No full 0.4 s block above the -70 LUFS gate: "-inf" (or -70 itself).
        if not math.isfinite(loudness.integrated) or loudness.integrated <= -70:
            return SkipReason.UNMEASURABLE
        return loudness

    def probe(self, clip: Path) -> ClipFormat | SkipReason:
        """How to re-encode the clip; the bitrate is what its audio packets average.

        Not the container's figure: Ogg states no stream bitrate, and its file
        average counts the headers, a third of a short clip.
        """
        command = [self._ffprobe, "-v", "error", "-select_streams", "a:0", "-of", "json"]
        command += ["-show_entries", "stream=codec_name,sample_rate,channels:format=format_name"]
        command += ["-show_entries", "packet=size,duration_time", str(clip)]
        result = self._run(command, "clip format")
        if result is None:
            return SkipReason.UNREADABLE
        try:
            info = json.loads(result.stdout)
            [stream] = info["streams"]
            packets = info["packets"]
            seconds = sum(float(p["duration_time"]) for p in packets)
            fmt = ClipFormat(
                codec=stream["codec_name"],
                container=info["format"]["format_name"],
                sample_rate=int(stream["sample_rate"]),
                channels=int(stream["channels"]),
                bitrate_kbps=round(sum(int(p["size"]) for p in packets) * 8 / seconds / 1000),
            )
        except (ValueError, KeyError, TypeError, ZeroDivisionError):
            logger.warning("Clip format unreadable: %s", clip.name)
            return SkipReason.UNREADABLE
        return fmt if (fmt.codec, fmt.container) in _FORMATS else SkipReason.UNSUPPORTED

    def encode(self, clip: Path, fmt: ClipFormat, gain: float, dest: Path) -> bool:
        encoder, muxer = _FORMATS[fmt.codec, fmt.container]
        command = [self._ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y", "-i", str(clip), "-map", "0:a:0"]
        command += ["-af", f"volume={gain:.2f}dB", "-ar", str(fmt.sample_rate), "-ac", str(fmt.channels)]
        command += [*encoder, "-b:a", f"{fmt.bitrate_kbps}k", "-f", muxer, str(dest)]
        return self._run(command, "clip volume") is not None

    def level(self, clip: Path, change: ClipChange, dest: Path) -> bool:
        """Write *clip* at its new level to *dest*; False when no encode of it passes the scan's rule."""
        gain = change.gain
        for _attempt in range(_MAX_ENCODES):
            if not self.encode(clip, change.fmt, gain, dest):
                return False
            landed = self.measure(dest)
            if isinstance(landed, SkipReason):
                break
            correction = gain_for(landed)
            if not correction:
                return True
            gain += correction
        logger.warning("Clip could not be brought to the target level: %s", change.filename)
        return False


def _sound_filenames(value: str) -> list[str]:
    """Every ``[sound:]`` file name in a field, as Anki stores it on disk."""
    return [html.unescape(name).strip() for name in _SOUND_RE.findall(value)]


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _audio_field(anki_service: AnkiService, config: AnkiMinerConfig) -> str:
    """The mapped sentence-audio field, once the note type is known to have it."""
    field = config.anki_fields.get("audio")
    if not field:
        raise SetupError("The sentence audio field is not mapped. Set Audio Field in Settings → Cards & Anki.")
    # Word audio in the same field would be changed along with the sentence's.
    collision = field_target_collision_message(
        config.anki_note_type, [field, config.anki_fields.get("expression_audio") or ""]
    )
    if collision:
        raise SetupError(collision)
    note_types = anki_service.note_type_names()
    if config.anki_note_type not in note_types:
        raise SetupError(missing_note_type_message(config.anki_note_type, note_types))
    mapping_error = field_mapping_error(
        config.anki_note_type, anki_service.ordered_note_type_field_names(config.anki_note_type), {field}
    )
    if mapping_error:
        raise SetupError(mapping_error)
    return field


def _check_cancelled(is_cancelled: Callable[[], bool] | None) -> None:
    if is_cancelled and is_cancelled():
        raise OperationCancelled


def scan_volume(
    anki_service: AnkiService,
    config: AnkiMinerConfig,
    deck: str | None,
    *,
    progress: Callable[[int, int], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> VolumePlan:
    """Measure the notes' sentence clips and plan the ones to even out. Writes nothing.

    Raises:
        SetupError: the note type or its sentence-audio field is not usable.
        FfmpegNotFoundError: ffmpeg or ffprobe could not be started.
        OperationCancelled: *is_cancelled* turned true.
    """
    log_summary(logger, "Volume scan start", note_type=config.anki_note_type, deck=deck)
    with timed_phase("volume-scan", logger):
        field = _audio_field(anki_service, config)
        query = f'note:"{_escape_anki_search(config.anki_note_type)}"'
        if deck:
            query += f' deck:"{_escape_anki_search(deck)}"'
        note_ids = anki_service.find_notes(query)
        names: dict[str, None] = {}  # an ordered set: one file, one measurement
        for note_chunk in _chunks(note_ids, _NOTES_CHUNK):
            _check_cancelled(is_cancelled)
            for note in anki_service.notes_info(list(note_chunk)):
                value = _field_value(note.get("fields") or {}, field)
                names.update(dict.fromkeys(_sound_filenames(value or "")))

        changes: list[ClipChange] = []
        skipped: list[tuple[str, SkipReason]] = []
        tools = _ClipTools(config, is_cancelled)

        def examine(name: str, data: bytes | None, clip: Path) -> ClipChange | SkipReason | None:
            """The change this clip needs, why it cannot have one, or None when its level is fine."""
            if data is None:
                return SkipReason.MISSING if _is_handled_name(name) else SkipReason.UNSUPPORTED
            clip.write_bytes(data)
            loudness = tools.measure(clip)
            if isinstance(loudness, SkipReason):
                return loudness
            gain = gain_for(loudness)
            if not gain:
                return None
            fmt = tools.probe(clip)
            return fmt if isinstance(fmt, SkipReason) else ClipChange(name, loudness, gain, fmt, _digest(data))

        done = 0
        with _workspace() as folder, ThreadPoolExecutor(max_workers=config.max_parallel_workers) as pool:
            for chunk in _chunks(list(names), _CLIPS_CHUNK):
                _check_cancelled(is_cancelled)
                stored = _retrieve(anki_service, [name for name in chunk if _is_handled_name(name)])
                clips = [_clip_path(folder, i, name) for i, name in enumerate(chunk, done)]
                verdicts = list(pool.map(examine, chunk, [stored.get(name) for name in chunk], clips))
                _discard(clips)
                for name, verdict in zip(chunk, verdicts, strict=True):
                    if isinstance(verdict, ClipChange):
                        changes.append(verdict)
                    elif verdict is not None:
                        skipped.append((name, verdict))
                done += len(chunk)
                if progress:
                    progress(done, len(names))

    plan = VolumePlan(
        deck=deck,
        scanned=len(note_ids),
        clips=len(names),
        changes=tuple(changes),
        skipped=tuple(skipped),
        config_version=config.config_version,
    )
    for name, reason in skipped:
        logger.debug("Volume scan skipped: %s (%s)", name, reason.value)
    counts = Counter(reason.value for _name, reason in skipped)
    log_summary(logger, "Volume scan", notes=plan.scanned, clips=plan.clips, changes=len(changes), **counts)
    return plan


def apply_volume(
    anki_service: AnkiService,
    config: AnkiMinerConfig,
    plan: VolumePlan,
    *,
    progress: Callable[[int, int], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> VolumeResult:
    """Re-encode the planned clips and store each one over its old file.

    Each clip is read again first: one that is gone, or no longer the bytes the
    scan measured, is left alone and counted stale. That also makes an Apply
    safe to repeat after a failure. A clip that cannot be encoded or that Anki
    does not confirm is counted failed and does not stop the rest.

    Cancelling stops between rounds: replaced clips stay replaced, the round
    being encoded is dropped, and the partial counts are returned.

    Raises:
        FfmpegNotFoundError: ffmpeg could not be started.
    """
    log_summary(logger, "Volume apply start", planned=len(plan.changes))
    replaced = stale = done = 0
    failed: list[str] = []
    tools = _ClipTools(config, is_cancelled)

    def level(change: ClipChange, data: bytes, clip: Path) -> Path | None:
        clip.write_bytes(data)
        leveled = clip.with_name(f"new_{clip.name}")
        return leveled if tools.level(clip, change, leveled) else None

    with (
        timed_phase("volume-apply", logger),
        _workspace() as folder,
        ThreadPoolExecutor(max_workers=config.max_parallel_workers) as pool,
    ):
        for chunk in _chunks(plan.changes, _CLIPS_CHUNK):
            if is_cancelled and is_cancelled():
                break
            stored = _retrieve(anki_service, [change.filename for change in chunk])
            current = [c for c in chunk if (data := stored.get(c.filename)) and _digest(data) == c.digest]
            clips = [_clip_path(folder, i, change.filename) for i, change in enumerate(current, done)]
            try:
                leveled = list(pool.map(level, current, [stored[c.filename] for c in current], clips))
            except OperationCancelled:
                break
            ready = {c.filename: path for c, path in zip(current, leveled, strict=True) if path is not None}
            confirmed = anki_service.replace_media_files(ready) if ready else set()
            _discard([*clips, *ready.values()])
            replaced += len(confirmed)
            stale += len(chunk) - len(current)
            failed.extend(c.filename for c in current if c.filename not in confirmed)
            done += len(chunk)
            if progress:
                progress(done, len(plan.changes))

    for name in failed:
        logger.warning("Volume: clip not replaced: %s", name)
    log_summary(logger, "Volume apply", planned=len(plan.changes), replaced=replaced, stale=stale, failed=len(failed))
    return VolumeResult(replaced=replaced, stale=stale, failed=tuple(failed))


def _retrieve(anki_service: AnkiService, names: Sequence[str]) -> dict[str, bytes]:
    return anki_service.retrieve_media_files(names) if names else {}


def _is_handled_name(name: str) -> bool:
    return PurePath(name).suffix.lower() in _SUFFIXES


def _workspace() -> tempfile.TemporaryDirectory[str]:
    """One folder per run, entered before the pool so it outlives a cancelled round's last ffmpeg."""
    return tempfile.TemporaryDirectory(prefix="anki_miner_volume_", ignore_cleanup_errors=True)


def _clip_path(folder: str, index: int, name: str) -> Path:
    """A path of our own, never the media name: that is note content.

    *index* is the clip's place in the run, so no two rounds share a path. Anki
    reads a replacement by path and may do so after a request timed out; at a
    reused path it would store another clip's audio under this one's name.
    """
    return Path(folder) / f"{index}{PurePath(name).suffix.lower()}"


def _discard(paths: Sequence[Path]) -> None:
    """Drop a finished round's files, so a large deck never sits in the temp folder whole."""
    for path in paths:
        with contextlib.suppress(OSError):  # the run's folder goes with it anyway
            path.unlink()
