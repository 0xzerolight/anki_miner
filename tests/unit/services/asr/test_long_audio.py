"""Windowed decode + transcribe for tracks past one window (services/asr/long_audio.py).

No ffmpeg, no ASR: the extractor is a stand-in that writes real 16 kHz WAVs,
``transcriber.transcribe`` is patched at its canonical module, and the duration
probe is injected. Marked ``asr`` because the fixtures build numpy arrays —
tests/unit/test_asr_marker_gating.py fails any unmarked test module that
imports numpy; health.sh runs the asr step as a hard gate, CI in test-asr.
"""

from __future__ import annotations

import threading
import wave
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import SetupError
from anki_miner.services.asr import long_audio
from anki_miner.services.asr.long_audio import LongAudioStatus, pick_cut_sample, transcribe_media

pytestmark = pytest.mark.asr

SR = 16000
# Shrunk windows so the fake WAVs stay tiny (a real 1820 s window is 58 MB on disk
# and 116 MB as float32 — too heavy under xdist). transcribe_media reads the two
# module globals at call time, so monkeypatching them is the whole seam.
W = 30
S = 2


@pytest.fixture(autouse=True)
def _small_windows(monkeypatch):
    monkeypatch.setattr(long_audio, "WINDOW_SECONDS", W)
    monkeypatch.setattr(long_audio, "CUT_SEARCH_SECONDS", S)


def _make_config(tmp_path: Path) -> AnkiMinerConfig:
    return AnkiMinerConfig(asr_models_root=tmp_path / "models", media_temp_folder=tmp_path / "temp")


def _write_wav(path: Path, seconds: float, *, quiet_at: float | None = None) -> None:
    n = int(seconds * SR)
    samples = np.full(n, 8000, dtype=np.int16)
    if quiet_at is not None:
        q = int(quiet_at * SR)
        samples[q : q + SR // 10] = 0  # one silent 100 ms frame
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(samples.tobytes())


class _FakeExtractor:
    """Records every call; writes a WAV of the requested length, clipped to the REAL audio length.

    ``total_s`` is the real audio; a window past it is clipped (like ffmpeg on
    a track whose container duration overstates the audio) and a window that
    starts at or past it yields an empty WAV → False (the zero-frame guard).
    """

    def __init__(self, total_s: float, *, quiet_at_in_window: float | None = None, fail_window: int | None = None):
        self.total_s = total_s
        self.quiet = quiet_at_in_window
        self.fail_window = fail_window
        self.full_calls: list[Path] = []
        self.window_calls: list[tuple[float, float]] = []

    def extract_full_audio(self, video_file, out_wav, *, cancel_event=None):
        self.full_calls.append(video_file)
        _write_wav(out_wav, self.total_s)
        return True

    def extract_audio_window(self, video_file, out_wav, *, start_s, duration_s, cancel_event=None):
        if self.fail_window is not None and len(self.window_calls) == self.fail_window:
            return False
        self.window_calls.append((start_s, duration_s))
        available = self.total_s - start_s
        if available <= 0:
            _write_wav(out_wav, 0.0)
            return False
        _write_wav(out_wav, min(duration_s, available), quiet_at=self.quiet)
        return True


def _patch_transcribe(monkeypatch, *, record: list, per_window=lambda d: [(0.0, 1.0, "a"), (d - 1.0, d, "b")]):
    import anki_miner.services.asr.transcriber as t

    def fake(audio, *, duration_s, progress_cb=None, cancel_event=None, ct2_model_session=None, **kwargs):
        record.append((len(audio), duration_s, ct2_model_session))
        if progress_cb is not None:
            progress_cb(1.0)
        return per_window(duration_s)

    monkeypatch.setattr(t, "transcribe", fake)


# --- pick_cut_sample -------------------------------------------------------


def test_pick_cut_sample_finds_the_quietest_frame_in_the_band():
    samples = np.full(SR * 60, 0.5, dtype=np.float32)
    samples[SR * 33 : SR * 33 + SR // 10] = 0.0  # silence at 33.0 s
    cut = pick_cut_sample(samples, SR, target_s=30.0, search_s=5.0)
    assert cut == SR * 33


def test_pick_cut_sample_clamps_the_band_to_the_array():
    samples = np.full(SR * 10, 0.5, dtype=np.float32)
    cut = pick_cut_sample(samples, SR, target_s=9.0, search_s=5.0)
    assert 0 <= cut <= len(samples)


def test_pick_cut_sample_is_deterministic_on_ties():
    samples = np.zeros(SR * 60, dtype=np.float32)
    assert pick_cut_sample(samples, SR, target_s=30.0, search_s=5.0) == SR * 25


# --- transcribe_media ---------------------------------------------------------


def test_short_track_uses_one_whole_file_extract(tmp_path, monkeypatch):
    record: list = []
    _patch_transcribe(monkeypatch, record=record)
    extractor = _FakeExtractor(total_s=20.0)  # < W + S → whole-file path
    result = transcribe_media(_make_config(tmp_path), extractor, tmp_path / "ep.mkv", probe_duration=lambda p: 20.0)
    assert result.status is LongAudioStatus.OK
    assert extractor.full_calls == [tmp_path / "ep.mkv"]
    assert extractor.window_calls == []
    assert result.segments == [(0.0, 1.0, "a"), (19.0, 20.0, "b")]


def test_unknown_duration_falls_back_to_whole_file(tmp_path, monkeypatch):
    record: list = []
    _patch_transcribe(monkeypatch, record=record)
    extractor = _FakeExtractor(total_s=30.0)
    result = transcribe_media(_make_config(tmp_path), extractor, tmp_path / "x.mp3", probe_duration=lambda p: None)
    assert result.status is LongAudioStatus.OK
    assert extractor.full_calls and not extractor.window_calls


def test_cantonese_on_small_is_refused_before_probe_and_extraction(tmp_path, monkeypatch):
    record: list = []
    _patch_transcribe(monkeypatch, record=record)
    probed: list = []
    extractor = _FakeExtractor(total_s=20.0)
    config = replace(_make_config(tmp_path), asr_model="small")

    with pytest.raises(SetupError, match="large-v3"):
        transcribe_media(
            config, extractor, tmp_path / "ep.mkv", language="yue", probe_duration=lambda p: probed.append(p) or 20.0
        )

    assert probed == []
    assert extractor.full_calls == []
    assert extractor.window_calls == []
    assert record == []


@pytest.mark.parametrize(
    ("model", "language", "forwarded"),
    [
        ("small", "ja", None),  # ja pin: the historical call shape, no language kwarg
        ("large-v3", "ja", None),
        ("large-v3", "yue", "yue"),  # large-v3 has <|yue|>: Cantonese decodes as itself
        ("small", "zh", "zh"),
    ],
)
def test_supported_language_reaches_the_transcriber_unchanged(tmp_path, monkeypatch, model, language, forwarded):
    import anki_miner.services.asr.transcriber as t

    seen: list = []

    def fake(audio, **kwargs):
        seen.append(kwargs)
        return [(0.0, 1.0, "a")]

    monkeypatch.setattr(t, "transcribe", fake)
    config = replace(_make_config(tmp_path), asr_model=model)
    result = transcribe_media(
        config, _FakeExtractor(total_s=5.0), tmp_path / "ep.mkv", language=language, probe_duration=lambda p: 5.0
    )

    assert result.status is LongAudioStatus.OK
    assert len(seen) == 1
    if forwarded is None:
        assert "language" not in seen[0]
    else:
        assert seen[0]["language"] == forwarded


def test_long_track_is_windowed_cut_at_silence_and_offset(tmp_path, monkeypatch):
    record: list = []
    _patch_transcribe(monkeypatch, record=record)
    total = 2.5 * W  # 75 s → 3 windows
    extractor = _FakeExtractor(total_s=total, quiet_at_in_window=W + 1.0)
    result = transcribe_media(_make_config(tmp_path), extractor, tmp_path / "book.m4b", probe_duration=lambda p: total)

    assert result.status is LongAudioStatus.OK
    starts = [s for s, _ in extractor.window_calls]
    assert starts[0] == 0.0
    # each cut landed on the silent frame 1 s past the nominal edge (band is ±S)
    assert starts[1] == pytest.approx(W + 1.0, abs=0.01)
    assert starts[2] == pytest.approx(2 * (W + 1.0), abs=0.01)
    assert len(extractor.window_calls) == 3
    # every non-final window asked for the search margin
    assert extractor.window_calls[0][1] == W + S
    # transcript of window 2 is offset by its start
    assert result.segments[2][0] == pytest.approx(starts[1], abs=0.01)
    assert result.segments[-1][1] == pytest.approx(total, abs=0.5)
    assert len(result.segments) == 6


@pytest.mark.parametrize(("total", "expected"), [(20.0, {True}), (2.5 * W, {False})])
def test_only_an_unwindowed_track_counts_as_a_whole_file(tmp_path, monkeypatch, total, expected):
    """A window without speech must not lose its lines: another window can hold speech."""
    import anki_miner.services.asr.transcriber as t

    seen: set[bool] = set()

    def fake(audio, *, whole_file=True, **kwargs):
        seen.add(whole_file)
        return []

    monkeypatch.setattr(t, "transcribe", fake)
    extractor = _FakeExtractor(total_s=total)
    transcribe_media(_make_config(tmp_path), extractor, tmp_path / "x.m4b", probe_duration=lambda p: total)
    assert seen == expected


def test_windows_share_one_model_session_and_report_progress(tmp_path, monkeypatch):
    record: list = []
    _patch_transcribe(monkeypatch, record=record)
    total = 2.5 * W  # 75 s → 3 windows
    extractor = _FakeExtractor(total_s=total)
    session = object()
    fractions: list[float] = []
    stages: list[str] = []
    transcribe_media(
        _make_config(tmp_path),
        extractor,
        tmp_path / "book.m4b",
        probe_duration=lambda p: total,
        ct2_model_session=session,  # type: ignore[arg-type]
        progress_cb=fractions.append,
        on_extract_start=lambda: stages.append("extract"),
        on_transcribe_start=lambda: stages.append("transcribe"),
    )
    assert all(entry[2] is session for entry in record)
    assert stages == ["extract", "transcribe"]  # each fires ONCE, before the first window
    assert fractions == sorted(fractions) and fractions[-1] == 1.0


def test_overstated_container_duration_ends_on_the_short_window(tmp_path, monkeypatch):
    """ffprobe's format=duration can exceed the audio (MKV with longer video, padded m4b).

    The window that comes back short is the last one: it is transcribed whole
    and the loop stops — never a request past EOF, never EXTRACTION_FAILED.
    """
    record: list = []
    _patch_transcribe(monkeypatch, record=record)
    real = 1.5 * W  # 45 s of audio
    claimed = real + 20.0  # container says 65 s
    extractor = _FakeExtractor(total_s=real)
    result = transcribe_media(
        _make_config(tmp_path), extractor, tmp_path / "book.mkv", probe_duration=lambda p: claimed
    )

    assert result.status is LongAudioStatus.OK
    assert len(extractor.window_calls) == 2
    assert result.segments[-1][1] == pytest.approx(real, abs=0.5)


def test_understated_container_duration_is_transcribed_to_the_real_end(tmp_path, monkeypatch):
    """B4-001: ffprobe can also UNDERstate the audio (cat-joined VBR mp3 parts
    keep the first part's Xing header). The probe only picks the windowed path;
    the audio itself says where it ends, as on the whole-file path."""
    record: list = []
    _patch_transcribe(monkeypatch, record=record)
    real = 50.0
    extractor = _FakeExtractor(total_s=real)
    result = transcribe_media(_make_config(tmp_path), extractor, tmp_path / "book.mp3", probe_duration=lambda p: 33.0)

    assert result.status is LongAudioStatus.OK
    assert result.segments[-1][1] == pytest.approx(real, abs=0.01)
    assert sum(seconds for _n, seconds, _session in record) == pytest.approx(real, abs=0.01)


def test_audio_just_past_one_window_is_transcribed_to_its_end(tmp_path, monkeypatch):
    record: list = []
    _patch_transcribe(monkeypatch, record=record)
    total = W + S + 0.4  # just past the windowing threshold, 0.4 s past the first full window
    extractor = _FakeExtractor(total_s=total, quiet_at_in_window=W)
    result = transcribe_media(_make_config(tmp_path), extractor, tmp_path / "book.m4b", probe_duration=lambda p: total)
    assert result.status is LongAudioStatus.OK
    assert extractor.window_calls == [(0.0, W + S), (pytest.approx(W, abs=0.01), W + S)]
    assert result.segments[-1][1] == pytest.approx(total, abs=0.01)


def test_window_extraction_failure_is_reported(tmp_path, monkeypatch):
    _patch_transcribe(monkeypatch, record=[])
    total = 2.5 * W  # 75 s → 3 windows
    extractor = _FakeExtractor(total_s=total, fail_window=1)
    result = transcribe_media(_make_config(tmp_path), extractor, tmp_path / "book.m4b", probe_duration=lambda p: total)
    assert result.status is LongAudioStatus.EXTRACTION_FAILED
    assert result.segments == []


def test_cancel_between_windows_is_reported(tmp_path, monkeypatch):
    event = threading.Event()
    import anki_miner.services.asr.transcriber as t

    def fake(audio, *, duration_s, progress_cb=None, cancel_event=None, **kwargs):
        cancel_event.set()
        return [(0.0, 1.0, "a")]

    monkeypatch.setattr(t, "transcribe", fake)
    total = 2.5 * W  # 75 s → 3 windows
    extractor = _FakeExtractor(total_s=total)
    result = transcribe_media(
        _make_config(tmp_path), extractor, tmp_path / "book.m4b", probe_duration=lambda p: total, cancel_event=event
    )
    assert result.status is LongAudioStatus.CANCELLED
    assert len(extractor.window_calls) == 1


def test_temp_wavs_are_removed(tmp_path, monkeypatch):
    _patch_transcribe(monkeypatch, record=[])
    total = 2.5 * W  # 75 s → 3 windows
    config = _make_config(tmp_path)
    transcribe_media(config, _FakeExtractor(total_s=total), tmp_path / "book.m4b", probe_duration=lambda p: total)
    assert list(config.media_temp_folder.glob("asr_*.wav")) == []


def test_default_probe_uses_the_resolved_ffprobe(tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(long_audio, "resolve_ffprobe", lambda config: "/opt/ffprobe")

    def fake_probe(path, ffprobe_cmd="ffprobe"):
        seen["cmd"] = ffprobe_cmd
        return None  # "unknown" → whole-file path; a str here would blow up the `>` comparison

    monkeypatch.setattr(long_audio, "get_media_duration_seconds", fake_probe)
    _patch_transcribe(monkeypatch, record=[])
    transcribe_media(_make_config(tmp_path), _FakeExtractor(total_s=5.0), tmp_path / "x.mp3")
    assert seen["cmd"] == "/opt/ffprobe"


# --- F-12 transcript cache ----------------------------------------------------


@pytest.fixture
def cache_dir(tmp_path, monkeypatch) -> Path:
    from anki_miner.services.asr import transcript_cache

    folder = tmp_path / "transcripts"
    monkeypatch.setattr(transcript_cache, "cache_root", lambda: folder)
    return folder


def _real_media(tmp_path: Path) -> Path:
    media = tmp_path / "book.m4b"
    media.write_bytes(b"not really audio" * 64)
    return media


def test_a_second_run_on_the_same_file_reuses_the_saved_transcript(tmp_path, monkeypatch, cache_dir):
    record: list = []
    _patch_transcribe(monkeypatch, record=record)
    media = _real_media(tmp_path)
    first_extractor = _FakeExtractor(total_s=20.0)
    first = transcribe_media(
        _make_config(tmp_path), first_extractor, media, probe_duration=lambda p: 20.0, use_cache=True
    )
    assert first.status is LongAudioStatus.OK and len(record) == 1

    again = _FakeExtractor(total_s=20.0)
    hits: list[str] = []
    fractions: list[float] = []
    second = transcribe_media(
        _make_config(tmp_path),
        again,
        media,
        probe_duration=lambda p: pytest.fail("a cache hit never probes"),
        use_cache=True,
        on_cache_hit=lambda: hits.append("hit"),
        progress_cb=fractions.append,
        on_extract_start=lambda: pytest.fail("a cache hit never extracts"),
    )

    assert second.status is LongAudioStatus.OK
    assert second.segments == first.segments
    assert again.full_calls == [] and again.window_calls == []
    assert len(record) == 1  # the transcriber ran once
    assert hits == ["hit"] and fractions == [1.0]


def test_a_cancel_set_before_a_cache_hit_still_cancels(tmp_path, monkeypatch, cache_dir):
    """A run cancelled before it starts (the API's queued cancel) is cancelled, saved transcript or not."""
    _patch_transcribe(monkeypatch, record=[])
    media = _real_media(tmp_path)
    transcribe_media(
        _make_config(tmp_path), _FakeExtractor(total_s=20.0), media, probe_duration=lambda p: 20.0, use_cache=True
    )
    cancel = threading.Event()
    cancel.set()
    result = transcribe_media(
        _make_config(tmp_path),
        _FakeExtractor(total_s=20.0),
        media,
        use_cache=True,
        cancel_event=cancel,
        on_cache_hit=lambda: pytest.fail("a cancelled run reads no transcript"),
    )
    assert result.status is LongAudioStatus.CANCELLED


def test_without_use_cache_nothing_is_read_or_saved(tmp_path, monkeypatch, cache_dir):
    record: list = []
    _patch_transcribe(monkeypatch, record=record)
    media = _real_media(tmp_path)
    for _ in range(2):
        transcribe_media(_make_config(tmp_path), _FakeExtractor(total_s=20.0), media, probe_duration=lambda p: 20.0)

    assert len(record) == 2
    assert not cache_dir.exists()


def test_a_language_switch_transcribes_again(tmp_path, monkeypatch, cache_dir):
    """Review Focus 5: a ja transcript is never served to a zh run of the same file."""
    record: list = []
    _patch_transcribe(monkeypatch, record=record)
    media = _real_media(tmp_path)
    config = replace(_make_config(tmp_path), asr_model="large-v3")
    transcribe_media(config, _FakeExtractor(total_s=20.0), media, probe_duration=lambda p: 20.0, use_cache=True)
    transcribe_media(
        config, _FakeExtractor(total_s=20.0), media, probe_duration=lambda p: 20.0, use_cache=True, language="zh"
    )

    assert len(record) == 2
    assert len(list(cache_dir.iterdir())) == 2


def test_a_transcript_made_without_silence_removal_is_redone_once_it_is_installed(tmp_path, monkeypatch, cache_dir):
    """The first run had no speech mask, so its cues can hold music garbage the installed pack would drop."""
    from anki_miner.services.asr import transcriber

    media = _real_media(tmp_path)
    calls: list = []
    _patch_transcribe(monkeypatch, record=calls)

    def _run() -> None:
        transcribe_media(
            _make_config(tmp_path),
            _FakeExtractor(total_s=20.0),
            media,
            probe_duration=lambda p: 20.0,
            use_cache=True,
        )

    monkeypatch.setattr(transcriber, "vad_available", lambda onnx_pack_root=None: False)
    _run()
    _run()
    assert len(calls) == 1  # still not installed: the saved transcript is as good as it gets

    monkeypatch.setattr(transcriber, "vad_available", lambda onnx_pack_root=None: True)
    _run()
    assert len(calls) == 2
    _run()
    assert len(calls) == 2  # the entry made with the mask is reused


def test_an_empty_or_cancelled_transcript_is_not_saved(tmp_path, monkeypatch, cache_dir):
    record: list = []
    _patch_transcribe(monkeypatch, record=record, per_window=lambda d: [])
    media = _real_media(tmp_path)
    result = transcribe_media(
        _make_config(tmp_path), _FakeExtractor(total_s=20.0), media, probe_duration=lambda p: 20.0, use_cache=True
    )
    assert result.status is LongAudioStatus.OK and result.segments == []

    cancel = threading.Event()
    cancel.set()
    cancelled = transcribe_media(
        _make_config(tmp_path),
        _FakeExtractor(total_s=20.0),
        media,
        probe_duration=lambda p: 20.0,
        use_cache=True,
        cancel_event=cancel,
    )
    assert cancelled.status is LongAudioStatus.CANCELLED
    assert not cache_dir.exists() or list(cache_dir.iterdir()) == []


# --- MS-21 sentence rules ---


def test_sentence_rules_reach_the_transcriber_only_when_given(tmp_path, monkeypatch):
    import anki_miner.services.asr.transcriber as t
    from anki_miner.languages.registry import get_profile

    seen: list[dict] = []

    def fake(audio, **kwargs):
        seen.append(kwargs)
        return [(0.0, 1.0, "a")]

    monkeypatch.setattr(t, "transcribe", fake)
    rules = get_profile("es").sentence_rules
    transcribe_media(
        _make_config(tmp_path), _FakeExtractor(total_s=5.0), tmp_path / "a.mkv", probe_duration=lambda p: 5.0
    )
    transcribe_media(
        _make_config(tmp_path),
        _FakeExtractor(total_s=5.0),
        tmp_path / "b.mkv",
        probe_duration=lambda p: 5.0,
        sentence_rules=rules,
    )

    assert "sentence_rules" not in seen[0]
    assert seen[1]["sentence_rules"] is rules
