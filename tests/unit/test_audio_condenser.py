"""Unit tests for :mod:`anki_miner.services.audio_condenser`.

Part 1 covers the pure interval-math + subtitle-I/O functions (no ffmpeg, no Qt,
no MeCab; all times integer milliseconds). Part 2 covers ``AudioCondenserService``
ffmpeg orchestration — subprocess is faked (no real ffmpeg is ever invoked; that
is validated later at E2E).
"""

from __future__ import annotations

import logging
import math
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pysubs2
import pytest

from anki_miner.services import audio_condenser
from anki_miner.services.audio_condenser import (
    AudioCondenserService,
    CondensedPart,
    CondenseResult,
    CondenseStatus,
    EncoderUnavailableError,
    FfmpegStepFailure,
    _concat_list,
    _resolve_subtitle_source,
    build_periods,
    build_trim_concat_graph,
    condense_one,
    filter_lines,
    load_subtitle_events,
    map_events_to_condensed,
    merge_condensed,
    shift_events,
    write_condensed_lrc,
    write_condensed_srt,
)
from anki_miner.services.audio_tagger import TaggingError, TrackMetadata
from anki_miner.utils.audio_track_detector import SubtitleStream

# ---------------------------------------------------------------------------
# shift_events
# ---------------------------------------------------------------------------


def test_shift_events_positive_offset():
    events = [(1000, 2000, "a"), (3000, 4000, "b")]
    assert shift_events(events, 500) == [(1500, 2500, "a"), (3500, 4500, "b")]


def test_shift_events_negative_offset_allows_negative_times():
    events = [(200, 1000, "a")]
    assert shift_events(events, -500) == [(-300, 500, "a")]


def test_shift_events_zero_offset_is_identity():
    events = [(0, 100, "x")]
    assert shift_events(events, 0) == events


# ---------------------------------------------------------------------------
# build_periods — merges + padding floor
# ---------------------------------------------------------------------------


def test_build_periods_overlapping_merge():
    events = [(0, 1000, "a"), (500, 1500, "b")]
    assert build_periods(events, 0) == [(0, 1500)]


def test_build_periods_adjacent_merge():
    events = [(0, 1000, "a"), (1000, 2000, "b")]
    assert build_periods(events, 0) == [(0, 2000)]


def test_build_periods_nested_merge():
    events = [(0, 3000, "outer"), (1000, 2000, "inner")]
    assert build_periods(events, 0) == [(0, 3000)]


def test_build_periods_disjoint_kept_separate():
    events = [(0, 1000, "a"), (2000, 3000, "b")]
    assert build_periods(events, 0) == [(0, 1000), (2000, 3000)]


def test_build_periods_unsorted_input_is_sorted():
    events = [(2000, 3000, "b"), (0, 1000, "a")]
    assert build_periods(events, 0) == [(0, 1000), (2000, 3000)]


def test_build_periods_padding_expands_and_merges():
    # Two cues 500ms apart become adjacent once padded by 300 each.
    events = [(0, 1000, "a"), (1500, 2000, "b")]
    assert build_periods(events, 300) == [(0, 2300)]


def test_build_periods_near_zero_cue_floors_at_zero_after_padding():
    # Regression for the pad-after-clamp bug: pad first, THEN floor at 0.
    events = [(100, 500, "a")]
    periods = build_periods(events, 500)
    assert periods == [(0, 1000)]
    assert periods[0][0] == 0  # never negative


def test_build_periods_trailing_pad_not_stripped_from_last_period():
    # D3: unlike the original condenser we keep the trailing pad.
    events = [(1000, 2000, "a")]
    assert build_periods(events, 250) == [(750, 2250)]


def test_build_periods_empty_events():
    assert build_periods([], 500) == []


def test_build_periods_drops_cue_shifted_fully_before_zero():
    # Regression: a cue whose padded end is <= 0 must NOT emit an inverted
    # (0, negative) period, which would drive the condensed offset accumulator
    # negative and map every later cue to negative timestamps.
    raw = [(100, 500, "early"), (3000, 4000, "later")]
    shifted = shift_events(raw, -2000)
    periods = build_periods(shifted, 500)
    # "early" (shifted to -1900..-1500, padded end -1000) is dropped; only the
    # non-inverted "later" period survives.
    assert periods == [(500, 2500)]
    assert all(start < end for start, end in periods)

    out = map_events_to_condensed(shifted, periods)
    # One 1000ms-duration condensed cue for "later"; leading pad becomes silence
    # ahead of it, so it lands at (500, 1500). Crucially: no negative timestamp.
    assert out == [(500, 1500, "later")]
    for start, end, _t in out:
        assert start >= 0
        assert end >= 0
        assert start < end


# ---------------------------------------------------------------------------
# filter_lines
# ---------------------------------------------------------------------------


def test_filter_lines_strips_markup():
    events = [(0, 1000, r"{\pos(1,2)}Hello\Nthere <b>bold</b>")]
    out = filter_lines(events, "")
    assert out == [(0, 1000, "Hello there bold")]


@pytest.mark.parametrize(
    "text",
    ["(aside)", "（独り言）", "[SFX cue]", "{stage note}"],
)
def test_filter_lines_drops_all_four_bracket_pairs(text):
    events = [(0, 1000, text)]
    assert filter_lines(events, "") == []


def test_filter_lines_keeps_partially_bracketed_line():
    events = [(0, 1000, "hello (world)")]
    assert filter_lines(events, "") == [(0, 1000, "hello (world)")]


def test_filter_lines_keeps_dialogue_between_two_bracket_captions():
    """A line that opens and closes with brackets but has dialogue between two
    separate SFX spans is kept (only ONE balanced span is a whole-line aside)."""
    events = [(0, 1000, "（拍手）だが断る（ため息）")]
    assert filter_lines(events, "") == [(0, 1000, "（拍手）だが断る（ため息）")]


@pytest.mark.parametrize("text", ["（拍手）", "（笑い声だけ）"])
def test_filter_lines_still_drops_single_bracket_span(text):
    assert filter_lines([(0, 1000, text)], "") == []


def test_filter_lines_music_note_only_line_dropped():
    events = [(0, 1000, "♪")]
    assert filter_lines(events, "♪♫♬") == []


def test_filter_lines_removes_filtered_chars_but_keeps_text():
    events = [(0, 1000, "♪♪ lalala ♪♪")]
    assert filter_lines(events, "♪") == [(0, 1000, "lalala")]


def test_filter_lines_drops_line_emptied_by_filtered_chars():
    events = [(0, 1000, "〜〜〜")]
    assert filter_lines(events, "〜") == []


def test_filter_lines_drops_whitespace_only_line():
    events = [(0, 1000, "   \\N  ")]
    assert filter_lines(events, "") == []


def test_filter_lines_keeps_normal_line_with_empty_filter_set():
    events = [(0, 1000, "普通のセリフ")]
    assert filter_lines(events, "") == [(0, 1000, "普通のセリフ")]


# ---------------------------------------------------------------------------
# map_events_to_condensed
# ---------------------------------------------------------------------------


def _total_duration(periods):
    return sum(end - start for start, end in periods)


def test_map_single_period_offsets_to_zero_base():
    periods = [(1000, 2000)]
    events = [(1000, 2000, "a")]
    assert map_events_to_condensed(events, periods) == [(0, 1000, "a")]


def test_map_two_periods_second_shifted_by_first_duration():
    periods = [(0, 1000), (2000, 3000)]
    events = [(2000, 3000, "b")]
    # first period contributes 1000ms of condensed timeline before period 2
    assert map_events_to_condensed(events, periods) == [(1000, 2000, "b")]


def test_map_straddling_cue_clamped_into_period():
    periods = [(1000, 2000)]
    # cue starts before the period: clamp start up to the period start
    assert map_events_to_condensed([(500, 1500, "x")], periods) == [(0, 500, "x")]
    # cue ends after the period: clamp end down to the period end
    assert map_events_to_condensed([(1800, 2500, "y")], periods) == [(800, 1000, "y")]


def test_map_cue_spanning_two_periods_emits_per_intersection():
    periods = [(0, 1000), (2000, 3000)]
    events = [(500, 2500, "span")]
    out = map_events_to_condensed(events, periods)
    assert out == [(500, 1000, "span"), (1000, 1500, "span")]


def test_map_cue_with_empty_intersection_dropped():
    periods = [(1000, 2000)]
    # cue lies entirely in a gap
    assert map_events_to_condensed([(3000, 4000, "gap")], periods) == []


def test_map_no_output_timestamp_negative_and_before_zero_cue_absent():
    # offset<0 pushes one cue across t=0 and another fully before it.
    raw = [(200, 1000, "cross"), (100, 250, "before")]
    shifted = shift_events(raw, -300)
    filtered = filter_lines(shifted, "")
    periods = build_periods(filtered, 50)
    out = map_events_to_condensed(filtered, periods)

    texts = [t for _s, _e, t in out]
    assert "cross" in texts
    assert "before" not in texts  # fully-before-0 cue dropped
    for start, end, _t in out:
        assert start >= 0
        assert end >= 0
        assert start < end


def test_map_offset_nonzero_cues_land_inside_condensed_timeline():
    raw = [(1000, 2000, "a"), (5000, 6000, "b")]
    shifted = shift_events(raw, 500)
    filtered = filter_lines(shifted, "")
    periods = build_periods(filtered, 100)
    out = map_events_to_condensed(filtered, periods)
    total = _total_duration(periods)
    assert out  # nothing dropped
    for start, end, _t in out:
        assert 0 <= start < end <= total


def test_filtered_line_never_appears_in_condensed_output():
    raw = [(0, 1000, "dialogue"), (1000, 2000, "♪")]
    shifted = shift_events(raw, 0)
    filtered = filter_lines(shifted, "♪")
    periods = build_periods(filtered, 0)
    out = map_events_to_condensed(filtered, periods)
    texts = [t for _s, _e, t in out]
    assert "dialogue" in texts
    assert "♪" not in texts


# ---------------------------------------------------------------------------
# load_subtitle_events
# ---------------------------------------------------------------------------


def test_load_subtitle_events_basic_srt(tmp_path):
    subs = pysubs2.SSAFile()
    subs.append(pysubs2.SSAEvent(start=1000, end=2000, text="one"))
    subs.append(pysubs2.SSAEvent(start=3000, end=4000, text="two"))
    path = tmp_path / "basic.srt"
    subs.save(str(path), format_="srt")

    events = load_subtitle_events(path)
    assert events == [(1000, 2000, "one"), (3000, 4000, "two")]


def test_load_subtitle_events_skips_comments(tmp_path):
    subs = pysubs2.SSAFile()
    comment = pysubs2.SSAEvent(start=0, end=1000, text="hidden")
    comment.type = "Comment"
    subs.append(comment)
    subs.append(pysubs2.SSAEvent(start=2000, end=3000, text="shown"))
    path = tmp_path / "with_comment.ass"
    subs.save(str(path), format_="ass")

    events = load_subtitle_events(path)
    assert events == [(2000, 3000, "shown")]


def test_load_subtitle_events_empty_file(tmp_path):
    path = tmp_path / "empty.srt"
    path.write_text("", encoding="utf-8")
    assert load_subtitle_events(path) == []


def test_load_subtitle_events_all_comment_file(tmp_path):
    subs = pysubs2.SSAFile()
    for i in range(3):
        ev = pysubs2.SSAEvent(start=i * 1000, end=i * 1000 + 500, text=f"c{i}")
        ev.type = "Comment"
        subs.append(ev)
    path = tmp_path / "all_comment.ass"
    subs.save(str(path), format_="ass")
    assert load_subtitle_events(path) == []


def test_load_subtitle_events_cp932_fallback(tmp_path):
    # Key regression (D10 amended): a real cp932-encoded SRT — the app's
    # dominant non-UTF-8 input — must decode correctly with NO monkeypatching of
    # the detector. cp932 is now tried before charset-normalizer precisely
    # because the detector confidently mis-detects cp932 Japanese as cp949 and
    # decodes it without error (silent mojibake). This test would produce
    # garbage under the old detector-first order.
    text = "1\r\n" "00:00:01,000 --> 00:00:02,000\r\n" "こんにちは、世界。ありがとうございました。\r\n" "\r\n"
    path = tmp_path / "cp932.srt"
    path.write_bytes(text.encode("cp932"))

    events = load_subtitle_events(path)
    assert events == [(1000, 2000, "こんにちは、世界。ありがとうございました。")]


# This UTF-16 fixture text is chosen so its UTF-16LE bytes contain a cp932 lead
# byte with no valid trail (0x93 mid-string): the cp932 retry raises
# UnicodeDecodeError, so the load deterministically reaches the detector leg.
_UTF16_DETECTOR_TEXT = "1\r\n00:00:01,000 --> 00:00:02,000\r\nこんにちは、世界。ありがとうございました。\r\n\r\n"


def test_load_subtitle_events_bom_utf16_parses_before_detector(tmp_path):
    # BOM dispatch (S6-002): UTF-16-with-BOM is decoded by the BOM branch before
    # the cp932 retry or the detector ever run.
    path = tmp_path / "utf16_bom.srt"
    path.write_bytes(_UTF16_DETECTOR_TEXT.encode("utf-16"))  # includes a BOM

    assert load_subtitle_events(path) == [(1000, 2000, "こんにちは、世界。ありがとうございました。")]


def test_load_subtitle_events_detector_leg_utf16(tmp_path):
    # Detector leg (D10 amended): BOM-less UTF-16LE fails the UTF-8 default AND
    # the cp932 retry, and has no BOM for the BOM dispatch, so the load falls
    # through to charset-normalizer. No monkeypatch — this exercises the real
    # detector branch end to end.
    path = tmp_path / "utf16.srt"
    path.write_bytes(_UTF16_DETECTOR_TEXT.encode("utf-16-le"))  # no BOM

    assert load_subtitle_events(path) == [(1000, 2000, "こんにちは、世界。ありがとうございました。")]


def test_load_subtitle_events_detector_unavailable_raises_original(tmp_path, monkeypatch):
    # If cp932 also fails to decode and the detector is unavailable (or yields
    # nothing), D10 re-raises the original UTF-8 error rather than swallowing it.
    monkeypatch.setattr(
        "anki_miner.utils.subtitle_encoding._detect_encoding",
        lambda _path: None,
    )
    path = tmp_path / "utf16_no_detector.srt"
    # BOM-less on purpose: a BOM'd file would be decoded by the BOM dispatch
    # (S6-002) and never reach the detector leg under test.
    path.write_bytes(_UTF16_DETECTOR_TEXT.encode("utf-16-le"))

    with pytest.raises(UnicodeDecodeError):
        load_subtitle_events(path)


# ---------------------------------------------------------------------------
# write_condensed_srt / write_condensed_lrc
# ---------------------------------------------------------------------------


def test_write_condensed_srt_roundtrips_via_segments_to_srt(tmp_path):
    events = [(1000, 2000, "Hi"), (2500, 4000, "Bye")]
    path = tmp_path / "out.srt"
    write_condensed_srt(events, path)

    reloaded = pysubs2.load(str(path), format_="srt")
    got = [(e.start, e.end, e.text) for e in reloaded]
    assert got == [(1000, 2000, "Hi"), (2500, 4000, "Bye")]


def test_write_condensed_lrc_golden_string(tmp_path):
    events = [(1000, 2000, "Hello"), (90500, 91000, "World")]
    path = tmp_path / "out.lrc"
    write_condensed_lrc(events, path)

    expected = "[00:01.00]Hello\n[00:02.00]\n[01:30.50]World\n[01:31.00]\n"
    assert path.read_text(encoding="utf-8") == expected


def test_write_condensed_lrc_minutes_exceed_59(tmp_path):
    events = [(3660000, 3661000, "late")]  # 61 minutes
    path = tmp_path / "long.lrc"
    write_condensed_lrc(events, path)
    assert path.read_text(encoding="utf-8") == "[61:00.00]late\n[61:01.00]\n"


def test_write_condensed_lrc_overlapping_lines_blank_only_once_both_ended(tmp_path):
    """A bare stamp ends whatever line shows, so A's end must not cut B off."""
    path = tmp_path / "out.lrc"
    write_condensed_lrc([(5000, 8000, "A"), (6000, 10_000, "B"), (12_000, 13_000, "C")], path)
    assert path.read_text(encoding="utf-8") == "[00:05.00]A\n[00:06.00]B\n[00:10.00]\n[00:12.00]C\n[00:13.00]\n"


def test_write_condensed_lrc_line_inside_another_blanks_at_the_outer_end(tmp_path):
    path = tmp_path / "out.lrc"
    write_condensed_lrc([(5000, 10_000, "A"), (6000, 7000, "B")], path)
    assert path.read_text(encoding="utf-8") == "[00:05.00]A\n[00:06.00]B\n[00:10.00]\n"


def test_write_condensed_lrc_orders_lines_by_time(tmp_path):
    path = tmp_path / "out.lrc"
    write_condensed_lrc([(5000, 6000, "second"), (1000, 2000, "first")], path)
    assert path.read_text(encoding="utf-8") == "[00:01.00]first\n[00:02.00]\n[00:05.00]second\n[00:06.00]\n"


def test_write_condensed_lrc_fault_preserves_existing_output(tmp_path, monkeypatch):
    path = tmp_path / "out.lrc"
    path.write_bytes(b"good lrc\n")

    def _fail_write_text(self, data, *, encoding=None, errors=None, newline=None):
        with self.open("w", encoding=encoding, errors=errors, newline=newline) as stream:
            stream.write("partial")
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", _fail_write_text)

    with pytest.raises(OSError, match="disk full"):
        write_condensed_lrc([(1000, 2000, "Hello")], path)

    assert path.read_bytes() == b"good lrc\n"
    assert sorted(child.name for child in tmp_path.iterdir()) == [path.name]


# ===========================================================================
# Part 2 — AudioCondenserService (ffmpeg orchestration, faked subprocess)
# ===========================================================================

_POPEN = "anki_miner.services.audio_condenser.subprocess.Popen"
_RESOLVE = "anki_miner.services.audio_condenser.resolve_ffmpeg"


class _FakePopen:
    """Minimal subprocess.Popen stand-in for the streaming runner.

    ``stdout`` is a concrete iterator (assigned once, like the real pipe). The
    cancel test replaces it with a blocking generator. Implements the context-manager
    protocol like the real ``Popen`` so ``_run_streaming``'s ``with proc:`` works;
    ``exit_calls`` is evidence that ``__exit__`` (which closes pipes on the real
    object) ran on every path.
    """

    def __init__(self, lines: list[str], returncode: int = 0) -> None:
        self.stdout = iter(lines)
        self._final_rc = returncode
        self.returncode: int | None = None
        self.kill_calls = 0
        self.exit_calls = 0

    def wait(self) -> int:
        self.returncode = self._final_rc
        return self._final_rc

    def kill(self) -> None:
        self.kill_calls += 1
        self.returncode = -9

    def __enter__(self) -> _FakePopen:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.exit_calls += 1


def _factory(captured: dict, lines: list[str], returncode: int = 0):
    """Popen side_effect: capture cmd/kwargs/graph, return a fake proc."""

    def _make(cmd: list[str], **kwargs: Any) -> _FakePopen:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        # Either filter-file spelling: -/filter:a on ffmpeg 7.0+, -filter_script:a
        # on older builds (it was removed in ffmpeg 9). _service picks which.
        for flag in ("-/filter:a", "-filter_script:a"):
            if flag in cmd:
                captured["filter_flag"] = flag
                captured["graph_path"] = cmd[cmd.index(flag) + 1]
                captured["graph"] = Path(captured["graph_path"]).read_text(encoding="utf-8")
                break
        fake = _FakePopen(lines, returncode)
        captured["proc"] = fake
        return fake

    return _make


def _progress_block(us: int, *, end: bool = False, include_us: bool = True, include_ms: bool = True) -> list[str]:
    """One ffmpeg ``-progress`` block; ``us`` is the out_time in MICROSECONDS."""
    lines = ["frame=100", "fps=25.0", "bitrate=  96.0kbits/s"]
    if include_us:
        lines.append(f"out_time_us={us}")
    if include_ms:
        lines.append(f"out_time_ms={us}")  # ffmpeg quirk: also microseconds
    lines.append("speed=9.5x")
    lines.append("progress=" + ("end" if end else "continue"))
    return lines


def _make_config(tmp_path: Path) -> MagicMock:
    cfg = MagicMock()
    cfg.media_temp_folder = tmp_path
    cfg.ffmpeg_location = None
    cfg.ffprobe_location = None
    # F-02: a MagicMock attribute is truthy; the suite was written before the switch.
    cfg.normalize_audio_loudness = False
    return cfg


def _make_extractor(
    global_index: int | None = None,
    encoder_ok: bool = True,
    filter_flag: str = "-/filter:a",
) -> MagicMock:
    ext = MagicMock()
    ext._resolve_audio_track_global_index.return_value = global_index
    ext._check_encoder_available.return_value = encoder_ok
    # Must be stubbed: an unstubbed MagicMock returns a MagicMock, which would
    # land in the ffmpeg argv as a non-string.
    ext._audio_filter_file_flag.return_value = filter_flag
    return ext


def _service(
    tmp_path: Path,
    *,
    global_index: int | None = None,
    encoder_ok: bool = True,
    filter_flag: str = "-/filter:a",
) -> AudioCondenserService:
    return AudioCondenserService(
        _make_config(tmp_path),
        _make_extractor(global_index, encoder_ok, filter_flag),
    )


# --- build_trim_concat_graph (pure) ----------------------------------------


def test_build_trim_concat_graph_single_period_float_seconds():
    assert build_trim_concat_graph([(0, 2000)]) == (
        "atrim=start=0.000:end=2.000,asetpts=N/SR/TB[t0];[t0]concat=n=1:v=0:a=1"
    )


def test_build_trim_concat_graph_multi_period_ms_to_seconds():
    """Every leaf restamps to 0 after its trim, or concat leaves the source gaps in."""
    graph = build_trim_concat_graph([(500, 1500), (3000, 4200), (61_005, 62_250)])
    assert graph == (
        "atrim=start=0.500:end=62.250,asplit=2[a0_3][b0_3];"
        "[a0_3]atrim=start=0.500:end=1.500,asetpts=N/SR/TB[t0];"
        "[b0_3]atrim=start=3.000:end=62.250,asplit=2[a1_3][b1_3];"
        "[a1_3]atrim=start=3.000:end=4.200,asetpts=N/SR/TB[t1];"
        "[b1_3]atrim=start=61.005:end=62.250,asetpts=N/SR/TB[t2];"
        "[t0][t1][t2]concat=n=3:v=0:a=1"
    )


def test_build_trim_concat_graph_rejects_empty_periods():
    with pytest.raises(ValueError):
        build_trim_concat_graph([])


_NODE = re.compile(r"(?:\[(\w+)\])?atrim=[^,]+,(?:asplit=2\[(\w+)\]\[(\w+)\]|asetpts=N/SR/TB\[(\w+)\])")


def test_build_trim_concat_graph_tree_stays_balanced():
    """Each frame must pass ~log2 n trims, not n.

    A flat ``asplit=n`` hands every frame to every period not yet reached, and
    ffmpeg scans the whole graph per filter step: a 2-hour source with 500
    periods took 78 s flat against 28 s balanced. Depth is what this pins.
    """
    count = 125
    graph = build_trim_concat_graph([(i * 2000, i * 2000 + 1000) for i in range(count)])
    parent: dict[str, str] = {}
    for chain in graph.split(";")[:-1]:
        match = _NODE.fullmatch(chain)
        assert match is not None, chain
        source, *outputs = match.groups()
        for label in outputs:
            if label is not None:
                parent[label] = source or ""

    def depth(label: str) -> int:
        trims = 0
        while label:
            label = parent[label]
            trims += 1
        return trims

    # A leaning chain is n deep; a flat asplit=n has no asplit=2 at all.
    assert max(depth(f"t{i}") for i in range(count)) <= math.ceil(math.log2(count)) + 1
    assert graph.count("asplit=2") == count - 1


# --- condense: command shape -----------------------------------------------


def test_condense_uses_resolved_ffmpeg_and_progress_header(tmp_path):
    svc = _service(tmp_path, global_index=None)
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="/bundled/ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        ok, _failure = svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")

    assert ok is True
    cmd = captured["cmd"]
    assert cmd[0] == "/bundled/ffmpeg"
    assert cmd[:6] == ["/bundled/ffmpeg", "-y", "-hide_banner", "-nostdin", "-progress", "pipe:1"]
    staged_output = Path(cmd[-1])
    assert staged_output != tmp_path / "out.mp3"
    assert staged_output.parent == tmp_path
    assert staged_output.suffix == ".mp3"
    # stderr must be merged into the read pipe (undrained PIPE deadlocks ffmpeg).
    assert captured["kwargs"]["stderr"] == subprocess.STDOUT
    assert captured["kwargs"]["stdout"] == subprocess.PIPE


def test_condense_map_fallback_when_track_resolution_none(tmp_path):
    svc = _service(tmp_path, global_index=None)
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")

    cmd = captured["cmd"]
    assert cmd[cmd.index("-map") + 1] == "0:a:0"


def test_condense_map_uses_global_index_when_resolved(tmp_path):
    svc = _service(tmp_path, global_index=3)
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3", audio_track_override=1)

    cmd = captured["cmd"]
    assert cmd[cmd.index("-map") + 1] == "0:3"
    svc.extractor._resolve_audio_track_global_index.assert_called_once_with(Path("/v/in.mkv"), 1)


def test_condense_disables_video_subtitle_data_streams(tmp_path):
    svc = _service(tmp_path, global_index=0)
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")

    cmd = captured["cmd"]
    for flag in ("-vn", "-sn", "-dn"):
        assert flag in cmd
    assert "-/filter:a" in cmd


# --- filter-file flag: ffmpeg 9 removed -filter_script ----------------------


def test_condense_uses_probed_modern_filter_flag(tmp_path):
    """ffmpeg 7.0+ must get ``-/filter:a``.

    ``-filter_script`` was removed in ffmpeg 9.0, where it aborts the run with
    ``exit 8`` / "Error splitting the argument list: Option not found" before any
    decoding happens. Fails without the fix, which hardcoded the removed spelling.
    """
    svc = _service(tmp_path, global_index=0, filter_flag="-/filter:a")
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        ok, _ = svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")

    assert ok
    assert captured["filter_flag"] == "-/filter:a"
    assert "-filter_script:a" not in captured["cmd"]


def test_condense_uses_probed_legacy_filter_flag(tmp_path):
    """ffmpeg <= 6.x must keep getting ``-filter_script:a`` — ``-/opt`` landed in 7.0.

    A pin on the fallback branch, not a regression proof: it also passes against
    the pre-fix code, which always emitted this spelling.
    """
    svc = _service(tmp_path, global_index=0, filter_flag="-filter_script:a")
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        ok, _ = svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")

    assert ok
    assert captured["filter_flag"] == "-filter_script:a"
    assert "-/filter:a" not in captured["cmd"]


def test_condense_passes_the_real_graph_file_to_the_probed_flag(tmp_path):
    """The flag's payload stays the condense graph — the probe owns no extra temp."""
    svc = _service(tmp_path, global_index=0)
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 2000), (3000, 5000)], tmp_path / "out.mp3")

    svc.extractor._audio_filter_file_flag.assert_called_once_with()
    assert captured["graph"] == build_trim_concat_graph([(0, 2000), (3000, 5000)])


def test_condense_graph_file_content_trims_in_seconds_and_restamps(tmp_path):
    svc = _service(tmp_path, global_index=0)
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 2000), (3000, 5000)], tmp_path / "out.mp3")

    assert captured["graph"] == (
        "atrim=start=0.000:end=5.000,asplit=2[a0_2][b0_2];"
        "[a0_2]atrim=start=0.000:end=2.000,asetpts=N/SR/TB[t0];"
        "[b0_2]atrim=start=3.000:end=5.000,asetpts=N/SR/TB[t1];"
        "[t0][t1]concat=n=2:v=0:a=1"
    )


# --- condense: encoder / bitrate / channel mapping -------------------------


def test_condense_mp3_encoder_bitrate_no_downmix(tmp_path):
    svc = _service(tmp_path, global_index=0)
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3", bitrate_kbps=128)

    cmd = captured["cmd"]
    assert cmd[cmd.index("-c:a") + 1] == "libmp3lame"
    assert cmd[cmd.index("-b:a") + 1] == "128k"
    assert "-ac" not in cmd


def test_condense_opus_encoder_bitrate_and_stereo_downmix(tmp_path):
    svc = _service(tmp_path, global_index=0)
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.opus", bitrate_kbps=64)

    cmd = captured["cmd"]
    assert cmd[cmd.index("-c:a") + 1] == "libopus"
    assert cmd[cmd.index("-b:a") + 1] == "64k"
    assert cmd[cmd.index("-ac") + 1] == "2"


def test_condense_flac_no_bitrate_no_downmix_no_probe(tmp_path):
    # encoder_ok=False would raise IF flac were probed — it must not be.
    svc = _service(tmp_path, global_index=0, encoder_ok=False)
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        ok, _failure = svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.flac")

    assert ok is True
    cmd = captured["cmd"]
    assert cmd[cmd.index("-c:a") + 1] == "flac"
    assert "-b:a" not in cmd
    assert "-ac" not in cmd
    svc.extractor._check_encoder_available.assert_not_called()


# --- condense: progress parsing (microsecond guard, D7) --------------------


def test_condense_progress_out_time_us_is_microseconds(tmp_path):
    svc = _service(tmp_path, global_index=0)
    pcts: list[int] = []
    # 14675 ms of kept audio; a mid-run out_time of 7_337_506 us == 7337.506 ms
    # => 49% (proves microsecond interpretation; a ms reading would jump to 100).
    lines = _progress_block(0) + _progress_block(7_337_506) + _progress_block(14_675_012, end=True)
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory({}, lines)),
    ):
        ok, _failure = svc.condense(Path("/v/in.mkv"), [(0, 14675)], tmp_path / "out.mp3", progress_cb=pcts.append)

    assert ok is True
    assert pcts[0] == 0
    assert 50 in pcts  # ~50%, NOT 100 — microseconds, not milliseconds
    assert pcts[-1] == 100
    assert pcts == sorted(pcts)  # monotonic


def test_condense_progress_out_time_ms_fallback_is_microseconds(tmp_path):
    svc = _service(tmp_path, global_index=0)
    pcts: list[int] = []
    # Only out_time_ms present — still MICROSECONDS (ffmpeg trac #7345).
    lines = _progress_block(7_337_506, include_us=False) + _progress_block(14_675_012, end=True, include_us=False)
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory({}, lines)),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 14675)], tmp_path / "out.mp3", progress_cb=pcts.append)

    assert 50 in pcts  # ~50%, not the 100 a millisecond misread would clamp to
    assert pcts[-1] == 100


# --- condense: cancellation / errors / guards ------------------------------


def test_condense_cancel_kills_process(tmp_path):
    svc = _service(tmp_path, global_index=0)
    cancel_event = threading.Event()
    killed = threading.Event()

    class _CancelFake:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.kill_calls = 0
            self.exit_calls = 0
            self.stdout = self._gen()

        def _gen(self):
            yield "frame=1"
            cancel_event.set()
            killed.wait(timeout=5.0)  # block "alive" until the watcher kills us
            yield "progress=continue"

        def wait(self) -> int:
            self.returncode = 0
            return 0

        def kill(self) -> None:
            self.kill_calls += 1
            self.returncode = -9
            killed.set()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> None:
            self.exit_calls += 1

    fake = _CancelFake()

    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=lambda cmd, **kw: fake),
    ):
        ok, _failure = svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3", cancel_event=cancel_event)

    assert ok is False
    assert fake.kill_calls >= 1
    assert killed.is_set()


def test_condense_raises_encoder_unavailable_without_running_ffmpeg(tmp_path):
    svc = _service(tmp_path, global_index=0, encoder_ok=False)
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN) as mock_popen,
        pytest.raises(EncoderUnavailableError),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")
    mock_popen.assert_not_called()
    assert list(tmp_path.glob("condense_graph_*.txt")) == []


def test_condense_empty_periods_returns_false_without_ffmpeg(tmp_path):
    svc = _service(tmp_path, global_index=0)
    with patch(_POPEN) as mock_popen:
        ok, _failure = svc.condense(Path("/v/in.mkv"), [], tmp_path / "out.mp3")
    assert ok is False
    mock_popen.assert_not_called()


def test_condense_unsupported_suffix_raises_value_error(tmp_path):
    svc = _service(tmp_path, global_index=0)
    with patch(_POPEN) as mock_popen, pytest.raises(ValueError):
        svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.wav")
    mock_popen.assert_not_called()


def test_condense_graph_temp_cleaned_on_success(tmp_path):
    svc = _service(tmp_path, global_index=0)
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory({}, _progress_block(0, end=True), returncode=0)),
    ):
        ok, _failure = svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")
    assert ok is True
    assert list(tmp_path.glob("condense_graph_*.txt")) == []


def test_run_streaming_uses_proc_as_context_manager_on_success(tmp_path):
    """``_run_streaming`` wraps the ffmpeg process in ``with proc:`` so pipes are
    closed and the process is waited on every path (mirrors media_extractor's
    ``_run_ffmpeg``)."""
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True), returncode=0)),
    ):
        ok, _failure = _service(tmp_path, global_index=0).condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")
    assert ok is True
    assert captured["proc"].exit_calls == 1


def test_run_streaming_uses_proc_as_context_manager_on_failure(tmp_path):
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, ["Conversion failed!"], returncode=1)),
    ):
        ok, _failure = _service(tmp_path, global_index=0).condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")
    assert ok is False
    assert captured["proc"].exit_calls == 1


def test_condense_graph_temp_cleaned_on_failure(tmp_path):
    svc = _service(tmp_path, global_index=0)
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory({}, ["Conversion failed!"], returncode=1)),
    ):
        ok, _failure = svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")
    assert ok is False
    assert list(tmp_path.glob("condense_graph_*.txt")) == []


def test_condense_failure_reports_exit_code_and_last_ffmpeg_line(tmp_path):
    """ffmpeg prints its diagnosis LAST — the banner comes first and is useless."""
    svc = _service(tmp_path, global_index=0)
    output = [
        "Input #0, matroska,webm, from '/v/in.mkv':",
        "  Duration: 00:25:18.77, start: 0.000000, bitrate: 749 kb/s",
        "[AVFilterGraph @ 0x1] Error initializing filters",
        "Error opening output files: Cannot allocate memory",
    ]
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory({}, output, returncode=1)),
    ):
        ok, failure = svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")

    assert ok is False
    assert failure is not None
    assert failure.returncode == 1
    assert failure.timed_out is False
    assert failure.summary() == "ffmpeg exited 1: Error opening output files: Cannot allocate memory"


_CONDENSER_MODULE = "anki_miner.services.audio_condenser"


def test_condense_failure_logs_argv_and_the_output_tail(tmp_path, caplog):
    """The one-line reason reaches the UI; the log carries argv + the full tail."""
    svc = _service(tmp_path, global_index=0)
    output = [f"ffmpeg line {n}" for n in range(1, 9)]
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory({}, output, returncode=1)),
        caplog.at_level(logging.DEBUG, logger=_CONDENSER_MODULE),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")

    detail = next(m for m in (r.getMessage() for r in caplog.records) if "argv=" in m and "rc=1" in m)
    assert detail.startswith("ffmpeg condense failed:")
    assert "condense_graph_" in detail  # the filter-graph temp is named in the argv
    assert "ffmpeg line 1" in detail and "ffmpeg line 8" in detail


def test_condense_spawn_failure_logs_the_argv_at_warning(tmp_path, caplog):
    svc = _service(tmp_path, global_index=0)
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=OSError("no such file")),
        caplog.at_level(logging.DEBUG, logger=_CONDENSER_MODULE),
    ):
        ok, _failure = svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")

    assert ok is False
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("argv=" in m for m in warnings)


def test_condense_success_logs_a_debug_ok_receipt(tmp_path, caplog):
    svc = _service(tmp_path, global_index=0)
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory({}, _progress_block(0, end=True))),
        caplog.at_level(logging.DEBUG, logger=_CONDENSER_MODULE),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")

    assert any(r.getMessage().startswith("ffmpeg condense ok: rc=0") for r in caplog.records)


def test_condense_failure_reason_is_truncated(tmp_path):
    """A filter-graph error can quote the whole multi-KB graph.

    It reaches the Activity Log and the Copy buffer behind it, so it is capped —
    the untruncated tail stays in the log.
    """
    svc = _service(tmp_path, global_index=0)
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory({}, ["x" * 5000], returncode=1)),
    ):
        _ok, failure = svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")

    assert failure is not None
    assert len(failure.reason) == 200
    assert failure.reason.endswith("…")


def test_condense_cancel_reports_no_failure(tmp_path):
    """A cancel is the user's doing, not a fault worth reporting back."""
    svc = _service(tmp_path, global_index=0)
    cancel_event = threading.Event()
    cancel_event.set()
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory({}, ["killed"], returncode=-9)),
    ):
        ok, failure = svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3", cancel_event=cancel_event)

    assert ok is False
    assert failure is None


def test_extract_embedded_subtitle_failure_returns_none_not_a_truthy_struct(tmp_path):
    """Regression: ``_run_streaming`` returns a PAIR, never a bare struct.

    ``extract_embedded_subtitle`` tests the result for truth. A returned
    dataclass — however empty — is truthy, which would hand the caller a path to
    a partial subtitle file and skip the cleanup unlink below.
    """
    svc = _service(tmp_path, global_index=0)
    stream = _sub_stream(sub_index=0, codec="subrip")

    def _make(cmd: list[str], **kwargs: Any) -> _FakePopen:
        Path(cmd[-1]).write_text("partial", encoding="utf-8")  # simulate a partial write
        return _FakePopen(["Conversion failed!"], returncode=1)

    with patch(_RESOLVE, return_value="ffmpeg"), patch(_POPEN, side_effect=_make):
        result = svc.extract_embedded_subtitle(Path("/v/ep01.mkv"), stream, tmp_path)

    assert result is None
    assert list(tmp_path.glob("ep01.s0*")) == []


def test_condense_removes_partial_output_on_failure(tmp_path):
    """A failed ffmpeg run must not leave a truncated ``<stem>_condensed.mp3``.

    ffmpeg's ``-y`` writes the output non-atomically, so a crash/timeout leaves a
    corrupt partial that the next run's skip gate would treat as complete.
    """
    svc = _service(tmp_path, global_index=0)
    out_audio = tmp_path / "ep01_condensed.mp3"

    def _make(cmd: list[str], **kwargs: Any) -> _FakePopen:
        Path(cmd[-1]).write_text("partial", encoding="utf-8")  # simulate ffmpeg -y partial write
        return _FakePopen(["Conversion failed!"], returncode=1)

    with patch(_RESOLVE, return_value="ffmpeg"), patch(_POPEN, side_effect=_make):
        ok, _failure = svc.condense(Path("/v/ep01.mkv"), [(0, 2000)], out_audio)

    assert ok is False
    assert not out_audio.exists()


def test_condenser_fault_preserves_existing_output(tmp_path):
    svc = _service(tmp_path, global_index=0)
    out_audio = tmp_path / "ep01_condensed.mp3"
    out_audio.write_bytes(b"good audio")

    def _make(cmd: list[str], **kwargs: Any) -> _FakePopen:
        Path(cmd[-1]).write_bytes(b"partial")
        return _FakePopen(["Conversion failed!"], returncode=1)

    with patch(_RESOLVE, return_value="ffmpeg"), patch(_POPEN, side_effect=_make):
        ok, _failure = svc.condense(Path("/v/ep01.mkv"), [(0, 2000)], out_audio)

    assert ok is False
    assert out_audio.read_bytes() == b"good audio"
    assert sorted(child.name for child in tmp_path.iterdir()) == [out_audio.name]


# --- extract_embedded_subtitle ---------------------------------------------


def _sub_stream(
    *,
    sub_index: int,
    codec: str | None,
    is_text: bool = True,
    language: str | None = "jpn",
    title: str | None = None,
    is_forced: bool = False,
    is_default: bool = False,
) -> SubtitleStream:
    return SubtitleStream(
        index=sub_index + 1,
        sub_index=sub_index,
        codec_name=codec,
        language_tag=language,
        title=title,
        is_text=is_text,
        is_forced=is_forced,
        is_default=is_default,
    )


def test_extract_embedded_subtitle_map_and_srt_extension(tmp_path):
    svc = _service(tmp_path)
    stream = _sub_stream(sub_index=1, codec="subrip")
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, [], returncode=0)),
    ):
        out = svc.extract_embedded_subtitle(Path("/v/ep01.mkv"), stream, tmp_path)

    cmd = captured["cmd"]
    assert cmd[cmd.index("-map") + 1] == "0:s:1"
    assert "-progress" not in cmd  # extraction runs the runner without progress
    assert out is not None and out.parent == tmp_path
    assert out.name.startswith("sub.s1.") and out.suffix == ".srt"
    assert cmd[-1] == str(out)


@pytest.mark.parametrize("codec", ["ass", "ssa"])
def test_extract_embedded_subtitle_ass_extension(tmp_path, codec):
    svc = _service(tmp_path)
    stream = _sub_stream(sub_index=0, codec=codec)
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory({}, [], returncode=0)),
    ):
        out = svc.extract_embedded_subtitle(Path("/v/ep01.mkv"), stream, tmp_path)
    assert out is not None and out.name.startswith("sub.s0.") and out.suffix == ".ass"


@pytest.mark.parametrize("codec", ["subrip", "webvtt", "mov_text"])
def test_extract_embedded_subtitle_srt_extension_for_text_codecs(tmp_path, codec):
    svc = _service(tmp_path)
    stream = _sub_stream(sub_index=2, codec=codec)
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory({}, [], returncode=0)),
    ):
        out = svc.extract_embedded_subtitle(Path("/v/ep01.mkv"), stream, tmp_path)
    assert out is not None and out.name.startswith("sub.s2.") and out.suffix == ".srt"


def test_extract_embedded_subtitle_refuses_bitmap_without_running_ffmpeg(tmp_path):
    svc = _service(tmp_path)
    stream = _sub_stream(sub_index=0, codec="hdmv_pgs_subtitle", is_text=False)
    with patch(_POPEN) as mock_popen:
        out = svc.extract_embedded_subtitle(Path("/v/ep01.mkv"), stream, tmp_path)
    assert out is None
    mock_popen.assert_not_called()


def test_extract_embedded_subtitle_uses_full_demux_timeout(tmp_path):
    """The demux ceiling matches extract_full_audio's (1800s), not the old 300s.

    A large remux is fully demuxed even to write only the subtitle stream, so the
    old flat 300 s timed out valid long sources.
    """
    svc = _service(tmp_path)
    stream = _sub_stream(sub_index=0, codec="subrip")
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch.object(svc, "_run_streaming", return_value=(True, None)) as run_streaming,
    ):
        svc.extract_embedded_subtitle(Path("/v/ep01.mkv"), stream, tmp_path)

    assert run_streaming.call_args.kwargs["timeout"] == 1800.0


def test_extract_embedded_subtitle_cleans_partial_on_failure(tmp_path):
    svc = _service(tmp_path)
    stream = _sub_stream(sub_index=0, codec="subrip")

    def _make(cmd: list[str], **kwargs: Any) -> _FakePopen:
        Path(cmd[-1]).write_text("partial", encoding="utf-8")  # simulate a partial write
        return _FakePopen([], returncode=1)

    with patch(_RESOLVE, return_value="ffmpeg"), patch(_POPEN, side_effect=_make):
        out = svc.extract_embedded_subtitle(Path("/v/ep01.mkv"), stream, tmp_path)

    assert out is None
    assert list(tmp_path.glob("ep01.s0*")) == []


# --- concat: merge-run stream copy (F5) ------------------------------------


def test_condense_uniform_layout_pins_rate_and_channels(tmp_path):
    svc = _service(tmp_path, global_index=0)
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3", uniform_layout=True)

    cmd = captured["cmd"]
    assert cmd[cmd.index("-ar") + 1] == "48000"
    assert cmd[cmd.index("-ac") + 1] == "2"


def test_condense_uniform_layout_stages_16_bit_parts(tmp_path):
    """A merge part is lossless for one lossy encode: 16-bit, not ffmpeg's 24-bit FLAC default."""
    svc = _service(tmp_path, global_index=0)
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "part.flac", uniform_layout=True)

    cmd = captured["cmd"]
    assert cmd[cmd.index("-sample_fmt") + 1] == "s16"


@pytest.mark.parametrize(("suffix", "encoder"), [(".mp3", "libmp3lame"), (".opus", "libopus")])
def test_require_encoder_raises_for_a_missing_lossy_encoder(tmp_path, suffix, encoder):
    svc = _service(tmp_path, encoder_ok=False)
    with pytest.raises(EncoderUnavailableError, match=encoder):
        svc.require_encoder(tmp_path / f"season{suffix}")
    svc.extractor._check_encoder_available.assert_called_once_with(encoder)


def test_condense_uniform_layout_does_not_double_the_opus_downmix(tmp_path):
    svc = _service(tmp_path, global_index=0)
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.opus", uniform_layout=True)

    assert captured["cmd"].count("-ac") == 1


def test_condense_without_uniform_layout_is_unchanged(tmp_path):
    """The default run must stay byte-identical to pre-merge behaviour."""
    svc = _service(tmp_path, global_index=0)
    captured: dict = {}
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        svc.condense(Path("/v/in.mkv"), [(0, 2000)], tmp_path / "out.mp3")

    assert "-ar" not in captured["cmd"]
    assert "-ac" not in captured["cmd"]


def test_concat_uses_the_demuxer_and_encodes_once(tmp_path):
    svc = _service(tmp_path, global_index=0)
    captured: dict = {}
    parts = [tmp_path / "0000_condensed.flac", tmp_path / "0001_condensed.flac"]
    for part in parts:
        part.write_bytes(b"")
    out = tmp_path / "season.mp3"
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        ok, failure = svc.concat(parts, out, total_ms=4000, bitrate_kbps=128)

    assert (ok, failure) == (True, None)
    cmd = captured["cmd"]
    assert cmd[:6] == ["ffmpeg", "-y", "-hide_banner", "-nostdin", "-progress", "pipe:1"]
    assert cmd[cmd.index("-f") + 1] == "concat"
    assert cmd[cmd.index("-safe") + 1] == "0"
    assert cmd[cmd.index("-c:a") + 1] == "libmp3lame"
    assert cmd[cmd.index("-b:a") + 1] == "128k"
    assert "copy" not in cmd
    assert cmd[-1] != str(out), "output is staged, then os.replace'd"
    assert out.exists()


def test_concat_writes_a_list_file_and_removes_it(tmp_path):
    svc = _service(tmp_path, global_index=0)
    captured: dict = {}
    parts = [tmp_path / "0000_condensed.mp3", tmp_path / "0001_condensed.mp3"]
    for part in parts:
        part.write_bytes(b"")

    def _make(cmd: list[str], **kwargs: Any) -> _FakePopen:
        captured["cmd"] = cmd
        list_path = Path(cmd[cmd.index("-i") + 1])
        captured["list"] = list_path.read_text(encoding="utf-8")
        captured["list_path"] = list_path
        return _FakePopen(_progress_block(0, end=True))

    with patch(_RESOLVE, return_value="ffmpeg"), patch(_POPEN, side_effect=_make):
        svc.concat(parts, tmp_path / "season.mp3", total_ms=4000)

    assert captured["list"] == f"file '{parts[0]}'\nfile '{parts[1]}'\n"
    assert not captured["list_path"].exists()


def test_concat_with_no_parts_fails_without_running_ffmpeg(tmp_path):
    svc = _service(tmp_path, global_index=0)
    with patch(_POPEN, side_effect=AssertionError("ffmpeg must not run")):
        ok, failure = svc.concat([], tmp_path / "season.mp3", total_ms=0)

    assert ok is False
    assert failure is not None and "no condensed parts" in failure.reason


def test_concat_failure_leaves_no_partial_output(tmp_path):
    svc = _service(tmp_path, global_index=0)
    parts = [tmp_path / "0000_condensed.mp3"]
    parts[0].write_bytes(b"")
    out = tmp_path / "season.mp3"

    def _make(cmd: list[str], **kwargs: Any) -> _FakePopen:
        Path(cmd[-1]).write_bytes(b"PARTIAL")
        return _FakePopen(["progress=end"], returncode=1)

    with patch(_RESOLVE, return_value="ffmpeg"), patch(_POPEN, side_effect=_make):
        ok, failure = svc.concat(parts, out, total_ms=1000)

    assert ok is False
    assert failure is not None and failure.returncode == 1
    assert not out.exists()


def test_concat_encodes_flac_without_a_bitrate(tmp_path):
    svc = _service(tmp_path, global_index=0)
    captured: dict = {}
    parts = [tmp_path / "0000_condensed.flac", tmp_path / "0001_condensed.flac"]
    for part in parts:
        part.write_bytes(b"")
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        svc.concat(parts, tmp_path / "season.flac", total_ms=4000)

    cmd = captured["cmd"]
    assert cmd[cmd.index("-c:a") + 1] == "flac"
    assert "-b:a" not in cmd


def test_concat_encodes_opus(tmp_path):
    svc = _service(tmp_path, global_index=0)
    captured: dict = {}
    parts = [tmp_path / "0000_condensed.flac"]
    parts[0].write_bytes(b"")
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory(captured, _progress_block(0, end=True))),
    ):
        svc.concat(parts, tmp_path / "season.opus", total_ms=2000)

    cmd = captured["cmd"]
    assert cmd[cmd.index("-c:a") + 1] == "libopus"
    assert "copy" not in cmd


def test_concat_list_quotes_a_path_containing_an_apostrophe(tmp_path):
    rendered = _concat_list([tmp_path / "Kaguya's ep01.mp3"])
    assert rendered == f"file '{tmp_path}/Kaguya'\\''s ep01.mp3'\n"


# ===========================================================================
# Part 3 — condense_one (ARC-015: per-file policy, no QThread, structured codes)
# ===========================================================================

_LIST_STREAMS = "anki_miner.services.audio_condenser.list_subtitle_streams"
_RESOLVE_FFPROBE = "anki_miner.services.audio_condenser.resolve_ffprobe"
_WRITE_SRT = "anki_miner.services.audio_condenser.write_condensed_srt"


def _write_srt(path: Path, cues: list[tuple[int, int, str]]) -> Path:
    subs = pysubs2.SSAFile()
    for start, end, text in cues:
        subs.append(pysubs2.SSAEvent(start=start, end=end, text=text))
    subs.save(str(path), format_="srt")
    return path


class _StubCondenser:
    """AudioCondenserService stand-in for condense_one — records calls, writes real files."""

    def __init__(
        self,
        *,
        condense_result: bool = True,
        encoder_error: bool = False,
        cancel_on_condense: bool = False,
        extract_returns: bool = True,
        condense_failure: FfmpegStepFailure | None = None,
        concat_result: bool = True,
        concat_failure: FfmpegStepFailure | None = None,
    ) -> None:
        self._condense_result = condense_result
        self._condense_failure = condense_failure
        self._concat_result = concat_result
        self._concat_failure = concat_failure
        self._encoder_error = encoder_error
        self._cancel_on_condense = cancel_on_condense
        self._extract_returns = extract_returns
        self.condense_calls: list[dict] = []
        self.extract_calls: list[dict] = []
        self.concat_calls: list[dict] = []

    def extract_embedded_subtitle(self, video, stream, out_dir, cancel_event=None):
        self.extract_calls.append({"video": video, "stream": stream, "out_dir": out_dir})
        if not self._extract_returns:
            return None
        out = Path(out_dir) / f"{video.stem}.s{stream.sub_index}.srt"
        _write_srt(out, [(1000, 2000, "embedded")])
        return out

    def condense(
        self,
        media,
        periods,
        out_audio,
        *,
        audio_track_override=None,
        bitrate_kbps=96,
        uniform_layout=False,
        progress_cb=None,
        cancel_event=None,
    ):
        self.condense_calls.append(
            {
                "media": media,
                "periods": list(periods),
                "out_audio": out_audio,
                "uniform_layout": uniform_layout,
            }
        )
        if self._encoder_error:
            raise EncoderUnavailableError("ffmpeg encoder 'libmp3lame' is unavailable")
        if self._cancel_on_condense and cancel_event is not None:
            cancel_event.set()
            return False, None
        if progress_cb is not None:
            progress_cb(50)
        if self._condense_result:
            Path(out_audio).write_bytes(b"AUDIO")
            return True, None
        return False, self._condense_failure

    def concat(self, parts, out_audio, *, total_ms, bitrate_kbps=96, progress_cb=None, cancel_event=None):
        self.concat_calls.append(
            {"parts": list(parts), "out_audio": out_audio, "total_ms": total_ms, "bitrate_kbps": bitrate_kbps}
        )
        if progress_cb is not None:
            progress_cb(50)
        if self._concat_result:
            Path(out_audio).write_bytes(b"MERGED")
            return True, None
        return False, self._concat_failure


def test_condense_one_external_sub_success(tmp_path):
    """External sub → SUCCESS with the built periods forwarded to the service."""
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "explicit.srt", [(1000, 2000, "hi"), (5000, 6000, "world")])
    out = tmp_path / "ep01_condensed.mp3"
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, sub, out)

    assert result == CondenseResult(CondenseStatus.SUCCESS, out_audio=out)
    assert svc.condense_calls[0]["periods"] == [(500, 2500), (4500, 6500)]


def test_condense_one_offset_shifts_periods_once(tmp_path):
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "explicit.srt", [(1000, 2000, "hi")])
    svc = _StubCondenser()

    condense_one(svc, _make_config(tmp_path), media, sub, tmp_path / "o.mp3", offset_ms=1000, padding_ms=0)

    assert svc.condense_calls[0]["periods"] == [(2000, 3000)]


def test_condense_one_no_dialogue_skips_ffmpeg(tmp_path):
    """Every line filtered out → NO_DIALOGUE and the service is never invoked."""
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "explicit.srt", [(1000, 2000, "♪"), (3000, 4000, "♫")])
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, sub, tmp_path / "o.mp3", filtered_chars="♪♫")

    assert result.status is CondenseStatus.NO_DIALOGUE
    assert svc.condense_calls == []


def test_condense_one_no_source(tmp_path, monkeypatch):
    """No explicit / sibling / embedded sub → NO_SOURCE."""
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    monkeypatch.setattr(_RESOLVE_FFPROBE, lambda config: "ffprobe")
    monkeypatch.setattr(_LIST_STREAMS, lambda m, ffprobe: [])
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, None, tmp_path / "o.mp3")

    assert result.status is CondenseStatus.NO_SOURCE
    assert svc.condense_calls == []


def test_resolve_subtitle_source_takes_a_tagged_sibling(tmp_path, monkeypatch):
    """A mining-language sibling named differently from the media is used before the embedded track (D9)."""
    # Red run falls through to the embedded track; keep it off real ffprobe.
    monkeypatch.setattr(_RESOLVE_FFPROBE, lambda config: "ffprobe")
    monkeypatch.setattr(_LIST_STREAMS, lambda m, ffprobe: [])
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    (tmp_path / "ep01.en.srt").touch()
    tagged = tmp_path / "ep01.ja.srt"
    tagged.touch()

    sub, temp, failure = _resolve_subtitle_source(_StubCondenser(), _make_config(tmp_path), media, None, None, None)

    assert (sub, temp, failure) == (tagged, None, None)


def test_condense_one_picked_track_beats_a_sibling(tmp_path, monkeypatch):
    """A subtitle track the user picked is used even when a subtitle file sits beside the media."""
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    (tmp_path / "ep01.srt").write_text("1\n00:00:10,000 --> 00:00:11,000\nsibling\n", encoding="utf-8")
    picked = _sub_stream(sub_index=1, codec="subrip")
    monkeypatch.setattr(_RESOLVE_FFPROBE, lambda config: "ffprobe")
    monkeypatch.setattr(_LIST_STREAMS, lambda m, ffprobe: [_sub_stream(sub_index=0, codec="subrip"), picked])
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, None, tmp_path / "o.mp3", subtitle_track_override=1)

    assert result.status is CondenseStatus.SUCCESS
    assert [call["stream"] for call in svc.extract_calls] == [picked]
    assert svc.condense_calls[0]["periods"] == [(500, 2500)]


def test_condense_one_bitmap_only_reports_codecs(tmp_path, monkeypatch):
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    monkeypatch.setattr(_RESOLVE_FFPROBE, lambda config: "ffprobe")
    monkeypatch.setattr(
        _LIST_STREAMS,
        lambda m, ffprobe: [_sub_stream(sub_index=0, codec="hdmv_pgs_subtitle", is_text=False)],
    )
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, None, tmp_path / "o.mp3")

    assert result.status is CondenseStatus.BITMAP_ONLY
    assert result.codecs == "hdmv_pgs_subtitle"
    assert svc.extract_calls == []


def test_condense_one_subtitle_track_override_not_found(tmp_path, monkeypatch):
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    monkeypatch.setattr(_RESOLVE_FFPROBE, lambda config: "ffprobe")
    monkeypatch.setattr(_LIST_STREAMS, lambda m, ffprobe: [_sub_stream(sub_index=0, codec="subrip")])
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, None, tmp_path / "o.mp3", subtitle_track_override=9)

    assert result.status is CondenseStatus.SUBTITLE_TRACK_NOT_FOUND


def test_condense_one_embedded_success_and_temp_cleanup(tmp_path, monkeypatch):
    """No external/sibling → embedded text track extracted, condensed, temp deleted."""
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    monkeypatch.setattr(_RESOLVE_FFPROBE, lambda config: "ffprobe")
    monkeypatch.setattr(_LIST_STREAMS, lambda m, ffprobe: [_sub_stream(sub_index=0, codec="subrip")])
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, None, tmp_path / "o.mp3")

    assert result.status is CondenseStatus.SUCCESS
    assert len(svc.extract_calls) == 1
    assert svc.condense_calls[0]["periods"] == [(500, 2500)]
    # Extracted embedded temp must be gone.
    assert not (tmp_path / "ep01.s0.srt").exists()


def test_condense_one_auto_prefers_full_japanese_subtitle_over_forced(tmp_path, monkeypatch):
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    forced = _sub_stream(sub_index=0, codec="ass", title="Forced", is_forced=True)
    full = _sub_stream(sub_index=1, codec="ass", title="Full", is_default=True)
    monkeypatch.setattr(_RESOLVE_FFPROBE, lambda config: "ffprobe")
    monkeypatch.setattr(_LIST_STREAMS, lambda m, ffprobe: [forced, full])
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, None, tmp_path / "o.mp3")

    assert result.status is CondenseStatus.SUCCESS
    assert svc.extract_calls[0]["stream"] is full


def test_condense_one_auto_uses_forced_subtitle_when_it_is_only_text_stream(tmp_path, monkeypatch):
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    forced = _sub_stream(sub_index=0, codec="ass", title="Forced", is_forced=True)
    monkeypatch.setattr(_RESOLVE_FFPROBE, lambda config: "ffprobe")
    monkeypatch.setattr(_LIST_STREAMS, lambda m, ffprobe: [forced])
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, None, tmp_path / "o.mp3")

    assert result.status is CondenseStatus.SUCCESS
    assert svc.extract_calls[0]["stream"] is forced


def test_condense_one_condense_failed(tmp_path):
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "explicit.srt", [(1000, 2000, "hi")])
    svc = _StubCondenser(condense_result=False)

    result = condense_one(svc, _make_config(tmp_path), media, sub, tmp_path / "o.mp3")

    assert result.status is CondenseStatus.CONDENSE_FAILED


def test_condense_one_names_a_file_without_audio(tmp_path, monkeypatch):
    monkeypatch.setattr("anki_miner.services.audio_condenser.has_no_audio", lambda *_a: True)
    media = tmp_path / "Silent.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "explicit.srt", [(1000, 2000, "hi")])
    svc = _StubCondenser(condense_result=False)

    result = condense_one(svc, _make_config(tmp_path), media, sub, tmp_path / "o.mp3")

    assert result.status is CondenseStatus.NO_AUDIO


def test_condense_one_carries_the_ffmpeg_failure_reason(tmp_path):
    """CONDENSE_FAILED must say WHY — it covers three unrelated faults."""
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "explicit.srt", [(1000, 2000, "hi")])
    failure = FfmpegStepFailure(1, False, "Error opening output files: Cannot allocate memory")
    svc = _StubCondenser(condense_result=False, condense_failure=failure)

    result = condense_one(svc, _make_config(tmp_path), media, sub, tmp_path / "o.mp3")

    assert result.status is CondenseStatus.CONDENSE_FAILED
    assert result.failure_reason == "ffmpeg exited 1: Error opening output files: Cannot allocate memory"


def test_condense_one_cancelled_during_condense(tmp_path):
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "explicit.srt", [(1000, 2000, "hi")])
    svc = _StubCondenser(cancel_on_condense=True)
    cancel = threading.Event()

    result = condense_one(svc, _make_config(tmp_path), media, sub, tmp_path / "o.mp3", cancel_event=cancel)

    assert result.status is CondenseStatus.CANCELLED


def test_condense_one_encoder_error_propagates(tmp_path):
    """EncoderUnavailableError is NOT swallowed — it propagates for the queue-stop path."""
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "explicit.srt", [(1000, 2000, "hi")])
    svc = _StubCondenser(encoder_error=True)

    with pytest.raises(EncoderUnavailableError):
        condense_one(svc, _make_config(tmp_path), media, sub, tmp_path / "o.mp3")


def test_condense_one_sidecar_error_is_non_fatal(tmp_path, monkeypatch):
    """A sidecar write failure returns SUCCESS with the raw error string, not a failure."""
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "explicit.srt", [(1000, 2000, "hi")])
    out = tmp_path / "ep01_condensed.mp3"

    def _boom(events, path):
        raise OSError("disk full")

    monkeypatch.setattr(_WRITE_SRT, _boom)
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, sub, out, write_subs=True)

    assert result.status is CondenseStatus.SUCCESS
    assert result.out_audio == out
    assert result.sidecar_error is not None and "disk full" in result.sidecar_error


def test_condense_one_write_subs_writes_sidecars(tmp_path):
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "explicit.srt", [(1000, 2000, "hello")])
    out = tmp_path / "ep01_condensed.mp3"
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, sub, out, write_subs=True)

    assert result.status is CondenseStatus.SUCCESS
    assert result.sidecar_error is None
    assert (tmp_path / "ep01_condensed.srt").exists()
    assert (tmp_path / "ep01_condensed.lrc").exists()


def test_condense_one_lrc_keeps_the_second_of_two_overlapping_speakers(tmp_path):
    """One overlap in an ordinary file reaches the writer (only a rolling track is clamped)."""
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    cues = [(1000, 2000, "one"), (3000, 5000, "A"), (4000, 7000, "B"), (8000, 9000, "two")]
    sub = _write_srt(tmp_path / "explicit.srt", cues)
    out = tmp_path / "ep01_condensed.mp3"

    condense_one(_StubCondenser(), _make_config(tmp_path), media, sub, out, padding_ms=1000, write_subs=True)

    assert (tmp_path / "ep01_condensed.lrc").read_text(encoding="utf-8").splitlines() == [
        "[00:01.00]one",
        "[00:02.00]",
        "[00:03.00]A",
        "[00:04.00]B",
        "[00:07.00]",
        "[00:08.00]two",
        "[00:09.00]",
    ]


def test_condense_one_metadata_tagged_on_success(tmp_path, monkeypatch):
    """metadata set → tag_audio_file(out_audio, meta) after a successful condense."""
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "explicit.srt", [(1000, 2000, "hi")])
    out = tmp_path / "ep01_condensed.mp3"
    tag = MagicMock()
    monkeypatch.setattr("anki_miner.services.audio_condenser.tag_audio_file", tag)
    meta = TrackMetadata(title="T", track=1)
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, sub, out, metadata=meta)

    assert result.status is CondenseStatus.SUCCESS
    assert result.tag_error is None
    tag.assert_called_once_with(out, meta)


def test_condense_one_tag_failure_is_best_effort(tmp_path, monkeypatch):
    """A TaggingError returns SUCCESS with the error string, never a failed result."""
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "explicit.srt", [(1000, 2000, "hi")])
    out = tmp_path / "ep01_condensed.mp3"
    monkeypatch.setattr(
        "anki_miner.services.audio_condenser.tag_audio_file",
        MagicMock(side_effect=TaggingError("no header")),
    )
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, sub, out, metadata=TrackMetadata(title="T"))

    assert result.status is CondenseStatus.SUCCESS
    assert result.out_audio == out
    assert result.tag_error == "no header"


def test_condense_one_no_metadata_no_tagging(tmp_path, monkeypatch):
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "explicit.srt", [(1000, 2000, "hi")])
    tag = MagicMock()
    monkeypatch.setattr("anki_miner.services.audio_condenser.tag_audio_file", tag)
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, sub, tmp_path / "o.mp3")

    assert result.status is CondenseStatus.SUCCESS
    tag.assert_not_called()


def test_condense_one_not_tagged_on_condense_failure(tmp_path, monkeypatch):
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "explicit.srt", [(1000, 2000, "hi")])
    tag = MagicMock()
    monkeypatch.setattr("anki_miner.services.audio_condenser.tag_audio_file", tag)
    svc = _StubCondenser(condense_result=False)

    result = condense_one(
        svc, _make_config(tmp_path), media, sub, tmp_path / "o.mp3", metadata=TrackMetadata(title="T")
    )

    assert result.status is CondenseStatus.CONDENSE_FAILED
    tag.assert_not_called()


# --- merge_condensed: one season-long output (F5) --------------------------


def test_condense_one_collects_the_condensed_timeline(tmp_path):
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi"), (5000, 6000, "world")])
    svc = _StubCondenser()

    result = condense_one(svc, _make_config(tmp_path), media, sub, tmp_path / "out.mp3", collect_events=True)

    # periods (500, 2500) and (4500, 6500) -> 4000 ms of condensed audio.
    assert result.condensed_duration_ms == 4000
    assert result.condensed_events == ((500, 1500, "hi"), (2500, 3500, "world"))


def test_condense_one_forwards_uniform_layout(tmp_path):
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi")])
    svc = _StubCondenser()

    condense_one(svc, _make_config(tmp_path), media, sub, tmp_path / "out.mp3", uniform_layout=True)

    assert svc.condense_calls[0]["uniform_layout"] is True


def test_condense_one_default_result_has_no_timeline(tmp_path):
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi")])
    out = tmp_path / "out.mp3"

    result = condense_one(_StubCondenser(), _make_config(tmp_path), media, sub, out)

    assert result == CondenseResult(CondenseStatus.SUCCESS, out_audio=out)


def test_merge_condensed_shifts_each_part_by_the_probed_duration(tmp_path, monkeypatch):
    parts = [
        CondensedPart(tmp_path / "0000.mp3", ((0, 1000, "a"),), 1000),
        CondensedPart(tmp_path / "0001.mp3", ((0, 1000, "b"),), 1000),
    ]
    # The first part is 1050 ms on disk (encoder padding); the second cannot be probed.
    durations = {parts[0].audio: 1.05, parts[1].audio: None}
    monkeypatch.setattr(audio_condenser, "get_media_duration_seconds", lambda p, _c: durations[p])
    monkeypatch.setattr(audio_condenser, "resolve_ffprobe", lambda _cfg: "ffprobe")
    written: dict = {}
    monkeypatch.setattr(audio_condenser, "write_condensed_srt", lambda ev, p: written.setdefault("srt", (list(ev), p)))
    monkeypatch.setattr(audio_condenser, "write_condensed_lrc", lambda ev, p: written.setdefault("lrc", (list(ev), p)))
    svc = _StubCondenser()
    out = tmp_path / "season.mp3"

    result = merge_condensed(svc, _make_config(tmp_path), parts, out, write_subs=True)

    assert result == CondenseResult(CondenseStatus.SUCCESS, out_audio=out)
    assert written["srt"][0] == [(0, 1000, "a"), (1050, 2050, "b")]
    assert written["srt"][1] == tmp_path / "season.srt"
    assert written["lrc"][1] == tmp_path / "season.lrc"
    assert svc.concat_calls[0]["total_ms"] == 2000
    assert svc.concat_calls[0]["parts"] == [parts[0].audio, parts[1].audio]


def test_merge_condensed_without_write_subs_writes_no_sidecar(tmp_path):
    parts = [CondensedPart(tmp_path / "0000.mp3", ((0, 1000, "a"),), 1000)]

    merge_condensed(_StubCondenser(), _make_config(tmp_path), parts, tmp_path / "season.mp3")

    assert not (tmp_path / "season.srt").exists()
    assert not (tmp_path / "season.lrc").exists()


def test_merge_condensed_with_no_parts_reports_no_dialogue(tmp_path):
    svc = _StubCondenser()

    result = merge_condensed(svc, _make_config(tmp_path), [], tmp_path / "season.mp3")

    assert result == CondenseResult(CondenseStatus.NO_DIALOGUE)
    assert svc.concat_calls == []


def test_merge_condensed_cancel_reports_cancelled(tmp_path):
    cancel = threading.Event()
    cancel.set()
    svc = _StubCondenser(concat_result=False)
    parts = [CondensedPart(tmp_path / "0000.mp3", ((0, 1000, "a"),), 1000)]

    result = merge_condensed(svc, _make_config(tmp_path), parts, tmp_path / "season.mp3", cancel_event=cancel)

    assert result == CondenseResult(CondenseStatus.CANCELLED)


def test_merge_condensed_failure_carries_the_ffmpeg_reason(tmp_path):
    svc = _StubCondenser(concat_result=False, concat_failure=FfmpegStepFailure(1, False, "boom"))
    parts = [CondensedPart(tmp_path / "0000.mp3", ((0, 1000, "a"),), 1000)]

    result = merge_condensed(svc, _make_config(tmp_path), parts, tmp_path / "season.mp3")

    assert result.status is CondenseStatus.CONDENSE_FAILED
    assert "boom" in (result.failure_reason or "")


def test_merge_condensed_tags_the_merged_file(tmp_path, monkeypatch):
    tagged: dict = {}
    monkeypatch.setattr(audio_condenser, "tag_audio_file", lambda path, meta: tagged.update(path=path, meta=meta))
    parts = [CondensedPart(tmp_path / "0000.mp3", ((0, 1000, "a"),), 1000)]
    meta = TrackMetadata(title="Season 1", album="Season 1")

    result = merge_condensed(_StubCondenser(), _make_config(tmp_path), parts, tmp_path / "season.mp3", metadata=meta)

    assert result.tag_error is None
    assert tagged == {"path": tmp_path / "season.mp3", "meta": meta}


_VENDOR_FFMPEG = Path(__file__).resolve().parents[2] / "vendor" / "ffmpeg"


@pytest.mark.skipif(not (_VENDOR_FFMPEG / "ffmpeg").is_file(), reason="needs the vendored ffmpeg")
@pytest.mark.parametrize("suffix", [".mp3", ".opus"])
def test_merged_cues_start_where_each_part_starts_in_the_merged_audio(tmp_path, suffix):
    """B3-001: the merged sidecar must not drift from the merged audio. A lossy
    part copied into the merge keeps its encoder delay/pre-skip as samples, so
    its probed length is not its advance in the merged stream."""
    from array import array

    from anki_miner.config import AnkiMinerConfig
    from anki_miner.gui.workers.condense_worker import plan_merge_part_paths

    ffmpeg, ffprobe = str(_VENDOR_FFMPEG / "ffmpeg"), str(_VENDOR_FFMPEG / "ffprobe")
    cfg = AnkiMinerConfig(media_temp_folder=tmp_path / "tmp", ffmpeg_location=ffmpeg, ffprobe_location=ffprobe)
    cfg.media_temp_folder.mkdir()
    src = tmp_path / "src.mkv"
    tone = "sine=frequency=440:sample_rate=44100:duration=60,volume='if(between(t,1,6),1,0)':eval=frame"
    subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", tone, "-c:a", "aac", str(src)], check=True)
    svc = AudioCondenserService(cfg)
    # Each part: the tone (1-6 s) under its one cue at 0 ms, then 18.7 s of silence.
    periods = [(1000, 6000), (10000, 17500), (30000, 41234)]
    parts = []
    for path in plan_merge_part_paths(4, tmp_path / "staging"):
        path.parent.mkdir(exist_ok=True)
        assert svc.condense(src, periods, path, uniform_layout=True) == (True, None)
        parts.append(CondensedPart(path, ((0, 5000, path.stem),), 23734))
    merged = tmp_path / f"season{suffix}"

    result = merge_condensed(svc, cfg, parts, merged, write_subs=True)

    assert result.status is CondenseStatus.SUCCESS and result.sidecar_error is None
    rate = 8000
    pcm = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(merged), "-f", "s16le", "-ac", "1", "-ar", str(rate), "-"],
        capture_output=True,
        check=True,
    ).stdout
    loud = [i for i, sample in enumerate(array("h", pcm)) if abs(sample) > 2000]
    onsets = [loud[0]] + [b for a, b in zip(loud, loud[1:], strict=False) if b - a > rate]
    cues = merged.with_suffix(".lrc").read_text(encoding="utf-8").splitlines()[0::2]
    cue_s = [int(line[1:3]) * 60 + float(line[4:9]) for line in cues]
    assert len(onsets) == len(cue_s) == 4
    for onset, cue in zip(onsets, cue_s, strict=True):
        assert abs(cue - onset / rate) <= 0.03, (cue, onset / rate)


_PATH_FFMPEG, _PATH_FFPROBE = shutil.which("ffmpeg"), shutil.which("ffprobe")


@pytest.mark.parametrize(
    ("ffmpeg", "ffprobe"),
    [
        pytest.param(
            str(_VENDOR_FFMPEG / "ffmpeg"),
            str(_VENDOR_FFMPEG / "ffprobe"),
            marks=pytest.mark.skipif(not (_VENDOR_FFMPEG / "ffmpeg").is_file(), reason="needs the vendored ffmpeg"),
            id="vendored",
        ),
        pytest.param(
            _PATH_FFMPEG,
            _PATH_FFPROBE,
            marks=pytest.mark.skipif(not (_PATH_FFMPEG and _PATH_FFPROBE), reason="needs ffmpeg on PATH"),
            id="path",
        ),
    ],
)
def test_condensed_cues_stay_on_their_lines_across_a_whole_file(tmp_path, ffmpeg, ffprobe):
    """B3b-004: each period's kept length must equal its interval. The old
    aselect kept whole decoder frames (4096 samples for FLAC), so the cue
    timeline drifted from the audio as a random walk over the file.

    Also on the system ffmpeg: Ubuntu's 8.0.1-3ubuntu2 ships an aselect that
    passes every frame, which the app refused to condense with at all."""
    import math
    import random
    import wave
    from array import array

    from anki_miner.config import AnkiMinerConfig

    cfg = AnkiMinerConfig(media_temp_folder=tmp_path / "tmp", ffmpeg_location=ffmpeg, ffprobe_location=ffprobe)
    cfg.media_temp_folder.mkdir()
    rng = random.Random(1119)
    events = []
    t = 1000
    for i in range(80):
        duration = rng.randint(800, 2000)
        events.append((t, t + duration, f"line {i}"))
        t += duration + rng.randint(1200, 3000)
    rate = 48000
    pcm = array("h", bytes(2 * (t + 2000) * rate // 1000))
    burst = [int(16000 * math.sin(2 * math.pi * 1000 * n / rate)) for n in range(rate // 100)]
    for start, _end, _text in events:
        offset = start * rate // 1000
        pcm[offset : offset + len(burst)] = array("h", burst)
    wav = tmp_path / "src.wav"
    with wave.open(str(wav), "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(rate)
        fh.writeframes(pcm.tobytes())
    src = tmp_path / "src.mkv"
    subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(wav), "-c:a", "flac", str(src)], check=True)
    periods = build_periods(events, 500)
    out = tmp_path / "condensed.flac"

    assert AudioCondenserService(cfg).condense(src, periods, out) == (True, None)

    decoded = array(
        "h",
        subprocess.run(
            [ffmpeg, "-v", "error", "-i", str(out), "-f", "s16le", "-ac", "1", "-ar", str(rate), "-"],
            capture_output=True,
            check=True,
        ).stdout,
    )
    loud = [i for i, sample in enumerate(decoded) if abs(sample) > 2000]
    onsets = [loud[0]] + [b for a, b in zip(loud, loud[1:], strict=False) if b - a > rate // 10]
    cues = map_events_to_condensed(events, periods)
    assert len(onsets) == len(cues) == len(events)
    drift_ms = [onset * 1000 / rate - cue_start for onset, (cue_start, _e, _t) in zip(onsets, cues, strict=True)]
    assert max(abs(d) for d in drift_ms) <= 20, drift_ms
    expected_ms = sum(end - start for start, end in periods)
    assert abs(len(decoded) * 1000 / rate - expected_ms) <= 20


def test_extract_embedded_subtitle_gives_each_call_its_own_file(tmp_path):
    """Condense and Retime share media_temp_folder and can run at once on videos
    with the same stem (two seasons' "Episode 01.mkv"); each extraction needs its
    own file, or one tool reads or deletes the other's subtitle."""
    svc = _service(tmp_path)
    stream = _sub_stream(sub_index=0, codec="subrip")
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory({}, [], returncode=0)),
    ):
        season1 = svc.extract_embedded_subtitle(Path("/s1/Episode 01.mkv"), stream, tmp_path)
        season2 = svc.extract_embedded_subtitle(Path("/s2/Episode 01.mkv"), stream, tmp_path)

    assert season1 is not None and season2 is not None
    assert season1 != season2


def test_extract_embedded_subtitle_handles_a_long_cjk_video_name(tmp_path):
    """B3-002: a legal 243-byte stem must not push the temp name past NAME_MAX."""
    svc = _service(tmp_path)
    stream = _sub_stream(sub_index=0, codec="subrip")
    video = tmp_path / ("【推しの子】第一話「母と子」" + "あ" * 66 + ".mkv")
    with (
        patch(_RESOLVE, return_value="ffmpeg"),
        patch(_POPEN, side_effect=_factory({}, [], returncode=0)),
    ):
        out = svc.extract_embedded_subtitle(video, stream, tmp_path)

    assert out is not None
    assert len(out.name.encode("utf-8")) <= 255
    assert out.suffix == ".srt"


def test_a_signs_track_loses_to_the_full_dialogue_track():
    """MS-06: Condense picks the full dialogue track, not a signs-and-songs track listed first."""
    from anki_miner.services.audio_condenser import _pick_subtitle_stream
    from anki_miner.utils.audio_track_detector import SubtitleStream

    signs = SubtitleStream(
        index=2, sub_index=0, codec_name="ass", language_tag="jpn", title="Signs & Songs", is_text=True
    )
    full = SubtitleStream(
        index=3, sub_index=1, codec_name="ass", language_tag="jpn", title="Full Subtitles", is_text=True
    )
    assert _pick_subtitle_stream([signs, full], None, frozenset({"jpn", "ja"})) is full
