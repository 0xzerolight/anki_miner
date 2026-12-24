"""Tests for SingleEpisodeTab file selector clear behavior (Issue #51).

Selectors are cleared only on successful runs:
- Failed/cancelled results (result.success is False) keep paths so the user
  can retry without re-picking files.
- Only a successful Process run clears the selectors and adds to recents.
Failed runs (failed result OR error signal) keep paths AND the audio-track
override so the user can retry without re-picking files or re-selecting a
track.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from anki_miner.gui.widgets.single_episode_tab import SingleEpisodeTab
from anki_miner.models.processing import ProcessingResult


@pytest.fixture
def tab(qapp, qtbot, test_config):
    widget = SingleEpisodeTab(
        config=test_config,
        presenter=MagicMock(name="Presenter"),
        progress_callback=MagicMock(name="ProgressCallback"),
    )
    qtbot.addWidget(widget)
    yield widget
    widget.deleteLater()


def test_processing_finished_clears_both_file_selectors(tab):
    """Regression for bug 3: video + subtitle inputs must clear on success.

    Completion works from the run snapshot captured at launch, never from the
    live selectors (A18-005), so the test supplies that snapshot rather than
    relying on whatever the widgets happen to hold when the run ends.
    """
    tab.video_selector.set_path("/tmp/video.mkv")
    tab.subtitle_selector.set_path("/tmp/subs.ass")
    assert tab.video_selector.get_path() == "/tmp/video.mkv"
    assert tab.subtitle_selector.get_path() == "/tmp/subs.ass"

    tab._curation_video = Path("/tmp/video.mkv")
    tab._curation_subtitle = Path("/tmp/subs.ass")
    tab._curation_video_raw = "/tmp/video.mkv"
    tab._curation_subtitle_raw = "/tmp/subs.ass"
    tab._curation_offset = 0.0

    recent_manager = MagicMock(name="RecentManager")
    recent_manager.get_recent.return_value = []
    tab.recent_manager = recent_manager

    success_result = ProcessingResult(
        total_words_found=5,
        new_words_found=3,
        cards_created=3,
    )
    tab._on_processing_finished(result=success_result)

    assert tab.video_selector.get_path() == ""
    assert tab.subtitle_selector.get_path() == ""
    recent_manager.add_entry.assert_called_once()


def test_processing_error_does_not_clear_file_selectors(tab):
    """Error path must preserve paths so user can retry without re-picking."""
    tab.video_selector.set_path("/tmp/video.mkv")
    tab.subtitle_selector.set_path("/tmp/subs.ass")

    tab._on_processing_error("boom")

    assert tab.video_selector.get_path() == "/tmp/video.mkv"
    assert tab.subtitle_selector.get_path() == "/tmp/subs.ass"


def test_failed_result_does_not_clear_file_selectors(tab):
    """A failed ProcessingResult must not clear selectors (Issue #51)."""
    tab.video_selector.set_path("/tmp/video.mkv")
    tab.subtitle_selector.set_path("/tmp/subs.ass")
    tab._audio_track_override = 2
    tab.recent_manager = MagicMock(name="RecentManager")

    failed_result = ProcessingResult(
        total_words_found=0,
        new_words_found=0,
        cards_created=0,
        errors=["Error: deck missing"],
    )
    assert not failed_result.success

    tab._on_processing_finished(result=failed_result)

    assert tab.video_selector.get_path() == "/tmp/video.mkv"
    assert tab.subtitle_selector.get_path() == "/tmp/subs.ass"
    assert tab._audio_track_override == 2, "audio track override must survive a failed run for retry"
    tab.recent_manager.add_entry.assert_not_called()


def test_success_resets_audio_track_override(tab):
    """A successful Process run resets the per-run audio track override."""
    recent_manager = MagicMock(name="RecentManager")
    recent_manager.get_recent.return_value = []
    tab.recent_manager = recent_manager

    tab._audio_track_override = 2
    success_result = ProcessingResult(
        total_words_found=10,
        new_words_found=5,
        cards_created=3,
    )
    tab._on_processing_finished(result=success_result)
    assert tab._audio_track_override is None


def test_a_run_that_found_no_words_keeps_the_files_and_the_audio_track(tab):
    """The wrong file was picked: only that one should need changing."""
    tab.video_selector.set_path("/tmp/video.mkv")
    tab.subtitle_selector.set_path("/tmp/subs.ass")
    tab._curation_video_raw = "/tmp/video.mkv"
    tab._curation_subtitle_raw = "/tmp/subs.ass"
    tab._audio_track_override = 2

    tab._on_processing_finished(result=ProcessingResult(total_words_found=0, new_words_found=0, cards_created=0))

    assert tab.video_selector.get_path() == "/tmp/video.mkv"
    assert tab.subtitle_selector.get_path() == "/tmp/subs.ass"
    assert tab._audio_track_override == 2
