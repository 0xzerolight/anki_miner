"""Tests for SubtitlesTab container.

Covers:
- Inner QTabWidget has exactly twelve tabs: Generate (0), Retime (1), Condense (2), Card Backfill (3),
  Deck Filter (4), Download (5), Manga OCR (6), Audiobook Sync (7), Readability (8),
  Tracks (9), Video OCR (10), Volume (11).
- update_config fans out to all child tabs.
- iter_close_workers yields workers from all children.
- SubtitlesTab has no worker_thread attribute (or it is None-safe via getattr).
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.capabilities import UTILITY_SUBTABS
from anki_miner.gui.utils.run_off_thread import still_running
from anki_miner.gui.widgets.base import AnimatedTabBar
from anki_miner.gui.widgets.subtitles_tab import SubtitlesTab
from anki_miner.gui.workers.backfill_worker import BackfillApplyWorker, BackfillScanWorker
from anki_miner.gui.workers.base_worker import CancellableWorker
from anki_miner.gui.workers.readability_worker import ReadabilityWorker

# ---------------------------------------------------------------------------
# Patch targets (suppress ASR engine + alass I/O during construction)
# ---------------------------------------------------------------------------

_ENGINE_AVAILABLE = "anki_miner.services.asr._engine.available"
_ALASS_RESOLVER = "anki_miner.gui.widgets.subtitle_retime_tab.resolve_alass"
_SHUTIL_WHICH = "anki_miner.gui.widgets.subtitle_retime_tab.shutil.which"
# The Condense sub-tab probes real ffmpeg on PATH (shutil.which) in its
# off-thread availability scan; the CI test job installs no ffmpeg, so without
# this its condense_button never enables and _make_tab's waitUntil hangs. Fake
# it available, mirroring test_condense_tab._make_tab.
_FFMPEG_COMPUTE_AVAILABLE = "anki_miner.gui.widgets.condense_tab.CondenseTab._compute_ffmpeg_available"
# Same rationale for the Download sub-tab's yt-dlp resolver probe.
_YTDLP_COMPUTE_AVAILABLE = "anki_miner.gui.widgets.download_tab.DownloadTab._compute_ytdlp_available"
# Same rationale for the Manga OCR sub-tab's mokuro resolver probe.
_MOKURO_COMPUTE_AVAILABLE = "anki_miner.gui.widgets.mokuro_tab.MokuroTab._compute_mokuro_available"
# Same rationale for the Readability sub-tab's language-engine probe.
_READABILITY_COMPUTE_AVAILABLE = "anki_miner.gui.widgets.readability_tab.ReadabilityTab._compute_engine_available"
# Same rationale for the Tracks sub-tab's ffmpeg + ffprobe probe.
_TRACKS_COMPUTE_AVAILABLE = "anki_miner.gui.widgets.tracks_tab.TracksTab._compute_ffmpeg_available"
# Same rationale for the Video OCR sub-tab's onnxruntime + models probe.
_VIDEO_OCR_COMPUTE_AVAILABLE = "anki_miner.gui.widgets.video_ocr_tab.VideoOcrTab._compute_engine_available"


def _make_config(tmp_path: Path) -> AnkiMinerConfig:
    return AnkiMinerConfig(
        asr_models_root=tmp_path / "asr_models",
        media_temp_folder=tmp_path / "tmp",
        hidden_utilities=(),
    )


def _make_tab(config: AnkiMinerConfig, qtbot) -> SubtitlesTab:
    """Construct a SubtitlesTab with engine/alass patched available."""
    with (
        patch(_ENGINE_AVAILABLE, return_value=True),
        patch(_ALASS_RESOLVER, return_value="/fake/alass"),
        patch(_FFMPEG_COMPUTE_AVAILABLE, return_value=True),
        patch(_YTDLP_COMPUTE_AVAILABLE, return_value=True),
        patch(_MOKURO_COMPUTE_AVAILABLE, return_value=True),
        patch(_READABILITY_COMPUTE_AVAILABLE, return_value=True),
        patch(_TRACKS_COMPUTE_AVAILABLE, return_value=True),
        patch(_VIDEO_OCR_COMPUTE_AVAILABLE, return_value=True),
        patch("pathlib.Path.exists", return_value=True),
    ):
        tab = SubtitlesTab(config)
        qtbot.addWidget(tab)
        for child in (
            tab.generate_tab,
            tab.retime_tab,
            tab.condense_tab,
            tab.download_tab,
            tab.mokuro_tab,
            tab.booksync_tab,
            tab.readability_tab,
            tab.tracks_tab,
            tab.video_ocr_tab,
        ):
            assert child._availability_worker.wait(3000)
        qtbot.waitUntil(tab.generate_tab.generate_button.isEnabled, timeout=3000)
        qtbot.waitUntil(tab.retime_tab.retime_button.isEnabled, timeout=3000)
        qtbot.waitUntil(tab.condense_tab.condense_button.isEnabled, timeout=3000)
        qtbot.waitUntil(tab.download_tab.download_button.isEnabled, timeout=3000)
        qtbot.waitUntil(tab.mokuro_tab.run_button.isEnabled, timeout=3000)
        # Audiobook Sync probes the same ASR engine as Generate (already patched).
        qtbot.waitUntil(tab.booksync_tab.sync_button.isEnabled, timeout=3000)
        qtbot.waitUntil(tab.readability_tab.check_button.isEnabled, timeout=3000)
        qtbot.waitUntil(tab.tracks_tab.extract_button.isEnabled, timeout=3000)
        qtbot.waitUntil(tab.video_ocr_tab.ocr_button.isEnabled, timeout=3000)
    return tab


# ---------------------------------------------------------------------------
# Inner tab structure
# ---------------------------------------------------------------------------


def test_inner_tab_count(qtbot, tmp_path):
    """Inner QTabWidget must have exactly twelve tabs."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab._inner_tabs.count() == 12


def test_inner_tab_labels(qtbot, tmp_path):
    """First inner tab is 'Generate', second 'Retime', third 'Condense'."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab._inner_tabs.tabText(0) == "Generate"
    assert tab._inner_tabs.tabText(1) == "Retime"
    assert tab._inner_tabs.tabText(2) == "Condense"
    assert tab._inner_tabs.tabText(3) == "Card Backfill"
    assert tab._inner_tabs.tabText(4) == "Deck Filter"
    assert tab._inner_tabs.tabText(5) == "Download"
    assert tab._inner_tabs.tabText(6) == "Manga OCR"
    assert tab._inner_tabs.tabText(7) == "Audiobook Sync"
    assert tab._inner_tabs.tabText(8) == "Readability"
    assert tab._inner_tabs.tabText(9) == "Tracks"
    assert tab._inner_tabs.tabText(10) == "Video OCR"
    assert tab._inner_tabs.tabText(11) == "Volume"


def test_generate_tab_is_first(qtbot, tmp_path):
    """generate_tab is the widget at index 0."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab._inner_tabs.widget(0) is tab.generate_tab


def test_retime_tab_is_second(qtbot, tmp_path):
    """retime_tab is the widget at index 1."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab._inner_tabs.widget(1) is tab.retime_tab


def test_condense_tab_is_third(qtbot, tmp_path):
    """condense_tab is the widget at index 2."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab._inner_tabs.widget(2) is tab.condense_tab


def test_backfill_tab_is_fourth(qtbot, tmp_path):
    """backfill_tab is the widget at index 3."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab._inner_tabs.widget(3) is tab.backfill_tab


def test_deck_filter_tab_is_fifth(qtbot, tmp_path):
    """deck_filter_tab is the widget at index 4."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab._inner_tabs.widget(4) is tab.deck_filter_tab


def test_download_tab_is_sixth(qtbot, tmp_path):
    """download_tab is the widget at index 5."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab._inner_tabs.widget(5) is tab.download_tab


def test_mokuro_tab_is_seventh(qtbot, tmp_path):
    """mokuro_tab is the widget at index 6."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab._inner_tabs.widget(6) is tab.mokuro_tab


def test_booksync_tab_is_eighth(qtbot, tmp_path):
    """booksync_tab is the widget at index 7."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab._inner_tabs.widget(7) is tab.booksync_tab


def test_readability_tab_is_ninth(qtbot, tmp_path):
    """readability_tab is the widget at index 8."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab._inner_tabs.widget(8) is tab.readability_tab


def test_tracks_tab_is_tenth(qtbot, tmp_path):
    """tracks_tab is the widget at index 9."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab._inner_tabs.widget(9) is tab.tracks_tab


def test_video_ocr_tab_is_eleventh(qtbot, tmp_path):
    """video_ocr_tab is the widget at index 10."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab._inner_tabs.widget(10) is tab.video_ocr_tab


def test_volume_tab_is_twelfth(qtbot, tmp_path):
    """volume_tab is the widget at index 11."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab._inner_tabs.widget(11) is tab.volume_tab


def test_the_sub_tab_underline_slides(qtbot, tmp_path):
    """Sub-tabs are navigation too -- see tests/unit/gui/test_animated_tab_bar.py."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert isinstance(tab._inner_tabs.tabBar(), AnimatedTabBar)


# ---------------------------------------------------------------------------
# open_subtab
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "expected_index"),
    [
        ("generate", 0),
        ("retime", 1),
        ("backfill", 3),
        ("deckfilter", 4),
        ("download", 5),
        ("mokuro", 6),
        ("booksync", 7),
        ("readability", 8),
        ("tracks", 9),
        ("videoocr", 10),
        ("volume", 11),
    ],
)
def test_open_subtab_switches_inner_tab(qtbot, tmp_path, key, expected_index):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab._inner_tabs.setCurrentIndex(1 if expected_index == 0 else 0)

    tab.open_subtab(key)

    assert tab._inner_tabs.currentIndex() == expected_index


def test_open_subtab_unknown_key_is_ignored(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab._inner_tabs.setCurrentIndex(1)

    tab.open_subtab("definitely-not-a-subtab")

    assert tab._inner_tabs.currentIndex() == 1


# ---------------------------------------------------------------------------
# current_subtab_key — the inverse, used to resume the last session (D7)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "generate",
        "retime",
        "condense",
        "backfill",
        "deckfilter",
        "download",
        "mokuro",
        "booksync",
        "readability",
        "tracks",
        "videoocr",
        "volume",
    ],
)
def test_current_subtab_key_round_trips_with_open_subtab(qtbot, tmp_path, key):
    tab = _make_tab(_make_config(tmp_path), qtbot)

    tab.open_subtab(key)

    assert tab.current_subtab_key() == key


def test_current_subtab_key_reports_the_default_subtab(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)

    assert tab.current_subtab_key() == "generate"


# ---------------------------------------------------------------------------
# update_config propagation
# ---------------------------------------------------------------------------


def test_update_config_propagates_to_generate_tab(qtbot, tmp_path):
    """update_config must call generate_tab.update_config with the new config."""
    import dataclasses

    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)

    new_config = dataclasses.replace(config, asr_model="small")
    tab.generate_tab.update_config = MagicMock()
    tab.retime_tab.update_config = MagicMock()
    tab.condense_tab.update_config = MagicMock()
    tab.backfill_tab.update_config = MagicMock()
    tab.download_tab.update_config = MagicMock()
    tab.mokuro_tab.update_config = MagicMock()
    tab.booksync_tab.update_config = MagicMock()
    tab.readability_tab.update_config = MagicMock()
    tab.tracks_tab.update_config = MagicMock()
    tab.video_ocr_tab.update_config = MagicMock()

    tab.update_config(new_config)

    tab.generate_tab.update_config.assert_called_once_with(new_config)


def test_update_config_propagates_to_retime_tab(qtbot, tmp_path):
    """update_config must call retime_tab.update_config with the new config."""
    import dataclasses

    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)

    new_config = dataclasses.replace(config, asr_model="small")
    tab.generate_tab.update_config = MagicMock()
    tab.retime_tab.update_config = MagicMock()
    tab.condense_tab.update_config = MagicMock()
    tab.backfill_tab.update_config = MagicMock()
    tab.download_tab.update_config = MagicMock()
    tab.mokuro_tab.update_config = MagicMock()
    tab.booksync_tab.update_config = MagicMock()
    tab.readability_tab.update_config = MagicMock()
    tab.tracks_tab.update_config = MagicMock()
    tab.video_ocr_tab.update_config = MagicMock()

    tab.update_config(new_config)

    tab.retime_tab.update_config.assert_called_once_with(new_config)


def test_update_config_propagates_to_condense_tab(qtbot, tmp_path):
    """update_config must call condense_tab.update_config with the new config."""
    import dataclasses

    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)

    new_config = dataclasses.replace(config, asr_model="small")
    tab.generate_tab.update_config = MagicMock()
    tab.retime_tab.update_config = MagicMock()
    tab.condense_tab.update_config = MagicMock()
    tab.backfill_tab.update_config = MagicMock()
    tab.download_tab.update_config = MagicMock()
    tab.mokuro_tab.update_config = MagicMock()
    tab.booksync_tab.update_config = MagicMock()
    tab.readability_tab.update_config = MagicMock()
    tab.tracks_tab.update_config = MagicMock()
    tab.video_ocr_tab.update_config = MagicMock()

    tab.update_config(new_config)

    tab.condense_tab.update_config.assert_called_once_with(new_config)


def test_update_config_propagates_to_backfill_tab(qtbot, tmp_path):
    """update_config must call backfill_tab.update_config with the new config."""
    import dataclasses

    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)

    new_config = dataclasses.replace(config, asr_model="small")
    tab.generate_tab.update_config = MagicMock()
    tab.retime_tab.update_config = MagicMock()
    tab.condense_tab.update_config = MagicMock()
    tab.backfill_tab.update_config = MagicMock()
    tab.download_tab.update_config = MagicMock()
    tab.mokuro_tab.update_config = MagicMock()
    tab.booksync_tab.update_config = MagicMock()
    tab.readability_tab.update_config = MagicMock()
    tab.tracks_tab.update_config = MagicMock()
    tab.video_ocr_tab.update_config = MagicMock()

    tab.update_config(new_config)

    tab.backfill_tab.update_config.assert_called_once_with(new_config)


def test_update_config_propagates_to_download_tab(qtbot, tmp_path):
    """update_config must call download_tab.update_config with the new config."""
    import dataclasses

    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)

    new_config = dataclasses.replace(config, asr_model="small")
    tab.generate_tab.update_config = MagicMock()
    tab.retime_tab.update_config = MagicMock()
    tab.condense_tab.update_config = MagicMock()
    tab.backfill_tab.update_config = MagicMock()
    tab.download_tab.update_config = MagicMock()
    tab.mokuro_tab.update_config = MagicMock()
    tab.booksync_tab.update_config = MagicMock()
    tab.readability_tab.update_config = MagicMock()
    tab.tracks_tab.update_config = MagicMock()
    tab.video_ocr_tab.update_config = MagicMock()

    tab.update_config(new_config)

    tab.download_tab.update_config.assert_called_once_with(new_config)


def test_update_config_propagates_to_mokuro_tab(qtbot, tmp_path):
    """update_config must call mokuro_tab.update_config with the new config."""
    import dataclasses

    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)

    new_config = dataclasses.replace(config, asr_model="small")
    tab.generate_tab.update_config = MagicMock()
    tab.retime_tab.update_config = MagicMock()
    tab.condense_tab.update_config = MagicMock()
    tab.backfill_tab.update_config = MagicMock()
    tab.download_tab.update_config = MagicMock()
    tab.mokuro_tab.update_config = MagicMock()
    tab.booksync_tab.update_config = MagicMock()
    tab.readability_tab.update_config = MagicMock()
    tab.tracks_tab.update_config = MagicMock()
    tab.video_ocr_tab.update_config = MagicMock()

    tab.update_config(new_config)

    tab.mokuro_tab.update_config.assert_called_once_with(new_config)


def test_update_config_propagates_to_booksync_tab(qtbot, tmp_path):
    """update_config must call booksync_tab.update_config with the new config."""
    import dataclasses

    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)

    new_config = dataclasses.replace(config, asr_model="small")
    tab.generate_tab.update_config = MagicMock()
    tab.retime_tab.update_config = MagicMock()
    tab.condense_tab.update_config = MagicMock()
    tab.backfill_tab.update_config = MagicMock()
    tab.download_tab.update_config = MagicMock()
    tab.mokuro_tab.update_config = MagicMock()
    tab.booksync_tab.update_config = MagicMock()
    tab.readability_tab.update_config = MagicMock()
    tab.tracks_tab.update_config = MagicMock()
    tab.video_ocr_tab.update_config = MagicMock()

    tab.update_config(new_config)

    tab.booksync_tab.update_config.assert_called_once_with(new_config)


def test_update_config_propagates_to_readability_tab(qtbot, tmp_path):
    """update_config must call readability_tab.update_config with the new config."""
    import dataclasses

    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)

    new_config = dataclasses.replace(config, asr_model="small")
    for child in (
        tab.generate_tab,
        tab.retime_tab,
        tab.condense_tab,
        tab.backfill_tab,
        tab.download_tab,
        tab.mokuro_tab,
        tab.booksync_tab,
        tab.readability_tab,
        tab.tracks_tab,
        tab.video_ocr_tab,
    ):
        child.update_config = MagicMock()

    tab.update_config(new_config)

    tab.readability_tab.update_config.assert_called_once_with(new_config)


def test_update_config_propagates_to_tracks_tab(qtbot, tmp_path):
    """update_config must call tracks_tab.update_config with the new config."""
    import dataclasses

    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)

    new_config = dataclasses.replace(config, asr_model="small")
    for child in (
        tab.generate_tab,
        tab.retime_tab,
        tab.condense_tab,
        tab.backfill_tab,
        tab.download_tab,
        tab.mokuro_tab,
        tab.booksync_tab,
        tab.readability_tab,
        tab.tracks_tab,
        tab.video_ocr_tab,
    ):
        child.update_config = MagicMock()

    tab.update_config(new_config)

    tab.tracks_tab.update_config.assert_called_once_with(new_config)


def test_update_config_propagates_to_video_ocr_tab(qtbot, tmp_path):
    """update_config must call video_ocr_tab.update_config with the new config."""
    import dataclasses

    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)

    new_config = dataclasses.replace(config, asr_model="small")
    for child in (
        tab.generate_tab,
        tab.retime_tab,
        tab.condense_tab,
        tab.backfill_tab,
        tab.download_tab,
        tab.mokuro_tab,
        tab.booksync_tab,
        tab.readability_tab,
        tab.tracks_tab,
        tab.video_ocr_tab,
    ):
        child.update_config = MagicMock()

    tab.update_config(new_config)

    tab.video_ocr_tab.update_config.assert_called_once_with(new_config)


def test_update_config_propagates_to_volume_tab(qtbot, tmp_path):
    """update_config must reach volume_tab: it drops a plan scanned under the old settings."""
    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)
    tab.volume_tab.update_config = MagicMock()

    new_config = replace(config, anki_deck_name="Other")
    _refresh(tab, new_config, qtbot)

    tab.volume_tab.update_config.assert_called_once_with(new_config)


def test_update_config_stores_config(qtbot, tmp_path):
    """update_config updates self.config."""
    import dataclasses

    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)

    new_config = dataclasses.replace(config, asr_model="small")
    _refresh(tab, new_config, qtbot)

    assert tab.config is new_config


# ---------------------------------------------------------------------------
# iter_close_workers
# ---------------------------------------------------------------------------


def test_iter_close_workers_empty_when_no_workers(qtbot, tmp_path):
    """iter_close_workers yields nothing when neither child has an active worker."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    workers = list(tab.iter_close_workers())
    assert workers == []


def test_iter_close_workers_yields_generate_worker(qtbot, tmp_path):
    """iter_close_workers yields a worker from generate_tab when it is active."""
    tab = _make_tab(_make_config(tmp_path), qtbot)

    fake_gen_worker = MagicMock()
    tab.generate_tab.iter_close_workers = MagicMock(return_value=iter([fake_gen_worker]))
    tab.retime_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.condense_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.backfill_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.download_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.mokuro_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.booksync_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.readability_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.tracks_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.video_ocr_tab.iter_close_workers = MagicMock(return_value=iter([]))

    workers = list(tab.iter_close_workers())
    assert fake_gen_worker in workers


def test_iter_close_workers_yields_retime_worker(qtbot, tmp_path):
    """iter_close_workers yields a worker from retime_tab when it is active."""
    tab = _make_tab(_make_config(tmp_path), qtbot)

    fake_retime_worker = MagicMock()
    tab.generate_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.retime_tab.iter_close_workers = MagicMock(return_value=iter([fake_retime_worker]))
    tab.condense_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.backfill_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.download_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.mokuro_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.booksync_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.readability_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.tracks_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.video_ocr_tab.iter_close_workers = MagicMock(return_value=iter([]))

    workers = list(tab.iter_close_workers())
    assert fake_retime_worker in workers


def test_iter_close_workers_yields_condense_worker(qtbot, tmp_path):
    """iter_close_workers yields a worker from condense_tab when it is active."""
    tab = _make_tab(_make_config(tmp_path), qtbot)

    fake_condense_worker = MagicMock()
    tab.generate_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.retime_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.condense_tab.iter_close_workers = MagicMock(return_value=iter([fake_condense_worker]))
    tab.backfill_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.download_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.mokuro_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.booksync_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.readability_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.tracks_tab.iter_close_workers = MagicMock(return_value=iter([]))
    tab.video_ocr_tab.iter_close_workers = MagicMock(return_value=iter([]))

    workers = list(tab.iter_close_workers())
    assert fake_condense_worker in workers


def test_iter_close_workers_yields_all_when_all_active(qtbot, tmp_path):
    """iter_close_workers yields workers from ALL children when all are active."""
    tab = _make_tab(_make_config(tmp_path), qtbot)

    fake_gen_worker = MagicMock(name="gen_worker")
    fake_retime_worker = MagicMock(name="retime_worker")
    fake_condense_worker = MagicMock(name="condense_worker")
    fake_backfill_worker = MagicMock(name="backfill_worker")
    fake_download_worker = MagicMock(name="download_worker")
    fake_mokuro_worker = MagicMock(name="mokuro_worker")
    fake_booksync_worker = MagicMock(name="booksync_worker")
    fake_readability_worker = MagicMock(name="readability_worker")
    fake_tracks_worker = MagicMock(name="tracks_worker")
    fake_video_ocr_worker = MagicMock(name="video_ocr_worker")
    fake_volume_worker = MagicMock(name="volume_worker")
    tab.generate_tab.iter_close_workers = MagicMock(return_value=iter([fake_gen_worker]))
    tab.retime_tab.iter_close_workers = MagicMock(return_value=iter([fake_retime_worker]))
    tab.condense_tab.iter_close_workers = MagicMock(return_value=iter([fake_condense_worker]))
    tab.backfill_tab.iter_close_workers = MagicMock(return_value=iter([fake_backfill_worker]))
    tab.download_tab.iter_close_workers = MagicMock(return_value=iter([fake_download_worker]))
    tab.mokuro_tab.iter_close_workers = MagicMock(return_value=iter([fake_mokuro_worker]))
    tab.booksync_tab.iter_close_workers = MagicMock(return_value=iter([fake_booksync_worker]))
    tab.readability_tab.iter_close_workers = MagicMock(return_value=iter([fake_readability_worker]))
    tab.tracks_tab.iter_close_workers = MagicMock(return_value=iter([fake_tracks_worker]))
    tab.video_ocr_tab.iter_close_workers = MagicMock(return_value=iter([fake_video_ocr_worker]))
    tab.volume_tab.iter_close_workers = MagicMock(return_value=iter([fake_volume_worker]))

    workers = list(tab.iter_close_workers())
    assert fake_gen_worker in workers
    assert fake_retime_worker in workers
    assert fake_condense_worker in workers
    assert fake_backfill_worker in workers
    assert fake_download_worker in workers
    assert fake_mokuro_worker in workers
    assert fake_booksync_worker in workers
    assert fake_readability_worker in workers
    assert fake_tracks_worker in workers
    assert fake_video_ocr_worker in workers
    assert fake_volume_worker in workers
    assert len(workers) == 11


# ---------------------------------------------------------------------------
# Dictionary resource release
# ---------------------------------------------------------------------------


def test_release_dictionary_resources_refuses_running_backfill_scan(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    worker = MagicMock(spec=BackfillScanWorker)
    worker.isRunning.return_value = True
    tab.backfill_tab.worker_thread = worker

    release = getattr(tab, "release_dictionary_resources", lambda: True)

    assert release() is False


def test_release_dictionary_resources_allows_running_backfill_apply(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    worker = MagicMock(spec=BackfillApplyWorker)
    worker.isRunning.return_value = True
    tab.backfill_tab.worker_thread = worker

    release = getattr(tab, "release_dictionary_resources", lambda: True)

    assert release() is True


def test_release_dictionary_resources_refuses_running_readability_check(qtbot, tmp_path):
    """A readability run parses through the shared dictionary handles (Issue #30)."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    worker = MagicMock(spec=ReadabilityWorker)
    worker.isRunning.return_value = True
    tab.readability_tab.worker_thread = worker

    assert tab.release_dictionary_resources() is False


# ---------------------------------------------------------------------------
# No worker_thread attribute (background_tasks safety)
# ---------------------------------------------------------------------------


def test_no_worker_thread_attribute(qtbot, tmp_path):
    """SubtitlesTab must not have a worker_thread attribute.

    background_tasks._collect_close_laggards uses getattr(tab, "worker_thread", None)
    and joins it directly if not None.  Exposing this would mislead it into
    expecting a single worker; the correct path is via iter_close_workers.
    """
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert getattr(tab, "worker_thread", None) is None
    assert not hasattr(tab, "worker_thread")


# ---------------------------------------------------------------------------
# Hand-off from the subtitle timing viewer (D35)
# ---------------------------------------------------------------------------


def test_open_retime_prefills_and_reveals_the_retime_subtab(qtbot, tmp_path):
    """The timing viewer's "Align automatically" lands on a filled-in Retime."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    video = tmp_path / "ep01.mkv"
    subtitle = tmp_path / "ep01.ja.ass"

    tab.open_retime(video, subtitle)

    assert tab.current_subtab_key() == "retime"
    assert tab.retime_tab.video_file_selector.get_path() == str(video)
    assert tab.retime_tab.subtitle_file_selector.get_path() == str(subtitle)


# ---------------------------------------------------------------------------
# Hidden tools (Settings -> Utilities)
# ---------------------------------------------------------------------------


def _visible_keys(tab: SubtitlesTab) -> list[str]:
    return [key for key in UTILITY_SUBTABS if tab._inner_tabs.isTabVisible(tab._subtab_index[key])]


def _refresh(tab: SubtitlesTab, config: AnkiMinerConfig, qtbot) -> None:
    """The live path: update_config, with the availability re-probes it starts faked and joined."""
    with (
        patch(_ENGINE_AVAILABLE, return_value=True),
        patch(_ALASS_RESOLVER, return_value="/fake/alass"),
        patch(_FFMPEG_COMPUTE_AVAILABLE, return_value=True),
        patch(_YTDLP_COMPUTE_AVAILABLE, return_value=True),
        patch(_MOKURO_COMPUTE_AVAILABLE, return_value=True),
        patch(_READABILITY_COMPUTE_AVAILABLE, return_value=True),
        patch(_TRACKS_COMPUTE_AVAILABLE, return_value=True),
        patch(_VIDEO_OCR_COMPUTE_AVAILABLE, return_value=True),
    ):
        tab.update_config(config)
        for child in (
            tab.generate_tab,
            tab.retime_tab,
            tab.condense_tab,
            tab.download_tab,
            tab.mokuro_tab,
            tab.booksync_tab,
            tab.readability_tab,
            tab.tracks_tab,
            tab.video_ocr_tab,
        ):
            # A hidden tool puts its check off, so its last worker may be long gone.
            assert not still_running(child._availability_worker) or child._availability_worker.wait(3000)
    qtbot.wait(10)


def test_a_hidden_tool_is_off_the_tab_from_construction(qtbot, tmp_path):
    tab = _make_tab(replace(_make_config(tmp_path), hidden_utilities=("retime", "mokuro")), qtbot)

    assert _visible_keys(tab) == [
        "generate",
        "condense",
        "backfill",
        "deckfilter",
        "download",
        "booksync",
        "readability",
        "tracks",
        "videoocr",
        "volume",
    ]


def test_hiding_the_default_tool_opens_on_the_next_visible_one(qtbot, tmp_path):
    tab = _make_tab(replace(_make_config(tmp_path), hidden_utilities=("generate",)), qtbot)

    assert tab.current_subtab_key() == "retime"


@pytest.mark.motion
def test_hiding_the_open_tool_moves_to_the_next_and_the_underline_follows(qtbot, tmp_path):
    """Review Focus 1: never a hidden page on show, and the underline under the new tab.

    Real motion: the underline has to settle through the animated path the user
    sees, not the instant one the suite uses by default.
    """
    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)
    tab.resize(1000, 700)
    tab.show()
    qtbot.waitExposed(tab)
    tab.open_subtab("retime")
    bar = tab._inner_tabs.tabBar()

    _refresh(tab, replace(config, hidden_utilities=("retime",)), qtbot)

    assert tab.current_subtab_key() == "condense"
    expected = bar.tabRect(tab._subtab_index["condense"])
    qtbot.waitUntil(
        lambda: bar.property("underlineRect").x() == expected.x()
        and bar.property("underlineRect").width() == expected.width(),
        timeout=2000,
    )


def test_showing_a_tool_again_puts_it_back_in_its_place(qtbot, tmp_path):
    """Review Focus 5: a hidden tab keeps its index, so it returns where it was."""
    tab = _make_tab(_make_config(tmp_path), qtbot)

    tab.apply_hidden(("retime",))
    tab.apply_hidden(())

    assert _visible_keys(tab) == list(UTILITY_SUBTABS)
    assert tab._inner_tabs.widget(1) is tab.retime_tab
    assert tab._inner_tabs.tabText(1) == "Retime"


def test_open_subtab_refuses_a_hidden_tool(qtbot, tmp_path):
    """Qt would switch to a hidden tab's page; the container must say no itself."""
    tab = _make_tab(replace(_make_config(tmp_path), hidden_utilities=("retime",)), qtbot)
    tab.open_subtab("condense")

    tab.open_subtab("retime")

    assert tab.current_subtab_key() == "condense"


def test_a_config_hiding_every_tool_shows_them_all(qtbot, tmp_path):
    tab = _make_tab(replace(_make_config(tmp_path), hidden_utilities=UTILITY_SUBTABS), qtbot)

    assert _visible_keys(tab) == list(UTILITY_SUBTABS)


def test_update_config_applies_a_new_hidden_set(qtbot, tmp_path):
    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)

    _refresh(tab, replace(config, hidden_utilities=("download",)), qtbot)

    assert "download" not in _visible_keys(tab)


class _SpinningWorker(CancellableWorker):
    """A real thread that runs until released or cancelled."""

    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()

    def run(self) -> None:
        while not self.release.is_set() and not self.check_cancelled():
            time.sleep(0.005)


def test_hiding_a_tool_leaves_its_running_work_alone(qtbot, tmp_path):
    """Review Focus 4 (container half): hiding the page on show stops nothing.

    The Retime page is on show when it is hidden, so its hideEvent really fires;
    a tool that cancelled its run on hide would fail here.
    """
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.show()
    qtbot.waitExposed(tab)
    tab.open_subtab("retime")
    worker = _SpinningWorker()
    tab.retime_tab.worker_thread = worker
    worker.start()
    try:
        tab.apply_hidden(("retime",))
        qtbot.wait(50)

        assert tab.retime_tab.isHidden()
        assert worker.isRunning()
        assert not worker.is_cancelled
        assert worker in list(tab.iter_close_workers())
    finally:
        worker.release.set()
        assert worker.wait(3000)
        tab.retime_tab.worker_thread = None
