"""Tests for CondenseTab (Audio Condenser GUI tab).

Covers:
- ffmpeg-availability guard: present → Condense enabled, notice hidden;
  absent → button disabled, notice visible.
- Single-mode item collection: media set → [CondenseItem]; missing media → warning;
  audio-only media accepted; explicit-sub picked disables the subtitle-track row.
- Folder-mode item collection: with subtitle folder → episode-number pairing
  (patched matcher) + "Matched N of M" logged; without → per-file auto-detect scan.
- Worker kwargs assembled from widget/config state (monkeypatched CondenseWorker).
- Unwritable-output abort.
- Cancel flips buttons + calls worker.cancel; reentrancy guard.
- update_config refreshes option defaults when idle, NOT during a run.

The shared ``_ToolTabBase`` contract (construction, mode toggle, Output row,
worker lifecycle, skipped-file log) is tested once in ``test_tool_tab_contract.py``.

No real ffmpeg/ffprobe runs: CondenseWorker and the availability check are patched.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from anki_miner.gui.widgets.condense_tab import (
    CONDENSE_AUDIO_EXTENSIONS,
    CONDENSE_MEDIA_EXTENSIONS,
    CondenseTab,
)
from anki_miner.gui.workers.condense_worker import CondenseItem
from anki_miner.utils.file_pairing import FilePair
from tests.unit._tool_tab_harness import FakeToolWorker as _FakeWorker
from tests.unit._tool_tab_harness import capture_slots as _capture_signal_slots
from tests.unit._tool_tab_harness import make_config as _make_config

# ---------------------------------------------------------------------------
# Patch-target constants
# ---------------------------------------------------------------------------

_AVAILABLE = "anki_miner.gui.widgets.condense_tab.CondenseTab._ffmpeg_available"
_COMPUTE_AVAILABLE = "anki_miner.gui.widgets.condense_tab.CondenseTab._compute_ffmpeg_available"
_OS_ACCESS = "anki_miner.gui.widgets._tool_tab_base.os.access"
_WORKER_CLS = "anki_miner.gui.widgets.condense_tab.CondenseWorker"
_FIND_PAIRS = "anki_miner.gui.widgets.condense_tab.FilePairMatcher.find_pairs_by_episode_number"
_WARN = "anki_miner.gui.widgets.condense_tab.QMessageBox.warning"
_LIST_AUDIO = "anki_miner.gui.widgets.condense_tab.list_audio_streams"
_LIST_SUBS = "anki_miner.gui.widgets.condense_tab.list_subtitle_streams"
_AUDIO_DIALOG = "anki_miner.gui.widgets.condense_tab.AudioTracksDialog"
_SUB_DIALOG = "anki_miner.gui.widgets.condense_tab.SubtitleTracksDialog"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_tab(config, qtbot):
    """Construct a CondenseTab with ffmpeg patched available=True."""
    with patch(_COMPUTE_AVAILABLE, return_value=True):
        tab = CondenseTab(config)
        qtbot.addWidget(tab)
        assert tab._availability_worker.wait(3000)
        qtbot.waitUntil(tab.condense_button.isEnabled, timeout=3000)
    return tab


def _start_condense(tab, qtbot, fake_worker, *, folder_mode=False):
    """Click Condense with availability + writability patched; return the worker mock.

    Folder mode's item collection runs off the GUI thread; ``folder_mode=True``
    waits for the worker to actually start instead of asserting right after
    the click. Single-file mode stays fully synchronous — no wait needed, and
    a test asserting the worker never started (a rejected metadata dialog)
    would hang waiting for a start that's never coming.
    """
    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker) as worker_cls,
    ):
        tab.condense_button.click()
        if folder_mode:
            qtbot.waitUntil(lambda: fake_worker._started, timeout=3000)
    return worker_cls


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


def test_update_config_swaps_config(qtbot, tmp_path):
    """update_config adopts the new config."""
    import dataclasses

    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)

    new_config = dataclasses.replace(config, ffmpeg_location="/some/path")
    with patch(_AVAILABLE, return_value=True):
        tab.update_config(new_config)

    assert tab.config is new_config


def test_media_extensions_include_audio(qtbot, tmp_path):
    """Condenser media set includes audio-only containers (D12)."""
    assert ".mp3" in CONDENSE_MEDIA_EXTENSIONS
    assert ".flac" in CONDENSE_MEDIA_EXTENSIONS
    assert CONDENSE_AUDIO_EXTENSIONS <= CONDENSE_MEDIA_EXTENSIONS


# ---------------------------------------------------------------------------
# Availability guard
# ---------------------------------------------------------------------------


def test_ffmpeg_present_enables_condense(qtbot, tmp_path):
    """ffmpeg present → Condense enabled, notice hidden."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab.condense_button.isEnabled()
    assert tab.engine_notice_label.isHidden()


def test_ffmpeg_absent_disables_condense(qtbot, tmp_path):
    """ffmpeg absent → Condense disabled, notice visible."""
    config = _make_config(tmp_path)
    with patch(_COMPUTE_AVAILABLE, return_value=False):
        tab = CondenseTab(config)
        assert tab._availability_worker.wait(3000)
        qtbot.waitUntil(lambda: not tab.engine_notice_label.isHidden(), timeout=3000)
    qtbot.addWidget(tab)
    assert not tab.condense_button.isEnabled()
    assert not tab.engine_notice_label.isHidden()


def test_ffmpeg_available_via_path_check(qtbot, tmp_path):
    """Both binaries resolve to PATH literals → shutil.which decides availability."""
    config = _make_config(tmp_path)
    with (
        patch("anki_miner.gui.widgets.condense_tab.resolve_ffmpeg", return_value="ffmpeg"),
        patch("anki_miner.gui.widgets.condense_tab.resolve_ffprobe", return_value="ffprobe"),
        patch("anki_miner.utils.ffmpeg_resolver.shutil.which", return_value="/usr/bin/x"),
    ):
        tab = CondenseTab(config)
        assert tab._availability_worker.wait(3000)
        qtbot.waitUntil(tab.condense_button.isEnabled, timeout=3000)
    qtbot.addWidget(tab)
    assert tab.condense_button.isEnabled()


def test_ffmpeg_unavailable_via_path_check(qtbot, tmp_path):
    """A PATH literal that shutil.which cannot find → unavailable."""
    config = _make_config(tmp_path)
    with (
        patch("anki_miner.gui.widgets.condense_tab.resolve_ffmpeg", return_value="ffmpeg"),
        patch("anki_miner.gui.widgets.condense_tab.resolve_ffprobe", return_value="ffprobe"),
        patch("anki_miner.utils.ffmpeg_resolver.shutil.which", return_value=None),
    ):
        tab = CondenseTab(config)
        assert tab._availability_worker.wait(3000)
        qtbot.waitUntil(lambda: not tab.engine_notice_label.isHidden(), timeout=3000)
    qtbot.addWidget(tab)
    assert not tab.condense_button.isEnabled()


# ---------------------------------------------------------------------------
# Mode toggle
# ---------------------------------------------------------------------------


def test_subtitle_track_choice_disabled_when_explicit_sub_picked(qtbot, tmp_path):
    """Picking an explicit subtitle file disables "Subtitle track…"."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab.subtitle_track_action.isEnabled()

    tab.subtitle_file_selector.set_path(str(tmp_path / "episode.srt"))
    assert not tab.subtitle_track_action.isEnabled()

    tab.subtitle_file_selector.set_path("")
    assert tab.subtitle_track_action.isEnabled()


def test_one_tracks_button_replaces_the_two_track_rows(qtbot, tmp_path):
    """E08: the track overrides are one menu on the Media File row."""
    tab = _make_tab(_make_config(tmp_path), qtbot)

    assert [a.text() for a in tab.tracks_button.menu().actions()] == ["Audio track…", "Subtitle track…"]
    assert not hasattr(tab, "audio_track_row_widget")
    assert tab.track_summary_label.isHidden()


def test_the_subtitle_hint_is_now_a_placeholder(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)

    assert tab.subtitle_file_selector.input.placeholderText() == "Optional — found automatically"


def test_the_offset_is_seconds_like_the_mining_screens(qtbot, tmp_path):
    """E15: "Subtitle offset", the mining screens' sign tooltip; stored in ms.

    Three decimals, not the mining screens' two: config stores whole
    milliseconds, so a stored value has to round-trip (B4.4).
    """
    tab = _make_tab(_make_config(tmp_path), qtbot)

    assert tab.offset_spinbox.decimals() == 3
    assert tab.offset_spinbox.suffix() == " seconds"
    assert tab.offset_spinbox.toolTip() == "Adjust subtitle timing (positive = later, negative = earlier)"
    tab.offset_spinbox.setValue(-1.25)
    assert tab.config.condenser_offset_ms == -1250


def test_a_millisecond_offset_survives_an_unrelated_edit(qtbot, tmp_path):
    """B4.4: a stored -321 ms stays -321 when another option is edited."""
    tab = _make_tab(replace(_make_config(tmp_path), condenser_offset_ms=-321), qtbot)

    assert tab._offset_ms() == -321
    assert tab._options_differ_from_widgets() is False

    tab.padding_spinbox.setValue(tab.padding_spinbox.value() + 50)

    assert tab.config.condenser_offset_ms == -321


# ---------------------------------------------------------------------------
# Single-mode item collection
# ---------------------------------------------------------------------------


def test_single_mode_collects_item_without_sub(qtbot, tmp_path):
    """Media set, no subtitle → [CondenseItem(media, None)]."""
    config = _make_config(tmp_path)
    media = tmp_path / "episode.mkv"
    media.write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.media_file_selector.set_path(str(media))

    items = tab._collect_single_item()
    assert items == [CondenseItem(media, None)]


def test_single_mode_collects_item_with_sub(qtbot, tmp_path):
    """Media + subtitle set → [CondenseItem(media, sub)]."""
    config = _make_config(tmp_path)
    media = tmp_path / "episode.mkv"
    sub = tmp_path / "episode.srt"
    media.write_bytes(b"fake")
    sub.write_text("1\n")

    tab = _make_tab(config, qtbot)
    tab.media_file_selector.set_path(str(media))
    tab.subtitle_file_selector.set_path(str(sub))

    items = tab._collect_single_item()
    assert items == [CondenseItem(media, sub)]


def test_single_mode_accepts_audio_only_file(qtbot, tmp_path):
    """An audio-only .mp3 is accepted as media (D12)."""
    config = _make_config(tmp_path)
    media = tmp_path / "episode.mp3"
    media.write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.media_file_selector.set_path(str(media))

    items = tab._collect_single_item()
    assert items == [CondenseItem(media, None)]


def test_single_mode_missing_media_warns(qtbot, tmp_path):
    """No media selected → warning, returns []."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    items = tab._collect_single_item()
    assert tab.issue_banner().current_issue() is not None
    assert items == []


def test_single_mode_nonexistent_media_warns(qtbot, tmp_path):
    """Media path that is not a file → warning, returns []."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.media_file_selector.set_path(str(tmp_path / "nope.mkv"))
    items = tab._collect_single_item()
    assert tab.issue_banner().current_issue() is not None
    assert items == []


def test_single_mode_nonexistent_sub_warns(qtbot, tmp_path):
    """An explicit subtitle path that is not a file → warning, returns []."""
    config = _make_config(tmp_path)
    media = tmp_path / "episode.mkv"
    media.write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.media_file_selector.set_path(str(media))
    tab.subtitle_file_selector.set_path(str(tmp_path / "nope.srt"))

    items = tab._collect_single_item()
    assert tab.issue_banner().current_issue() is not None
    assert items == []


# ---------------------------------------------------------------------------
# Folder-mode item collection
# ---------------------------------------------------------------------------


def test_folder_mode_auto_scans_media(qtbot, tmp_path):
    """Folder mode, no subtitle folder → sorted media scan, non-media excluded."""
    config = _make_config(tmp_path)
    media_folder = tmp_path / "media"
    media_folder.mkdir()
    m1 = media_folder / "ep01.mkv"
    m2 = media_folder / "ep02.mp3"  # audio-only accepted
    junk = media_folder / "notes.txt"
    for p in (m1, m2, junk):
        p.write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(media_folder))

    result: list[list[CondenseItem]] = []
    tab._collect_folder_items_async(result.append)
    qtbot.waitUntil(lambda: bool(result), timeout=3000)
    assert result[0] == [CondenseItem(m1, None), CondenseItem(m2, None)]


def test_folder_mode_auto_scan_skips_appledouble_sidecars(qtbot, tmp_path):
    """A macOS ``._`` sidecar keeps the media extension; it is not its own job."""
    config = _make_config(tmp_path)
    media_folder = tmp_path / "media"
    media_folder.mkdir()
    m1 = media_folder / "ep01.mkv"
    m1.write_bytes(b"fake")
    (media_folder / "._ep01.mkv").write_bytes(b"\x00\x05\x16\x07")

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(media_folder))

    result: list[list[CondenseItem]] = []
    tab._collect_folder_items_async(result.append)
    qtbot.waitUntil(lambda: bool(result), timeout=3000)
    assert result[0] == [CondenseItem(m1, None)]


def test_folder_mode_empty_folder_warns(qtbot, tmp_path):
    """Folder mode with no media files → warning, returns []."""
    config = _make_config(tmp_path)
    media_folder = tmp_path / "media"
    media_folder.mkdir()
    (media_folder / "notes.txt").write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(media_folder))

    result: list[list[CondenseItem]] = []
    tab._collect_folder_items_async(result.append)
    qtbot.waitUntil(lambda: tab.issue_banner().current_issue() is not None, timeout=3000)
    assert result == [[]]


def test_folder_mode_missing_media_folder_warns(qtbot, tmp_path):
    """No media folder selected → warning, returns [] — synchronously, before
    any scan is dispatched (no folder picked yet to scan). on_items is still
    called with [] so the caller (_on_condense) re-enables the run button."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    result: list[list[CondenseItem]] = []
    tab._collect_folder_items_async(result.append)
    assert tab.issue_banner().current_issue() is not None
    assert result == [[]]


def test_folder_mode_with_subfolder_pairs_and_logs(qtbot, tmp_path):
    """Folder mode + subtitle folder → episode pairing + 'Matched N of M' logged."""
    config = _make_config(tmp_path)
    media_folder = tmp_path / "media"
    sub_folder = tmp_path / "subs"
    media_folder.mkdir()
    sub_folder.mkdir()
    m1 = media_folder / "ep01.mkv"
    m2 = media_folder / "ep02.mkv"
    m1.write_bytes(b"fake")
    m2.write_bytes(b"fake")
    s1 = sub_folder / "ep01.srt"
    s2 = sub_folder / "ep02.srt"
    s1.write_text("1\n")
    s2.write_text("1\n")

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(media_folder))
    tab.subtitle_folder_selector.set_path(str(sub_folder))

    fake_pairs = [FilePair(m1, s1), FilePair(m2, s2)]
    result: list[list[CondenseItem]] = []
    with patch(_FIND_PAIRS, return_value=fake_pairs) as find_pairs:
        tab._collect_folder_items_async(result.append)
        qtbot.waitUntil(lambda: bool(result), timeout=3000)

    assert result[0] == [CondenseItem(m1, s1), CondenseItem(m2, s2)]
    # Condenser extension sets are forwarded to the matcher.
    assert find_pairs.call_args.kwargs["video_extensions"] is CONDENSE_MEDIA_EXTENSIONS
    log_text = tab.log_widget.text_edit.toPlainText()
    assert "Matched 2 of 2" in log_text


def _folder_with_previous_outputs(tmp_path: Path) -> tuple[Path, Path]:
    """A folder a previous Condense run wrote into "Next to source"."""
    folder = tmp_path / "Anime"
    folder.mkdir()
    media = folder / "Anime - 01.mkv"
    media.write_bytes(b"fake")
    (folder / "Anime - 01.ja.ass").write_text("[Script Info]\n")
    (folder / "Anime - 01_condensed.mp3").write_bytes(b"old")
    (folder / "Anime - 01_condensed.srt").write_text("1\n")
    return folder, media


def test_folder_scan_skips_previous_condensed_outputs(qtbot, tmp_path):
    """X4-003: a second run over the same folder must not queue its own outputs."""
    folder, media = _folder_with_previous_outputs(tmp_path)
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(folder))

    result: list[list[CondenseItem]] = []
    tab._collect_folder_items_async(result.append)
    qtbot.waitUntil(lambda: bool(result), timeout=3000)

    assert result[0] == [CondenseItem(media, None)]


def test_folder_pairing_skips_previous_condensed_outputs(qtbot, tmp_path):
    """X4-003: the subtitle-folder pairing scan also drops the previous outputs."""
    folder, media = _folder_with_previous_outputs(tmp_path)
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(folder))
    tab.subtitle_folder_selector.set_path(str(folder))

    result: list[list[CondenseItem]] = []
    tab._collect_folder_items_async(result.append)
    qtbot.waitUntil(lambda: bool(result), timeout=3000)

    assert [item.media for item in result[0]] == [media]
    assert "Matched 1 of 1" in tab.log_widget.text_edit.toPlainText()


def test_folder_mode_subfolder_unmatched_logs_warning(qtbot, tmp_path):
    """Fewer matches than media files logs a WARNING, not an ERROR.

    An ERROR here raised the never-self-dismissing run_problem banner ("Some
    files could not be condensed.") before the run had even started.
    """
    config = _make_config(tmp_path)
    media_folder = tmp_path / "media"
    sub_folder = tmp_path / "subs"
    media_folder.mkdir()
    sub_folder.mkdir()
    m1 = media_folder / "ep01.mkv"
    m2 = media_folder / "ep02.mkv"
    m1.write_bytes(b"fake")
    m2.write_bytes(b"fake")
    s1 = sub_folder / "ep01.srt"
    s1.write_text("1\n")

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(media_folder))
    tab.subtitle_folder_selector.set_path(str(sub_folder))

    result: list[list[CondenseItem]] = []
    with patch(_FIND_PAIRS, return_value=[FilePair(m1, s1)]):
        tab._collect_folder_items_async(result.append)
        qtbot.waitUntil(lambda: bool(result), timeout=3000)

    assert result[0] == [CondenseItem(m1, s1)]
    log_text = tab.log_widget.text_edit.toPlainText()
    assert "Matched 1 of 2" in log_text
    assert "No subtitle found for: ep02.mkv." in log_text
    assert tab.issue_banner().current_issue() is None


def test_folder_mode_subfolder_sidecars_are_not_counted_as_media(qtbot, tmp_path):
    """macOS ``._`` sidecars in both folders neither pair nor count as unmatched."""
    config = _make_config(tmp_path)
    media_folder = tmp_path / "media"
    sub_folder = tmp_path / "subs"
    media_folder.mkdir()
    sub_folder.mkdir()
    m1 = media_folder / "ep01.mkv"
    m1.write_bytes(b"fake")
    s1 = sub_folder / "ep01.srt"
    s1.write_text("1\n")
    (media_folder / "._ep01.mkv").write_bytes(b"\x00\x05\x16\x07")
    (sub_folder / "._ep01.srt").write_bytes(b"\x00\x05\x16\x07")

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(media_folder))
    tab.subtitle_folder_selector.set_path(str(sub_folder))

    result: list[list[CondenseItem]] = []
    tab._collect_folder_items_async(result.append)
    qtbot.waitUntil(lambda: bool(result), timeout=3000)

    assert result[0] == [CondenseItem(m1, s1)]
    log_text = tab.log_widget.text_edit.toPlainText()
    assert "Matched 1 of 1" in log_text
    assert "No subtitle found" not in log_text


def test_folder_mode_empty_media_folder_does_not_blame_the_subtitles(qtbot, tmp_path):
    media_folder = tmp_path / "media"
    sub_folder = tmp_path / "subs"
    media_folder.mkdir()
    sub_folder.mkdir()
    (sub_folder / "ep01.srt").write_text("1\n")
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(media_folder))
    tab.subtitle_folder_selector.set_path(str(sub_folder))

    result: list[list[CondenseItem]] = []
    tab._collect_folder_items_async(result.append)
    qtbot.waitUntil(lambda: bool(result), timeout=3000)

    assert result == [[]]
    assert tab.issue_banner().current_issue().summary == "No media files were found in that folder."
    assert "Matched" not in tab.log_widget.text_edit.toPlainText()


def test_folder_mode_subfolder_no_pairs_warns(qtbot, tmp_path):
    """Subtitle folder with no matched pairs → warning, returns []."""
    config = _make_config(tmp_path)
    media_folder = tmp_path / "media"
    sub_folder = tmp_path / "subs"
    media_folder.mkdir()
    sub_folder.mkdir()
    (media_folder / "ep01.mkv").write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(media_folder))
    tab.subtitle_folder_selector.set_path(str(sub_folder))

    result: list[list[CondenseItem]] = []
    with patch(_FIND_PAIRS, return_value=[]):
        tab._collect_folder_items_async(result.append)
        qtbot.waitUntil(lambda: tab.issue_banner().current_issue() is not None, timeout=3000)

    assert result == [[]]


def test_pairing_summary_survives_log_clear_on_start(qtbot, tmp_path):
    """The 'Matched N of M' line logged during collection survives the pre-run
    log clear (clear happens before item collection, not after)."""
    config = _make_config(tmp_path)
    media_folder = tmp_path / "media"
    sub_folder = tmp_path / "subs"
    media_folder.mkdir()
    sub_folder.mkdir()
    m1 = media_folder / "ep01.mkv"
    m2 = media_folder / "ep02.mkv"
    m1.write_bytes(b"fake")
    m2.write_bytes(b"fake")
    s1 = sub_folder / "ep01.srt"
    s2 = sub_folder / "ep02.srt"
    s1.write_text("1\n")
    s2.write_text("1\n")

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(media_folder))
    tab.subtitle_folder_selector.set_path(str(sub_folder))

    fake_pairs = [FilePair(m1, s1), FilePair(m2, s2)]
    fake_worker = _FakeWorker()
    with (
        patch(_FIND_PAIRS, return_value=fake_pairs),
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker),
    ):
        tab.condense_button.click()
        qtbot.waitUntil(lambda: fake_worker._started, timeout=3000)

    assert fake_worker._started
    assert "Matched 2 of 2" in tab.log_widget.text_edit.toPlainText()


def test_folder_same_stem_outputs_are_rejected_before_worker_start(qtbot, tmp_path):
    config = _make_config(tmp_path)
    media_folder = tmp_path / "media"
    media_folder.mkdir()
    for suffix in (".mkv", ".mp4"):
        (media_folder / f"episode{suffix}").write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(media_folder))

    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS) as worker_cls,
    ):
        tab._on_condense()
        qtbot.waitUntil(lambda: tab.issue_banner().current_issue() is not None, timeout=3000)

    worker_cls.assert_not_called()
    issue = tab.issue_banner().current_issue()
    assert issue is not None
    assert "same output" in issue.summary.lower()
    assert "episode.mkv" in issue.details
    assert "episode.mp4" in issue.details
    assert "episode_condensed.mp3" in issue.details


# ---------------------------------------------------------------------------
# Worker kwargs assembly
# ---------------------------------------------------------------------------


def test_worker_kwargs_from_widget_state_single(qtbot, tmp_path):
    """Single-mode Condense forwards widget/config state as worker kwargs."""
    config = _make_config(tmp_path)
    media = tmp_path / "episode.mkv"
    sub = tmp_path / "episode.srt"
    media.write_bytes(b"fake")
    sub.write_text("1\n")

    tab = _make_tab(config, qtbot)
    tab.media_file_selector.set_path(str(media))
    tab.subtitle_file_selector.set_path(str(sub))
    tab.padding_spinbox.setValue(700)
    tab.offset_spinbox.setValue(-0.25)
    tab.format_combo.setCurrentIndex(tab.format_combo.findData("opus"))
    tab.write_subs_checkbox.setChecked(True)
    tab.overwrite_checkbox.setChecked(True)

    fake_worker = _FakeWorker()
    worker_cls = _start_condense(tab, qtbot, fake_worker)

    assert worker_cls.call_count == 1
    args, kwargs = worker_cls.call_args
    # Editing the run options now folds them into tab.config (persistence);
    # the worker receives that live config, carrying the edited values.
    assert args[0] is tab.config
    assert args[0].condenser_padding_ms == 700
    assert args[1] == [CondenseItem(media, sub)]
    assert kwargs["output_dir"] is None
    assert kwargs["output_paths"] == [tmp_path / "episode_condensed.opus"]
    assert kwargs["overwrite"] is True
    assert kwargs["padding_ms"] == 700
    assert kwargs["offset_ms"] == -250
    assert kwargs["output_format"] == "opus"
    assert kwargs["bitrate_kbps"] == 96
    assert kwargs["filtered_chars"] == "♪♫♬♩〜～"
    assert kwargs["write_subs"] is True
    assert kwargs["audio_track_override"] is None
    assert kwargs["subtitle_track_override"] is None
    assert fake_worker._started
    assert not tab.condense_button.isEnabled()


def test_worker_kwargs_single_track_overrides_forwarded(qtbot, tmp_path):
    """Single-mode track overrides are forwarded to the worker."""
    config = _make_config(tmp_path)
    media = tmp_path / "episode.mkv"
    media.write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.media_file_selector.set_path(str(media))
    tab._audio_track_override = 2
    tab._subtitle_track_override = 1

    fake_worker = _FakeWorker()
    worker_cls = _start_condense(tab, qtbot, fake_worker)

    kwargs = worker_cls.call_args.kwargs
    assert kwargs["audio_track_override"] == 2
    assert kwargs["subtitle_track_override"] == 1


def test_worker_track_overrides_none_in_folder_mode(qtbot, tmp_path):
    """Folder mode ignores single-mode track overrides (auto-detect per file)."""
    config = _make_config(tmp_path)
    media_folder = tmp_path / "media"
    media_folder.mkdir()
    m1 = media_folder / "ep01.mkv"
    m1.write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    # Leave a stale single-mode override, then switch to folder mode.
    tab._audio_track_override = 3
    tab._subtitle_track_override = 4
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(media_folder))

    fake_worker = _FakeWorker()
    worker_cls = _start_condense(tab, qtbot, fake_worker, folder_mode=True)

    args, kwargs = worker_cls.call_args
    assert args[1] == [CondenseItem(m1, None)]
    assert kwargs["audio_track_override"] is None
    assert kwargs["subtitle_track_override"] is None


def test_custom_output_dir_forwarded(qtbot, tmp_path):
    """A chosen output folder is forwarded as output_dir."""
    config = _make_config(tmp_path)
    media = tmp_path / "episode.mkv"
    media.write_bytes(b"fake")
    out = tmp_path / "out"
    out.mkdir()

    tab = _make_tab(config, qtbot)
    tab.media_file_selector.set_path(str(media))
    tab._custom_output_dir = out

    fake_worker = _FakeWorker()
    worker_cls = _start_condense(tab, qtbot, fake_worker)

    assert worker_cls.call_args.kwargs["output_dir"] == out


def test_unwritable_output_aborts_no_worker(qtbot, tmp_path):
    """Unwritable output dir aborts before a worker is created, with its own banner.

    Not a logged ERROR: that raises the generic run_problem banner ("Some files
    could not be condensed.") about a run that never started.
    """
    config = _make_config(tmp_path)
    media = tmp_path / "episode.mkv"
    media.write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.media_file_selector.set_path(str(media))

    issues: list[object] = []
    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=False),
        patch(_WORKER_CLS, side_effect=AssertionError("worker must not be created")),
        patch.object(tab, "show_screen_issue", side_effect=issues.append),
    ):
        tab.condense_button.click()

    assert tab.worker_thread is None
    assert issues, "refusal must raise a ScreenIssue, not a log line"
    assert issues[0].summary == "Output folder is not writable."
    assert issues[0].summary != tab._strings.run_problem
    assert issues[0].details == str(media.parent)


def test_second_condense_refused_while_running(qtbot, tmp_path):
    """A second Condense while the worker runs must not start a new one."""
    config = _make_config(tmp_path)
    media = tmp_path / "episode.mkv"
    media.write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.media_file_selector.set_path(str(media))

    fake_worker = _FakeWorker()
    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker) as worker_cls,
    ):
        tab.condense_button.click()  # starts worker (isRunning → True)
        tab.condense_button.setEnabled(True)  # simulate premature re-enable
        tab.condense_button.click()

    assert worker_cls.call_count == 1
    assert tab.worker_thread is fake_worker


# ---------------------------------------------------------------------------
# Cancel + lifecycle
# ---------------------------------------------------------------------------


def test_cancel_flips_buttons_and_calls_worker_cancel(qtbot, tmp_path):
    """Cancel disables itself, relabels, and calls worker.cancel()."""
    config = _make_config(tmp_path)
    media = tmp_path / "episode.mkv"
    media.write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.media_file_selector.set_path(str(media))

    fake_worker = _FakeWorker()
    _start_condense(tab, qtbot, fake_worker)
    assert not tab.cancel_button.isHidden()

    tab._on_cancel()
    assert fake_worker._cancelled
    assert not tab.cancel_button.isEnabled()
    assert tab._cancelled is True


def test_queue_finished_re_enables_condense(qtbot, tmp_path):
    """queue_finished re-enables the Condense button and hides Cancel."""
    config = _make_config(tmp_path)
    media = tmp_path / "episode.mkv"
    media.write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.media_file_selector.set_path(str(media))

    fake_worker = _FakeWorker()
    slots = _capture_signal_slots(fake_worker.queue_finished)
    _start_condense(tab, qtbot, fake_worker)

    for slot in slots:
        slot()

    assert tab.condense_button.isEnabled()
    assert tab.cancel_button.isHidden()


# ---------------------------------------------------------------------------
# Worker signal slots
# ---------------------------------------------------------------------------


def test_file_finished_error_logs_error(qtbot, tmp_path):
    """file_finished(idx, None, error) logs the error text."""
    config = _make_config(tmp_path)
    media = tmp_path / "episode.mkv"
    media.write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.media_file_selector.set_path(str(media))

    fake_worker = _FakeWorker()
    slots = _capture_signal_slots(fake_worker.file_finished)
    _start_condense(tab, qtbot, fake_worker)

    for slot in slots:
        slot(0, None, "boom")

    assert "boom" in tab.log_widget.text_edit.toPlainText()


# ---------------------------------------------------------------------------
# update_config option-default refresh (idle-only)
# ---------------------------------------------------------------------------


def _config_with_defaults(tmp_path: Path):
    """A config carrying non-default condenser_* values."""
    return replace(
        _make_config(tmp_path),
        condenser_padding_ms=1234,
        condenser_offset_ms=-321,
        condenser_output_format="flac",
        condenser_write_subtitles=True,
        condenser_tag_outputs=True,
        condenser_filtered_chars="XYZ",
        condenser_merge_output=True,
    )


def test_update_config_refreshes_defaults_when_idle(qtbot, tmp_path):
    """update_config re-seeds option widgets from the new config while idle."""
    tab = _make_tab(_make_config(tmp_path), qtbot)

    with patch(_AVAILABLE, return_value=True):
        tab.update_config(_config_with_defaults(tmp_path))

    assert tab.padding_spinbox.value() == 1234
    assert tab.offset_spinbox.value() == pytest.approx(-0.321)
    assert tab.format_combo.currentData() == "flac"
    assert tab.write_subs_checkbox.isChecked() is True
    assert tab.tag_outputs_checkbox.isChecked() is True


def test_update_config_does_not_refresh_defaults_during_run(qtbot, tmp_path):
    """A run in flight keeps its option widgets; update_config must not re-seed."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.padding_spinbox.setValue(500)
    tab.offset_spinbox.setValue(0)
    tab.flush_run_options()

    running = _FakeWorker()
    running._started = True  # isRunning() → True
    tab.worker_thread = running

    with patch(_AVAILABLE, return_value=True):
        tab.update_config(_config_with_defaults(tmp_path))

    # Widgets untouched during a run.
    assert tab.padding_spinbox.value() == 500
    assert tab.offset_spinbox.value() == 0
    # But the config handle itself is swapped.
    assert tab.config.condenser_padding_ms == 1234


def test_profile_switch_mid_run_reseeds_when_the_run_ends(qtbot, tmp_path):
    """The new profile's options must not be overwritten by the old profile's widgets."""
    tab = _make_tab(replace(_make_config(tmp_path), condenser_padding_ms=500), qtbot)
    running = _FakeWorker()
    running._started = True
    tab.worker_thread = running
    with patch(_AVAILABLE, return_value=True):
        tab.update_config(replace(tab.config, condenser_padding_ms=200, condenser_output_format="opus"))

    running._started = False
    tab._on_queue_finished()
    tab._on_worker_finished()

    assert tab.padding_spinbox.value() == 200
    assert tab.format_combo.currentData() == "opus"
    tab.write_subs_checkbox.setChecked(not tab.write_subs_checkbox.isChecked())
    assert tab.config.condenser_padding_ms == 200
    assert tab.config.condenser_output_format == "opus"


# ---------------------------------------------------------------------------
# Run-option persistence (run_options_changed) + refresh no-clobber
# ---------------------------------------------------------------------------


def test_editing_option_persists_to_config(qtbot, tmp_path):
    """Editing a run option updates config and emits run_options_changed."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    emitted: list = []
    tab.run_options_changed.connect(emitted.append)

    tab.padding_spinbox.setValue(777)
    tab.offset_spinbox.setValue(-0.25)
    tab.format_combo.setCurrentIndex(tab.format_combo.findData("flac"))
    tab.write_subs_checkbox.setChecked(True)
    tab.tag_outputs_checkbox.setChecked(True)

    assert tab.config.condenser_padding_ms == 777
    assert tab.config.condenser_offset_ms == -250
    assert tab.config.condenser_output_format == "flac"
    assert tab.config.condenser_write_subtitles is True
    assert tab.config.condenser_tag_outputs is True
    # Each edit emitted a fresh config carrying the new value.
    assert emitted
    assert emitted[-1].condenser_tag_outputs is True


def test_seeding_does_not_emit_run_options_changed(qtbot, tmp_path):
    """Construction/reseed seeds widgets without emitting run_options_changed."""
    emitted: list = []
    with patch(_COMPUTE_AVAILABLE, return_value=True):
        tab = CondenseTab(_make_config(tmp_path))
        assert tab._availability_worker.wait(3000)
        qtbot.waitUntil(tab.condense_button.isEnabled, timeout=3000)
    qtbot.addWidget(tab)
    tab.run_options_changed.connect(emitted.append)

    with patch(_AVAILABLE, return_value=True):
        tab.update_config(_config_with_defaults(tmp_path))

    assert emitted == []


def test_unrelated_refresh_keeps_edited_option(qtbot, tmp_path):
    """A refresh carrying the same condenser values must not reset the widget."""
    import dataclasses

    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.padding_spinbox.setValue(777)  # user edit → folded into tab.config

    # A theme-toggle-style refresh carries the latest config (incl. the edit).
    refreshed = dataclasses.replace(tab.config, ffmpeg_location="/x")
    with patch(_AVAILABLE, return_value=True):
        tab.update_config(refreshed)

    assert tab.padding_spinbox.value() == 777


def test_a_settings_update_does_not_put_an_unsettled_number_back(qtbot, tmp_path):
    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)
    emitted: list = []
    tab.run_options_changed.connect(emitted.append)
    tab.padding_spinbox.setValue(777)
    assert emitted == []

    with patch(_AVAILABLE, return_value=True):
        tab.update_config(replace(config, ffmpeg_location="/x", condenser_output_format="flac"))

    assert tab.padding_spinbox.value() == 777
    assert tab.format_combo.currentData() == "flac"

    tab.padding_spinbox.editingFinished.emit()
    assert [(c.condenser_padding_ms, c.condenser_output_format, str(c.ffmpeg_location)) for c in emitted] == [
        (777, "flac", "/x")
    ]


def test_saving_its_own_options_leaves_the_condense_button_on(qtbot, tmp_path):
    """Clicking Condense takes the focus from a number box, which saves it: a
    re-probe there would disable the button under the click."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.run_options_changed.connect(lambda c: tab.update_config(replace(c, config_version=c.config_version + 1)))

    tab.padding_spinbox.setValue(777)
    tab.flush_run_options()

    assert tab.config.condenser_padding_ms == 777
    assert tab.condense_button.isEnabled()


# ---------------------------------------------------------------------------
# Track probing runs off the GUI thread
# ---------------------------------------------------------------------------


def _audio_stream():
    from anki_miner.utils.audio_track_detector import AudioStream

    return AudioStream(
        global_index=1,
        audio_index=0,
        language_tag="jpn",
        title_tag=None,
        codec="aac",
        channels=2,
        is_default=True,
    )


def _sub_stream():
    from anki_miner.utils.audio_track_detector import SubtitleStream

    return SubtitleStream(
        index=2,
        sub_index=0,
        codec_name="ass",
        language_tag="jpn",
        title=None,
        is_text=True,
    )


def test_audio_tracks_clicked_warns_when_no_media(qtbot, tmp_path):
    """No media selected → warning, ffprobe never runs."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.media_file_selector.set_path("")
    with patch(_LIST_AUDIO) as mock_list:
        tab._on_audio_tracks_clicked()
    assert tab.issue_banner().current_issue() is not None
    mock_list.assert_not_called()


def test_audio_tracks_probe_applies_override(qtbot, tmp_path):
    """Accepting the audio dialog applies the override and updates the label."""
    from PyQt6.QtWidgets import QDialog

    tab = _make_tab(_make_config(tmp_path), qtbot)
    media = tmp_path / "ep01.mkv"
    media.touch()
    tab.media_file_selector.set_path(str(media))

    mock_dialog = MagicMock()
    mock_dialog.exec.return_value = QDialog.DialogCode.Accepted
    mock_dialog.selected_override.return_value = 2
    mock_class = MagicMock(return_value=mock_dialog)
    mock_class.DialogCode = QDialog.DialogCode

    with patch(_LIST_AUDIO, return_value=[_audio_stream()]), patch(_AUDIO_DIALOG, mock_class):
        tab._on_audio_tracks_clicked()
        qtbot.waitUntil(lambda: mock_class.called, timeout=3000)

    assert tab._audio_track_override == 2
    assert "3" in tab.track_summary_label.text()
    assert not tab.track_summary_label.isHidden()
    assert tab.audio_track_action.isEnabled()


def test_late_track_probe_does_not_override_after_source_change(qtbot, tmp_path):
    """A probe result belongs only to the media selected when it started."""
    import threading

    from PyQt6.QtWidgets import QDialog

    tab = _make_tab(_make_config(tmp_path), qtbot)
    source_a = tmp_path / "a.mkv"
    source_b = tmp_path / "b.mkv"
    source_a.touch()
    source_b.touch()
    tab.media_file_selector.set_path(str(source_a))

    entered = threading.Event()
    release = threading.Event()

    def _probe(*_args, **_kwargs):
        entered.set()
        assert release.wait(3)
        return [_audio_stream()]

    dialog = MagicMock()
    dialog.exec.return_value = QDialog.DialogCode.Accepted
    dialog.selected_override.return_value = 2
    dialog_cls = MagicMock(return_value=dialog)
    dialog_cls.DialogCode = QDialog.DialogCode

    with patch(_LIST_AUDIO, side_effect=_probe), patch(_AUDIO_DIALOG, dialog_cls):
        before = set(getattr(tab, "_off_thread_workers", set()))
        tab._on_audio_tracks_clicked()
        assert entered.wait(3)
        worker = next(iter(set(tab._off_thread_workers) - before))
        tab.media_file_selector.set_path(str(source_b))
        release.set()
        assert worker.wait(3000)
        qtbot.waitUntil(tab.audio_track_action.isEnabled, timeout=3000)

    dialog_cls.assert_not_called()
    assert tab._audio_track_override is None


def test_subtitle_tracks_probe_applies_override(qtbot, tmp_path):
    """Accepting the subtitle dialog applies the sub_index override."""
    from PyQt6.QtWidgets import QDialog

    tab = _make_tab(_make_config(tmp_path), qtbot)
    media = tmp_path / "ep01.mkv"
    media.touch()
    tab.media_file_selector.set_path(str(media))

    mock_dialog = MagicMock()
    mock_dialog.exec.return_value = QDialog.DialogCode.Accepted
    mock_dialog.selected_override.return_value = 0
    mock_class = MagicMock(return_value=mock_dialog)
    mock_class.DialogCode = QDialog.DialogCode

    with patch(_LIST_SUBS, return_value=[_sub_stream()]), patch(_SUB_DIALOG, mock_class):
        tab._on_subtitle_tracks_clicked()
        qtbot.waitUntil(lambda: mock_class.called, timeout=3000)

    assert tab._subtitle_track_override == 0
    assert "1" in tab.track_summary_label.text()
    assert tab.subtitle_track_action.isEnabled()


def test_late_subtitle_track_probe_does_not_override_after_source_change(qtbot, tmp_path):
    """X4-004: A's subtitle-track list must not set an override on a newly chosen B."""
    from PyQt6.QtWidgets import QDialog

    tab = _make_tab(_make_config(tmp_path), qtbot)
    source_a = tmp_path / "a.mkv"
    source_b = tmp_path / "b.mkv"
    source_a.touch()
    source_b.touch()
    tab.media_file_selector.set_path(str(source_a))

    held: list[tuple] = []
    dialog = MagicMock()
    dialog.exec.return_value = QDialog.DialogCode.Accepted
    dialog.selected_override.return_value = 2
    dialog_cls = MagicMock(return_value=dialog)
    dialog_cls.DialogCode = QDialog.DialogCode

    with (
        patch("anki_miner.gui.widgets.condense_tab.run_off_thread", side_effect=lambda *a, **k: held.append(a)),
        patch(_SUB_DIALOG, dialog_cls),
    ):
        tab._on_subtitle_tracks_clicked()
        tab.media_file_selector.set_path(str(source_b))
        _owner, _probe, on_done, _on_error = held[0]
        on_done([_sub_stream()])

    dialog_cls.assert_not_called()
    assert tab._subtitle_track_override is None
    assert tab.subtitle_track_action.isEnabled()


# ---------------------------------------------------------------------------
# Metadata tagging opt-in (Issue #113)
# ---------------------------------------------------------------------------

_META_DIALOG = "anki_miner.gui.widgets.condense_tab.CondenseMetadataDialog"


def _single_item_tab(qtbot, tmp_path):
    """Tab in single mode with a valid media+sub pair selected."""
    media = tmp_path / "episode.mkv"
    sub = tmp_path / "episode.srt"
    media.write_bytes(b"fake")
    sub.write_text("1\n")
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.media_file_selector.set_path(str(media))
    tab.subtitle_file_selector.set_path(str(sub))
    return tab, media, sub


def test_unchecked_never_instantiates_dialog(qtbot, tmp_path):
    tab, _media, _sub = _single_item_tab(qtbot, tmp_path)
    assert not tab.tag_outputs_checkbox.isChecked()

    with patch(_META_DIALOG) as dialog_cls:
        _start_condense(tab, qtbot, _FakeWorker())

    dialog_cls.assert_not_called()


def test_accepted_dialog_attaches_metadata(qtbot, tmp_path):
    from PyQt6.QtWidgets import QDialog

    from anki_miner.services.audio_tagger import TrackMetadata

    tab, media, sub = _single_item_tab(qtbot, tmp_path)
    tab.tag_outputs_checkbox.setChecked(True)

    meta = TrackMetadata(title="T", track=1)
    dialog = MagicMock()
    dialog.exec.return_value = QDialog.DialogCode.Accepted
    dialog.metadata.return_value = [meta]

    with patch(_META_DIALOG, return_value=dialog) as dialog_cls:
        worker_cls = _start_condense(tab, qtbot, _FakeWorker())

    dialog_cls.assert_called_once()
    # Dialog received the filenames and a prefill list of equal length.
    names, prefill = dialog_cls.call_args.args
    assert names == [media.name]
    assert len(prefill) == 1
    items = worker_cls.call_args.args[1]
    assert items == [CondenseItem(media, sub, metadata=meta)]
    assert items[0].metadata is meta


def test_rejected_dialog_aborts_run(qtbot, tmp_path):
    from PyQt6.QtWidgets import QDialog

    tab, _media, _sub = _single_item_tab(qtbot, tmp_path)
    tab.tag_outputs_checkbox.setChecked(True)

    dialog = MagicMock()
    dialog.exec.return_value = QDialog.DialogCode.Rejected

    with patch(_META_DIALOG, return_value=dialog):
        worker_cls = _start_condense(tab, qtbot, _FakeWorker())

    worker_cls.assert_not_called()
    # The run never started, so the button stays available.
    assert tab.condense_button.isEnabled()


# ---------------------------------------------------------------------------
# Merge into one file (F5)
# ---------------------------------------------------------------------------


def _merge_folder(tmp_path: Path, name: str = "Season 1", episodes: int = 1) -> Path:
    folder = tmp_path / name
    folder.mkdir()
    for n in range(1, episodes + 1):
        (folder / f"ep{n:02d}.mkv").write_bytes(b"fake")
    return folder


def test_merge_row_is_folder_mode_only(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.show()

    assert tab.merge_row_widget.isHidden()
    tab.folder_mode_button.click()
    assert not tab.merge_row_widget.isHidden()
    tab.file_mode_button.click()
    assert tab.merge_row_widget.isHidden()


def test_merge_name_field_follows_the_checkbox(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()

    assert not tab.merge_name_edit.isEnabled()
    tab.merge_checkbox.setChecked(True)
    assert tab.merge_name_edit.isEnabled()


def test_merge_checkbox_persists_to_config(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    changes: list = []
    tab.run_options_changed.connect(changes.append)

    tab.merge_checkbox.setChecked(True)

    assert changes[-1].condenser_merge_output is True


def test_merge_checkbox_seeded_from_config(qtbot, tmp_path):
    config = replace(_make_config(tmp_path), condenser_merge_output=True)
    tab = _make_tab(config, qtbot)
    assert tab.merge_checkbox.isChecked()


def test_merge_run_names_the_output_after_the_folder(qtbot, tmp_path):
    folder = _merge_folder(tmp_path)
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(folder))
    tab.merge_checkbox.setChecked(True)

    worker_cls = _start_condense(tab, qtbot, _FakeWorker(), folder_mode=True)

    assert worker_cls.call_args.kwargs["merge_into"] == folder / "Season 1.mp3"


def test_merge_run_uses_a_typed_name(qtbot, tmp_path):
    folder = _merge_folder(tmp_path)
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(folder))
    tab.merge_checkbox.setChecked(True)
    tab.merge_name_edit.setText("My/Season: two.mp3")

    worker_cls = _start_condense(tab, qtbot, _FakeWorker(), folder_mode=True)

    assert worker_cls.call_args.kwargs["merge_into"] == folder / "My_Season_ two.mp3"


def test_merge_run_keeps_a_dotted_folder_name_whole(qtbot, tmp_path):
    """X4-005: 'Show.S01' and 'Show.S02' must not both merge to Show.mp3."""
    folder = _merge_folder(tmp_path, name="Show.S01")
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(folder))
    tab.merge_checkbox.setChecked(True)

    worker_cls = _start_condense(tab, qtbot, _FakeWorker(), folder_mode=True)

    assert worker_cls.call_args.kwargs["merge_into"] == folder / "Show.S01.mp3"


def test_merge_run_keeps_a_dotted_typed_name_whole(qtbot, tmp_path):
    """X4-005: a typed 'Re.Zero' is the name; only a typed output extension is dropped."""
    folder = _merge_folder(tmp_path)
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(folder))
    tab.merge_checkbox.setChecked(True)
    tab.merge_name_edit.setText("Re.Zero")

    worker_cls = _start_condense(tab, qtbot, _FakeWorker(), folder_mode=True)

    assert worker_cls.call_args.kwargs["merge_into"] == folder / "Re.Zero.mp3"


def test_mode_flip_during_the_folder_listing_keeps_the_folder_run(qtbot, tmp_path):
    """X4-006: the mode is the one the run was started in, not the one when the listing lands."""
    folder = _merge_folder(tmp_path, episodes=2)
    single = tmp_path / "other.mkv"
    single.write_bytes(b"fake")
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.media_file_selector.set_path(str(single))
    tab._audio_track_override = 2
    tab._subtitle_track_override = 1
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(folder))
    tab.merge_checkbox.setChecked(True)

    held: list[tuple] = []
    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=_FakeWorker()) as worker_cls,
        patch("anki_miner.gui.widgets._tool_tab_base.run_off_thread", side_effect=lambda *a, **k: held.append(a)),
    ):
        tab.condense_button.click()
        tab._set_mode(True)  # flipped while the folder listing is in flight
        _owner, scan, on_done, _on_error = held[0]
        on_done(scan())

    kwargs = worker_cls.call_args.kwargs
    assert kwargs["merge_into"] == folder / "Season 1.mp3"
    assert kwargs["audio_track_override"] is None
    assert kwargs["subtitle_track_override"] is None


def test_merge_off_leaves_the_run_unmerged(qtbot, tmp_path):
    folder = _merge_folder(tmp_path)
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(folder))

    worker_cls = _start_condense(tab, qtbot, _FakeWorker(), folder_mode=True)

    assert worker_cls.call_args.kwargs["merge_into"] is None
    assert worker_cls.call_args.kwargs["output_paths"]


def test_single_file_mode_never_merges(qtbot, tmp_path):
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"fake")
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.merge_checkbox.setChecked(True)  # stale state from a previous folder run
    tab.media_file_selector.set_path(str(media))

    worker_cls = _start_condense(tab, qtbot, _FakeWorker())

    assert worker_cls.call_args.kwargs["merge_into"] is None


def test_merge_run_refuses_when_the_merged_file_exists(qtbot, tmp_path):
    folder = _merge_folder(tmp_path)
    (folder / "Season 1.mp3").write_bytes(b"old")
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(folder))
    tab.merge_checkbox.setChecked(True)

    worker_cls = _start_condense(tab, qtbot, _FakeWorker())

    # Folder collection is async; the refusal lands when the button comes back.
    qtbot.waitUntil(tab.condense_button.isEnabled, timeout=3000)
    assert worker_cls.call_count == 0


def test_merge_run_overwrites_when_asked(qtbot, tmp_path):
    folder = _merge_folder(tmp_path)
    (folder / "Season 1.mp3").write_bytes(b"old")
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(folder))
    tab.merge_checkbox.setChecked(True)
    tab.overwrite_checkbox.setChecked(True)

    worker_cls = _start_condense(tab, qtbot, _FakeWorker(), folder_mode=True)

    assert worker_cls.call_args.kwargs["merge_into"] == folder / "Season 1.mp3"


def test_merge_rerun_does_not_take_its_own_output_as_an_input(qtbot, tmp_path):
    folder = _merge_folder(tmp_path, episodes=2)
    (folder / "Season 1.mp3").touch()  # an earlier run's merged file
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(folder))
    tab.merge_checkbox.setChecked(True)
    tab.overwrite_checkbox.setChecked(True)

    worker_cls = _start_condense(tab, qtbot, _FakeWorker(), folder_mode=True)

    items = worker_cls.call_args.args[1]
    assert folder / "Season 1.mp3" not in [item.media for item in items]
    assert len(items) == 2


def test_merge_run_refuses_a_folder_holding_only_its_own_output(qtbot, tmp_path):
    folder = _merge_folder(tmp_path, episodes=0)
    (folder / "Season 1.mp3").touch()
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(folder))
    tab.merge_checkbox.setChecked(True)
    tab.overwrite_checkbox.setChecked(True)

    with patch(_WORKER_CLS) as worker_cls:
        tab._continue_condense([CondenseItem(folder / "Season 1.mp3")], single=False)

    worker_cls.assert_not_called()
    assert tab.condense_button.isEnabled()
    assert tab.issue_banner().current_issue() is not None


def test_merge_run_asks_for_one_metadata_row(qtbot, tmp_path, monkeypatch):
    from PyQt6.QtWidgets import QDialog

    folder = _merge_folder(tmp_path, episodes=2)
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(folder))
    tab.merge_checkbox.setChecked(True)
    tab.tag_outputs_checkbox.setChecked(True)
    seen: dict = {}

    class _Dialog:
        def __init__(self, files, prefill, parent=None):
            seen["files"] = files
            seen["prefill"] = prefill

        def exec(self):
            return QDialog.DialogCode.Accepted

        def metadata(self):
            return seen["prefill"]

    monkeypatch.setattr("anki_miner.gui.widgets.condense_tab.CondenseMetadataDialog", _Dialog)
    worker_cls = _start_condense(tab, qtbot, _FakeWorker(), folder_mode=True)

    assert seen["files"] == ["Season 1.mp3"]
    assert len(seen["prefill"]) == 1
    assert seen["prefill"][0].title == "Season 1"
    assert seen["prefill"][0].track is None
    assert worker_cls.call_args.kwargs["merge_metadata"] == seen["prefill"][0]
    # Per-item metadata stays unset: there is one output to tag.
    assert all(item.metadata is None for item in worker_cls.call_args.args[1])


def test_merge_run_counts_the_merge_as_one_more_step(qtbot, tmp_path):
    folder = _merge_folder(tmp_path, episodes=2)
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(folder))
    tab.merge_checkbox.setChecked(True)

    _start_condense(tab, qtbot, _FakeWorker(), folder_mode=True)

    assert tab._item_total() == 3


def test_the_four_input_labels_share_one_column(qtbot, qapp, tmp_path):
    """E04: Media File, Subtitle File and both folder rows start their fields at one x."""
    from anki_miner.gui.resources.styles.theme import Theme

    # Under the theme the labels are 93-124 px wide, so a shared 100 px
    # default would still leave the fields at four different x positions.
    previous = qapp.styleSheet()
    qapp.setStyleSheet(Theme.get_stylesheet("light"))
    try:
        tab = _make_tab(_make_config(tmp_path), qtbot)
        labels = [
            tab.media_file_selector.label,
            tab.subtitle_file_selector.label,
            tab.media_folder_selector.label,
            tab.subtitle_folder_selector.label,
        ]
        for label in labels:
            label.ensurePolished()
        widths = {label.minimumWidth() for label in labels}

        assert len(widths) == 1
        # The shared column holds the widest label, so every field starts after it.
        assert widths.pop() >= max(label.sizeHint().width() for label in labels)
    finally:
        qapp.setStyleSheet(previous)


def test_an_error_landing_after_a_fatal_one_carries_the_fatals_summary(qtbot, tmp_path):
    """Four files at once: a file already running when ffmpeg's encoder went missing reports later.

    The banner reads the worker's first fatal live, so that later, ordinary error
    shows the fatal's sentence with its own text as the Details. Harmless: the
    run did stop on the fatal, and the Details still say what this file hit.
    """
    from anki_miner.services.audio_condenser import EncoderUnavailableError

    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"fake")
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.media_file_selector.set_path(str(media))
    worker = _FakeWorker()
    finished = _capture_signal_slots(worker.file_finished)
    _start_condense(tab, qtbot, worker)
    worker.fatal_exception = EncoderUnavailableError("ffmpeg encoder 'libmp3lame' is unavailable")

    for slot in finished:
        slot(0, None, "ffmpeg encoder 'libmp3lame' is unavailable")
    for slot in finished:
        slot(1, None, "Condensing failed for ep02.mkv")

    issue = tab.issue_banner().current_issue()
    assert issue is not None
    assert issue.summary == tab._typed_problem_summary(worker.fatal_exception)
    assert issue.details == "Condensing failed for ep02.mkv"
