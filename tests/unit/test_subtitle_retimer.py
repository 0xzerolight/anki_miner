"""Tests for the retime orchestrator (engines and reference resolution mocked).

Engine internals are covered by test_alass_engine / test_ffsubsync_engine;
here the engines are fakes that write real subtitle files, so the chain,
cleaning round-trip, validation gate, commit/backup, and keep-original
guarantee are exercised on real file contents.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pysubs2
import pytest

from anki_miner.exceptions.subtitle import AlassNotFoundError
from anki_miner.services.retime_reference import RetimeReference
from anki_miner.services.subtitle_retimer import (
    TMP_SUBDIR_NAME,
    no_audio_reason,
    no_fit_reason,
    no_lines_reason,
    retime_subtitle,
)
from anki_miner.services.sync_engines import SyncResult
from anki_miner.utils.file_pairing import FilePairMatcher

_FFS = "anki_miner.services.subtitle_retimer.sync_with_ffsubsync"
_ALASS = "anki_miner.services.subtitle_retimer.sync_with_alass"
_REF = "anki_miner.services.subtitle_retimer.resolve_reference"
_DUR = "anki_miner.services.subtitle_retimer.get_media_duration_seconds"
_NO_AUDIO = "anki_miner.services.subtitle_retimer.has_no_audio"
_FFPROBE = "anki_miner.services.subtitle_retimer.resolve_ffprobe"


def _write_sub(path: Path, starts: list[int], texts: list[str] | None = None) -> Path:
    subs = pysubs2.SSAFile()
    for i, start in enumerate(starts):
        text = texts[i] if texts else f"せりふ {i}"
        subs.events.append(pysubs2.SSAEvent(start=start, end=start + 1000, text=text))
    subs.save(str(path), encoding="utf-8")
    return path


def _starts(count: int = 14) -> list[int]:
    return [2000 + i * 3000 for i in range(count)]


def _fake_engine(shift_ms: int = 1500, *, ok: bool = True, engine: str = "fake"):
    """An engine stand-in that writes a uniformly shifted copy of its input."""

    def _run(config: Any, reference: Path, in_sub: Path, out: Path, **kwargs: Any) -> SyncResult:
        if not ok:
            return SyncResult(ok=False, engine=engine, detail="engine failed")
        subs = pysubs2.load(str(in_sub))
        for event in subs.events:
            event.start += shift_ms
            event.end += shift_ms
        subs.save(str(out), encoding="utf-8")
        return SyncResult(ok=True, engine=engine)

    return _run


@pytest.fixture()
def video(tmp_path: Path) -> Path:
    p = tmp_path / "ep01.mkv"
    p.touch()
    return p


@pytest.fixture()
def in_sub(tmp_path: Path) -> Path:
    return _write_sub(tmp_path / "jp01.srt", _starts())


@pytest.fixture()
def out_sub(tmp_path: Path) -> Path:
    return tmp_path / "ep01.srt"


@pytest.fixture()
def cfg() -> MagicMock:
    return MagicMock()


@pytest.fixture(autouse=True)
def quiet_probes():
    """No reference resolution and no ffprobe duration probe by default."""
    with (
        patch(_REF, return_value=None),
        patch(_DUR, return_value=None),
        patch(_FFPROBE, return_value="ffprobe"),
        patch(_NO_AUDIO, return_value=False),
    ):
        yield


def _cue_starts(path: Path) -> list[int]:
    return [e.start for e in pysubs2.load(str(path)).events]


class TestEngineChain:
    def test_first_engine_success_writes_and_skips_alass(self, cfg, video, in_sub, out_sub):
        with (
            patch(_FFS, side_effect=_fake_engine(1500, engine="ffsubsync")),
            patch(_ALASS) as mock_alass,
        ):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert outcome
        assert outcome.engine == "ffsubsync"
        assert out_sub.exists()
        assert _cue_starts(out_sub) == [s + 1500 for s in _starts()]
        mock_alass.assert_not_called()
        assert outcome.attempts == ("ffsubsync: accepted",)

    def test_invalid_first_result_falls_back_to_alass(self, cfg, video, in_sub, out_sub):
        with (
            patch(_FFS, side_effect=_fake_engine(30 * 60 * 1000, engine="ffsubsync")),
            patch(_ALASS, side_effect=_fake_engine(1500, engine="alass")),
        ):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert outcome
        assert outcome.engine == "alass"
        assert _cue_starts(out_sub) == [s + 1500 for s in _starts()]
        assert len(outcome.attempts) == 2
        assert "max cue shift" in outcome.attempts[0]

    def test_third_attempt_runs_alass_no_split(self, cfg, video, in_sub, out_sub):
        alass_calls: list[dict[str, Any]] = []

        def _alass(config, reference, sub, out, **kwargs):
            alass_calls.append(kwargs)
            if not kwargs.get("no_split"):
                return SyncResult(ok=False, engine="alass", detail="split failed")
            return _fake_engine(700, engine="alass (single offset)")(config, reference, sub, out, **kwargs)

        with (
            patch(_FFS, side_effect=_fake_engine(ok=False, engine="ffsubsync")),
            patch(_ALASS, side_effect=_alass),
        ):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert outcome
        assert [call.get("no_split") for call in alass_calls] == [False, True]
        assert _cue_starts(out_sub) == [s + 700 for s in _starts()]

    def test_fourth_attempt_runs_ffsubsync_no_split(self, cfg, video, in_sub, out_sub):
        ffs_calls: list[dict[str, Any]] = []

        def _ffs(config, reference, sub, out, **kwargs):
            ffs_calls.append(kwargs)
            if kwargs.get("split_mode", True):
                return SyncResult(ok=False, engine="ffsubsync", detail="split failed")
            return _fake_engine(400, engine="ffsubsync")(config, reference, sub, out, **kwargs)

        with (
            patch(_FFS, side_effect=_ffs),
            patch(_ALASS, side_effect=_fake_engine(ok=False, engine="alass")),
        ):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert outcome
        assert outcome.attempts[-1].startswith("ffsubsync (single offset)")
        assert [call.get("split_mode", True) for call in ffs_calls] == [True, False]
        assert _cue_starts(out_sub) == [s + 400 for s in _starts()]

    @pytest.mark.parametrize(("kwargs", "expected"), [({}, True), ({"fix_framerate": False}, False)])
    def test_fix_framerate_reaches_both_ffsubsync_runs(self, cfg, video, in_sub, out_sub, kwargs, expected):
        ffs_calls: list[dict[str, Any]] = []

        def _ffs(config, reference, sub, out, **kw):
            ffs_calls.append(kw)
            return SyncResult(ok=False, engine="ffsubsync", detail="failed")

        with (
            patch(_FFS, side_effect=_ffs),
            patch(_ALASS, side_effect=_fake_engine(ok=False, engine="alass")),
        ):
            retime_subtitle(cfg, video, in_sub, out_sub, **kwargs)

        assert [call["fix_framerate"] for call in ffs_calls] == [expected, expected]

    def test_all_engines_fail_keeps_original(self, cfg, video, in_sub, out_sub):
        before = in_sub.read_bytes()
        with (
            patch(_FFS, side_effect=_fake_engine(ok=False, engine="ffsubsync")),
            patch(_ALASS, side_effect=_fake_engine(ok=False, engine="alass")),
        ):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert not outcome
        assert outcome.reason == no_fit_reason()
        assert not out_sub.exists()
        assert in_sub.read_bytes() == before
        assert len(outcome.attempts) == 4
        assert [a.split(":", 1)[0] for a in outcome.attempts] == [
            "ffsubsync",
            "alass",
            "alass (single offset)",
            "ffsubsync (single offset)",
        ]

    def test_all_candidates_rejected_by_validator_keeps_original_bytes(self, cfg, video, in_sub, out_sub):
        """Every engine can report success (``ok=True``) and still lose every
        candidate to the validator -- an aligner that locks onto the wrong
        optimum exits 0 and writes a syntactically valid file. The
        keep-original guarantee has to hold on THIS path too, not only when
        an engine itself reports failure
        (``test_all_engines_fail_keeps_original`` above)."""
        before = in_sub.read_bytes()
        # Shift far past the validator's 5-minute max-shift bound: every
        # engine "succeeds" but every real candidate file gets rejected.
        huge_shift = _fake_engine(30 * 60 * 1000, ok=True, engine="huge-shift")
        with patch(_FFS, side_effect=huge_shift), patch(_ALASS, side_effect=huge_shift):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert not outcome
        assert outcome.reason == no_fit_reason()
        assert not out_sub.exists()
        assert in_sub.read_bytes() == before
        assert len(outcome.attempts) == 4
        assert all("max cue shift" in a for a in outcome.attempts)

    def test_all_candidates_rejected_by_validator_in_place_leaves_input_untouched(self, cfg, video, in_sub):
        """Degenerate variant: a caller that hands the input in as *out_sub*
        (the GUI worker never does -- it appends ``_retimed``). A wrongly
        "successful" candidate on every engine must still never reach
        ``os.replace``, so the input comes out byte-identical."""
        before = in_sub.read_bytes()
        huge_shift = _fake_engine(30 * 60 * 1000, ok=True, engine="huge-shift")
        with patch(_FFS, side_effect=huge_shift), patch(_ALASS, side_effect=huge_shift):
            outcome = retime_subtitle(cfg, video, in_sub, in_sub)

        assert not outcome
        assert in_sub.read_bytes() == before

    def test_missing_alass_skips_remaining_alass_attempts(self, cfg, video, in_sub, out_sub):
        alass_calls: list[Any] = []

        def _alass(*args: Any, **kwargs: Any) -> SyncResult:
            alass_calls.append(args)
            raise AlassNotFoundError("not installed")

        with (
            patch(_FFS, side_effect=_fake_engine(ok=False, engine="ffsubsync")),
            patch(_ALASS, side_effect=_alass),
        ):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert not outcome
        assert len(alass_calls) == 1
        assert any("not installed" in a for a in outcome.attempts)
        assert [a.split(":", 1)[0] for a in outcome.attempts] == [
            "ffsubsync",
            "alass",
            "ffsubsync (single offset)",
        ]

    def test_sub_reference_forwarded_to_alass(self, cfg, video, in_sub, out_sub, tmp_path):
        reference = _write_sub(tmp_path / "ref.srt", _starts())
        captured: list[dict[str, Any]] = []

        def _alass(config, ref, sub, out, **kwargs):
            captured.append(kwargs)
            return _fake_engine(500, engine="alass")(config, ref, sub, out, **kwargs)

        with (
            patch(_REF, return_value=RetimeReference(path=reference, kind="subtitle", temp=None, label="eng")),
            patch(_FFS, side_effect=_fake_engine(ok=False, engine="ffsubsync")),
            patch(_ALASS, side_effect=_alass),
        ):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert outcome
        assert captured[0]["sub_reference"] is True
        assert outcome.reference_label == "eng"


class TestCleaningRoundTrip:
    def test_engine_sees_dialogue_only_output_keeps_all_lines(self, cfg, video, tmp_path, out_sub):
        starts = _starts(14)
        texts = [f"せりふ {i}" for i in range(14)]
        # Three non-dialogue cues interleaved.
        starts = [*starts[:5], 15_500, *starts[5:10], 30_500, *starts[10:], 44_000]
        texts = [*texts[:5], "♪～", *texts[5:10], "（雷鳴）", *texts[10:], "♪♪～"]
        in_sub = _write_sub(tmp_path / "jp01.srt", starts, texts)
        seen_counts: list[int] = []

        def _ffs(config, reference, sub, out, **kwargs):
            seen_counts.append(len(pysubs2.load(str(sub)).events))
            return _fake_engine(1200, engine="ffsubsync")(config, reference, sub, out, **kwargs)

        with patch(_FFS, side_effect=_ffs), patch(_ALASS):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert outcome
        assert seen_counts == [14]  # aligner saw dialogue only
        out_events = pysubs2.load(str(out_sub)).events
        assert len(out_events) == 17  # every original line survived
        assert all(e.start == s + 1200 for e, s in zip(out_events, starts, strict=True))

    def test_vtt_split_scramble_is_rejected_like_srt(self, cfg, video, tmp_path):
        """pysubs2's WebVTT writer sorts cues by start, so the gate must judge the
        mapped cues in the original's order, not a .vtt file re-read after writing."""
        starts = [2000 + i * 3000 for i in range(60)]
        in_sub = tmp_path / "jp01.vtt"
        subs = pysubs2.SSAFile()
        subs.events = [pysubs2.SSAEvent(start=s, end=s + 1000, text=f"せりふ {i}") for i, s in enumerate(starts)]
        subs.save(str(in_sub), format_="vtt")
        out_sub = tmp_path / "jp01_retimed.vtt"

        def _scrambled(config, reference, sub, out, **kwargs):
            synced = pysubs2.load(str(sub))
            for i, event in enumerate(synced.events):
                if i >= 30:
                    event.start -= 20_000
                    event.end -= 20_000
            synced.save(str(out), encoding="utf-8")
            return SyncResult(ok=True, engine="ffsubsync", block_shifts_seconds=(0.0, -20.0))

        with patch(_FFS, side_effect=_scrambled), patch(_ALASS, side_effect=_fake_engine(1000, engine="alass")):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert outcome.attempts[0] == "ffsubsync: cue order scrambled by divergent block shifts"
        assert outcome.engine == "alass"
        assert _cue_starts(out_sub) == [s + 1000 for s in starts]

    def test_song_lines_in_the_gap_do_not_reject_a_split_fit(self, cfg, video, tmp_path):
        """The shift changes during the opening: the song lines the engine never saw
        take their neighbours' shifts and cross, which says nothing about the fit."""
        dialogue = [2000 + i * 4000 for i in range(15)] + [160_000 + i * 4000 for i in range(15)]
        songs = [60_000 + i * 3000 for i in range(30)]
        subs = pysubs2.SSAFile()
        subs.styles["OP"] = pysubs2.SSAStyle()
        for style, starts in (("Default", dialogue), ("OP", songs)):
            subs.events += [
                pysubs2.SSAEvent(start=s, end=s + 1000, text=f"せりふ {i}", style=style) for i, s in enumerate(starts)
            ]
        in_sub = tmp_path / "jp01.ass"
        subs.save(str(in_sub), encoding="utf-8")
        out_sub = tmp_path / "jp01_retimed.ass"

        def _split(config, reference, sub, out, **kwargs):
            synced = pysubs2.load(str(sub))
            assert len(synced.events) == len(dialogue)
            for event in synced.events[15:]:
                event.start -= 10_000
                event.end -= 10_000
            synced.save(str(out), encoding="utf-8")
            return SyncResult(ok=True, engine="ffsubsync")

        with patch(_FFS, side_effect=_split), patch(_ALASS, side_effect=_fake_engine(-10_000, engine="alass")):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert outcome.attempts == ("ffsubsync: accepted",)
        assert _cue_starts(out_sub)[:30] == dialogue[:15] + [s - 10_000 for s in dialogue[15:]]

    def test_a_short_file_keeps_a_line_ffsubsync_clipped_to_ten_seconds(self, cfg, video, tmp_path):
        """Too few cues to clean: the engine's output is still mapped back, not committed."""
        in_sub = tmp_path / "jp01.srt"
        subs = pysubs2.SSAFile()
        subs.events = [pysubs2.SSAEvent(start=s, end=s + 1000, text=f"せりふ {i}") for i, s in enumerate(_starts(5))]
        subs.events[2].end = subs.events[2].start + 14_000
        subs.save(str(in_sub), encoding="utf-8")
        out_sub = tmp_path / "jp01_retimed.srt"

        def _ffs(config, reference, sub, out, **kwargs):
            synced = pysubs2.load(str(sub))
            for event in synced.events:
                event.start += 3000
                event.end = min(event.end + 3000, event.start + 10_000)
            synced.save(str(out), encoding="utf-8")
            return SyncResult(ok=True, engine="ffsubsync", offset_seconds=3.0, framerate_scale=1.0)

        with patch(_FFS, side_effect=_ffs), patch(_ALASS):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert outcome
        long_cue = pysubs2.load(str(out_sub)).events[2]
        assert long_cue.start == _starts(5)[2] + 3000
        assert long_cue.end - long_cue.start == 14_000


class TestNothingToAlign:
    def test_a_video_without_audio_fails_without_running_an_engine(self, cfg, video, in_sub, out_sub):
        with patch(_NO_AUDIO, return_value=True), patch(_FFS) as ffs, patch(_ALASS) as alass:
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert not outcome and outcome.reason == no_audio_reason()
        ffs.assert_not_called()
        alass.assert_not_called()
        assert not (out_sub.parent / TMP_SUBDIR_NAME).exists()

    def test_an_embedded_reference_needs_no_audio(self, cfg, video, in_sub, out_sub, tmp_path):
        reference = RetimeReference(
            path=_write_sub(tmp_path / "ref.srt", _starts()), kind="subtitle", temp=None, label="track 1"
        )
        with (
            patch(_NO_AUDIO, return_value=True),
            patch(_REF, return_value=reference),
            patch(_FFS, side_effect=_fake_engine(1500)),
            patch(_ALASS, side_effect=_fake_engine(1500)),
        ):
            assert retime_subtitle(cfg, video, in_sub, out_sub)

    def test_an_empty_subtitle_fails_without_running_an_engine(self, cfg, video, out_sub, tmp_path):
        empty = tmp_path / "empty.srt"
        empty.touch()
        with patch(_FFS) as ffs, patch(_ALASS) as alass:
            outcome = retime_subtitle(cfg, video, empty, out_sub)

        assert not outcome and outcome.reason == no_lines_reason()
        ffs.assert_not_called()
        alass.assert_not_called()


class TestCommit:
    def test_existing_output_replaced_without_a_backup(self, cfg, video, in_sub, out_sub):
        """The file at *out_sub* is a previous retime of the same pair, so it is
        replaced outright: no ``.bak`` sibling is left behind anywhere."""
        out_sub.write_text("old content", encoding="utf-8")
        with patch(_FFS, side_effect=_fake_engine(1500, engine="ffsubsync")), patch(_ALASS):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert outcome
        assert _cue_starts(out_sub) == [s + 1500 for s in _starts()]
        assert list(out_sub.parent.glob("*.bak")) == []

    def test_input_untouched_by_a_successful_commit(self, cfg, video, in_sub, out_sub):
        """The input keeps its bytes: the pipeline reads it and writes elsewhere."""
        original = in_sub.read_bytes()
        with patch(_FFS, side_effect=_fake_engine(1500, engine="ffsubsync")), patch(_ALASS):
            assert retime_subtitle(cfg, video, in_sub, out_sub)

        assert in_sub.read_bytes() == original

    def test_no_backup_when_output_is_new(self, cfg, video, in_sub, out_sub):
        with patch(_FFS, side_effect=_fake_engine(1500, engine="ffsubsync")), patch(_ALASS):
            assert retime_subtitle(cfg, video, in_sub, out_sub)
        assert list(out_sub.parent.glob("*.bak")) == []

    @pytest.mark.parametrize("succeed", [True, False])
    def test_temps_cleaned_up(self, cfg, video, in_sub, out_sub, tmp_path, succeed):
        engine = _fake_engine(1500, engine="ffsubsync") if succeed else _fake_engine(ok=False, engine="x")
        with (
            patch(_FFS, side_effect=engine),
            patch(_ALASS, side_effect=_fake_engine(ok=False, engine="alass")),
        ):
            retime_subtitle(cfg, video, in_sub, out_sub)

        # Nothing named ".retime-" leaks at the pairing-folder top level...
        leftovers = [p.name for p in tmp_path.iterdir() if ".retime-" in p.name]
        assert leftovers == []
        # ...and the working subdirectory itself is gone (emptied, then rmdir'd).
        assert not (out_sub.parent / TMP_SUBDIR_NAME).exists()


class TestTempFileLocation:
    """Working files must never land in the pairing folder itself.

    A crash-orphaned ``ep01.retime-cand-0.srt`` sitting directly beside the
    real subtitle is a pairable file (real ``.srt`` suffix) that the next
    folder run's episode matcher would consume, shadowing the genuine
    subtitle. Confining temps to a subdirectory keeps them invisible to
    FilePairMatcher's non-recursive folder scan.
    """

    def test_temps_live_under_tmp_subdir(self, cfg, video, in_sub, out_sub):
        seen: list[Path] = []

        def _ffs(config, reference, sub, out, **kwargs):
            seen.append(sub)
            seen.append(out)
            return _fake_engine(1500, engine="ffsubsync")(config, reference, sub, out, **kwargs)

        with patch(_FFS, side_effect=_ffs), patch(_ALASS):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert outcome
        tmp_dir = out_sub.parent / TMP_SUBDIR_NAME
        seen_temps = [p for p in seen if p != in_sub]
        assert seen_temps, "engine should have been handed at least one temp path"
        for p in seen_temps:
            assert p.parent == tmp_dir
            # Engines infer the output format from the suffix, so it must
            # stay a real subtitle extension even while hidden from pairing.
            assert p.suffix in FilePairMatcher.SUBTITLE_EXTENSIONS

    @pytest.mark.parametrize("own_reference", [False, True])
    def test_an_output_name_near_the_name_limit_is_retimed(self, cfg, video, tmp_path, own_reference):
        """The working files' own suffixes must not push a legal long name past NAME_MAX."""
        in_sub = _write_sub(tmp_path / ("あ" * 80 + ".srt"), _starts())
        out_sub = tmp_path / ("あ" * 80 + "_retimed.srt")
        reference = _write_sub(tmp_path / "en.srt", _starts()) if own_reference else None

        with (
            patch(_FFS, side_effect=_fake_engine(1500, engine="ffsubsync")),
            patch(_ALASS, side_effect=_fake_engine(ok=False, engine="alass")),
        ):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub, reference_subtitle=reference)

        assert outcome.attempts == ("ffsubsync: accepted",)
        assert _cue_starts(out_sub) == [s + 1500 for s in _starts()]

    def test_tmp_dir_removed_when_empty_after_run(self, cfg, video, in_sub, out_sub):
        with patch(_FFS, side_effect=_fake_engine(1500, engine="ffsubsync")), patch(_ALASS):
            assert retime_subtitle(cfg, video, in_sub, out_sub)

        assert not (out_sub.parent / TMP_SUBDIR_NAME).exists()

    def test_leftover_temp_not_paired_as_subtitle(self, tmp_path):
        """Documents the hazard the fix removes: an orphaned temp from a
        crashed run must not be pickable as the episode's subtitle."""
        tmp_dir = tmp_path / TMP_SUBDIR_NAME
        tmp_dir.mkdir()
        (tmp_dir / "ep01.retime-cand-0.srt").write_text("orphaned candidate", encoding="utf-8")
        real_sub = tmp_path / "ep01.srt"
        real_sub.write_text("real subtitle", encoding="utf-8")
        video_file = tmp_path / "ep01.mkv"
        video_file.touch()

        pairs = FilePairMatcher.find_pairs_by_episode_number(tmp_path, tmp_path)

        assert len(pairs) == 1
        assert pairs[0].subtitle == real_sub


class TestCancellation:
    def test_pre_set_cancel_runs_no_engine(self, cfg, video, in_sub, out_sub):
        cancel = threading.Event()
        cancel.set()
        with patch(_FFS) as mock_ffs, patch(_ALASS) as mock_alass:
            outcome = retime_subtitle(cfg, video, in_sub, out_sub, cancel_event=cancel)

        assert not outcome
        assert outcome.cancelled
        mock_ffs.assert_not_called()
        mock_alass.assert_not_called()

    def test_a_cancel_during_the_last_engine_is_a_cancel_not_a_failed_fit(self, cfg, video, in_sub, out_sub):
        """The cancel kills the chain's last engine, which then reports a failed run like any other."""
        cancel = threading.Event()
        runs: list[str] = []

        def ffsubsync(*args: Any, **kwargs: Any) -> SyncResult:
            runs.append("ffsubsync")
            if len(runs) == 2:  # ffsubsync (single offset), the last engine
                cancel.set()
            return SyncResult(ok=False, engine="ffsubsync", detail="engine failed")

        with patch(_FFS, side_effect=ffsubsync), patch(_ALASS, side_effect=_fake_engine(ok=False, engine="alass")):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub, cancel_event=cancel)

        assert runs == ["ffsubsync", "ffsubsync"]
        assert outcome.cancelled and not outcome
        assert not out_sub.exists()


def _write_dialogue(path: Path, *, count: int, fmt: str) -> None:
    """Write *count* plain dialogue cues to *path* in *fmt*."""
    subs = pysubs2.SSAFile()
    for i in range(count):
        start = 1000 + i * 2000
        subs.append(pysubs2.SSAEvent(start=start, end=start + 1500, text=f"日本語のテスト{i}を読む"))
    subs.save(str(path), format_=fmt)


class TestAlignmentFormatTranscode:
    """alass reads only SubRip/SSA, so a .vtt is aligned as .srt and mapped back."""

    def test_engines_receive_srt_for_a_vtt_input(self, cfg, video, tmp_path):
        in_sub = tmp_path / "EP01.vtt"
        _write_dialogue(in_sub, count=20, fmt="vtt")
        out_sub = tmp_path / "EP01_retimed.vtt"

        seen: list[Path] = []

        def _spy(config, reference, sub_in, out, **kwargs):
            seen.append(sub_in)
            return _fake_engine(1500, engine="ffsubsync")(config, reference, sub_in, out, **kwargs)

        with patch(_FFS, side_effect=_spy), patch(_ALASS):
            assert retime_subtitle(cfg, video, in_sub, out_sub)

        assert seen, "engine should have been handed an input"
        assert all(path.suffix == ".srt" for path in seen), seen

    def test_committed_output_is_still_vtt(self, cfg, video, tmp_path):
        in_sub = tmp_path / "EP01.vtt"
        _write_dialogue(in_sub, count=20, fmt="vtt")
        out_sub = tmp_path / "EP01_retimed.vtt"

        with patch(_FFS, side_effect=_fake_engine(1500, engine="ffsubsync")), patch(_ALASS):
            assert retime_subtitle(cfg, video, in_sub, out_sub)

        assert pysubs2.load(str(out_sub)).format == "vtt"

    def test_candidate_never_outlives_the_input_format(self, cfg, video, tmp_path):
        """_commit is a bare os.replace, so a .srt candidate must never reach a
        .vtt out_sub -- that would write SRT bytes under a .vtt name."""
        in_sub = tmp_path / "EP01.vtt"
        _write_dialogue(in_sub, count=20, fmt="vtt")
        out_sub = tmp_path / "EP01_retimed.vtt"

        with patch(_FFS, side_effect=_fake_engine(1500, engine="ffsubsync")), patch(_ALASS):
            assert retime_subtitle(cfg, video, in_sub, out_sub)

        assert out_sub.read_text(encoding="utf-8").lstrip().startswith("WEBVTT")

    def test_short_vtt_below_the_clean_floor_still_transcodes(self, cfg, video, tmp_path):
        """Under 10 dialogue cues clean_for_alignment declines; the transcode
        fallback must still keep alass-readable input reaching the engines."""
        in_sub = tmp_path / "EP01.vtt"
        _write_dialogue(in_sub, count=4, fmt="vtt")
        out_sub = tmp_path / "EP01_retimed.vtt"

        seen: list[Path] = []

        def _spy(config, reference, sub_in, out, **kwargs):
            seen.append(sub_in)
            return _fake_engine(1500, engine="ffsubsync")(config, reference, sub_in, out, **kwargs)

        with patch(_FFS, side_effect=_spy), patch(_ALASS):
            retime_subtitle(cfg, video, in_sub, out_sub)

        assert seen and all(path.suffix == ".srt" for path in seen), seen

    def test_srt_input_path_is_unchanged(self, cfg, video, tmp_path):
        """Regression guard: existing formats must take exactly today's path."""
        in_sub = tmp_path / "EP01.srt"
        _write_dialogue(in_sub, count=20, fmt="srt")
        out_sub = tmp_path / "EP01_retimed.srt"

        seen: list[Path] = []

        def _spy(config, reference, sub_in, out, **kwargs):
            seen.append(sub_in)
            return _fake_engine(1500, engine="ffsubsync")(config, reference, sub_in, out, **kwargs)

        with patch(_FFS, side_effect=_spy), patch(_ALASS):
            assert retime_subtitle(cfg, video, in_sub, out_sub)

        assert all(path.suffix == ".srt" for path in seen)
        assert pysubs2.load(str(out_sub)).format == "srt"


class TestEngineSkipLogging:
    def test_missing_alass_logs_a_skip_line(self, cfg, video, in_sub, out_sub, caplog):
        import logging

        def _alass(*args: Any, **kwargs: Any) -> SyncResult:
            raise AlassNotFoundError("alass binary not found: 'alass'.")

        with (
            caplog.at_level(logging.WARNING, logger="anki_miner.services.subtitle_retimer"),
            patch(_FFS, side_effect=_fake_engine(ok=False, engine="ffsubsync")),
            patch(_ALASS, side_effect=_alass),
        ):
            retime_subtitle(cfg, video, in_sub, out_sub)

        line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("Retime engine skipped:"))
        assert "engine=alass" in line
        assert "reason=not_found" in line
        assert "alass binary not found" in line


class TestMiningLanguageEncoding:
    """The retimed file the user keeps is decoded with the mining language's ladder."""

    _SIMPLIFIED = [
        "这是一个测试字幕",
        "我们明天再见面吧",
        "他说的话很有道理",
        "请把门关上好吗",
        "今天的天气真不错",
        "你吃过午饭了没有",
        "这本书我看了三遍",
        "她走得非常快",
        "小心路上的车辆",
        "谢谢你的帮助",
        "我不太明白你的意思",
        "明天早上八点出发",
    ]

    def _write(self, path: Path, lines: list[str], encoding: str) -> Path:
        subs = pysubs2.SSAFile()
        for i, text in enumerate(lines):
            start = 2000 + i * 3000
            subs.events.append(pysubs2.SSAEvent(start=start, end=start + 1000, text=text))
        subs.save(str(path), encoding=encoding)
        return path

    def test_gb18030_input_is_committed_as_chinese(self, video, tmp_path):
        cfg = MagicMock()
        cfg.language = "zh"
        in_sub = self._write(tmp_path / "zh01.srt", self._SIMPLIFIED, "gb18030")
        out_sub = tmp_path / "zh01_retimed.srt"

        with patch(_FFS, side_effect=_fake_engine(1500, engine="ffsubsync")), patch(_ALASS):
            assert retime_subtitle(cfg, video, in_sub, out_sub)

        committed = pysubs2.load(str(out_sub))
        assert [event.text for event in committed] == self._SIMPLIFIED
        assert _cue_starts(out_sub) == [2000 + i * 3000 + 1500 for i in range(len(self._SIMPLIFIED))]


class TestReferenceSubtitleFile:
    """A subtitle file already timed to the video (the API's reference_subtitle) as the reference."""

    def test_the_file_reaches_both_engines_as_a_cleaned_subtitle_reference(self, cfg, video, in_sub, out_sub, tmp_path):
        reference = _write_sub(tmp_path / "en.ass", _starts(), texts=[f"line {i}" for i in range(14)])
        seen: list[tuple[str, Path, list[int], dict[str, Any]]] = []

        def _engine(name: str, ok: bool):
            def run(config, ref, sub, out, **kwargs):
                seen.append((name, ref, _cue_starts(ref), kwargs))
                return _fake_engine(500, ok=ok, engine=name)(config, ref, sub, out, **kwargs)

            return run

        with (
            patch(_REF) as auto,
            patch(_FFS, side_effect=_engine("ffsubsync", ok=False)),
            patch(_ALASS, side_effect=_engine("alass", ok=True)),
        ):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub, reference_subtitle=reference)

        assert outcome and outcome.reference_label == "en.ass"
        auto.assert_not_called()  # the video's own tracks and audio are not consulted
        [(_, ffs_ref, ffs_starts, _), (_, alass_ref, alass_starts, alass_kwargs)] = seen
        assert ffs_ref == alass_ref and ffs_ref.parent.name == TMP_SUBDIR_NAME and ffs_ref.suffix == ".srt"
        assert ffs_starts == alass_starts == _starts()
        assert alass_kwargs["sub_reference"] is True
        assert not ffs_ref.exists() and not (out_sub.parent / TMP_SUBDIR_NAME).exists()
        assert reference.exists() and _cue_starts(reference) == _starts()

    def test_a_reference_with_no_dialogue_fails_without_running_an_engine(self, cfg, video, in_sub, out_sub, tmp_path):
        reference = _write_sub(tmp_path / "signs.srt", [1000, 4000], texts=["♪", "♪♪"])
        with patch(_FFS) as ffs, patch(_ALASS) as alass:
            outcome = retime_subtitle(cfg, video, in_sub, out_sub, reference_subtitle=reference)
        assert not outcome and "no dialogue" in outcome.reason
        ffs.assert_not_called()
        alass.assert_not_called()
        assert not out_sub.exists() and not (out_sub.parent / TMP_SUBDIR_NAME).exists()


class TestWinningShift:
    @pytest.mark.parametrize(
        ("result", "offset", "scale", "shifts"),
        [
            (SyncResult(ok=True, engine="ffsubsync", offset_seconds=-1.84, framerate_scale=1.001), -1.84, 1.001, ()),
            (SyncResult(ok=True, engine="alass", block_shifts_seconds=(1.5, 2.0)), None, None, (1.5, 2.0)),
        ],
    )
    def test_the_winning_engines_shift_is_carried(self, cfg, video, in_sub, out_sub, result, offset, scale, shifts):
        def _run(config, ref, sub, out, **kwargs):
            _fake_engine(1500)(config, ref, sub, out, **kwargs)
            return result

        with patch(_FFS, side_effect=_run), patch(_ALASS, side_effect=_run):
            outcome = retime_subtitle(cfg, video, in_sub, out_sub)

        assert outcome.engine == result.engine
        assert (outcome.offset_seconds, outcome.framerate_scale, outcome.block_shifts_seconds) == (
            offset,
            scale,
            shifts,
        )


class TestSharedWorkFolder:
    """Retimes writing into one folder share its working subfolder (Utilities runs several at once)."""

    @staticmethod
    def _race(cfg: Any, tmp_path: Path, out_b: Path) -> tuple[dict[str, object], Path]:
        """B makes the working folder and stops before its first write; A runs start to finish; then B goes on."""
        video_a, video_b = tmp_path / "ep01.mkv", tmp_path / "ep02.mkv"
        video_a.touch()
        video_b.touch()
        sub_a = _write_sub(tmp_path / "jp01.srt", _starts())
        sub_b = _write_sub(tmp_path / "jp02.srt", _starts())
        out_a = tmp_path / "jp01_retimed.srt"
        b_entered, a_done = threading.Event(), threading.Event()
        results: dict[str, object] = {}

        def duration(video: Path, _ffprobe: str) -> None:
            if video == video_b:
                # The duration probe is B's first step after making the folder.
                b_entered.set()
                assert a_done.wait(10)
            return None

        def run_b() -> None:
            try:
                results["b"] = retime_subtitle(cfg, video_b, sub_b, out_b)
            except Exception as exc:  # noqa: BLE001 - reported by the assertion below
                results["b"] = exc

        with (
            patch(_DUR, side_effect=duration),
            patch(_FFS, side_effect=_fake_engine(1500, engine="ffsubsync")),
            patch(_ALASS),
        ):
            thread = threading.Thread(target=run_b)
            thread.start()
            assert b_entered.wait(10)
            assert (tmp_path / TMP_SUBDIR_NAME).is_dir()
            results["a"] = retime_subtitle(cfg, video_a, sub_a, out_a)
            # A left, B is still inside: the folder stays.
            assert (tmp_path / TMP_SUBDIR_NAME).is_dir()
            a_done.set()
            thread.join(10)
        assert not thread.is_alive()
        return results, out_a

    def test_the_first_to_finish_leaves_the_folder_to_the_other(self, cfg, tmp_path):
        out_b = tmp_path / "jp02_retimed.srt"

        results, out_a = self._race(cfg, tmp_path, out_b)

        assert [getattr(results[k], "ok", results[k]) for k in "ab"] == [True, True]
        assert out_a.is_file() and out_b.is_file()
        # The last one out removed it.
        assert not (tmp_path / TMP_SUBDIR_NAME).exists()

    def test_two_spellings_of_one_folder_share_one_count(self, cfg, tmp_path):
        link = tmp_path / "link"
        link.symlink_to(tmp_path, target_is_directory=True)
        out_b = link / "jp02_retimed.srt"

        results, out_a = self._race(cfg, tmp_path, out_b)

        assert [getattr(results[k], "ok", results[k]) for k in "ab"] == [True, True]
        assert out_a.is_file() and (tmp_path / "jp02_retimed.srt").is_file()
        assert not (tmp_path / TMP_SUBDIR_NAME).exists()
