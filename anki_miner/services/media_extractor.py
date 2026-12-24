"""Service for extracting media (screenshots and audio) from video files."""

import contextlib
import hashlib
import itertools
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from collections import Counter
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from decimal import Decimal
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QCoreApplication

from anki_miner.config import AnkiMinerConfig
from anki_miner.interfaces import ProgressCallback
from anki_miner.models import MediaData, TokenizedWord
from anki_miner.utils import (
    AudioStream,
    ensure_directory,
    find_japanese_audio_stream,
    list_audio_streams,
    safe_filename,
)
from anki_miner.utils.audio_track_detector import TitleLanguage, has_video_stream, pick_audio_stream
from anki_miner.utils.ffmpeg_resolver import binary_available, resolve_ffmpeg, resolve_ffprobe
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.logging_ext import log_summary
from anki_miner.utils.subprocess_log import log_command, log_command_result, tail_for_log
from anki_miner.utils.subprocess_utils import no_window_kwargs

logger = logging.getLogger(__name__)

# Sentinel default for the threaded ``animated_format`` parameter. Distinct from
# ``None`` (which means "no usable animated encoder — skip the screenshot"):
# ``_RESOLVE`` means "argument not supplied — resolve the format myself". The
# orchestrator threads a concrete ``str | None`` down the call chain; direct
# callers (and existing tests) omit it and get the self-resolving behavior.
_RESOLVE: Any = object()

#: Filter-file option spellings. ``-/opt <path>`` (read an option's value from a
#: file) arrived in ffmpeg 7.0; ``-filter_script`` was deprecated the same cycle
#: and REMOVED in ffmpeg 9.0. No single spelling spans both ends, so
#: :meth:`MediaExtractorService._audio_filter_file_flag` probes for one.
_FILTER_FILE_FLAG_MODERN = "-/filter:a"
_FILTER_FILE_FLAG_LEGACY = "-filter_script:a"

#: Probe input. ``anullsrc`` is an INFINITE source, so ``d=`` bounds it and the
#: probe terminates.
_FILTER_PROBE_SOURCE = "anullsrc=r=44100:cl=stereo:d=0.1"

#: Probe filtergraph. Only the option spelling is probed, so the graph is a
#: pass-through any build has.
_FILTER_PROBE_GRAPH = "anull"

#: Shortest audio clip window. Guards against a zero- or negative-length
#: ffmpeg ``-t``, which ffmpeg reads as no limit.
MIN_CLIP_SECONDS = 0.2

#: Filter that re-lays a frame in square pixels at its display width. A DVD
#: remux (720x480, SAR 32:27) or a broadcast capture (1440x1080, SAR 4:3) stores
#: non-square pixels, and the card's web view ignores a picture's pixel-ratio
#: tag, so every card picture is stored in square pixels. ``iw*sar`` is ``iw``
#: exactly for a square-pixel (or untagged) source, which passes through as is.
SQUARE_PIXELS_FILTER = "scale=iw*sar:ih,setsar=1"

#: Tallest static card picture when the caller names no height. Matches the
#: animated picture's default; a shorter source is never enlarged.
STILL_MAX_HEIGHT = 720

#: libopus's bitrate ceiling for one channel; card clips are mono.
OPUS_MONO_MAX_KBPS = 256

#: F-02 (R1): one loudness target for every sentence clip and condensed track,
#: EBU R128 in a single pass. Fixed in code on purpose: there is no dB setting.
#: The Volume tool (``audio_leveler``) aims old cards' clips at the same two numbers.
LOUDNESS_TARGET_LUFS = -16
TRUE_PEAK_CEILING_DBTP = -1.5
LOUDNORM_FILTER = f"loudnorm=I={LOUDNESS_TARGET_LUFS}:TP={TRUE_PEAK_CEILING_DBTP}:LRA=11"

#: loudnorm upsamples to 192 kHz internally, so the output rate is pinned back
#: to one that libmp3lame and libopus both take.
LOUDNORM_SAMPLE_RATE = "48000"

#: CC-07: the fade at each end of a clip, so a cut mid-waveform does not click.
#: It follows the loudness switch, so a switched-off clip stays byte-identical.
CLIP_FADE_SECONDS = 0.03

#: Longest track ``wav_to_float32`` will decode. Deliberately generous — this
#: stops the 20h-audiobook OOM-kill (float32 output ≈ 230 MB/hour; the ~7 GB
#: peak at 20h was the OLD int16-buffer-plus-float32-buffer combined resident
#: size, before the chunked fill below made only the float32 output resident),
#: not policing any normal episode or film length. Checked against the WAV
#: header before any frame data is read.
_MAX_ASR_DURATION_S = 6 * 60 * 60  # 6 hours

#: Frames per ``readframes`` call while filling the preallocated float32
#: output array. Keeps only one small int16 chunk resident alongside the
#: full-length float32 array, instead of the whole int16 byte buffer.
_WAV_READ_CHUNK_FRAMES = 1_000_000


def clip_audio_filter(duration: float) -> str:
    """The ``-af`` chain for a normalised sentence clip ``duration`` seconds long.

    Loudness first, then the fades, so the fades act on the final level. The
    clip's own clock starts at 0 (``-ss`` sits before ``-i``), so the fade-out
    starts ``CLIP_FADE_SECONDS`` before the end of the window the cut was given.
    """
    fade_out_start = max(duration - CLIP_FADE_SECONDS, 0.0)
    return (
        f"{LOUDNORM_FILTER},afade=t=in:d={CLIP_FADE_SECONDS},"
        f"afade=t=out:st={fade_out_start:.3f}:d={CLIP_FADE_SECONDS}"
    )


def ffmpeg_seconds(seconds: float) -> str:
    """``str(seconds)`` without exponent notation, for an ffmpeg ``-ss``/``-t``.

    ffmpeg's time parser takes digits and one dot only, so a float-rounding
    hair above zero (``5.551115123125783e-17``) fails the whole cut. The digits
    are exactly ``str()``'s, never rounded, because a rounded seek can land on
    a different frame on a high-frame-rate source.
    """
    return format(Decimal(repr(seconds)), "f")


def resolve_audio_window(word: TokenizedWord, padding: float) -> tuple[float, float]:
    """Return ``(start, duration)`` in seconds for ``word``'s audio clip.

    The single place either bound of the audio window is decided. A word
    carrying a user-edited ``clip_override`` (set in the curator's audio clip
    strip) uses those absolute bounds as-is — the user typed the window they
    want, so no padding is added on top. Every other word gets the historical
    behaviour: the subtitle window widened by ``padding`` on both sides.

    Args:
        word: The word being extracted.
        padding: ``config.audio_padding`` — seconds added either side of the
            subtitle window when the word carries no override.
    """
    if word.clip_override is not None:
        start, end = word.clip_override
        start = max(0.0, start)
        return start, max(end - start, MIN_CLIP_SECONDS)
    padded_start = word.start_time - padding
    start = max(0.0, padded_start)
    duration = word.duration + (padding * 2) - (start - padded_start)
    # Padding 0 and a zero-length line (one a negative offset pushed wholly
    # before 0:00) give 0 s, which ffmpeg's -t reads as no limit.
    return start, max(duration, MIN_CLIP_SECONDS)


def _media_window_key(word: TokenizedWord) -> tuple[float, float, tuple[float, float] | None, float | None]:
    """The word fields that decide ``extract_media``'s ffmpeg commands.

    These are every word field ``extract_media`` reads besides the name
    (``mined_form`` only names the file). Words with equal keys, which is every
    word of one subtitle line, run the same commands except the output path, so
    ``extract_media_batch`` encodes each key once and copies the files to the
    other words. A new field that changes a command must join the key, or two
    words would share a clip that should differ.
    """
    return (word.start_time, word.duration, word.clip_override, word.screenshot_override)


def _media_stem(word: TokenizedWord, seq: int) -> str:
    """The name every media file of ``word`` shares before its extension.

    Card-front identity, not UniDic's canonical lemma: the latter can be a
    different lexical item (呪言 → 言祝ぎ), making future media files lie about
    the expression they belong to. Per-run temp files are ephemeral; existing
    Anki media remain referenced by their existing notes. ``seq`` keeps two
    words sharing lemma+timestamp (kanji-variant collapse / dedup bypass) off
    one temp path.
    """
    return f"{safe_filename(word.mined_form)}_{int(word.start_time * 1000)}_{seq}"


def _copy_media_file(source: Path | None, stem: str) -> Path | None:
    """Copy ``source`` beside itself as ``stem`` plus its extension.

    ``None`` when there is no file to copy, or when the copy fails: that word
    then lacks the medium, as when its own ffmpeg run fails.
    """
    if source is None:
        return None
    target = source.parent / f"{stem}{source.suffix}"
    try:
        shutil.copyfile(source, target)
    except OSError as e:
        logger.warning("Media copy failed for %s: %s: %s", target.name, type(e).__name__, e)
        return None
    return target


def _copy_window_media(source: MediaData, word: TokenizedWord, seq: int) -> MediaData:
    """``word``'s own copy of the files ``extract_media`` wrote for another word of its window.

    ``source`` must be ``extract_media``'s result as returned, before the batch
    adds the audiobook cover to it: the cover is shared by name, never copied.
    """
    stem = _media_stem(word, seq)
    screenshot = _copy_media_file(source.screenshot_path, stem)
    audio = _copy_media_file(source.audio_path, stem)
    return MediaData(
        screenshot_path=screenshot,
        audio_path=audio,
        screenshot_filename=screenshot.name if screenshot is not None else None,
        audio_filename=audio.name if audio is not None else None,
    )


def resolve_screenshot_time(
    word: TokenizedWord | None, start_time: float, duration: float, screenshot_offset: float
) -> float:
    """Return the absolute second the static screenshot is grabbed at.

    The single place the frame is decided. A word carrying a
    ``screenshot_override`` (set by the curator's "Use current frame" button)
    is grabbed at that instant as-is — the user looked at the frame and picked
    it, so ``screenshot_offset`` is not applied on top. Every other word gets
    the historical behaviour: the line's start plus the configured offset,
    capped at half the line so a short cue cannot overshoot its own window.

    Args:
        word: The word being extracted, or ``None`` for a caller that holds no
            word and therefore only wants the computed default.
        start_time: The line's start, in source-video seconds.
        duration: The line's duration, in seconds.
        screenshot_offset: ``config.screenshot_offset``.
    """
    if word is not None and word.screenshot_override is not None:
        return max(0.0, word.screenshot_override)
    return start_time + min(screenshot_offset, duration / 2)


def wav_to_float32(path: Path) -> "tuple[Any, int, float]":
    """Read a mono 16-bit PCM WAV and return (samples, sample_rate, duration_s).

    The WAV produced by :meth:`MediaExtractorService.extract_full_audio` is
    always 16 kHz mono ``pcm_s16le`` (WAVE format tag 1), the only family
    Python's stdlib ``wave`` module can read. The int16 samples are scaled to
    float32 in ``[-1.0, 1.0]`` — Whisper's expected input — by dividing by
    32768.

    Memory note: a track whose HEADER duration (``nframes / framerate``)
    exceeds :data:`_MAX_ASR_DURATION_S` is refused before any frame data is
    read — the 20h-audiobook OOM-kill this guards against. Within the cap,
    the float32 output (~230 MB/hour at 16 kHz) is preallocated and filled
    from chunked ``readframes`` reads, so the whole int16 byte buffer is
    never resident alongside it.

    Args:
        path: Path to the WAV file written by ``extract_full_audio``.

    Raises:
        ValueError: The WAV is not mono ``pcm_s16le``, or its header duration
            exceeds :data:`_MAX_ASR_DURATION_S`.

    Returns:
        A 3-tuple of:
        - ``samples``: 1-D float32 numpy array in ``[-1.0, 1.0]``.
        - ``sample_rate``: Frame rate in Hz (typically 16 000).
        - ``duration_s``: Duration in seconds (``nframes / framerate``).
    """
    import numpy as np  # noqa: PLC0415  (intentional function-local import — numpy is an [asr] extra)

    with wave.open(str(path), "rb") as wf:
        # Fail loudly on an unexpected layout rather than silently reinterpreting
        # float/stereo bytes as garbage int16. extract_full_audio always writes
        # mono pcm_s16le; a mismatch means a stale or foreign WAV reached us.
        if wf.getnchannels() != 1 or wf.getsampwidth() != 2 or wf.getcomptype() != "NONE":
            raise ValueError(
                "wav_to_float32 expects mono pcm_s16le; got "
                f"channels={wf.getnchannels()} sampwidth={wf.getsampwidth()} comptype={wf.getcomptype()}"
            )
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()

        # Ceiling check off the HEADER, before any readframes call — the
        # allocation this prevents does not exist yet at this point.
        duration = n_frames / sample_rate
        if duration > _MAX_ASR_DURATION_S:
            logger.warning(
                "ASR audio too long: duration=%.0fs ceiling=%ds",
                duration,
                _MAX_ASR_DURATION_S,
            )
            raise ValueError(f"This audio is too long to transcribe (over {_MAX_ASR_DURATION_S // 3600} h).")

        # Preallocate the float32 output and fill it from chunked int16 reads
        # — never the whole int16 byte buffer and the whole float32 array
        # alive at once. np.frombuffer is a view pinning the source bytes, so
        # a whole-file read + astype keeps both resident until the function
        # returns; chunking keeps only one small int16 chunk resident at a
        # time alongside the (already-required) float32 output.
        samples = np.empty(n_frames, dtype=np.float32)
        filled = 0
        while filled < n_frames:
            raw = wf.readframes(min(_WAV_READ_CHUNK_FRAMES, n_frames - filled))
            if not raw:
                break
            chunk = np.frombuffer(raw, dtype=np.int16)
            samples[filled : filled + len(chunk)] = chunk
            filled += len(chunk)
        # A short final read (truncated file) leaves samples shorter than the
        # header claimed; trim rather than return trailing garbage.
        samples = samples[:filled]

    # int16 → float32 in [-1.0, 1.0]. The assignment above already casts
    # element-wise (int16 is exactly representable in float32), matching the
    # old whole-buffer ``.astype(np.float32)`` bit-for-bit.
    samples /= 32768.0
    return samples, sample_rate, duration


def _kill_quietly(proc: "subprocess.Popen[str]") -> None:
    """Kill *proc*, tolerating a process that already exited.

    ``Popen.kill`` can raise ``ProcessLookupError`` (an ``OSError``) when the
    process finished and was reaped between our liveness check and the kill;
    cancellation must never crash on that race.
    """
    with contextlib.suppress(OSError):
        proc.kill()


#: What ffmpeg prints after the line that says why it failed.
_FFMPEG_CLOSING_LINES = ("Conversion failed!", "frame=", "size=", "video:")
_FFMPEG_COMPONENT_RE = re.compile(r"^(\[[^\]]*\]\s*)+")
_FFMPEG_CODE_RE = re.compile(r"code:? -?\d+ \((.+)\)$")


def _ffmpeg_reason(stderr: str) -> str:
    """ffmpeg's own words for a failure, without component tags or paths ("" when it said nothing).

    Stripped so every word that failed for one reason gives the same text.
    """
    for line in reversed(stderr.splitlines()):
        text = _FFMPEG_COMPONENT_RE.sub("", line.strip())
        if not text or text.startswith(_FFMPEG_CLOSING_LINES):
            continue
        if code := _FFMPEG_CODE_RE.search(text):
            return code[1]
        return text.rsplit(": ", 1)[-1][:200]
    return ""


class _FfmpegProcRegistry:
    """Live ffmpeg ``Popen`` handles for a single ``extract_media_batch`` run.

    On cancel the batch thread calls :meth:`kill_all`. Without it, in-flight
    encodes (30-60s timeouts) ran to completion and the executor's context
    exit joined them, blocking the cancelling caller for the full encode
    time. Once cancelled, :meth:`register` refuses new processes so a worker
    that was between two ffmpeg calls cannot spawn fresh work. Reaping stays
    with the owning worker thread (``communicate``/``wait``) — no zombies.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: set[subprocess.Popen[str]] = set()
        self._cancelled = False
        self._failures: Counter[str] = Counter()

    def note_failure(self, reason: str) -> None:
        """Count one failed cut's reason; an empty one says nothing."""
        if reason:
            with self._lock:
                self._failures[reason] += 1

    @property
    def common_failure(self) -> str:
        """The reason most cuts failed for, or "" when none was given."""
        with self._lock:
            return self._failures.most_common(1)[0][0] if self._failures else ""

    def forget_failures(self) -> None:
        with self._lock:
            self._failures.clear()

    @property
    def cancelled(self) -> bool:
        """True once :meth:`kill_all` ran; new spawns must be skipped."""
        with self._lock:
            return self._cancelled

    def register(self, proc: "subprocess.Popen[str]") -> bool:
        """Track a live process. Returns False when already cancelled."""
        with self._lock:
            if self._cancelled:
                return False
            self._procs.add(proc)
            return True

    def unregister(self, proc: "subprocess.Popen[str]") -> None:
        with self._lock:
            self._procs.discard(proc)

    def kill_all(self) -> None:
        """Mark the run cancelled and kill every tracked process."""
        with self._lock:
            self._cancelled = True
            procs = list(self._procs)
        for proc in procs:
            _kill_quietly(proc)


class MediaExtractorService:
    """Extract screenshots and audio clips from video files (stateless service)."""

    # Seconds between cancelled_check polls while encodes are still in flight.
    _CANCEL_POLL_INTERVAL = 0.2

    def __init__(self, config: AnkiMinerConfig, *, still_height: int | None = None):
        """Initialize the media extractor.

        Args:
            config: Configuration for media extraction
            still_height: Scale the static picture to this height in pixels
                (the ``--api media`` call's key); ``None`` caps it at
                ``STILL_MAX_HEIGHT`` without enlarging a shorter video.
        """
        self.config = config
        self._still_height = still_height
        self.prepared_media: Mapping[str, object] | None = None
        self.prepared_hits = 0
        ensure_directory(config.media_temp_folder)
        self._audio_stream_cache: dict[Path, int | None] = {}
        self._audio_stream_list_cache: dict[Path, list[AudioStream]] = {}
        # Files already warned about missing Japanese audio. The probe result
        # is cached per file, but the fallback WARNING fired per clip — one
        # line per mined word, hundreds per episode (Issue #100 log).
        self._no_jp_audio_warned: set[Path] = set()
        self._cache_lock = threading.Lock()
        # Lazy, cached encoder-availability probe for animated screenshots.
        # Keyed by ffmpeg encoder name (e.g. "libsvtav1", "libwebp_anim").
        self._animated_encoder_ok: dict[str, bool] = {}
        self._encoder_probe_lock = threading.Lock()
        # Lazy, cached filter-file flag probe — see _audio_filter_file_flag.
        # Shares _encoder_probe_lock: both are leaf probes that never call
        # each other, so there is nothing to deadlock.
        self._filter_file_flag: str | None = None
        # Per-extraction discriminator for temp clip filenames. Two words that
        # share lemma+start_time (kanji-variant collapse, or an
        # allow_duplicate_cards run's dedup bypass) would otherwise map to the
        # same {word}_{ms} name and, run
        # in parallel by extract_media_batch's ThreadPoolExecutor, race two
        # ``ffmpeg -y`` writes to one path → a corrupt clip. next() on
        # itertools.count is atomic under the GIL, so no lock is needed.
        # extract_media_batch draws every word's seq in input order before its
        # pool starts; a direct extract_media call draws its own.
        self._clip_seq = itertools.count()

    def ffmpeg_available(self) -> bool:
        """Whether the ffmpeg every cut would run is there. A path lookup, not a launch."""
        return binary_available(resolve_ffmpeg(self.config))

    def has_picture(self, video_file: Path) -> bool | None:
        """Whether *video_file* has a picture to cut; None when it cannot be read."""
        return has_video_stream(video_file, resolve_ffprobe(self.config))

    def media_plan(self, source: Path, word: TokenizedWord, track: int | None) -> dict[str, object] | None:
        """Describe only combinations covered by the versioned still + MP3 contract."""
        cfg = self.config
        if (
            cfg.screenshot_animated
            or self._still_height is not None
            or cfg.audio_format != "mp3"
            or not cfg.normalize_audio_loudness
            or cfg.audio_bitrate not in (96, 192)
        ):
            return None
        from anki_miner.services.prepared_media import plan

        try:
            stream = self._resolve_audio_track_global_index(source, track)
            if stream is None:
                return None
            start, duration = resolve_audio_window(word, cfg.audio_padding)
            frame = resolve_screenshot_time(word, word.start_time, word.duration, cfg.screenshot_offset)
            return plan(
                source,
                resolve_ffmpeg(cfg),
                stream,
                ffmpeg_seconds(frame),
                ffmpeg_seconds(start),
                ffmpeg_seconds(duration),
                cfg.audio_bitrate,
                clip_audio_filter(duration),
                LOUDNORM_SAMPLE_RATE,
                f"{SQUARE_PIXELS_FILTER},scale=-2:'min({STILL_MAX_HEIGHT},ih)'",
            )
        except (OSError, ValueError, RuntimeError):
            return None

    def extract_media(
        self,
        video_file: Path,
        word: TokenizedWord,
        temp_folder: Path | None = None,
        *,
        audio_track_override: int | None = None,
        proc_registry: _FfmpegProcRegistry | None = None,
        audio_only: bool = False,
        include_screenshot: bool = True,
        include_audio: bool = True,
        animated_format: Any = _RESOLVE,
        seq: int | None = None,
        threads: int | None = None,
    ) -> MediaData:
        """Extract screenshot and audio for a single word.

        Args:
            video_file: Path to video file
            word: TokenizedWord with timing information
            temp_folder: Per-run temp directory to write output into; when
                omitted, falls back to the config-level media_temp_folder.
            audio_track_override: Optional 0-indexed audio track (audio_index) to use instead
                of auto-detecting Japanese. None (default) preserves existing JP auto-detect.
            proc_registry: Internal batch-cancel registry; extract_media_batch
                passes one so cancelled runs can kill in-flight ffmpeg.
            audio_only: When True (audiobook mining), skip screenshot extraction
                entirely; screenshot fields stay None. extract_media_batch fills
                them with per-book cover art instead.
            animated_format: Effective animated screenshot format, threaded from
                the batch so the format is resolved once per run. ``_RESOLVE``
                (the default, used by direct callers) self-resolves via
                ``resolve_animated_format``; a ``str`` is used as-is; ``None``
                means no animated encoder is available, so the animated
                screenshot is skipped (no ffmpeg spawn).
            seq: This word's file-name discriminator, drawn by
                extract_media_batch in input order; ``None`` draws the next one.
            threads: The screenshot ffmpeg's thread budget, from
                extract_media_batch; ``None`` (direct callers) adds no thread
                flag, so ffmpeg picks its own count.

        Returns:
            MediaData with paths to extracted files
        """
        stem = _media_stem(word, next(self._clip_seq) if seq is None else seq)

        # Effective animated format (str = encode it; None = animated unavailable).
        # _RESOLVE means "not threaded" — resolve here for direct callers/tests.
        if animated_format is _RESOLVE:
            effective_fmt = (
                self.resolve_animated_format()
                if (include_screenshot and self.config.screenshot_animated and not audio_only)
                else None
            )
        else:
            effective_fmt = animated_format

        # The extension is the single source of the screenshot filename; it must
        # match the container _extract_animated_screenshot writes (both derive
        # from effective_fmt), or a WebP clip lands in a .avif filename.
        screenshot_ext = effective_fmt if (self.config.screenshot_animated and effective_fmt is not None) else "jpg"
        screenshot_file = f"{stem}.{screenshot_ext}"
        audio_file = f"{stem}.{self.config.audio_format}"

        output_dir = temp_folder if temp_folder is not None else self.config.media_temp_folder
        screenshot_path = output_dir / screenshot_file
        audio_path = output_dir / audio_file

        if (
            self.prepared_media
            and not audio_only
            and include_audio
            and include_screenshot
            and effective_fmt is None
            and temp_folder is not None
        ):
            from anki_miner.services.prepared_media import restore

            if proc_registry is not None and proc_registry.cancelled:
                return MediaData()
            try:
                plan = self.media_plan(video_file, word, audio_track_override)
            except Exception as exc:
                logger.debug("Prepared media plan unavailable (%s). Using ordinary extraction.", type(exc).__name__)
                plan = None
            if proc_registry is not None and proc_registry.cancelled:
                return MediaData()
            if plan and restore(self.prepared_media, plan, screenshot_path, audio_path):
                if proc_registry is not None and proc_registry.cancelled:
                    return MediaData()
                with self._cache_lock:
                    self.prepared_hits += 1
                return MediaData(
                    screenshot_path=screenshot_path,
                    audio_path=audio_path,
                    screenshot_filename=screenshot_file,
                    audio_filename=audio_file,
                )

        # OVH-049: two separate ffmpeg invocations each re-open the source
        # container.  Merging them into one ``-i input -map 0:v -map 0:a``
        # with two outputs would halve container-open cost, but it is
        # behavior-sensitive: the single -ss seek position is shared, so
        # the screenshot frame timing and audio window could shift relative
        # to the current per-invocation seeks (static screenshot uses
        # ``-ss before -i`` fast seek; audio uses a different start/duration
        # with padding applied).  Without a benchmark harness on real
        # multi-GB MKV sources, the container-open cost is unquantified and
        # the precision/quality risk is non-zero.  Deferred; leave as-is.

        # The audio window, resolved once: a user-edited clip_override (curator
        # audio clip strip) or the padded subtitle window. Threaded into BOTH
        # the audio encode and the animated screenshot, so a clip that is
        # configured to match the audio still matches it after an edit.
        audio_start, audio_duration = resolve_audio_window(word, self.config.audio_padding)
        # The static frame's instant, resolved once: a frame the user picked in
        # the curator, or the configured offset from the line's start.
        screenshot_time = resolve_screenshot_time(word, word.start_time, word.duration, self.config.screenshot_offset)

        # Extract screenshot (skipped for audiobooks — no video stream to grab).
        # When animated is configured but no encoder is available (effective_fmt
        # is None), the screenshot is skipped without spawning ffmpeg.
        screenshot_success = False
        if include_screenshot and not audio_only and not (self.config.screenshot_animated and effective_fmt is None):
            screenshot_success = self._extract_screenshot(
                video_file,
                word.start_time,
                word.duration,
                screenshot_path,
                effective_fmt,
                proc_registry,
                audio_window=(audio_start, audio_duration),
                screenshot_time=screenshot_time,
                threads=threads,
            )

        # Extract audio
        audio_success = False
        if include_audio:
            audio_success = self._extract_audio(
                video_file, audio_start, audio_duration, audio_path, audio_track_override, proc_registry
            )

        return MediaData(
            screenshot_path=screenshot_path if screenshot_success else None,
            audio_path=audio_path if audio_success else None,
            screenshot_filename=screenshot_file if screenshot_success else None,
            audio_filename=audio_file if audio_success else None,
        )

    def extract_media_batch(
        self,
        video_file: Path,
        words: list[TokenizedWord],
        progress_callback: ProgressCallback | None = None,
        cancelled_check: Callable[[], bool] | None = None,
        temp_folder: Path | None = None,
        *,
        audio_track_override: int | None = None,
        audio_only: bool = False,
        include_screenshot: bool = True,
        include_audio: bool = True,
        animated_format: Any = _RESOLVE,
        dropped_media: dict[str, MediaData] | None = None,
    ) -> list[tuple[TokenizedWord, MediaData]]:
        """Extract media for multiple words in parallel.

        Words that share a media window (``_media_window_key``) are encoded
        once; the other words of the window get byte copies under their own
        names. Progress, errors and the result stay per word.

        Args:
            video_file: Path to video file
            words: List of words to extract media for
            progress_callback: Optional callback for progress reporting
            cancelled_check: Optional callable returning True when the caller
                wants in-flight work cancelled.
            temp_folder: Per-run temp directory forwarded to extract_media.
            audio_track_override: Optional 0-indexed audio track (audio_index) to use instead
                of auto-detecting Japanese. None (default) preserves existing JP auto-detect.
            audio_only: When True (audiobook mining), skip screenshots, extract
                embedded cover art once for the whole batch and share it across
                every word, and keep words on audio success when audio is
                requested. Picture-only batches keep every word even without
                cover art.
            animated_format: Effective animated screenshot format, resolved once
                per run. ``_RESOLVE`` (the default) self-resolves here before the
                pool so every worker shares one value; the orchestrator passes
                the format it already resolved (for the Activity Log) so the
                warning and the encode are always the same value.
            dropped_media: Filled with what a dropped word's cuts did produce,
                by ``mined_form``, so the caller can name the cut that failed.

        Returns:
            List of (word, media_data) tuples — only words whose screenshot
            succeeded (or, in audio_only mode, whose requested audio succeeded).
            Picture-only audio_only batches retain every word; the other
            medium's failure does not exclude.
        """
        log_summary(
            logger,
            "Media extraction",
            words=len(words),
            screenshots=include_screenshot,
            audio=include_audio,
            audio_only=audio_only,
            animated=include_screenshot and self.config.screenshot_animated and not audio_only,
        )
        if progress_callback:
            progress_callback.on_start(
                len(words),
                QCoreApplication.translate("MediaExtractorService", "Extracting media"),
            )

        # Resolve the animated screenshot format once, before the pool, so every
        # worker shares one value (no per-word re-resolution). A threaded value
        # (str | None) is used as-is; only the _RESOLVE default self-resolves.
        if animated_format is _RESOLVE:
            animated_fmt = (
                self.resolve_animated_format()
                if (include_screenshot and self.config.screenshot_animated and not audio_only)
                else None
            )
        else:
            animated_fmt = animated_format

        # Keyed by submission index, not appended: the pool is harvested with
        # wait(FIRST_COMPLETED) over a set, so append order is ffmpeg-completion
        # order and varies run to run. Cards are created in this list's order
        # (phases 4/5 and addNotes are all strictly positional), so the return
        # must be the caller's input order — matching the sequential reading
        # path, _phase3_reading_media.
        kept: dict[int, tuple[TokenizedWord, MediaData]] = {}
        max_workers = self.config.max_parallel_workers
        was_cancelled = False
        attempted = 0
        succeeded = 0
        screenshot_failures = 0
        audio_failures = 0
        exception_failures = 0
        n_logged = 0
        failed_words = 0
        without_audio: list[str] = []
        # Per-run registry of live ffmpeg processes so the cancel path can
        # kill them instead of waiting out their 30-60s encode timeouts.
        proc_registry = _FfmpegProcRegistry()

        # Audiobooks have no video stream, so the Picture field uses the
        # embedded cover art (attached_pic) instead — extracted once per book,
        # shared by every card. None (no cover) leaves the field blank.
        # Cover extraction runs synchronously before the polling loop, where
        # proc_registry.kill_all() cannot reach it from this thread — so honour
        # an already-set cancellation before starting it, mirroring the loop.
        if cancelled_check and cancelled_check():
            was_cancelled = True
            log_summary(
                logger,
                "Media extraction done",
                attempted=attempted,
                succeeded=succeeded,
                screenshot_failures=screenshot_failures,
                audio_failures=audio_failures,
                exception_failures=exception_failures,
                warnings_logged=n_logged,
                cancelled=was_cancelled,
            )
            return []
        cover_path: Path | None = None
        if audio_only and include_screenshot:
            output_dir = temp_folder if temp_folder is not None else self.config.media_temp_folder
            cover_path = self.extract_cover_art(video_file, output_dir, proc_registry=proc_registry)
            proc_registry.forget_failures()  # a book without a cover is no word's failure
        # Poll only when the caller can actually cancel; otherwise block
        # until the next future completes.
        poll = self._CANCEL_POLL_INTERVAL if cancelled_check else None

        # Every word of one subtitle line runs the same ffmpeg commands except
        # the output name (EP01: 1312 words, 733 windows), so each window is
        # encoded once, by its first word, and the files are copied to the
        # line's other words. The seqs are drawn here, in input order, so every
        # word keeps its own file names whichever encode finishes first.
        seqs = [next(self._clip_seq) for _ in words]
        windows: dict[tuple[float, float, tuple[float, float] | None, float | None], list[int]] = {}
        for index, word in enumerate(words):
            windows.setdefault(_media_window_key(word), []).append(index)
        # Fixed for the whole batch, from the encodes that can run at once, so
        # a re-mine of a few lines gets more threads per encode, not fewer.
        threads = self._ffmpeg_threads(min(max(1, max_workers), len(windows)))

        batch = None
        if (
            os.environ.get("ANKI_MINER_VIDEO_BATCH")
            and include_screenshot
            and include_audio
            and not audio_only
            and not self.config.screenshot_animated
            and animated_fmt is None
            and windows
        ):
            from anki_miner.services import video_batch

            batch = video_batch.create(self, video_file, audio_track_override, proc_registry, threads)

        def make_cut(index: int) -> "video_batch.Cut":
            word = words[index]
            stem = _media_stem(word, seqs[index])
            directory = temp_folder if temp_folder is not None else self.config.media_temp_folder
            start, length = resolve_audio_window(word, self.config.audio_padding)
            frame = resolve_screenshot_time(word, word.start_time, word.duration, self.config.screenshot_offset)
            return video_batch.Cut(
                frame, start, length, directory / f"{stem}.jpg", directory / f"{stem}.{self.config.audio_format}"
            )

        if batch is not None and batch.mode in {"shared", "dxva2"} and 16 <= len(windows) <= 256:
            batch.prepare([make_cut(indices[0]) for indices in windows.values()])

        def extract(index: int) -> MediaData:
            word = words[index]
            if batch is not None:
                cut = make_cut(index)
                result = batch.take(cut)
                if result is not None:
                    return result
                if proc_registry.cancelled:
                    return MediaData()
            return self.extract_media(
                video_file,
                word,
                temp_folder,
                audio_track_override=audio_track_override,
                proc_registry=proc_registry,
                audio_only=audio_only,
                include_screenshot=include_screenshot,
                include_audio=include_audio,
                animated_format=animated_fmt,
                seq=seqs[index],
                threads=threads,
            )

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            # One job per window, run by the window's first word.
            future_to_window = {executor.submit(extract, indices[0]): indices for indices in windows.values()}

            # Collect results as they complete. concurrent.futures.wait with a
            # short timeout (instead of as_completed) so a cancel request is
            # noticed while encodes are still in flight, not only after one
            # of them happens to finish.
            pending = set(future_to_window)
            while pending and not was_cancelled:
                done, pending = wait(pending, timeout=poll, return_when=FIRST_COMPLETED)
                if not done:
                    # Nothing finished within the poll window; only check cancel.
                    if cancelled_check and cancelled_check():
                        was_cancelled = True
                    continue
                for future in done:
                    indices = future_to_window[future]
                    error: Exception | None = None
                    medias: list[MediaData] = []
                    try:
                        representative = future.result()
                    except Exception as e:
                        error = e
                    else:
                        # Copies come from the result as extract_media returned
                        # it, before the loop below adds the audiobook cover to
                        # it: the cover is shared by name, never copied. Each
                        # word gets its own MediaData (store_batch renames per
                        # object).
                        medias = [representative] + [
                            _copy_window_media(representative, words[index], seqs[index]) for index in indices[1:]
                        ]

                    for position, index in enumerate(indices):
                        # Check cancellation between items
                        if cancelled_check and cancelled_check():
                            was_cancelled = True
                            break

                        attempted += 1
                        word = words[index]

                        try:
                            if error is not None:
                                raise error
                            media = medias[position]
                            has_screenshot = media.has_screenshot
                            has_audio = media.has_audio
                            failed_media: list[str] = []
                            if include_screenshot and not audio_only and not has_screenshot:
                                screenshot_failures += 1
                                failed_media.append("screenshot")
                            if include_audio and not has_audio:
                                audio_failures += 1
                                failed_media.append("audio")
                            failed_words += bool(failed_media)
                            if failed_media and n_logged < 5:
                                logger.warning(
                                    "Media extraction failed: lemma=%s medium=%s",
                                    word.lemma,
                                    ",".join(failed_media),
                                )
                                n_logged += 1

                            # audio_only normally keys the keep/drop decision on
                            # audio (there is no per-word screenshot); picture-only
                            # batches request no audio and keep every word. Default
                            # mode keeps the original screenshot-based filter.
                            if audio_only:
                                keep = has_audio if include_audio else True
                            else:
                                keep = has_screenshot if include_screenshot else include_audio and has_audio
                            if keep:
                                if audio_only and include_screenshot and cover_path is not None:
                                    media.screenshot_path = cover_path
                                    media.screenshot_filename = cover_path.name
                                kept[index] = (word, media)
                                succeeded += 1
                                if progress_callback:
                                    progress_callback.on_progress(
                                        attempted,
                                        tr_format(
                                            QCoreApplication.translate("MediaExtractorService", "Extracting media: %1"),
                                            word.mined_form,
                                        ),
                                    )
                                # OVH-044: screenshot succeeded but audio failed (default
                                # mode only).  The card is still kept — that is the
                                # intended curation policy — but the silent gap in the
                                # Audio field is named below, after the batch.
                                # audio_only with requested audio keys on has_audio,
                                # so a word reaching here has audio. Picture-only is
                                # the deliberate exception, with include_audio=False.
                                if not audio_only and include_audio and not has_audio:
                                    without_audio.append(word.mined_form)
                            else:
                                if dropped_media is not None:
                                    dropped_media[word.mined_form] = media
                                # Full translated templates — never compose from a
                                # bare skip_reason variable (untranslatable).
                                skip_template = (
                                    QCoreApplication.translate("MediaExtractorService", "No audio: %1")
                                    if include_audio and (audio_only or not include_screenshot)
                                    else QCoreApplication.translate("MediaExtractorService", "No screenshot: %1")
                                )
                                if progress_callback:
                                    progress_callback.on_progress(attempted, tr_format(skip_template, word.mined_form))
                                # OVH-043: word dropped because the primary medium
                                # failed (screenshot in default mode, audio in
                                # audio_only mode).  A frame can always be grabbed at a
                                # valid timestamp, so a screenshot miss is a real ffmpeg
                                # failure, not a clean skip: it counts in the summary
                                # below, and the run's Not mined block names it.

                        except Exception as e:
                            exception_failures += 1
                            if n_logged < 5:
                                logger.warning(
                                    "Media extraction exception: lemma=%s medium=unknown exc=%s",
                                    word.lemma,
                                    type(e).__name__,
                                )
                                n_logged += 1
                            failed_words += 1
                            proc_registry.note_failure(str(e))
                    if was_cancelled:
                        break

            if was_cancelled:
                # Drop queued futures, then kill in-flight ffmpeg so the
                # executor context exit (which joins workers) returns promptly.
                executor.shutdown(wait=False, cancel_futures=True)
                proc_registry.kill_all()

        if progress_callback:
            self._report_failures(progress_callback, failed_words, proc_registry.common_failure, without_audio)
            if not was_cancelled:
                progress_callback.on_complete()

        log_summary(
            logger,
            "Media extraction done",
            attempted=attempted,
            succeeded=succeeded,
            screenshot_failures=screenshot_failures,
            audio_failures=audio_failures,
            exception_failures=exception_failures,
            warnings_logged=n_logged,
            cancelled=was_cancelled,
        )
        return [kept[index] for index in sorted(kept)]

    @staticmethod
    def _report_failures(
        progress_callback: ProgressCallback, failed_words: int, reason: str, without_audio: list[str]
    ) -> None:
        """Say once how many words lost a cut and why, and which cards have no audio.

        Through ``on_error``, which is non-fatal and does not abort the run.
        """
        if not failed_words:
            return
        if reason:
            template = QCoreApplication.translate(
                "MediaExtractorService", "Audio or picture failed for %n word(s): %1", "", failed_words
            )
        else:
            template = QCoreApplication.translate(
                "MediaExtractorService", "Audio or picture failed for %n word(s).", "", failed_words
            )
        progress_callback.on_error("", tr_format(template, reason))
        if without_audio:
            progress_callback.on_error(
                "",
                tr_format(
                    QCoreApplication.translate("MediaExtractorService", "Cards without audio: %1"),
                    ", ".join(without_audio),
                ),
            )

    def extract_cover_art(
        self,
        media_file: Path,
        temp_folder: Path,
        *,
        proc_registry: _FfmpegProcRegistry | None = None,
    ) -> Path | None:
        """Extract embedded cover art (attached_pic stream) from an audiobook.

        Audiobook formats (.m4b/.mp3) commonly embed the cover as an
        attached_pic video stream; ``-map 0:v:0 -frames:v 1`` pulls it out as a
        single JPEG. The filename is keyed on the source path + size so
        AnkiConnect dedups the media file across cards and runs.

        Args:
            media_file: Path to the audiobook file
            temp_folder: Directory to write the cover JPEG into
            proc_registry: Internal batch-cancel registry for killing in-flight ffmpeg.

        Returns:
            Path to the extracted cover, or None on failure / no embedded art.
        """
        try:
            size = media_file.stat().st_size
        except OSError as e:
            logger.warning("Cover art extraction skipped, cannot stat %s: %s", media_file, e)
            return None

        digest = hashlib.sha1(f"{media_file}:{size}".encode(), usedforsecurity=False).hexdigest()[:12]
        output_path = temp_folder / f"audiobook_cover_{digest}.jpg"

        cmd = [
            resolve_ffmpeg(self.config),
            "-y",
            "-i",
            str(media_file),
            "-map",
            "0:v:0",  # attached_pic is exposed as a video stream; first only —
            # the single-image muxer fails on multi-stream maps
            "-frames:v",
            "1",
            str(output_path),
        ]

        if not self._run_ffmpeg(
            cmd, "Cover art extraction", timeout=30, context=output_path.name, proc_registry=proc_registry
        ):
            return None
        return output_path if output_path.exists() else None

    def extract_full_audio(
        self,
        video_file: Path,
        out_wav: Path,
        *,
        track_override: int | None = None,
        cancel_event: "threading.Event | None" = None,
    ) -> bool:
        """Extract the full audio track from *video_file* as a 16 kHz mono 16-bit WAV.

        The output format is ``pcm_s16le`` — a raw integer PCM encoding (WAVE
        format tag 1). Float (``pcm_f32le``, tag 3) is deliberately *not* used:
        Python's stdlib ``wave`` module (which both the zero-frame guard below
        and :func:`wav_to_float32` rely on) cannot read tag-3 float WAVs and
        raises ``unknown format: 3``. 16-bit at 16 kHz is standard, ample
        Whisper input. No encoder-availability probe is performed: all ffmpeg
        builds include the ``pcm_*`` family of codecs.

        Audio stream resolution follows the same logic as :meth:`_extract_audio`:

        - When *track_override* is set, ``-map 0:<track_override>`` is used directly.
        - Otherwise :meth:`_get_japanese_audio_stream` is called (cache + ``0:a:0``
          fallback).

        A generous flat timeout ceiling is applied so long files don't time out.

        Args:
            video_file: Path to the source video or audio file.
            out_wav: Destination path for the output WAV (will be overwritten).
            track_override: Global ffprobe stream index to use; when given, JP
                auto-detect is skipped entirely.
            cancel_event: Optional :class:`threading.Event`; when set the call
                returns ``False`` immediately without spawning ffmpeg.

        Returns:
            ``True`` on success (ffmpeg exited 0 and *out_wav* exists on disk);
            ``False`` on any failure or cancellation.
        """
        # Flat 30-minute ceiling. Audio-only decode + 16 kHz resample runs far
        # faster than realtime, so this comfortably covers multi-hour sources
        # (the old 300 s could time out a long film on slow I/O). A flat value
        # avoids an extra ffprobe round-trip; it is a ceiling, not a target.
        return self._extract_pcm16k(
            video_file,
            out_wav,
            track_override=track_override,
            cancel_event=cancel_event,
            seek=None,
            op_name="Full audio extraction",
            timeout=1800,
        )

    def extract_audio_window(
        self,
        video_file: Path,
        out_wav: Path,
        *,
        start_s: float,
        duration_s: float,
        track_override: int | None = None,
        cancel_event: "threading.Event | None" = None,
    ) -> bool:
        """Extract ``[start_s, start_s + duration_s)`` of the audio as 16 kHz mono pcm_s16le.

        The window form of :meth:`extract_full_audio`, for tracks longer than
        :data:`anki_miner.services.asr.long_audio.WINDOW_SECONDS`: ``-ss`` is
        placed BEFORE ``-i`` (input seeking — ffmpeg decodes from the nearest
        seek point and discards up to the target, so a window near the end of
        a 7 h book does not decode the 7 h before it) and ``-t`` after the
        stream map. Same track resolution, cancel wiring and zero-frame guard.
        Timeout is per window, not per file.
        """
        return self._extract_pcm16k(
            video_file,
            out_wav,
            track_override=track_override,
            cancel_event=cancel_event,
            seek=(start_s, duration_s),
            op_name="Audio window extraction",
            timeout=900,
        )

    def _extract_pcm16k(
        self,
        video_file: Path,
        out_wav: Path,
        *,
        track_override: int | None,
        cancel_event: "threading.Event | None",
        seek: tuple[float, float] | None,
        op_name: str,
        timeout: int,
    ) -> bool:
        """Shared body of :meth:`extract_full_audio` / :meth:`extract_audio_window`.

        ``seek=None`` produces the historical whole-file argv byte for byte;
        ``seek=(start_s, duration_s)`` adds ``-ss`` before ``-i`` and ``-t``
        after the stream map.
        """
        if cancel_event is not None and cancel_event.is_set():
            return False

        # Resolve track_override through the same audio-index → global-index
        # helper as _extract_audio, so callers get identical semantics: the
        # integer is an *audio* index (0-indexed among audio streams), not a
        # raw ffprobe global stream index.
        global_index = self._resolve_audio_track_global_index(video_file, track_override)

        proc_registry = _FfmpegProcRegistry()

        # Wire cancel_event → kill_all so long encodes can be interrupted.
        # A done_event signals the watcher to exit on the normal success path
        # so the daemon thread doesn't block forever holding the registry.
        cancel_thread: threading.Thread | None = None
        done_event: threading.Event | None = None
        if cancel_event is not None:
            done_event = threading.Event()
            # Capture as non-optional locals so mypy and the closure agree on type.
            _ce: threading.Event = cancel_event
            _de: threading.Event = done_event

            def _watch() -> None:
                # Poll with a short timeout so the thread wakes when either
                # cancel fires OR the work finishes — without blocking forever.
                while not _ce.is_set() and not _de.is_set():
                    _ce.wait(timeout=0.05)
                if _ce.is_set() and not _de.is_set():
                    proc_registry.kill_all()

            cancel_thread = threading.Thread(target=_watch, daemon=True)
            cancel_thread.start()

        cmd = [resolve_ffmpeg(self.config), "-y"]
        if seek is not None:
            cmd.extend(["-ss", f"{seek[0]:.3f}"])
        cmd.extend(["-i", str(video_file)])

        if global_index is not None:
            cmd.extend(["-map", f"0:{global_index}"])
            logger.debug("%s: using audio stream %d", op_name, global_index)
        else:
            cmd.extend(["-map", "0:a:0"])
            self._warn_no_japanese_audio_once(video_file)

        if seek is not None:
            cmd.extend(["-t", f"{seek[1]:.3f}"])
        cmd.extend(
            [
                "-vn",
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(out_wav),
            ]
        )

        started = time.monotonic()
        success = self._run_ffmpeg(
            cmd,
            op_name,
            timeout=timeout,
            context=out_wav.name,
            proc_registry=proc_registry,
        )
        # Signal the cancel-watcher thread that the work is done so it exits
        # cleanly without holding the registry open indefinitely.
        if done_event is not None:
            done_event.set()
        if not success or not out_wav.exists():
            return False

        # Guard against a zero-frame WAV: when the source has no decodable audio
        # for the mapped stream, ffmpeg can still exit 0 and write a valid but
        # empty WAV. Without this check that empty audio would transcribe to an
        # empty SRT reported to the user as a clean "Done".
        try:
            with wave.open(str(out_wav), "rb") as wf:
                if wf.getnframes() == 0:
                    logger.warning("%s: %s has no audio frames (no audio stream?)", op_name, out_wav.name)
                    return False
        except (wave.Error, OSError) as exc:
            logger.warning("%s: could not verify %s: %s", op_name, out_wav.name, exc)
            return False
        # The only line this stage leaves on success. Subtitle generation runs
        # this, then a WAV load, then model construction, before it has a segment
        # to report; without a receipt here the log cannot tell a stall inside
        # ffmpeg from one after it.
        log_summary(
            logger,
            f"{op_name} done",
            file=video_file,
            seconds=f"{time.monotonic() - started:.1f}",
        )
        return True

    def _extract_screenshot(
        self,
        video_file: Path,
        start_time: float,
        duration: float,
        output_path: Path,
        animated_fmt: str | None = None,
        proc_registry: _FfmpegProcRegistry | None = None,
        *,
        audio_window: tuple[float, float] | None = None,
        screenshot_time: float | None = None,
        threads: int | None = None,
    ) -> bool:
        """Extract a screenshot, dispatching to the static or animated path.

        ``animated_fmt`` decides the path: a format string ("avif"/"webp")
        takes the animated path with that format; ``None`` takes the static
        JPEG path. The caller (``extract_media``) has already resolved which
        applies, so this no longer reads ``config.screenshot_animated``.

        ``audio_window`` is the resolved ``(start, duration)`` of the audio
        clip; the animated path uses it when configured to match the audio.
        The static frame never reads it — a trim to fix cut-off dialogue must
        not silently move which frame the card shows.

        ``screenshot_time`` is the resolved instant for the static frame (the
        curator's chosen frame, or the computed default). The animated path
        ignores it: its window comes from the clip, which ``clip_override``
        already edits.

        ``threads`` is the ffmpeg thread budget (``_ffmpeg_threads``); ``None``
        adds no thread flag.
        """
        if animated_fmt is not None:
            return self._extract_animated_screenshot(
                video_file,
                start_time,
                duration,
                output_path,
                proc_registry,
                fmt=animated_fmt,
                audio_window=audio_window,
                threads=threads,
            )
        return self._extract_static_screenshot(
            video_file,
            start_time,
            duration,
            output_path,
            proc_registry,
            screenshot_time=screenshot_time,
            threads=threads,
        )

    def _run_ffmpeg(
        self,
        cmd: list[str],
        op_name: str,
        timeout: int,
        context: str = "",
        proc_registry: _FfmpegProcRegistry | None = None,
    ) -> bool:
        """Run an ffmpeg command. Log + swallow errors. Return success bool.

        Returns True only on a zero exit code. Callers may impose additional
        post-run checks (e.g. ``output_path.exists()``) on top of this.

        Spawns via ``Popen`` (not ``subprocess.run``) so a cancelled batch can
        kill in-flight encodes through *proc_registry*. The timeout semantics
        of the old ``subprocess.run`` path are preserved: on expiry the
        process is killed, reaped, and False is returned.
        """
        suffix = f" for {context}" if context else ""
        if proc_registry is not None and proc_registry.cancelled:
            return False
        log_command(logger, op_name, cmd, timeout_s=timeout)
        started_at = time.monotonic()
        try:
            # Decode ffmpeg's stderr as UTF-8 with replacement, not the platform
            # locale codec: ffmpeg echoes the (often non-ASCII Japanese) input
            # filename + stream titles to stderr, which on Windows (cp932/cp1252)
            # raises UnicodeDecodeError. Mirrors audio_track_detector._run_ffprobe_json.
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,  # detach from the TTY: a backgrounded ffmpeg reading
                # the controlling terminal gets SIGTTIN-stopped and the extraction times out.
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                **no_window_kwargs(),  # hide the Windows cmd.exe flash (Issue #79)
            )
        except (subprocess.SubprocessError, OSError) as e:
            # Re-log the argv at WARNING: a binary that never executed leaves no
            # stderr, so the command line is the entire diagnosis.
            log_command(logger, op_name, cmd, timeout_s=timeout, level=logging.WARNING)
            logger.warning("%s error%s: %s: %s", op_name, suffix, type(e).__name__, e)
            if proc_registry is not None:
                proc_registry.note_failure(getattr(e, "strerror", None) or str(e))
            return False
        if proc_registry is not None and not proc_registry.register(proc):
            # Cancel raced the spawn: kill the fresh process; the context
            # manager exit closes its pipes and reaps it.
            with proc:
                _kill_quietly(proc)
            return False
        stderr = ""
        try:
            with proc:  # closes pipes and waits on every path — no zombies
                try:
                    _, stderr = proc.communicate(timeout=timeout)
                except subprocess.TimeoutExpired:
                    _kill_quietly(proc)
                    proc.communicate()  # drain pipes + reap the killed process
                    logger.warning("%s timed out%s after %ss", op_name, suffix, timeout)
                    if proc_registry is not None:
                        proc_registry.note_failure("ffmpeg timed out")
                    log_command_result(
                        logger,
                        op_name,
                        cmd,
                        returncode=proc.returncode,
                        state="timed_out",
                        elapsed_s=time.monotonic() - started_at,
                        level=logging.WARNING,
                    )
                    return False
                except (subprocess.SubprocessError, OSError, ValueError) as e:
                    # ValueError covers UnicodeDecodeError from communicate()'s
                    # decode of non-ASCII ffmpeg stderr (defence-in-depth alongside
                    # errors="replace" on the Popen above).
                    _kill_quietly(proc)
                    logger.warning("%s error%s: %s: %s", op_name, suffix, type(e).__name__, e)
                    log_command_result(
                        logger,
                        op_name,
                        cmd,
                        returncode=proc.returncode,
                        state="communicate_failed",
                        elapsed_s=time.monotonic() - started_at,
                        level=logging.WARNING,
                    )
                    return False
        finally:
            if proc_registry is not None:
                proc_registry.unregister(proc)
        elapsed_s = time.monotonic() - started_at
        if proc.returncode == 0:
            log_command_result(logger, op_name, cmd, returncode=0, elapsed_s=elapsed_s)
            return True
        if proc_registry is not None and proc_registry.cancelled:
            # Killed by a batch cancel — expected, not an ffmpeg failure.
            logger.debug("%s cancelled%s", op_name, suffix)
            return False
        if proc_registry is not None:
            proc_registry.note_failure(_ffmpeg_reason(stderr))
        stderr_last_line = stderr.rstrip().splitlines()[-1] if stderr.strip() else "-"
        logger.warning("%s failed%s: ffmpeg exit code %s: %s", op_name, suffix, proc.returncode, stderr_last_line)
        # The last line is usually "Conversion failed!"; ffmpeg's actual cause
        # ("No such file", "Invalid data found") sits 3-10 lines above it, so
        # the bounded tail ships alongside the argv that produced it.
        log_command_result(
            logger,
            op_name,
            cmd,
            returncode=proc.returncode,
            stderr_tail=tail_for_log(stderr),
            elapsed_s=elapsed_s,
            level=logging.WARNING,
        )
        return False

    def _extract_static_screenshot(
        self,
        video_file: Path,
        start_time: float,
        duration: float,
        output_path: Path,
        proc_registry: _FfmpegProcRegistry | None = None,
        *,
        screenshot_time: float | None = None,
        threads: int | None = None,
    ) -> bool:
        """Extract a single still frame as JPEG."""
        # ``extract_media`` resolves the instant (the curator's chosen frame,
        # or the computed default). None means the caller held no word, so ask
        # the resolver for the default rather than restating the formula here.
        if screenshot_time is None:
            screenshot_time = resolve_screenshot_time(None, start_time, duration, self.config.screenshot_offset)

        def grab(second: float) -> bool:
            cmd = self._still_command(video_file, second, output_path, threads)
            return (
                self._run_ffmpeg(
                    cmd,
                    "Static screenshot extraction",
                    timeout=30,
                    context=output_path.name,
                    proc_registry=proc_registry,
                )
                and output_path.exists()
            )

        # A line can claim to end after the video does (YouTube's last
        # auto-caption cue usually does), which puts its offset past the last
        # frame. The line's own start is still inside the video.
        return grab(screenshot_time) or (screenshot_time > start_time and grab(start_time))

    def _still_command(
        self, video_file: Path, screenshot_time: float, output_path: Path, threads: int | None
    ) -> list[str]:
        # The quotes are filtergraph quoting for the comma inside min(); ffmpeg
        # reads them itself, so they belong in the argv element.
        scale = [
            "-vf",
            SQUARE_PIXELS_FILTER
            + ","
            + (f"scale=-2:{self._still_height}" if self._still_height else f"scale=-2:'min({STILL_MAX_HEIGHT},ih)'"),
        ]
        return [
            resolve_ffmpeg(self.config),
            "-y",  # Overwrite output
            "-ss",
            ffmpeg_seconds(screenshot_time),
            *([] if threads is None else ["-threads", str(threads)]),  # decoder threads (_ffmpeg_threads)
            "-i",
            str(video_file),
            "-frames:v",
            "1",  # Extract single frame
            *scale,
            "-q:v",
            "2",  # Quality (2 = high)
            str(output_path),
        ]

    @staticmethod
    def _ffmpeg_threads(concurrency: int) -> int | None:
        """Threads for each screenshot ffmpeg when ``concurrency`` of them run at once.

        Left alone, every ffmpeg starts a decoder, filter and SVT-AV1 thread per
        core, so six to sixteen parallel encodes oversubscribe the machine many
        times over. Each one gets its share of the cores instead, never fewer
        than two. Both the floor of 2 and the ``None`` (no flags, ffmpeg's own
        count) for a lone encode are measured (perf audit 2026-11-28, PLAN
        round 3): one thread per encode left a lone encode 2.35x slower and
        lost 7 % on an 8-window batch on 8 cores. The output bytes do not
        depend on the count (md5-identical at every budget from 2 to 16 on two
        ffmpeg/SVT-AV1 builds), so this only moves time.
        """
        cpu = os.cpu_count() or 1
        if concurrency < 2 or cpu < 2:
            return None
        return max(2, cpu // concurrency)

    @staticmethod
    def _quality_to_avif_crf(quality: int) -> int:
        """Map user-facing 0-100 quality (higher = better) to AVIF CRF 0-63 (lower = better)."""
        clamped = max(0, min(100, int(quality)))
        return round(63 - (clamped / 100) * 63)

    @staticmethod
    def _encoder_for_format(fmt: str) -> str:
        """Return the ffmpeg encoder name for an animated format."""
        if fmt == "avif":
            return "libsvtav1"
        if fmt == "webp":
            return "libwebp_anim"
        raise ValueError(f"Unsupported animated screenshot format: {fmt}")

    def _check_encoder_available(self, encoder: str) -> bool:
        """Probe ffmpeg once for an encoder; cache result.

        Animated screenshots are opt-in via ``config.screenshot_animated`` and
        need specific ffmpeg encoders: AVIF needs a build with ``libsvtav1``,
        WebP needs ``libwebp_anim``. Distro ffmpeg packages vary, so this probes
        once and caches; a missing encoder logs a clear error and returns False
        rather than silently producing broken files.
        """
        with self._encoder_probe_lock:
            cached = self._animated_encoder_ok.get(encoder)
            if cached is not None:
                return cached
            try:
                proc = subprocess.run(
                    [resolve_ffmpeg(self.config), "-hide_banner", "-encoders"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=15,
                    text=True,
                    **no_window_kwargs(),  # hide the Windows cmd.exe flash (Issue #79)
                )
                available = proc.returncode == 0 and encoder in proc.stdout
            except (subprocess.SubprocessError, OSError) as e:
                logger.warning("ffmpeg encoder probe failed: %s", e)
                available = False
            self._animated_encoder_ok[encoder] = available
            if not available:
                logger.error(
                    "ffmpeg encoder '%s' not available. "
                    "Animated screenshots in this format will fail. "
                    "Install ffmpeg with the required encoder, or switch format in Settings.",
                    encoder,
                )
            return available

    def _audio_filter_file_flag(self) -> str:
        """Probe ffmpeg once for the option that reads an audio filter graph from a file.

        Returns :data:`_FILTER_FILE_FLAG_MODERN` on ffmpeg 7.0+, else
        :data:`_FILTER_FILE_FLAG_LEGACY`. Guessing breaks one end or the other
        with ``exit 8`` / "Error splitting the argument list: Option not found".
        The probe runs a pass-through graph over a short synthetic input; a
        rejected spelling exits nonzero.

        Cached for the service's lifetime. A probe that cannot run at all (binary
        missing, timeout) falls back to the legacy flag: that is the pre-probe
        behaviour, so an inconclusive probe cannot regress a setup that works
        today, and a genuinely broken binary still fails the real run with its
        own message.
        """
        with self._encoder_probe_lock:
            if self._filter_file_flag is None:
                self._filter_file_flag = self._probe_audio_filter_file_flag()
            return self._filter_file_flag

    def _probe_audio_filter_file_flag(self) -> str:
        """Run the probe for :meth:`_audio_filter_file_flag` (called under its lock)."""
        with tempfile.NamedTemporaryFile(
            "w",
            suffix=".txt",
            prefix="filter_probe_",
            dir=str(self.config.media_temp_folder),
            encoding="utf-8",
            delete=False,
        ) as fh:
            fh.write(_FILTER_PROBE_GRAPH)
            graph_path = Path(fh.name)

        try:
            for flag in (_FILTER_FILE_FLAG_MODERN, _FILTER_FILE_FLAG_LEGACY):
                cmd = [
                    resolve_ffmpeg(self.config),
                    "-hide_banner",
                    "-v",
                    "error",
                    "-nostdin",
                    "-f",
                    "lavfi",
                    "-i",
                    _FILTER_PROBE_SOURCE,
                    flag,
                    str(graph_path),
                    "-f",
                    "null",
                    "-",
                ]
                try:
                    proc = subprocess.run(
                        cmd,
                        capture_output=True,
                        timeout=15,
                        **no_window_kwargs(),  # hide the Windows cmd.exe flash (Issue #79)
                    )
                except (subprocess.SubprocessError, OSError) as e:
                    logger.warning("ffmpeg filter-file option probe failed: %s", e)
                    break
                if proc.returncode != 0:
                    continue  # This spelling is not in this build; try the other.
                if flag == _FILTER_FILE_FLAG_LEGACY:
                    logger.info("ffmpeg predates 7.0; falling back to the deprecated %s.", flag)
                return flag
        finally:
            with contextlib.suppress(OSError):
                graph_path.unlink()

        return _FILTER_FILE_FLAG_LEGACY

    def resolve_animated_format(self) -> str | None:
        """Effective animated screenshot format usable on this ffmpeg build.

        Returns the configured format when its encoder is present; ``"webp"``
        when the configured format is AVIF but ``libsvtav1`` is missing and
        ``libwebp_anim`` is available (the AVIF -> WebP fallback that lets the
        SVT-AV1-less macOS Intel bundle still produce animated screenshots);
        or ``None`` when no animated encoder is available at all.

        An unknown/unsupported configured format is returned unchanged (no
        fallback) — that is a config error, handled downstream exactly as
        before (the word is skipped without spawning ffmpeg). Pure query;
        encoder probes are cached via ``_check_encoder_available`` (its lock
        makes this thread-safe), so it is cheap to call more than once.
        """
        configured = self.config.screenshot_animated_format
        try:
            encoder = self._encoder_for_format(configured)
        except ValueError:
            return configured  # unsupported format: leave it to the existing skip path
        if self._check_encoder_available(encoder):
            return configured
        if configured == "avif" and self._check_encoder_available("libwebp_anim"):
            return "webp"
        return None

    def _extract_animated_screenshot(
        self,
        video_file: Path,
        start_time: float,
        duration: float,
        output_path: Path,
        proc_registry: _FfmpegProcRegistry | None = None,
        *,
        fmt: str | None = None,
        audio_window: tuple[float, float] | None = None,
        threads: int | None = None,
    ) -> bool:
        """Extract a short animated clip (AVIF or WebP) instead of a static frame.

        ``fmt`` is the resolved format to encode (the AVIF -> WebP fallback is
        applied upstream by ``resolve_animated_format``); ``None`` falls back to
        ``config.screenshot_animated_format`` for direct callers. The encoder,
        container, and the caller's output filename all derive from this one
        value, so they cannot disagree.

        ``audio_window`` is the caller's resolved ``(start, duration)`` for the
        audio clip, which may carry the user's per-word edit. It is used only
        on the ``screenshot_animated_match_audio`` path — that setting means
        "span the audio range", so it must follow an edited range too. ``None``
        (direct callers and tests) recomputes the padded window locally.
        """
        fmt = self.config.screenshot_animated_format if fmt is None else fmt
        try:
            encoder = self._encoder_for_format(fmt)
        except ValueError as e:
            logger.error(str(e))
            return False

        if not self._check_encoder_available(encoder):
            return False

        # Clip timing:
        # - When `screenshot_animated_match_audio` is enabled, the clip spans the
        #   full audio range (the caller's resolved window — the subtitle window
        #   plus audio padding, or the user's per-word edit) so the visual
        #   matches the audio exactly.
        # - Otherwise, clip duration is capped by subtitle duration and configurable.
        # In both cases a 0.5s floor avoids 0-frame clips on very short subtitles.
        if self.config.screenshot_animated_match_audio:
            if audio_window is None:
                pad = float(self.config.audio_padding)
                padded_end = start_time + duration + pad
                clip_start = max(0.0, start_time - pad)
                audio_window = (clip_start, padded_end - clip_start)
            clip_start, audio_duration = audio_window
            clip_duration = max(audio_duration, 0.5)
        else:
            clip_start = start_time
            configured = float(self.config.screenshot_animated_clip_duration)
            clip_duration = min(configured, max(duration, 0.5))

        fps = int(self.config.screenshot_animated_fps)
        height = int(self.config.screenshot_animated_height)
        quality = int(self.config.screenshot_animated_quality)

        # The thread budget (``_ffmpeg_threads``) caps the filter graph, the
        # decoder and, for AVIF, SVT-AV1's own pool; ``None`` adds no flag.
        cmd: list[str] = [
            resolve_ffmpeg(self.config),
            *([] if threads is None else ["-filter_threads", str(threads)]),
            "-y",
            "-ss",
            ffmpeg_seconds(clip_start),
            "-t",
            ffmpeg_seconds(clip_duration),
            *([] if threads is None else ["-threads", str(threads)]),
            "-i",
            str(video_file),
            "-an",
            "-sn",
            "-vf",
            f"fps={fps},{SQUARE_PIXELS_FILTER},scale=-2:{height}",
        ]

        if fmt == "avif":
            crf = self._quality_to_avif_crf(quality)
            cmd.extend(
                [
                    "-c:v",
                    "libsvtav1",
                    "-crf",
                    str(crf),
                    "-pix_fmt",
                    "yuv420p",
                    "-loop",
                    "0",
                    *([] if threads is None else ["-svtav1-params", f"lp={threads}"]),
                ]
            )
        else:  # webp
            cmd.extend(
                [
                    "-c:v",
                    "libwebp_anim",
                    "-quality",
                    str(max(0, min(100, quality))),
                    "-loop",
                    "0",
                ]
            )

        cmd.append(str(output_path))

        if not self._run_ffmpeg(
            cmd, "Animated screenshot extraction", timeout=60, context=output_path.name, proc_registry=proc_registry
        ):
            return False
        return output_path.exists()

    def _audio_codes(self) -> frozenset[str]:
        """The mining language's audio-track language codes (ja by default)."""
        from anki_miner.languages.registry import config_language, get_profile

        return get_profile(config_language(self.config)).audio_track_codes

    def _audio_titles(self) -> TitleLanguage:
        """The mining language's names, for audio streams that carry a title but no language tag."""
        from anki_miner.languages.registry import audio_title_language, config_language

        return audio_title_language(config_language(self.config))

    def _get_japanese_audio_stream(self, video_file: Path) -> int | None:
        """Detect Japanese audio stream index using ffprobe.

        Returns the global ffprobe stream index for ffmpeg `-map 0:N`.
        Thread-safe cache avoids re-probing the same file.
        """
        with self._cache_lock:
            if video_file in self._audio_stream_cache:
                return self._audio_stream_cache[video_file]

        result = find_japanese_audio_stream(
            video_file, ffprobe_cmd=resolve_ffprobe(self.config), codes=self._audio_codes(), titles=self._audio_titles()
        )
        global_index = result.global_index if result is not None else None

        with self._cache_lock:
            self._audio_stream_cache[video_file] = global_index
        return global_index

    def invalidate_audio_stream_cache(self, video_file: Path | None = None) -> None:
        """Clear the per-file audio stream cache.

        Pass a specific path to clear one entry; pass ``None`` to clear all.
        The orchestrator calls this at the start of each ``process_episode``
        run so cross-run file replacement (re-encode, swap, restore from
        backup) cannot strand the resolver on stale ffprobe output. Within a
        single run the cache still protects against double-probes.
        """
        with self._cache_lock:
            if video_file is None:
                self._audio_stream_list_cache.clear()
                self._audio_stream_cache.clear()
                self._no_jp_audio_warned.clear()
            else:
                self._audio_stream_list_cache.pop(video_file, None)
                self._audio_stream_cache.pop(video_file, None)
                self._no_jp_audio_warned.discard(video_file)

    def unmatched_audio_track(self, video_file: Path, audio_track_override: int | None) -> AudioStream | None:
        """The first audio track, when the cards' clips come from it for want of one in the mining language.

        ``None`` when a track was chosen or matched, and for a lone track that
        names no language: ordinary unlabelled videos stay quiet.
        """
        if self._resolve_audio_track_global_index(video_file, audio_track_override) is not None:
            return None
        streams = self._list_audio_streams_cached(video_file)
        if not streams or (len(streams) == 1 and streams[0].language_tag in (None, "und")):
            return None
        return streams[0]

    def _warn_no_japanese_audio_once(self, video_file: Path) -> None:
        """Warn about the first-audio-stream fallback once per file per run."""
        with self._cache_lock:
            if video_file in self._no_jp_audio_warned:
                return
            self._no_jp_audio_warned.add(video_file)
        from anki_miner.languages.registry import config_language, get_profile

        language = get_profile(config_language(self.config)).english_name
        logger.warning("No %s audio found in %s, using first audio stream", language, video_file)

    def _list_audio_streams_cached(self, video_file: Path) -> list[AudioStream]:
        """Return full audio stream list for *video_file*, probing once and caching.

        Thread-safe under ``_cache_lock``.
        """
        with self._cache_lock:
            if video_file in self._audio_stream_list_cache:
                return self._audio_stream_list_cache[video_file]

        streams = list_audio_streams(video_file, ffprobe_cmd=resolve_ffprobe(self.config))

        with self._cache_lock:
            self._audio_stream_list_cache[video_file] = streams
        return streams

    def _resolve_audio_track_global_index(self, video_file: Path, audio_track_override: int | None) -> int | None:
        """Translate an optional *audio_track_override* (audio_index) to a ffprobe global index.

        - If *audio_track_override* is ``None``, returns the JP auto-detect result.
        - Otherwise looks up the stream with matching ``audio_index`` in the cached stream list
          and returns its ``global_index``. Falls back to JP auto-detect (with a warning) when
          no stream matches.
        """
        if audio_track_override is None:
            return self._get_japanese_audio_stream(video_file)

        streams = self._list_audio_streams_cached(video_file)
        for stream in streams:
            if stream.audio_index == audio_track_override:
                return stream.global_index

        logger.warning(
            "audio_track_override=%d not found in stream list (got %d streams); falling back to Japanese auto-detect",
            audio_track_override,
            len(streams),
        )
        # Reuse the streams list we already probed; don't re-run ffprobe.
        auto = pick_audio_stream(streams, self._audio_codes(), self._audio_titles())
        return auto.global_index if auto is not None else None

    def _extract_audio(
        self,
        video_file: Path,
        audio_start: float,
        audio_duration: float,
        output_path: Path,
        audio_track_override: int | None = None,
        proc_registry: _FfmpegProcRegistry | None = None,
    ) -> bool:
        """Extract audio clip from video, preferring Japanese audio.

        The clip window arrives already resolved — padding is applied (or the
        user's per-word edit honoured) by ``resolve_audio_window`` in the
        caller, which is the single place either bound is decided. This method
        encodes the window it is given and does no timing arithmetic.

        Args:
            video_file: Path to video file
            audio_start: Clip start in seconds, padding/edit already applied
            audio_duration: Clip length in seconds, padding/edit already applied
            output_path: Output path for audio
            audio_track_override: Optional 0-indexed audio track (audio_index) to use instead
                of auto-detecting Japanese. None (default) preserves existing JP auto-detect.
            proc_registry: Internal batch-cancel registry for killing in-flight ffmpeg.

        Returns:
            True if successful, False otherwise
        """
        cmd = self._audio_command(video_file, audio_start, audio_duration, output_path, audio_track_override)
        if cmd is None:
            return False
        # Past the end of the audio, ffmpeg writes a headers-only file and exits
        # 0. This makes that a failed cut instead of a silent clip.
        cmd[1:1] = ["-abort_on", "empty_output"]
        if not self._run_ffmpeg(
            cmd, "Audio extraction", timeout=30, context=output_path.name, proc_registry=proc_registry
        ):
            return False
        return output_path.exists()

    def _audio_command(
        self,
        video_file: Path,
        audio_start: float,
        audio_duration: float,
        output_path: Path,
        audio_track_override: int | None,
    ) -> list[str] | None:
        # Resolve encoder for the configured format and probe ffmpeg for support
        # before launching the encode. Cached probe; failure logs a clear error.
        encoder = "libopus" if self.config.audio_format == "opus" else "libmp3lame"
        if not self._check_encoder_available(encoder):
            return None

        # Resolve audio stream: honour override when set, else JP auto-detect.
        global_index = self._resolve_audio_track_global_index(video_file, audio_track_override)

        # Build ffmpeg command
        cmd = [
            resolve_ffmpeg(self.config),
            "-y",
            "-ss",
            ffmpeg_seconds(audio_start),
            "-t",
            ffmpeg_seconds(audio_duration),
            "-i",
            str(video_file),
        ]

        if global_index is not None:
            cmd.extend(["-map", f"0:{global_index}"])
            logger.debug("Using audio stream %d", global_index)
        else:
            cmd.extend(["-map", "0:a:0"])  # First audio stream
            self._warn_no_japanese_audio_once(video_file)

        # libopus takes at most 256 kbps per channel, so a mono opus clip caps
        # there; a saved 272-320 kbps opus setting would otherwise fail every cut.
        bitrate = self.config.audio_bitrate
        if encoder == "libopus":
            bitrate = min(bitrate, OPUS_MONO_MAX_KBPS)
        cmd.extend(
            [
                "-vn",  # No video
                "-acodec",
                encoder,
                "-b:a",
                f"{bitrate}k",
            ]
        )

        # Mono for every codec: a dialogue clip gains nothing from stereo, so the
        # bitrate all goes to one channel. -ac also downmixes 5.1 (common in anime
        # BD/WEB-DL releases), which libopus rejects without a channel mapping.
        cmd.extend(["-ac", "1"])

        # F-02 + CC-07 (R1): one switch covers the loudness filter and the fade.
        # Off, the command stays byte-identical to the cut before the switch.
        if self.config.normalize_audio_loudness:
            cmd.extend(["-af", clip_audio_filter(audio_duration), "-ar", LOUDNORM_SAMPLE_RATE])

        cmd.append(str(output_path))
        return cmd
