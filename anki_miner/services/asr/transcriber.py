"""ASR transcription — convert audio to timed text segments.

No top-level numpy or faster-whisper imports. numpy is a transitive dependency
of faster-whisper so a function-local ``import numpy`` is fine in Wave B
bodies, but this skeleton must be importable without either package installed.
"""

from __future__ import annotations

import glob
import itertools
import logging
import math
import os
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from anki_miner.services.asr import _engine, ggml_model_installer, model_manager, onnx_pack_installer, resegment
from anki_miner.utils.logging_ext import log_summary
from anki_miner.utils.timing import timed_phase

if TYPE_CHECKING:
    from anki_miner.languages.profile import SentenceRules

logger = logging.getLogger(__name__)

# Sentinel for "first-segment peek exhausted the iterator" (empty transcript) so
# an empty result is not confused with a falsy real segment.
_PEEK_EMPTY = object()

# Junk-segment drop thresholds. These are Whisper's own internal fallback gates
# (compression_ratio_threshold=2.4, log_prob_threshold=-1.0), reused here as hard
# drops on the emitted segments — they remove the residual hallucinations VAD and
# the decode flags don't catch: degenerate repetition loops (あら あら …, high
# compression ratio) and low-confidence token salad (English garbage, very low
# avg_logprob).
_MAX_COMPRESSION_RATIO = 2.4
_MIN_AVG_LOGPROB = -1.0

# whisper.cpp Segments expose only a single geometric-mean token probability in
# [0, 1] (with extract_probability=True), not compression_ratio/avg_logprob, so
# _is_junk_segment is a no-op on them. This floor is the cpp path's lone junk
# drop: a CONSERVATIVE cut that only removes egregious low-confidence garbage
# (think English token salad / dead-air hallucinations), never marginal speech.
# NaN/None probabilities are treated as "unknown" and kept.
# PROVISIONAL: confirmed/tuned against the manual JP-clip release gate.
_MIN_CPP_SEGMENT_PROBABILITY = 0.2


@dataclass
class Ct2ModelSession:
    """Queue-owned faster-whisper model state reused across sequential decodes."""

    model: Any | None = None
    device_used: str | None = None
    backend: str | None = None
    #: Called once, on the decoding thread, when a graphics card that was asked
    #: for or detected could not be used and the CPU decodes instead.
    on_gpu_fallback: Callable[[], None] | None = None

    def note_gpu_fallback(self) -> None:
        """Tell the queue's owner about the first drop from GPU to CPU."""
        callback, self.on_gpu_fallback = self.on_gpu_fallback, None
        if callback is not None:
            callback()

    def release(self) -> None:
        """Drop the native model reference at queue completion."""
        self.model = None
        self.device_used = None
        self.backend = None


@dataclass(frozen=True)
class DecodedSegment:
    """One segment as the engine emitted it, with the engine's own numbers.

    ``kept`` is whether :func:`transcribe` returns it (the junk and non-speech
    rules below). faster-whisper gives ``avg_logprob``, ``no_speech_prob`` and
    ``compression_ratio``; whisper.cpp gives only ``probability``.
    """

    start: float
    end: float
    text: str
    kept: bool
    avg_logprob: float | None = None
    no_speech_prob: float | None = None
    compression_ratio: float | None = None
    probability: float | None = None


@dataclass
class DecodeDetail:
    """What one :func:`transcribe` call saw, for a caller that asks for it (``--api assess``).

    Filled once, by the engine path that finished; a path that failed and fell
    back leaves nothing in it. Left empty when the decode was cancelled.
    """

    engine: str | None = None
    device: str | None = None
    #: The Silero speech regions in seconds; None when the VAD cannot run.
    speech: list[tuple[float, float]] | None = None
    segments: list[DecodedSegment] = field(default_factory=list)
    #: Whisper's own language detection on the audio, apart from the language it was told.
    detected_language: str | None = None
    detected_language_probability: float | None = None
    language_probabilities: dict[str, float] = field(default_factory=dict)


def _finite(value: Any) -> float | None:
    """*value* as a plain float, or None when absent or not finite.

    pywhispercpp hands out ``np.float32`` (which ``json`` refuses) and NaN for
    a segment with no tokens.
    """
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _record_detail(
    detail: DecodeDetail,
    *,
    engine: str,
    device: str,
    speech: list[tuple[float, float]] | None,
    segments: list[DecodedSegment],
    detected: tuple[Any, Any, Any],
) -> None:
    """Fill *detail* from a finished decode; *detected* is ``(language, probability, {language: probability})``."""
    language, probability, probabilities = detected
    detail.engine = engine
    detail.device = device
    detail.speech = speech
    detail.segments = segments
    detail.detected_language = str(language)
    detail.detected_language_probability = _finite(probability)
    detail.language_probabilities = {
        str(code): number for code, value in probabilities.items() if (number := _finite(value)) is not None
    }


# --- Non-speech drop, CT2 path (vad_filter is OFF; see _transcribe_ct2) ---
# Whisper transcribes the whole timeline, so it hallucinates over non-speech:
# YouTube-outro phrases ("ご視聴ありがとうございました"), breaths/grunts, degenerate
# repetition loops, sung ED/OP lyrics, crowd chants. We drop a segment when an
# INDEPENDENT Silero-VAD speech mask says it lies outside speech AND a second
# junk signal agrees — so a real line the VAD merely MISSED is never deleted on
# the VAD verdict alone (the cardinal rule: never drop real dialogue).
#
# no_speech_prob is NOT a drop signal. faster-whisper scores it once per 30 s
# window and stamps it on every segment decoded there, and on large-v3 it is
# uncalibrated: clean audiobook narration measured 0.98 at avg_logprob -0.10, and a
# drama episode lost 2,301 chars of real dialogue to a >=0.60 cut. Whisper itself
# only skips a high-nsp window whose avg_logprob is also below -1.0, and
# _is_junk_segment already drops that logprob on its own.
#
# The one exception is a whole file where the VAD finds no speech at all: missing
# every line of a file is not a missed line, and Whisper's one short outro phrase
# over a silent video used to become cards.
#
# SAMPLE_RATE for the mask: faster-whisper fixes audio at 16 kHz, so get_speech_
# timestamps' sample-indexed regions convert to seconds by ÷ this.
_ASR_SAMPLE_RATE = 16000
# A segment whose own time span is covered by the speech mask below this fraction
# lies OUTSIDE detected speech. Non-speech measured at exactly 0% here; real
# dialogue ≥10% (segments slightly overrun the tight, un-padded mask).
_MIN_SPEECH_OVERLAP = 0.05
# Out-of-speech segments are dropped only with a corroborating junk signal:
# a repetition loop (compression_ratio) or a long sustained span — sung lyrics
# run 7–12 s, whereas a real line the VAD missed is a short interjection (a real
# ≥ this-many-seconds line is always DETECTED by the VAD, so long+out-of-speech
# is safely non-speech). This pair, not nsp, drops songs — keeping any short
# out-of-speech real utterance regardless of its (unreliable, per-window) nsp.
_NONSPEECH_MIN_DURATION_S = 4.0
# Max silence (s) bridged when extending a whisper.cpp segment's end through
# consecutive Silero speech regions in _clip_cpp_segment_to_speech: a gap this small
# is a within-utterance pause (keep going); a larger gap is a real silence where the
# utterance ended (stop, the next region belongs to another segment).
_CPP_INTRA_UTTERANCE_GAP_S = 1.5
# PROVISIONAL: tuned against the manual JP-clip release gate (anime; verify on
# dense-BGM / quiet-VO before trusting on other genres).


def vad_available(onnx_pack_root: Path | None = None) -> bool:
    """Return True when Silero VAD can run, i.e. onnxruntime is importable.

    onnxruntime is a hard dependency of faster-whisper, so a pip ``[asr]`` install
    always has it. The PyInstaller bundle strips it (~57 MB) and ships the VAD as
    an optional in-app download pack instead; when that pack is present in
    *onnx_pack_root* this injects it onto ``sys.path`` first. ``find_spec`` is used
    so no actual import (or onnxruntime init) happens here.
    """
    return onnx_pack_installer.onnxruntime_importable(onnx_pack_root)


def _is_junk_segment(seg) -> bool:
    """Return True for a likely-hallucinated / non-speech segment to drop.

    ``getattr`` defaults make this a no-op for segment objects lacking the fields
    (e.g. minimal test fakes), so only real faster-whisper segments are filtered.
    A present-but-``None`` field is treated as "unknown" (not junk on that axis)
    rather than crashing the comparison.
    """
    compression_ratio = getattr(seg, "compression_ratio", 0.0)
    if compression_ratio is not None and compression_ratio > _MAX_COMPRESSION_RATIO:
        return True
    avg_logprob = getattr(seg, "avg_logprob", 0.0)
    return avg_logprob is not None and avg_logprob < _MIN_AVG_LOGPROB


def _speech_mask(audio, onnx_pack_root: Path | None):
    """Return Silero-VAD speech regions as ``[(start_s, end_s), ...]`` or None.

    Runs faster-whisper's bundled Silero VAD once over *audio* to locate speech.
    Returns None when the VAD cannot run (onnxruntime absent — the slim bundle
    without the downloaded pack), in which case the caller skips the overlap-based
    non-speech drop and only the confidence gates apply (documented degradation:
    sung lyrics / faint non-speech may leak). Never raises.

    ``get_speech_timestamps`` returns SAMPLE indices; they convert to seconds by
    ÷ :data:`_ASR_SAMPLE_RATE`. ``speech_pad_ms=0`` keeps the mask tight (padding
    would widen regions and let near-speech hallucinations pass the overlap test);
    ``min_speech_duration_ms=0`` keeps short real interjections IN the mask so
    they are never manufactured into out-of-speech inputs for the drop.
    """
    if not vad_available(onnx_pack_root):
        return None
    try:
        from faster_whisper.vad import (  # noqa: PLC0415  (function-local: keep module importable without onnxruntime)
            VadOptions,
            get_speech_timestamps,
        )

        regions = get_speech_timestamps(
            audio,
            vad_options=VadOptions(speech_pad_ms=0, min_speech_duration_ms=0),
            sampling_rate=_ASR_SAMPLE_RATE,
        )
        return [(r["start"] / _ASR_SAMPLE_RATE, r["end"] / _ASR_SAMPLE_RATE) for r in regions]
    except MemoryError:
        raise  # never degrade a real allocation failure to "no mask" (service_factory.py policy)
    except Exception as exc:  # noqa: BLE001 — a VAD failure degrades to "no mask", never aborts
        logger.warning("ASR: Silero VAD speech-mask failed (%s); non-speech overlap drop disabled.", exc)
        return None


def _speech_overlap(start: float, end: float, speech: list[tuple[float, float]]) -> float:
    """Fraction of the segment span ``[start, end]`` (seconds) covered by *speech*."""
    if end <= start:
        return 0.0
    covered = 0.0
    for a, b in speech:
        lo, hi = max(start, a), min(end, b)
        if hi > lo:
            covered += hi - lo
    return covered / (end - start)


def _is_nonspeech_ct2_segment(seg, speech: list[tuple[float, float]] | None) -> bool:
    """Return True for a CT2 segment to drop as non-speech (vad_filter-OFF path).

    Reuses Whisper's own gates (:func:`_is_junk_segment`: compression_ratio /
    avg_logprob) and adds one non-speech drop (see the module constants):
    out-of-speech (overlap < :data:`_MIN_SPEECH_OVERLAP`) AND corroborated by a
    repetition (compression_ratio) or a long span (:data:`_NONSPEECH_MIN_DURATION_S`).

    ``no_speech_prob`` never drops a segment (see the module comment), so a real
    line the VAD merely missed (short, out-of-speech, any nsp) survives. ``getattr``
    defaults keep this a no-op on field-less fakes. Applied ONLY to CT2 segments;
    the cpp path has no nsp/compression and uses :func:`_is_junk_segment` +
    :func:`_is_low_probability_cpp_segment`.
    """
    if _is_junk_segment(seg):
        return True
    if speech is not None:
        start = getattr(seg, "start", 0.0)
        end = getattr(seg, "end", 0.0)
        if _speech_overlap(start, end, speech) < _MIN_SPEECH_OVERLAP:
            compression_ratio = getattr(seg, "compression_ratio", 0.0) or 0.0
            if compression_ratio > _MAX_COMPRESSION_RATIO or (end - start) > _NONSPEECH_MIN_DURATION_S:
                return True
    return False


def _clip_cpp_segment_to_speech(seg, speech):
    """Re-anchor a whisper.cpp segment to its OWN speech window on the Silero mask.

    Returns a TIGHT ``(start, end, text)``, or None to drop.

    whisper.cpp's built-in VAD detects tight speech windows but maps segment
    timestamps back onto the original timeline so that a segment's start/end
    balloon across removed silence — a one-line utterance can report a multi-minute
    span whose end (or the first segment's start) lands on a *different* utterance.
    Clipping the end to the LAST speech region in the span would keep the balloon
    (the span covers many later utterances); instead we anchor to the FIRST speech
    region the span reaches and extend the end only through consecutive regions
    separated by a within-utterance pause, stopping at the first real silence gap
    (later regions belong to other segments). ``text`` is never touched.

      * ``speech is None`` (VAD pack absent) → ``(start, end, text)`` unchanged
        (documented degradation, identical to the CT2 mask-None branch).
      * No speech region intersects the span → out of speech: drop when long
        (> :data:`_NONSPEECH_MIN_DURATION_S`, outro / sung lyric) but KEEP a short
        VAD miss (cardinal rule: never drop real dialogue).
    """
    start = float(seg.start)
    end = float(seg.end)
    text = seg.text.strip()
    if not text or end <= start:
        return None
    if speech is None:
        return (start, end, text)

    # Speech regions overlapping the span, in chronological order.
    overlapping = [(a, b) for a, b in speech if b > start and a < end]
    if not overlapping:
        # No speech region intersects the span → truly out of speech.
        if (end - start) > _NONSPEECH_MIN_DURATION_S:
            return None  # long out-of-speech: drop (outro / sung lyric)
        return (start, end, text)  # short VAD miss: keep (cardinal rule)

    # Anchor to the FIRST overlapping region; extend the end through consecutive
    # regions bridged only by a within-utterance pause, stop at the first real gap.
    clipped_start = max(start, overlapping[0][0])
    clipped_end = min(overlapping[0][1], end)
    for a, b in overlapping[1:]:
        if a - clipped_end <= _CPP_INTRA_UTTERANCE_GAP_S:
            clipped_end = min(b, end)
        else:
            break
    if clipped_end <= clipped_start:
        return (start, end, text)  # defensive: never emit an inverted/zero span
    return (clipped_start, clipped_end, text)


def _is_low_probability_cpp_segment(seg) -> bool:
    """Return True for a whisper.cpp segment to drop on low geom-mean probability.

    Only drops when ``probability`` is a real number strictly below the floor; a
    ``None`` or ``NaN`` probability (extract_probability off, or an undefined
    score) is "unknown" and kept. This is the cpp counterpart to
    :func:`_is_junk_segment`, which is a harmless no-op on cpp segments (they
    lack compression_ratio/avg_logprob).
    """
    prob = getattr(seg, "probability", None)
    if prob is None or not isinstance(prob, (int, float)) or math.isnan(prob):
        return False
    return bool(prob < _MIN_CPP_SEGMENT_PROBABILITY)


def _cpp_ggml_present(model_name: str, models_root: Path) -> bool:
    """Return True iff *model_name*'s ggml acoustic file is on disk under *models_root*.

    Thin seam over ``ggml_model_installer`` so the cascade can short-circuit to
    CT2 CPU when the GPU weights were never downloaded. Never raises — an unknown
    model (no spec) or a stat failure degrades to "absent".
    """
    try:
        return ggml_model_installer.is_ggml_downloaded(model_name, models_root)
    except MemoryError:
        raise  # never degrade a real allocation failure to "absent" (service_factory.py policy)
    except Exception as exc:  # noqa: BLE001 — unknown model / odd path → treat as absent
        # Bucket B: a missing optional ggml model falls back to CT2.
        logger.debug(
            "ASR ggml model probe: model=%s available=false exc=%s: %s",
            model_name,
            type(exc).__name__,
            exc,
        )
        return False


def _cpp_decode_params(models_root: Path, language: str = "ja") -> dict[str, Any]:
    """Build the whisper.cpp decode params.

    ``language`` (ISO code from ``LanguageProfile.asr_language``; the default keeps
    every existing caller on Japanese) and ``no_context=True`` (disable conditioning
    on previously decoded text, curbing runaway repetition loops).

    whisper.cpp's built-in VAD is kept ON when the ggml Silero file is present: it
    feeds only detected speech to the decoder, which is what stops the QUANTIZED
    ggml model from hallucinating over the long silences / music of a sparse track.
    Turning it OFF (mirroring CT2's ``vad_filter=False``) was tried and REGRESSED
    the cpp path badly — verified on real audio it emitted "thanks for watching"-
    style hallucinations, repetition loops, and ♪ music segments while DROPPING the
    real dialogue, because the cpp path has none of CT2's no_speech_prob /
    compression_ratio gates that make VAD-off safe there.

    The VAD's known downside — it maps speech-only timestamps back onto the original
    timeline and balloons a segment's start/end across removed silence (the
    multi-minute-subtitle bug) — is corrected AFTERWARDS by re-anchoring each
    segment to its own speech window against an independent Silero mask in
    :func:`_transcribe_cpp` (see :func:`_clip_cpp_segment_to_speech`).
    """
    params: dict[str, Any] = {"language": language, "no_context": True}
    if ggml_model_installer.is_vad_downloaded(models_root):
        params["vad"] = True
        params["vad_model_path"] = str(ggml_model_installer.vad_model_path(models_root))
    else:
        params["vad"] = False
    return params


def _cpp_segments(model, audio, *, duration_s, progress_cb, cancel_event, decode_params):
    """Yield CT2-shaped segments from a whisper.cpp (pywhispercpp) decode.

    pywhispercpp's ``transcribe`` is a single blocking call returning a fully
    materialized ``List[Segment]`` — there is no lazy iterator — so live progress
    MUST come from ``new_segment_callback`` (iterating the returned list is
    instant and would snap the bar 0→100). The callback fires once per segment as
    whisper.cpp emits it; ``abort_callback`` lets a set ``cancel_event`` stop the
    in-flight decode. Each returned ``Segment`` is re-yielded as a
    ``types.SimpleNamespace`` carrying ``start``/``end`` (t0/t1 are CENTISECONDS:
    seconds = value / 100.0), ``text`` and ``probability`` — the SAME duck type
    the CT2 result loop consumes (start/end/text).
    """

    def _on_segment(seg) -> None:
        if progress_cb is not None and duration_s > 0:
            progress_cb(min(seg.t1 / 100.0 / duration_s, 1.0))

    def _should_abort() -> bool:
        return bool(cancel_event is not None and cancel_event.is_set())

    segments = model.transcribe(
        audio,
        new_segment_callback=_on_segment,
        abort_callback=_should_abort,
        extract_probability=True,
        **decode_params,
    )
    for seg in segments:
        yield types.SimpleNamespace(
            start=seg.t0 / 100.0,
            end=seg.t1 / 100.0,
            text=seg.text,
            probability=seg.probability,
        )


def _preload_cuda_libs(cuda_libs_root: Path | None) -> None:
    """Best-effort dlopen of the cuDNN + cuBLAS shared libs into the global namespace.

    ctranslate2 dlopens these lazily at ``WhisperModel(device="cuda")`` construction.
    Loading them here with ``RTLD_GLOBAL`` lets that later dlopen resolve them WITHOUT
    the user touching ``LD_LIBRARY_PATH``. Two sources are tried, in order:

    1. The managed pack dir (``cuda_libs_root``), if provided — the in-app download
       target (a later task populates it).
    2. The ``nvidia-cudnn-cu12`` / ``nvidia-cublas-cu12`` pip packages (the
       ``[asr-cuda]`` extra), if importable.

    This helper NEVER raises: any failure (missing dir, ImportError, OSError, no libs)
    is swallowed. If nothing can be preloaded, the CUDA build attempt simply fails and
    the caller falls back to CPU.
    """
    import ctypes  # noqa: PLC0415  (function-local: module stays importable without CUDA)

    # RTLD_GLOBAL is POSIX-only; on Windows CDLL takes the default mode.
    mode = getattr(ctypes, "RTLD_GLOBAL", 0)

    def _load(path: str) -> None:
        try:
            if hasattr(ctypes, "RTLD_GLOBAL"):
                ctypes.CDLL(path, mode=mode)
            else:
                ctypes.CDLL(path)
        except MemoryError:
            raise  # never degrade a real allocation failure to "bypass this library" (service_factory.py policy)
        except Exception as exc:  # noqa: BLE001  (best-effort; a single bad lib must not abort)
            # Bucket B: one unusable optional CUDA library may be bypassed.
            # The message names the dependent DLL that could not be found,
            # which is the whole question when CUDA silently falls back to CPU.
            logger.debug(
                "ASR CUDA library preload: path=%s result=failed exc=%s: %s",
                path,
                type(exc).__name__,
                exc,
            )

    # --- Source 1: managed pack dir ---
    if cuda_libs_root is not None:
        try:
            root = str(cuda_libs_root)
            patterns = (
                os.path.join(root, "cudnn", "**", "libcudnn*.so*"),
                os.path.join(root, "cublas", "**", "libcublas*.so*"),
                os.path.join(root, "**", "cudnn*.dll"),
                os.path.join(root, "**", "cublas*.dll"),
            )
            for pattern in patterns:
                for match in glob.glob(pattern, recursive=True):
                    _load(match)
        except MemoryError:
            raise  # never degrade a real allocation failure to "fall back" (service_factory.py policy)
        except Exception as exc:  # noqa: BLE001
            # Bucket B: an unusable optional managed CUDA pack falls back to other sources.
            logger.debug(
                "ASR CUDA pack probe: source=managed available=false exc=%s: %s",
                type(exc).__name__,
                exc,
            )

    # --- Source 2: pip packages (nvidia-cudnn-cu12 / nvidia-cublas-cu12) ---
    for pkg_name, lib_glob, dll_glob in (
        ("nvidia.cudnn", "libcudnn*.so*", "cudnn*.dll"),
        ("nvidia.cublas", "libcublas*.so*", "cublas*.dll"),
    ):
        try:
            import importlib  # noqa: PLC0415

            pkg = importlib.import_module(pkg_name)
            pkg_dir = Path(pkg.__file__).parent if pkg.__file__ else None
            if pkg_dir is None:
                continue
            # Linux libs live in <pkg>/lib, Windows DLLs in <pkg>/bin.
            for subdir, file_glob in (("lib", lib_glob), ("bin", dll_glob)):
                for match in glob.glob(str(pkg_dir / subdir / file_glob)):
                    _load(match)
        except MemoryError:
            raise  # never degrade a real allocation failure to "fall back" (service_factory.py policy)
        except Exception as exc:  # noqa: BLE001
            # Bucket B: an absent optional pip CUDA package is a normal fallback.
            logger.debug(
                "ASR CUDA pack probe: source=%s available=false exc=%s: %s",
                pkg_name,
                type(exc).__name__,
                exc,
            )


def _cuda_device_count() -> int:
    """Return ctranslate2's reported CUDA device count, or 0 on any failure.

    Also 0 once this process recorded a CT2 CUDA failure
    (:func:`_engine.mark_ct2_cuda_unusable`): re-entering CT2's CUDA setup after
    it threw hangs the MSVC build, so no later queue may try again.
    """
    if _engine.ct2_cuda_unusable() is not None:
        return 0
    try:
        import ctranslate2  # noqa: PLC0415  (function-local: stays importable without backend)

        return int(ctranslate2.get_cuda_device_count())
    except MemoryError:
        raise  # never degrade a real allocation failure to "no GPU" (service_factory.py policy)
    except Exception as exc:  # noqa: BLE001  (no backend / driver error → treat as no GPU)
        # Bucket B: an absent optional CUDA accelerator is a normal fallback.
        logger.debug("ASR CUDA probe: devices=0 exc=%s: %s", type(exc).__name__, exc)
        return 0


class _Ct2CudaUnavailable(Exception):
    """CT2's CUDA attempt failed (build or first decode) and the caller asked to know.

    Raised only when ``raise_on_cuda_failure`` is set — i.e. for device='auto',
    where the engine cascade committed to CT2 on CUDA-device *presence* alone and
    the caller wants to reconsider the whisper.cpp (Vulkan) route before settling
    for the slow CT2 CPU decode (e.g. another app holds the VRAM, or cuDNN is
    missing). Never escapes ``transcribe``.
    """


def _ct2_cpu_threads(cpu_count: int | None) -> int:
    """CTranslate2 CPU threads: about one per physical core (logical count / 2).

    Never below the old fixed ``min(4, n)``, and at most 8: on a 16-core/32-thread
    CPU, large-v3 int8 took 18.6 s at 4 threads, 14.8 s at 8 and 15.3 s at 16 for
    a 60 s clip, with the same text at every count.
    """
    n = cpu_count or 4
    return max(min(4, n), min(8, n // 2))


def _resolve_model(
    requested_device: str,
    cuda_libs_root: Path | None,
    whisper_model_cls,
    model_name: str,
    models_root: Path,
    cpu_threads: int,
    *,
    raise_on_cuda_failure: bool = False,
) -> tuple[Any, str]:
    """Construct a WhisperModel honouring *requested_device* with a CPU fallback.

    ``cpu`` builds CPU directly. ``auto``/``cuda`` build on GPU when one is present
    and construction succeeds; on no GPU or ANY construction failure they fall back
    to a CPU build (the always-safe path) — a GPU problem must never crash a run.

    Returns ``(model, device_used)`` where ``device_used`` is ``"cpu"`` or
    ``"cuda"``. The caller uses that flag to force the first decode under CUDA so
    a *deferred* GPU runtime failure (ctranslate2 validates compute-type/cuDNN
    lazily on first inference) can still fall back to CPU.
    """

    def _build_cpu():
        return whisper_model_cls(
            model_name,
            device="cpu",
            compute_type="int8",
            cpu_threads=cpu_threads,
            download_root=models_root,
            local_files_only=True,
        )

    if requested_device == "cpu":
        return _build_cpu(), "cpu"

    # requested_device in {"auto", "cuda"}
    if _cuda_device_count() <= 0:
        disabled = _engine.ct2_cuda_unusable()
        if disabled is not None:
            logger.info("ASR: CUDA disabled for this session (%s); using CPU.", disabled)
        elif requested_device == "cuda":
            logger.warning("ASR: device='cuda' requested but no CUDA GPU is available; falling back to CPU.")
        else:
            logger.info("ASR: no CUDA GPU available; using CPU.")
        return _build_cpu(), "cpu"

    if not model_manager.is_downloaded(model_name, models_root):
        # Fails in the model lookup, before any CUDA code: not a CUDA verdict,
        # so it must not switch CUDA off for a model downloaded later.
        if raise_on_cuda_failure:
            raise _Ct2CudaUnavailable(f"model {model_name} is not downloaded")
        return _build_cpu(), "cpu"

    _preload_cuda_libs(cuda_libs_root)
    try:
        model = whisper_model_cls(
            model_name,
            device="cuda",
            compute_type="float16",
            download_root=models_root,
            local_files_only=True,
        )
        return model, "cuda"
    except MemoryError:
        raise  # never degrade a real allocation failure to "fall back to CPU" (service_factory.py policy)
    except Exception as exc:  # noqa: BLE001  (CUDA libs may be missing/incompatible)
        # First CUDA failure of the process: no later queue may retry - the
        # retry hangs on Windows (see _engine.mark_ct2_cuda_unusable).
        _engine.mark_ct2_cuda_unusable(str(exc))
        if raise_on_cuda_failure:
            raise _Ct2CudaUnavailable(str(exc)) from exc
        if requested_device == "cuda":
            logger.warning(
                "ASR: device='cuda' requested but CUDA initialisation failed (%s); "
                "falling back to CPU. Ensure cuDNN/cuBLAS are installed.",
                exc,
            )
        else:
            logger.info("ASR: CUDA unavailable (%s); using CPU.", exc)
        return _build_cpu(), "cpu"


def transcribe(
    audio,  # np.ndarray float32, mono 16 kHz — typed as Any to avoid top-level numpy import
    *,
    model_name: str,
    models_root: Path,
    sample_rate: int,
    duration_s: float,
    cancel_event=None,
    progress_cb: Callable[[float], None] | None = None,
    device: str = "auto",
    cuda_libs_root: Path | None = None,
    onnx_pack_root: Path | None = None,
    ct2_model_session: Ct2ModelSession | None = None,
    language: str = "ja",
    sentence_rules: SentenceRules | None = None,
    detail: DecodeDetail | None = None,
    whole_file: bool = True,
) -> list[tuple[float, float, str]]:
    """Transcribe *audio* using the specified faster-whisper model.

    Args:
        audio: Raw audio as a float32 numpy array, mono, sampled at *sample_rate* Hz.
        model_name: Model identifier (see ``model_manager.KNOWN_MODELS``).
        models_root: Directory containing downloaded model weights.
        sample_rate: Sampling rate of *audio* in Hz (typically 16 000).
        duration_s: Total duration of the audio in seconds; used for progress
            normalisation.
        cancel_event: Optional ``threading.Event``; transcription is aborted
            cooperatively when set.
        progress_cb: Optional callback receiving a float in ``[0.0, 1.0]``
            representing transcription progress.
        device: ``"auto"`` (GPU if usable, else CPU), ``"cuda"`` (force GPU,
            fall back to CPU if unavailable), or ``"cpu"``. A GPU problem never
            crashes a run — CPU is the always-safe fallback.
        cuda_libs_root: Optional managed dir holding downloaded cuDNN/cuBLAS
            shared libs to preload before a CUDA build.
        onnx_pack_root: Optional managed dir holding a downloaded onnxruntime
            pack; enables Silero VAD in the bundle (where onnxruntime is
            stripped) by making it importable. Ignored when onnxruntime is
            already available (pip ``[asr]`` install).
        ct2_model_session: Optional queue-owned faster-whisper model state.
            Sequential callers reuse its resolved model and must call
            :meth:`Ct2ModelSession.release` after the queue terminates.
        language: ISO code from ``LanguageProfile.asr_language``; the default
            keeps every existing caller on Japanese.
        sentence_rules: The mining language's sentence rules. Given, a long
            CT2 segment is re-broken at sentence ends using its word
            timestamps (MS-21, :mod:`~anki_miner.services.asr.resegment`);
            whisper.cpp segments have no word times and stay whole.
        detail: Given, the engine that finished fills it with every segment
            it emitted, the speech mask and Whisper's own language detection
            (one extra encoder pass); see :class:`DecodeDetail`.
        whole_file: False for one window of a longer track. A whole file with
            no detected speech transcribes to nothing; a window keeps its
            segments, because the rest of the track can hold speech.

    Returns:
        A list of ``(start_s, end_s, text)`` tuples in chronological order.
    """
    # sample_rate is part of the public interface for callers that need it
    # (e.g. resampling before passing the array); faster-whisper infers it
    # from the audio array's shape directly.
    del sample_rate

    if cancel_event is not None and cancel_event.is_set():
        if progress_cb is not None:
            progress_cb(1.0)
        return []

    with timed_phase("ASR transcribe", logger):
        # Keep the queue's preferred route separate from its reusable CT2
        # fallback model. A per-file cpp failure must not make later files skip
        # their own cpp attempt.
        if ct2_model_session is not None and ct2_model_session.backend is None:
            ct2_model_session.backend = "cpp" if _use_whisper_cpp_engine(device, model_name, models_root) else "ct2"

        # Pick the engine from *device*. CT2 (cpu/cuda) is the unchanged default; only
        # vulkan/auto with a usable Vulkan device and a present ggml model route to the
        # whisper.cpp engine. A GPU/engine problem there never crashes the run — it
        # falls back to a full CT2 CPU re-decode.
        use_cpp = (
            ct2_model_session.backend == "cpp"
            if ct2_model_session is not None
            else _use_whisper_cpp_engine(device, model_name, models_root)
        )
        if use_cpp:
            results = _transcribe_cpp(
                audio,
                model_name=model_name,
                models_root=models_root,
                duration_s=duration_s,
                cancel_event=cancel_event,
                progress_cb=progress_cb,
                cuda_libs_root=cuda_libs_root,
                onnx_pack_root=onnx_pack_root,
                ct2_model_session=ct2_model_session,
                language=language,
                sentence_rules=sentence_rules,
                detail=detail,
                whole_file=whole_file,
            )
        else:
            # CT2 only understands cpu/cuda/auto; a 'vulkan' request that did not
            # route to whisper.cpp (backend lib absent — e.g. the CPU-only PyPI
            # wheel — no Vulkan device, or missing ggml) falls back to CT2 "auto",
            # NOT forced CPU: the user asked for GPU, so use a CUDA GPU if one is
            # present and usable (auto already rebuilds on CPU for no-GPU /
            # CUDA-init failure). This salvages GPU speed for a persisted
            # device='vulkan' config before the user reopens Settings (where the
            # now-unavailable option is dropped to 'auto' by the load_from_config
            # hygiene); strictly >= the old forced-CPU behaviour.
            ct2_device = "auto" if device == "vulkan" else device
            try:
                results = _transcribe_ct2(
                    audio,
                    model_name=model_name,
                    models_root=models_root,
                    duration_s=duration_s,
                    cancel_event=cancel_event,
                    progress_cb=progress_cb,
                    device=ct2_device,
                    cuda_libs_root=cuda_libs_root,
                    onnx_pack_root=onnx_pack_root,
                    ct2_model_session=ct2_model_session,
                    language=language,
                    sentence_rules=sentence_rules,
                    detail=detail,
                    whole_file=whole_file,
                    # Only 'auto' reconsiders: it committed to CT2 on CUDA-device
                    # PRESENCE alone, before knowing CUDA can initialise (another
                    # app may own the VRAM; cuDNN may be absent). Explicit
                    # cpu/cuda keep their established CT2-only fallback.
                    raise_on_cuda_failure=device == "auto",
                )
            except _Ct2CudaUnavailable as exc:
                if _use_whisper_cpp_engine("vulkan", model_name, models_root):
                    logger.warning(
                        "ASR: CUDA unusable (%s); retrying on whisper.cpp (Vulkan) before CPU.",
                        exc,
                    )
                    if ct2_model_session is not None:
                        # Later queue files skip the doomed CUDA attempt; a
                        # per-file cpp failure still re-decodes on CT2 CPU
                        # inside _transcribe_cpp.
                        ct2_model_session.backend = "cpp"
                    results = _transcribe_cpp(
                        audio,
                        model_name=model_name,
                        models_root=models_root,
                        duration_s=duration_s,
                        cancel_event=cancel_event,
                        progress_cb=progress_cb,
                        cuda_libs_root=cuda_libs_root,
                        onnx_pack_root=onnx_pack_root,
                        ct2_model_session=ct2_model_session,
                        language=language,
                        sentence_rules=sentence_rules,
                        detail=detail,
                        whole_file=whole_file,
                    )
                else:
                    logger.warning("ASR: CUDA unusable (%s) and no whisper.cpp route; using CPU.", exc)
                    # Not set when the attempt stopped at a missing model, which is no GPU fault.
                    if ct2_model_session is not None and _engine.ct2_cuda_unusable() is not None:
                        ct2_model_session.note_gpu_fallback()
                    results = _transcribe_ct2(
                        audio,
                        model_name=model_name,
                        models_root=models_root,
                        duration_s=duration_s,
                        cancel_event=cancel_event,
                        progress_cb=progress_cb,
                        device="cpu",
                        cuda_libs_root=cuda_libs_root,
                        onnx_pack_root=onnx_pack_root,
                        ct2_model_session=ct2_model_session,
                        language=language,
                        sentence_rules=sentence_rules,
                        detail=detail,
                        whole_file=whole_file,
                    )

    log_summary(
        logger,
        "ASR transcribe done",
        model=model_name,
        language=language,
        duration_s=duration_s,
        segments=len(results),
        chars=sum(len(text) for _start, _end, text in results),
    )
    return results


def _use_whisper_cpp_engine(device: str, model_name: str, models_root: Path) -> bool:
    """Decide whether the whisper.cpp engine should run, given *device*.

    Implements the device→engine cascade (CT2 behaviour unchanged):
      * ``cpu`` / ``cuda`` → never (pure CT2; the seam is not even queried).
      * ``vulkan`` → cpp iff whisper.cpp is available AND a Vulkan device exists;
        else CT2 CPU.
      * ``auto`` → CT2 CUDA wins if a CUDA GPU is present; otherwise cpp iff
        whisper.cpp is available AND a Vulkan device exists; else CT2 CPU.

    When cpp is otherwise selected but either required model file is missing on
    disk, logs and returns False so the caller falls back to CT2 (never crashes).
    """
    if device in ("cpu", "cuda"):
        return False

    if device == "vulkan":
        if not _engine.whisper_cpp_available():
            logger.info("ASR backend fallback: requested=vulkan reason=backend_unavailable fallback=ctranslate2")
            return False
        if _engine.vulkan_device_count() <= 0:
            logger.info("ASR backend fallback: requested=vulkan reason=no_device fallback=ctranslate2")
            return False
    elif device == "auto":
        # CUDA wins over Vulkan when both are present.
        if _engine.cuda_device_count() > 0:
            return False
        if not (_engine.whisper_cpp_available() and _engine.vulkan_device_count() > 0):
            return False
    else:  # pragma: no cover — config validates device into the known set.
        return False

    if not _cpp_ggml_present(model_name, models_root):
        logger.warning(
            "ASR backend fallback: requested=whisper.cpp reason=model_missing fallback=ctranslate2 model=%s",
            model_name,
        )
        return False
    if not ggml_model_installer.is_vad_downloaded(models_root):
        logger.warning(
            "ASR backend fallback: requested=whisper.cpp reason=vad_missing fallback=ctranslate2 model=%s",
            model_name,
        )
        return False
    return True


def _transcribe_cpp(
    audio,
    *,
    model_name: str,
    models_root: Path,
    duration_s: float,
    cancel_event,
    progress_cb: Callable[[float], None] | None,
    cuda_libs_root: Path | None,
    onnx_pack_root: Path | None,
    ct2_model_session: Ct2ModelSession | None = None,
    language: str = "ja",
    sentence_rules: SentenceRules | None = None,
    detail: DecodeDetail | None = None,
    whole_file: bool = True,
) -> list[tuple[float, float, str]]:
    """Transcribe via the whisper.cpp (pywhispercpp) engine, with a CT2 CPU fallback.

    Wraps the ENTIRE attempt (Model construction + the single blocking
    ``transcribe`` call) in try/except: pywhispercpp returns a fully-materialized
    list AFTER decoding, so the CT2 peek-first-segment deferred-failure trick does
    not apply — on ANY exception we log and re-run on CT2 CPU (a full CPU
    re-decode), so a GPU/driver failure never crashes the run. Junk filtering,
    cancel checks and live progress mirror the CT2 loop.

    Every call builds its own Model, even within a queue session: a Model's
    whisper state seeds its first decoder's sampler once and never reseeds it,
    so when whisper.cpp falls back to sampling (temperature > 0) a reused Model
    transcribes differently from a fresh one (measured on real speech, tiny
    model, pywhispercpp 1.5.0). A fresh Model keeps each file reproducible.
    """
    decode_params = _cpp_decode_params(models_root, language)
    try:
        # Register the ggml DL backends (cpu+vulkan) BEFORE importing pywhispercpp:
        # ensure_ggml_backends_loaded() dlopens libggml with RTLD_GLOBAL and calls
        # ggml_backend_load_all_from_path on it. Doing this first means pywhispercpp's
        # extension binds THAT libggml instance (whose registry we just populated),
        # not a second copy it would otherwise load via its own RUNPATH — otherwise
        # whisper reads an empty registry and GGML_ASSERT(device) aborts on Model().
        _engine.ensure_ggml_backends_loaded()
        model_cls = _engine.get_whisper_cpp_model_cls()
        # Same receipt as the CT2 branch: the weights upload inside Model() is
        # silent and is a place a run can stall.
        log_summary(logger, "ASR model load", backend="whisper.cpp", device="vulkan", model=model_name)
        model = model_cls(str(ggml_model_installer.ggml_model_path(model_name, models_root)))

        # Independent Silero speech mask (same helper the CT2 path uses) to (a) clip
        # each cpp segment's END back onto detected speech — cpp has no per-word times
        # so a segment Whisper stretched across silence must be clipped, not re-cut —
        # and (b) drop segments that lie entirely outside speech. None when the VAD
        # cannot run (onnxruntime absent — slim bundle without the pack): then no
        # clip/overlap drop applies and only the confidence gates run (documented
        # degradation, identical to the CT2 mask-None branch).
        speech = _speech_mask(audio, onnx_pack_root)

        results: list[tuple[float, float, str]] = []
        rows: list[DecodedSegment] = []
        for seg in _cpp_segments(
            model,
            audio,
            duration_s=duration_s,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            decode_params=decode_params,
        ):
            if cancel_event is not None and cancel_event.is_set():
                break
            # _is_junk_segment is a harmless no-op on cpp segments (no
            # compression_ratio/avg_logprob); the probability floor is the cpp
            # path's actual junk drop.
            junk = _is_junk_segment(seg) or _is_low_probability_cpp_segment(seg)
            clipped = None if junk or (whole_file and speech == []) else _clip_cpp_segment_to_speech(seg, speech)
            if clipped is not None:
                results.append(clipped)
            rows.append(
                DecodedSegment(
                    seg.start, seg.end, seg.text.strip(), clipped is not None, probability=_finite(seg.probability)
                )
            )

        if detail is not None and not (cancel_event is not None and cancel_event.is_set()):
            (detected, probability), probabilities = model.auto_detect_language(audio)
            _record_detail(
                detail,
                engine="whisper.cpp",
                device="vulkan",
                speech=speech,
                segments=rows,
                detected=(detected, probability, probabilities),
            )
        if progress_cb is not None:
            progress_cb(1.0)
        log_summary(
            logger,
            "ASR backend selected",
            backend="whisper.cpp",
            device="vulkan",
            devices=_engine.vulkan_device_count(),
        )
        return results
    except MemoryError:
        raise  # never re-decode on CPU from a memory-starved interpreter (service_factory.py policy)
    except Exception as exc:  # noqa: BLE001 — any cpp/GPU failure → full CT2 CPU re-decode
        logger.warning("ASR: whisper.cpp transcription failed (%s); falling back to CPU.", exc)
        if ct2_model_session is not None:
            ct2_model_session.note_gpu_fallback()
        return _transcribe_ct2(
            audio,
            model_name=model_name,
            models_root=models_root,
            duration_s=duration_s,
            cancel_event=cancel_event,
            progress_cb=progress_cb,
            device="cpu",
            cuda_libs_root=cuda_libs_root,
            onnx_pack_root=onnx_pack_root,
            ct2_model_session=ct2_model_session,
            language=language,
            sentence_rules=sentence_rules,
            detail=detail,
            whole_file=whole_file,
        )


def _transcribe_ct2(
    audio,
    *,
    model_name: str,
    models_root: Path,
    duration_s: float,
    cancel_event,
    progress_cb: Callable[[float], None] | None,
    device: str,
    cuda_libs_root: Path | None,
    onnx_pack_root: Path | None,
    ct2_model_session: Ct2ModelSession | None = None,
    raise_on_cuda_failure: bool = False,
    language: str = "ja",
    sentence_rules: SentenceRules | None = None,
    detail: DecodeDetail | None = None,
    whole_file: bool = True,
) -> list[tuple[float, float, str]]:
    """The faster-whisper (ctranslate2) transcription path — unchanged behaviour.

    Honours ``device`` in ``{"cpu", "cuda", "auto"}`` with the established CPU
    fallback (construction failure and deferred CUDA-runtime failure both rebuild
    on CPU). Extracted verbatim from the original ``transcribe`` body so the
    cpu/cuda paths stay byte-for-byte behaviourally identical.

    With ``raise_on_cuda_failure`` both CUDA failure sites raise
    :class:`_Ct2CudaUnavailable` instead of rebuilding on CPU, so ``transcribe``
    can reconsider the whisper.cpp route first (device='auto' only).
    """
    whisper_model_cls = _engine.get_whisper_model_cls()
    cpu_threads = _ct2_cpu_threads(os.cpu_count())
    if ct2_model_session is not None and ct2_model_session.model is not None:
        model = ct2_model_session.model
        device_used = ct2_model_session.device_used or "cpu"
    else:
        # Construction (weights load, CUDA/cuDNN init) can run for a long time
        # and emits nothing itself; this line is what makes a hang inside it
        # attributable in the log. Once per queue: the session branch above
        # reuses the model.
        log_summary(logger, "ASR model load", backend="ctranslate2", device=device, model=model_name)
        model, device_used = _resolve_model(
            device,
            cuda_libs_root,
            whisper_model_cls,
            model_name,
            models_root,
            cpu_threads,
            raise_on_cuda_failure=raise_on_cuda_failure,
        )
        if ct2_model_session is not None:
            ct2_model_session.model = model
            ct2_model_session.device_used = device_used
            # 'auto' on a machine without a CUDA GPU is no fallback: say nothing.
            if device_used == "cpu" and (
                device == "cuda" or (device == "auto" and _engine.ct2_cuda_unusable() is not None)
            ):
                ct2_model_session.note_gpu_fallback()

    # Decode flags that suppress the classic large-model hallucination failures:
    #  * condition_on_previous_text=False — a hallucinated phrase no longer seeds
    #    the next window, killing runaway loops (あら×22, 何を×14).
    #  * word_timestamps=True — REQUIRED: it unlocks hallucination_silence_threshold
    #    (faster-whisper only applies that gate when word timestamps are on) and
    #    snaps each segment's start/end onto real word boundaries. Do NOT remove it
    #    as "unused": nothing else references it, but dropping it silently disables
    #    hallucination_silence_threshold and loosens every subtitle boundary.
    #  * hallucination_silence_threshold — skips long silent gaps; works even
    #    without VAD (the bundle path).
    #  * temperature=0.0 — collapse Whisper's decode-temperature fallback ladder to
    #    greedy, so the same media transcribes to the SAME text run-to-run (the app
    #    re-mines media and de-dups on episode identity; a nondeterministic
    #    transcript would defeat that). Note: _is_junk_segment drops
    #    compression_ratio > 2.4 UNCONDITIONALLY — everywhere, NOT only out of
    #    speech (the extra out-of-speech-corroborated arm in
    #    _is_nonspeech_ct2_segment is on top of, not a replacement for, that
    #    unconditional drop). With the fallback ladder collapsed a high ratio no
    #    longer means "already retried and failed", so this is an accepted aggressive
    #    junk filter: a genuinely repetitive line above the ratio is dropped too.
    #  * vad_filter=False — DELIBERATELY OFF. With it ON, faster-whisper removes
    #    silence, transcribes the concatenated speech, then restores the timeline;
    #    Whisper groups words across removed silences into one segment whose restored
    #    start/end SPAN the gap (the multi-minute-subtitle bug) and mis-align single
    #    moras (the single-character-fragment bug). Transcribing the real timeline
    #    instead yields tight, coherent segments; non-speech hallucinations are then
    #    removed by _is_nonspeech_ct2_segment against an independent Silero mask.
    transcribe_kwargs = {
        "language": language,
        "condition_on_previous_text": False,
        "word_timestamps": True,
        "hallucination_silence_threshold": 2.0,
        "temperature": 0.0,
        "vad_filter": False,
    }
    # Independent Silero speech mask for the non-speech drop (None when the VAD
    # cannot run — then only the confidence gates apply). Computed once.
    speech = _speech_mask(audio, onnx_pack_root)
    segments_iter, _info = model.transcribe(audio, **transcribe_kwargs)

    # ctranslate2 validates the CUDA compute-type / cuDNN kernels lazily — a model
    # that constructs cleanly on GPU can still raise when the first segment is
    # decoded. Force that first pull here; on a CUDA runtime failure rebuild on CPU
    # (the always-safe path) and restart so a GPU problem never aborts the run
    # mid-stream. The peeked segment is chained back so none is lost.
    if device_used == "cuda":
        try:
            first = next(segments_iter, _PEEK_EMPTY)
        except MemoryError:
            # Drop the constructed-but-unusable CUDA model first (mirrors the
            # raise_on_cuda_failure cleanup below): ct2_model_session is reused
            # across a whole queue, and leaving it set would hand the next
            # file a model that just failed mid-decode. Never rebuild+retry on
            # CPU from a memory-starved interpreter (service_factory.py policy).
            if ct2_model_session is not None:
                ct2_model_session.model = None
                ct2_model_session.device_used = None
            raise
        except Exception as exc:  # noqa: BLE001  (deferred CUDA runtime failure)
            # Same rule as the construction failure: the first CUDA failure of
            # the process is the last attempt (see _engine.mark_ct2_cuda_unusable).
            _engine.mark_ct2_cuda_unusable(str(exc))
            if raise_on_cuda_failure:
                # Drop the constructed-but-unusable CUDA model so the caller's
                # retry (cpp, or CT2 CPU) never reuses it via the session.
                if ct2_model_session is not None:
                    ct2_model_session.model = None
                    ct2_model_session.device_used = None
                raise _Ct2CudaUnavailable(str(exc)) from exc
            logger.warning("ASR: CUDA inference failed (%s); falling back to CPU.", exc)
            model, device_used = _resolve_model(
                "cpu",
                cuda_libs_root,
                whisper_model_cls,
                model_name,
                models_root,
                cpu_threads,
            )
            if ct2_model_session is not None:
                ct2_model_session.model = model
                ct2_model_session.device_used = device_used
                ct2_model_session.note_gpu_fallback()
            segments_iter, _info = model.transcribe(audio, **transcribe_kwargs)
            first = next(segments_iter, _PEEK_EMPTY)
        if first is not _PEEK_EMPTY:
            segments_iter = itertools.chain((first,), segments_iter)

    if device_used == "cuda":
        log_summary(
            logger,
            "ASR backend selected",
            backend="ctranslate2",
            device=device_used,
            devices=_cuda_device_count(),
        )
    else:
        log_summary(
            logger,
            "ASR backend selected",
            backend="ctranslate2",
            device=device_used,
        )

    results: list[tuple[float, float, str]] = []
    rows: list[DecodedSegment] = []
    for seg in segments_iter:
        if cancel_event is not None and cancel_event.is_set():
            break
        kept = not (whole_file and speech == []) and not _is_nonspeech_ct2_segment(seg, speech)
        if kept:
            results.extend(
                resegment.split_segment(seg.start, seg.end, seg.text, getattr(seg, "words", None), sentence_rules)
            )
        rows.append(
            DecodedSegment(
                seg.start,
                seg.end,
                seg.text.strip(),
                kept,
                avg_logprob=_finite(getattr(seg, "avg_logprob", None)),
                no_speech_prob=_finite(getattr(seg, "no_speech_prob", None)),
                compression_ratio=_finite(getattr(seg, "compression_ratio", None)),
            )
        )
        if progress_cb is not None and duration_s > 0:
            progress_cb(min(seg.end / duration_s, 1.0))

    # A detection pass of its own: the decode is told the language, so its
    # TranscriptionInfo reports that language at probability 1. `model` and
    # `device_used` are final here (a deferred CUDA failure rebuilt them on CPU).
    if detail is not None and not (cancel_event is not None and cancel_event.is_set()):
        detected, probability, probabilities = model.detect_language(audio)
        _record_detail(
            detail,
            engine="ctranslate2",
            device=device_used,
            speech=speech,
            segments=rows,
            detected=(detected, probability, dict(probabilities)),
        )
    if progress_cb is not None:
        progress_cb(1.0)

    return results
