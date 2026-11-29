"""Tests for app.py wiring Video OCR's setup card to its install worker.

The install may lay down the onnxruntime pack that Settings' silence-removal
(VAD) row also reads, even when it then fails on the models, so every finish
refreshes that row while the row's own download is idle. A refusal must leave
it alone: the refusal is sent while that download runs, and refreshing the row
then would clear its in-flight guard. The production wiring lives in
``anki_miner.gui.app._connect_video_ocr_install``; these tests call that real
helper against fakes.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QObject, pyqtSignal

from anki_miner.config import AnkiMinerConfig
from anki_miner.services.ocr.model_installer import MEIKI_SPECS
from anki_miner.services.ocr.recognizers import RECOGNIZERS
from tests.unit._ocr_profiles import with_recognizer


class _FakeVideoOcrTab(QObject):
    """Records each status line and finish notification."""

    video_ocr_install_requested = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        self.statuses: list[str] = []
        self.notified: list[bool] = []

    def set_install_status(self, text: str) -> None:
        self.statuses.append(text)

    def notify_install_finished(self, ok: bool) -> None:
        self.notified.append(ok)


class _FakeSubtitlesPanel:
    def __init__(self) -> None:
        self.vad_refreshes: list[object] = []

    def notify_vad_pack_download_finished(self, onnx_pack_root) -> None:
        self.vad_refreshes.append(onnx_pack_root)


_REFUSAL = "Wait for the silence-removal download to finish, then try again."


def _wire(tmp_path, *, refuse: bool = False, language: str = "ja", settings_built: bool = True):
    from anki_miner.gui import app as app_module

    config = AnkiMinerConfig(
        onnx_pack_root=tmp_path / "onnx_pack", video_ocr_models_root=tmp_path / "ocr_models", language=language
    )
    captured: dict = {}

    def _start(onnx_pack_root, models_root, specs, on_status, on_finished):
        captured.update(onnx_pack_root=onnx_pack_root, models_root=models_root, specs=specs, on_finished=on_finished)
        if refuse:
            # As BackgroundTaskController does while the VAD pack download runs.
            on_finished(False, _REFUSAL)

    # The controller refuses only while the VAD pack download runs.
    vad_download = SimpleNamespace(isRunning=lambda: True) if refuse else None
    window = SimpleNamespace(
        get_config=lambda: config,
        background_tasks=SimpleNamespace(start_video_ocr_install=_start, onnx_pack_download_worker=vad_download),
    )
    tab = _FakeVideoOcrTab()
    panel = _FakeSubtitlesPanel()
    # Settings is built on first open (R4-05): the wiring looks it up at finish.
    settings = SimpleNamespace(subtitles_panel=panel) if settings_built else None
    app_module._connect_video_ocr_install(window, SimpleNamespace(video_ocr_tab=tab), lambda: settings)
    return config, captured, tab, panel


@pytest.fixture
def wired(tmp_path):
    return _wire(tmp_path)


class TestVideoOcrInstallWiring:
    def test_request_starts_install_with_config_roots(self, wired):
        config, captured, tab, _panel = wired
        tab.video_ocr_install_requested.emit()

        assert captured["onnx_pack_root"] == config.onnx_pack_root
        assert captured["models_root"] == config.video_ocr_models_root
        assert captured["specs"] == MEIKI_SPECS

    def test_request_installs_the_mining_languages_models(self, monkeypatch, tmp_path):
        from anki_miner.gui import app as app_module

        with_recognizer(monkeypatch, app_module, "ko", "korean")
        _config, captured, tab, _panel = _wire(tmp_path, language="ko")
        tab.video_ocr_install_requested.emit()

        assert captured["specs"] == (MEIKI_SPECS[0], RECOGNIZERS["korean"].model)

    def test_success_notifies_the_tab_and_refreshes_the_vad_row_once(self, wired):
        config, captured, tab, panel = wired
        tab.video_ocr_install_requested.emit()

        captured["on_finished"](True, "Video OCR is ready.")

        assert tab.notified == [True]
        assert panel.vad_refreshes == [config.onnx_pack_root]
        assert tab.statuses[-1] == "Video OCR is ready."

    def test_failure_notifies_the_tab_and_refreshes_the_idle_vad_row(self, wired):
        """The onnxruntime pack may have landed before the models failed."""
        config, captured, tab, panel = wired
        tab.video_ocr_install_requested.emit()

        captured["on_finished"](False, "boom")

        assert tab.notified == [False]
        assert panel.vad_refreshes == [config.onnx_pack_root]
        assert tab.statuses[-1] == "boom"

    def test_a_refusal_leaves_the_vad_rows_in_flight_guard_alone(self, tmp_path):
        """The refusal arrives synchronously, while the VAD row's own download runs."""
        _config, _captured, tab, panel = _wire(tmp_path, refuse=True)

        tab.video_ocr_install_requested.emit()

        assert tab.notified == [False]
        assert panel.vad_refreshes == []
        assert tab.statuses == [_REFUSAL]

    def test_an_unbuilt_settings_is_left_to_read_the_pack_when_built(self, tmp_path):
        _config, captured, tab, panel = _wire(tmp_path, settings_built=False)
        tab.video_ocr_install_requested.emit()

        captured["on_finished"](True, "Video OCR is ready.")

        assert tab.notified == [True]
        assert panel.vad_refreshes == []
