"""Tests for the merged SubtitlesSettingsPanel.

Covers the alass path override/round-trip, the ASR model dropdown + download
gating, the engine-missing guidance, and the in-app alass download button.
"""

from __future__ import annotations

import sys
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtWidgets import QLabel

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.widgets.panels.subtitles_settings_panel import (
    SubtitlesSettingsPanel,
    _device_options,
)
from anki_miner.services.asr._engine import cuda_device_count_isolated as _real_cuda_count_isolated
from anki_miner.utils import alass_resolver

_PANEL_MOD = "anki_miner.gui.widgets.panels.subtitles_settings_panel"


class _FakePlatform:
    """Stand-in for the panel module's ``sys`` with a fixed ``platform``.

    Lets a test pin ``sys.platform`` for the device-option helper without
    mutating the real interpreter ``sys``.
    """

    def __init__(self, platform: str) -> None:
        self.platform = platform


def _wait_state_settled(qtbot, panel) -> None:
    """Block until any in-flight off-thread state probe has been applied."""
    qtbot.waitUntil(lambda: not panel._state_in_flight, timeout=5000)


def _enable_vulkan(monkeypatch, *, platform: str = "linux", available: bool = True) -> None:
    """Make Vulkan 'offerable' in a panel built after this call.

    Pins the panel module's ``sys.platform`` and the whisper.cpp backend probe
    (``_engine.whisper_cpp_available``) so the Vulkan device option + download
    button appear deterministically. Without this, CI has no libggml-vulkan so
    ``whisper_cpp_available()`` is False and Vulkan is correctly omitted.
    """
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform(platform))
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.whisper_cpp_available", lambda: available)


# ---------------------------------------------------------------------------
# Panel construction
# ---------------------------------------------------------------------------


def test_panel_constructs(qtbot):
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    assert panel is not None


def test_the_auto_device_item_is_translated(qtbot):
    """Z5b: the label reached the combo as raw module data, so no catalogue ever held it."""
    from PyQt6.QtCore import QTranslator
    from PyQt6.QtWidgets import QApplication

    class _Stub(QTranslator):
        def translate(self, context, source, disambiguation=None, n=-1):  # noqa: N802
            return {("SubtitlesSettingsPanel", "Auto (GPU if available)"): "Auto (GPU si disponible)"}.get(
                (context, source), source
            )

    app = QApplication.instance()
    assert app is not None
    stub = _Stub()
    app.installTranslator(stub)
    try:
        panel = SubtitlesSettingsPanel()
        qtbot.addWidget(panel)
    finally:
        app.removeTranslator(stub)

    assert panel.device_combo.itemText(0) == "Auto (GPU si disponible)"
    assert panel.get_device() == "auto"


def test_panel_has_alass_selector(qtbot, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    assert panel.alass_selector is not None


# ---------------------------------------------------------------------------
# load_from_config
# ---------------------------------------------------------------------------


def test_load_from_config_populates_selector_from_path(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    alass_path = tmp_path / "alass"
    config = AnkiMinerConfig(alass_location=alass_path)
    panel.load_from_config(config)
    _wait_state_settled(qtbot, panel)
    assert panel.alass_selector.get_path() == str(alass_path)


def test_load_from_config_with_none_clears_selector(qtbot, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    config = AnkiMinerConfig(alass_location=None)
    panel.load_from_config(config)
    _wait_state_settled(qtbot, panel)
    assert panel.alass_selector.get_path() == ""


def test_load_from_config_replaces_previous_value(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    first_path = tmp_path / "alass_v1"
    second_path = tmp_path / "alass_v2"

    panel.load_from_config(AnkiMinerConfig(alass_location=first_path))
    _wait_state_settled(qtbot, panel)
    assert panel.alass_selector.get_path() == str(first_path)

    panel.load_from_config(AnkiMinerConfig(alass_location=second_path))
    _wait_state_settled(qtbot, panel)
    assert panel.alass_selector.get_path() == str(second_path)


# ---------------------------------------------------------------------------
# contribute
# ---------------------------------------------------------------------------


def test_contribute_with_path_set_returns_config_with_alass_location(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    alass_path = tmp_path / "alass"
    panel.alass_selector.set_path(str(alass_path))
    config = AnkiMinerConfig()
    new_config = panel.contribute(config)
    assert new_config.alass_location == alass_path


def test_alignment_knob_widgets_are_gone(qtbot):
    """The three alass alignment knobs were removed with the self-tuning
    retime pipeline; the panel must not grow them back."""
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    assert not hasattr(panel, "retime_split_penalty_spinbox")
    assert not hasattr(panel, "retime_correct_framerate_checkbox")
    assert not hasattr(panel, "retime_single_offset_checkbox")


def test_contribute_with_empty_selector_returns_none(qtbot, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.alass_selector.set_path("")
    config = AnkiMinerConfig()
    new_config = panel.contribute(config)
    assert new_config.alass_location is None


def test_contribute_does_not_mutate_original_config(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    alass_path = tmp_path / "alass"
    panel.alass_selector.set_path(str(alass_path))
    config = AnkiMinerConfig(alass_location=None)
    panel.contribute(config)
    # Original config unchanged (frozen dataclass)
    assert config.alass_location is None


def test_contribute_whitespace_only_is_treated_as_none(qtbot, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.alass_selector.set_path("   ")
    config = AnkiMinerConfig()
    new_config = panel.contribute(config)
    assert new_config.alass_location is None


# ---------------------------------------------------------------------------
# Round-trip
# ---------------------------------------------------------------------------


def test_round_trip_with_path(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    alass_path = tmp_path / "alass"
    config = AnkiMinerConfig(alass_location=alass_path)
    panel.load_from_config(config)
    _wait_state_settled(qtbot, panel)
    result = panel.contribute(config)
    assert result.alass_location == alass_path


def test_round_trip_with_none(qtbot, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    config = AnkiMinerConfig(alass_location=None)
    panel.load_from_config(config)
    _wait_state_settled(qtbot, panel)
    result = panel.contribute(config)
    assert result.alass_location is None


# ---------------------------------------------------------------------------
# ASR section — model dropdown + contribute
# ---------------------------------------------------------------------------


def test_panel_has_model_combo(qtbot):
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    items = [panel.model_combo.itemText(i) for i in range(panel.model_combo.count())]
    assert "large-v3" in items
    assert "small" in items


def test_contribute_preserves_asr_model_and_alass(qtbot, tmp_path, monkeypatch):
    """contribute folds BOTH asr_model and alass_location into the new config."""
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    alass_path = tmp_path / "alass"
    config = AnkiMinerConfig(asr_model="large-v3", alass_location=None)
    panel.load_from_config(config)
    _wait_state_settled(qtbot, panel)

    panel.model_combo.setCurrentText("small")
    panel.alass_selector.set_path(str(alass_path))
    new_config = panel.contribute(config)

    assert new_config.asr_model == "small"
    assert new_config.alass_location == alass_path
    # Original frozen config untouched.
    assert config.asr_model == "large-v3"


# ---------------------------------------------------------------------------
# ASR engine-missing guidance + download gating
# ---------------------------------------------------------------------------


def test_engine_unavailable_disables_download_and_shows_guidance(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: False)
    monkeypatch.setattr(f"{_PANEL_MOD}.asr_pack_installer.asr_pack_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel.download_model_button.isEnabled()
    assert panel._asr_engine_guidance.isVisibleTo(panel)


def test_engine_available_enables_download_and_hides_guidance(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", lambda name, root: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert panel.download_model_button.isEnabled()
    assert not panel._asr_engine_guidance.isVisibleTo(panel)
    assert "not installed" in panel.model_status_label.text().lower()


def test_download_click_emits_when_engine_available(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", lambda name, root: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_model="small", asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    received: list[str] = []
    panel.asr_download_requested.connect(received.append)
    panel.download_model_button.click()

    assert received == ["small"]
    assert not panel.download_model_button.isEnabled()  # disabled in flight


def test_download_click_noop_when_engine_unavailable(qtbot, tmp_path, monkeypatch):
    """A direct click handler call must not emit when the engine is missing."""
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: False)
    monkeypatch.setattr(f"{_PANEL_MOD}.asr_pack_installer.asr_pack_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    received: list[str] = []
    panel.asr_download_requested.connect(received.append)
    panel._on_download_clicked()

    assert received == []


def test_engine_guidance_command_copies_to_clipboard(qtbot, monkeypatch):
    from PyQt6.QtWidgets import QApplication

    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)

    panel._copy_to_clipboard('pip install "anki-miner[asr]"')
    clipboard = QApplication.clipboard()
    assert clipboard is not None
    assert clipboard.text() == 'pip install "anki-miner[asr]"'


# ---------------------------------------------------------------------------
# alass in-app download
# ---------------------------------------------------------------------------


def test_alass_download_button_emits_when_supported(qtbot, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)

    received: list[None] = []
    panel.alass_download_requested.connect(lambda: received.append(None))
    panel.download_alass_button.click()

    assert len(received) == 1
    assert not panel.download_alass_button.isEnabled()  # disabled in flight


def test_alass_status_reflects_installed_state(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: True)
    # The probe resolves availability (override/bundled/managed/PATH), not just
    # the managed dir — so it patches the resolver helper, not is_installed.
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_resolver.alass_available", lambda loc, root: True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(bin_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert "installed" in panel.alass_status_label.text().lower()
    assert not panel.download_alass_button.isVisibleTo(panel)


def test_alass_status_installed_when_bundled_without_managed_download(qtbot, tmp_path, monkeypatch):
    """Regression: a bundled alass (frozen build) with an EMPTY managed bin_root
    must show "Installed", not "Not installed".

    The Settings probe must resolve through the full chain (override/bundled/
    managed/PATH), like the retime tab — checking only the managed bin_root
    mislabeled bundled Linux/Windows builds as "Not installed".
    """
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: True)

    # Simulate a frozen bundle that ships bin/alass; the managed bin_root is empty.
    meipass = tmp_path / "bundle"
    bundled = meipass / "bin" / "alass"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("#!/bin/sh\n")
    bundled.chmod(0o755)
    empty_bin_root = tmp_path / "bin"
    empty_bin_root.mkdir()

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    alass_resolver._clear_cache()

    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(bin_root=empty_bin_root))
    _wait_state_settled(qtbot, panel)

    assert "installed" in panel.alass_status_label.text().lower()
    assert not panel.download_alass_button.isVisibleTo(panel)
    alass_resolver._clear_cache()


def test_unsupported_platform_has_no_alass_button(qtbot, monkeypatch):
    """On macOS (unsupported) the panel shows guidance, not a download button."""
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)

    assert not hasattr(panel, "download_alass_button")
    # set_alass_status is a safe no-op when unsupported.
    panel.set_alass_status("anything")  # must not raise


# ---------------------------------------------------------------------------
# ASR device dropdown — round-trip + config marshalling
# ---------------------------------------------------------------------------


def test_panel_has_device_combo(qtbot, monkeypatch):
    # Vulkan offerable (non-macOS + backend present) → auto/cuda/cpu/vulkan = 4.
    _enable_vulkan(monkeypatch)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    assert panel.device_combo is not None
    assert panel.device_combo.count() == 4


def test_panel_device_combo_omits_vulkan_without_backend(qtbot, monkeypatch):
    """Non-macOS but no whisper.cpp Vulkan backend (the CPU-only pip wheel) →
    only auto/cuda/cpu; the Vulkan option is not offered."""
    _enable_vulkan(monkeypatch, available=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    assert panel.device_combo.count() == 3
    assert "vulkan" not in [value for _label, value in panel._device_options]


def test_device_default_is_auto(qtbot):
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    assert panel.get_device() == "auto"


def test_set_device_round_trips(qtbot):
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_device("cuda")
    assert panel.get_device() == "cuda"
    panel.set_device("cpu")
    assert panel.get_device() == "cpu"
    panel.set_device("auto")
    assert panel.get_device() == "auto"


def test_set_device_unknown_falls_back_to_auto(qtbot):
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_device("cpu")
    panel.set_device("nonsense")
    assert panel.get_device() == "auto"


def test_load_from_config_sets_device(qtbot, tmp_path):
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_device="cuda", cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    assert panel.get_device() == "cuda"


def test_contribute_includes_device(qtbot):
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_device("cpu")
    new_config = panel.contribute(AnkiMinerConfig())
    assert new_config.asr_device == "cpu"


# ---------------------------------------------------------------------------
# Vulkan device option — platform gating + persisted-device hygiene
# ---------------------------------------------------------------------------


def test_device_options_includes_vulkan_when_available():
    """The helper offers Vulkan alongside auto/cuda/cpu when offerable."""
    values = [value for _label, value in _device_options(vulkan_available=True)]
    assert values == ["auto", "cuda", "cpu", "vulkan"]


def test_device_options_omits_vulkan_when_unavailable():
    """The helper omits Vulkan when the backend is not offerable."""
    values = [value for _label, value in _device_options(vulkan_available=False)]
    assert "vulkan" not in values
    assert values == ["auto", "cuda", "cpu"]


def test_vulkan_option_present_in_dropdown_when_offerable(qtbot, monkeypatch):
    """The Vulkan label is in the device dropdown on a non-macOS platform with
    the whisper.cpp Vulkan backend present."""
    _enable_vulkan(monkeypatch)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    items = [panel.device_combo.itemText(i) for i in range(panel.device_combo.count())]
    assert any("Vulkan" in item for item in items)
    assert "vulkan" in [value for _label, value in panel._device_options]


def test_load_from_config_vulkan_without_backend_falls_back_to_auto(qtbot, tmp_path, monkeypatch):
    """A persisted device='vulkan' opened on a non-macOS box WITHOUT the Vulkan
    backend (the CPU-only pip wheel) migrates to 'auto' — the reporter's case."""
    _enable_vulkan(monkeypatch, available=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_device="vulkan", cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    assert panel.get_device() == "auto"
    assert panel.contribute(AnkiMinerConfig()).asr_device == "auto"


def test_vulkan_option_absent_in_dropdown_on_macos(qtbot, monkeypatch):
    """The Vulkan label is omitted from the device dropdown on macOS."""
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform("darwin"))
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    items = [panel.device_combo.itemText(i) for i in range(panel.device_combo.count())]
    assert not any("Vulkan" in item for item in items)
    assert "vulkan" not in [value for _label, value in panel._device_options]


def test_select_vulkan_round_trips_through_contribute(qtbot, monkeypatch):
    """Selecting vulkan when offerable yields get_device()=='vulkan' and persists it."""
    _enable_vulkan(monkeypatch)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)

    panel.set_device("vulkan")
    assert panel.get_device() == "vulkan"

    new_config = panel.contribute(AnkiMinerConfig())
    assert new_config.asr_device == "vulkan"


def test_load_from_config_vulkan_on_macos_falls_back_to_auto(qtbot, tmp_path, monkeypatch):
    """A config carrying 'vulkan' opened on macOS (where it is unavailable) falls
    back to 'auto' so the foreign value does not silently round-trip."""
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform("darwin"))
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_device="vulkan", cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    assert panel.get_device() == "auto"
    assert panel.contribute(AnkiMinerConfig()).asr_device == "auto"


# ---------------------------------------------------------------------------
# GPU acceleration pack download — gating + in-flight guard
# ---------------------------------------------------------------------------


def _patch_cuda(monkeypatch, *, supported: bool, gpu_count: int, installed: bool = False) -> None:
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.cuda_pack_supported", lambda: supported)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.is_installed", lambda root: installed)
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.cuda_device_count_isolated", lambda: gpu_count)


def test_cuda_button_enabled_when_supported_and_gpu_present(qtbot, tmp_path, monkeypatch):
    _patch_cuda(monkeypatch, supported=True, gpu_count=1, installed=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert panel.download_cuda_button.isEnabled()
    assert panel.download_cuda_button.isVisibleTo(panel)
    assert "not installed" in panel.cuda_status_label.text().lower()


def test_cuda_status_reflects_installed(qtbot, tmp_path, monkeypatch):
    _patch_cuda(monkeypatch, supported=True, gpu_count=2, installed=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel.download_cuda_button.isVisibleTo(panel)
    assert "installed" in panel.cuda_status_label.text().lower()


def test_cuda_button_disabled_when_no_gpu(qtbot, tmp_path, monkeypatch):
    _patch_cuda(monkeypatch, supported=True, gpu_count=0)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel.download_cuda_button.isEnabled()


def test_cuda_button_hidden_when_unsupported(qtbot, tmp_path, monkeypatch):
    _patch_cuda(monkeypatch, supported=False, gpu_count=0)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel.download_cuda_button.isEnabled()
    assert not panel.download_cuda_button.isVisibleTo(panel)


def test_cuda_download_click_emits_when_available(qtbot, tmp_path, monkeypatch):
    _patch_cuda(monkeypatch, supported=True, gpu_count=1)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    received: list[None] = []
    panel.cuda_pack_download_requested.connect(lambda: received.append(None))
    panel.download_cuda_button.click()

    assert len(received) == 1
    assert not panel.download_cuda_button.isEnabled()  # disabled in flight


def test_cuda_download_click_noop_when_unsupported(qtbot, tmp_path, monkeypatch):
    _patch_cuda(monkeypatch, supported=False, gpu_count=0)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    received: list[None] = []
    panel.cuda_pack_download_requested.connect(lambda: received.append(None))
    panel._on_cuda_pack_download_clicked()

    assert received == []


def test_cuda_in_flight_guard_lifecycle(qtbot, tmp_path, monkeypatch):
    """Click disables + flags in flight; a refresh mid-flight keeps it disabled;
    notify clears it."""
    _patch_cuda(monkeypatch, supported=True, gpu_count=1)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    panel.download_cuda_button.click()
    assert panel._cuda_pack_active
    assert not panel.download_cuda_button.isEnabled()

    # A reload (config refresh) mid-download must keep it disabled, even after
    # the off-thread probe lands.
    panel.load_from_config(AnkiMinerConfig(cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    assert not panel.download_cuda_button.isEnabled()

    panel.notify_cuda_pack_download_finished(tmp_path)
    _wait_state_settled(qtbot, panel)
    assert not panel._cuda_pack_active
    assert panel.download_cuda_button.isEnabled()


def test_set_cuda_pack_status_sets_label(qtbot):
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_cuda_pack_status("Downloading…")
    assert panel.cuda_status_label.text() == "Downloading…"


# ---------------------------------------------------------------------------
# Off-thread state probing (startup-freeze fix)
# ---------------------------------------------------------------------------


def test_heavy_probes_run_off_the_gui_thread(qtbot, tmp_path, monkeypatch):
    """The expensive ctranslate2/find_spec/disk probes must not run on the GUI
    thread when load_from_config fires (this is the startup-freeze fix)."""
    main_thread_id = threading.get_ident()
    seen: dict[str, int] = {}

    def _record(key, value):
        def _probe(*_args, **_kwargs):
            seen[key] = threading.get_ident()
            return value

        return _probe

    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", _record("available", True))
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.cuda_device_count_isolated", _record("cuda", 1))
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", _record("model", False))
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.cuda_pack_supported", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.is_installed", _record("cuda_pack", False))
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_resolver.alass_available", _record("alass", False))

    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path, cuda_libs_root=tmp_path, bin_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    for key in ("available", "cuda", "model", "cuda_pack", "alass"):
        assert key in seen, f"{key} probe did not run"
        assert seen[key] != main_thread_id, f"{key} probe ran on the GUI thread"


def test_checking_status_shown_and_buttons_disabled_while_probe_in_flight(qtbot, tmp_path, monkeypatch):
    """Before the probe lands the download buttons are disabled (so a click can't
    race the probe) and a neutral status is shown."""
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.cuda_device_count_isolated", lambda: 1)
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", lambda name, root: False)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.cuda_pack_supported", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.is_installed", lambda root: False)

    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path, cuda_libs_root=tmp_path))

    # Synchronously after load_from_config (before the worker finishes) the
    # buttons are disabled.
    assert panel._state_in_flight
    assert not panel.download_model_button.isEnabled()
    assert not panel.download_cuda_button.isEnabled()

    _wait_state_settled(qtbot, panel)
    assert panel.download_model_button.isEnabled()
    assert panel.download_cuda_button.isEnabled()


def test_cuda_device_count_cached_across_reloads(qtbot, tmp_path, monkeypatch):
    """cuda_device_count + engine.available are stable for the process lifetime;
    they must be probed once and reused on later reloads (no ctranslate2
    re-import)."""
    available_calls = {"n": 0}
    cuda_calls = {"n": 0}

    def _available():
        available_calls["n"] += 1
        return True

    def _cuda():
        cuda_calls["n"] += 1
        return 1

    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", _available)
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.cuda_device_count_isolated", _cuda)
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", lambda name, root: False)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.cuda_pack_supported", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.is_installed", lambda root: False)

    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path, cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path, cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert cuda_calls["n"] == 1
    assert available_calls["n"] == 1


def test_install_flags_reprobed_on_each_refresh(qtbot, tmp_path, monkeypatch):
    """model_downloaded / cuda_pack_installed / alass_installed change after a
    download, so they must be re-probed on every refresh (not cached)."""
    model_calls = {"n": 0}
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.cuda_device_count_isolated", lambda: 0)

    def _model(name, root):
        model_calls["n"] += 1
        return False

    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", _model)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.cuda_pack_supported", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.is_installed", lambda root: False)

    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path, cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path, cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert model_calls["n"] == 2


def test_notify_asr_download_finished_reprobes_model(qtbot, tmp_path, monkeypatch):
    """A finished model download re-probes the install flag and updates the label."""
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.cuda_device_count_isolated", lambda: 0)
    state = {"downloaded": False}
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", lambda name, root: state["downloaded"])
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.cuda_pack_supported", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.is_installed", lambda root: False)

    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_model="small", asr_models_root=tmp_path, cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    assert "not installed" in panel.model_status_label.text().lower()

    state["downloaded"] = True
    panel.notify_asr_download_finished("small", tmp_path)
    _wait_state_settled(qtbot, panel)

    assert not panel._asr_download_active
    assert panel.model_status_label.text().lower() == "installed"


def test_asr_finish_after_model_switch_describes_the_selected_model(qtbot, tmp_path, monkeypatch):
    """Switching models mid-download: the finish re-probes the current pick, not the downloaded one."""
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.cuda_device_count_isolated", lambda: 0)
    on_disk = {"large-v3": False, "small": False}
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", lambda name, root: on_disk[name])

    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_model="large-v3", asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    panel.download_model_button.click()
    assert panel._asr_download_active
    panel.set_model("small")
    _wait_state_settled(qtbot, panel)

    on_disk["large-v3"] = True
    panel.notify_asr_download_finished("large-v3", tmp_path, ok=True)
    _wait_state_settled(qtbot, panel)

    assert panel.get_model() == "small"
    assert panel.model_status_label.text() == "Not installed"
    assert panel.download_model_button.isVisibleTo(panel)


def test_notify_asr_download_failure_keeps_error_status(qtbot, tmp_path, monkeypatch):
    """A FAILED download must leave its error message on the status label.

    The success path re-probes and rewrites the label from on-disk state; doing
    that after a failure overwrites the just-written error text with
    "Not installed" within milliseconds, which reads as "the button did
    nothing". On-disk state cannot have changed on a failure, so ok=False only
    clears the in-flight guard and re-enables the button.
    """
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.cuda_device_count_isolated", lambda: 0)
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", lambda name, root: False)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.cuda_pack_supported", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.is_installed", lambda root: False)

    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_model="small", asr_models_root=tmp_path, cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    panel._on_download_clicked()
    assert panel._asr_download_active
    panel.set_model_status("Download failed: connection reset")

    panel.notify_asr_download_finished("small", tmp_path, ok=False)
    _wait_state_settled(qtbot, panel)

    assert not panel._asr_download_active
    assert panel.download_model_button.isEnabled()
    assert panel.model_status_label.text() == "Download failed: connection reset"


def test_notify_alass_download_finished_reprobes_install(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.cuda_device_count_isolated", lambda: 0)
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", lambda name, root: False)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.cuda_pack_supported", lambda: False)
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: True)
    state = {"installed": False}
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_resolver.alass_available", lambda loc, root: state["installed"])

    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(bin_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    assert "not installed" in panel.alass_status_label.text().lower()
    assert panel.download_alass_button.isVisibleTo(panel)

    state["installed"] = True
    panel.notify_alass_download_finished()
    _wait_state_settled(qtbot, panel)

    assert not panel._alass_download_active
    assert panel.alass_status_label.text().lower() == "installed"
    assert not panel.download_alass_button.isVisibleTo(panel)


def test_probe_error_preserves_last_known_installed_state(qtbot, tmp_path, monkeypatch):
    """A probe FAILURE must not relabel an already-downloaded model as missing or
    offer its download again — it falls back to the last successful probe's flags."""
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.cuda_device_count_isolated", lambda: 0)
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", lambda name, root: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.cuda_pack_supported", lambda: False)

    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    assert panel.model_status_label.text().lower() == "installed"

    # A later probe blows up: the model must STILL read "Downloaded".
    panel._on_state_error("boom")
    assert panel.model_status_label.text().lower() == "installed"
    assert not panel.download_model_button.isVisibleTo(panel)


def test_inflight_reload_redispatches_latest(qtbot, tmp_path, monkeypatch):
    """A reload requested while a probe is in flight is not dropped: the latest
    config wins via a single trailing re-dispatch."""
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.cuda_device_count_isolated", lambda: 0)
    seen_models: list = []

    def _is_downloaded(name, root):
        seen_models.append(root)
        return False

    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", _is_downloaded)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.cuda_pack_supported", lambda: False)

    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()

    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    # First load starts a probe; second load while in flight must re-dispatch
    # with root_b after the first lands.
    panel.load_from_config(AnkiMinerConfig(asr_model="small", asr_models_root=root_a, cuda_libs_root=tmp_path))
    panel.load_from_config(AnkiMinerConfig(asr_model="small", asr_models_root=root_b, cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    # The trailing (latest) config's models_root must have been probed.
    assert root_b in seen_models


# ---------------------------------------------------------------------------
# Silence-removal (VAD) pack download section
# ---------------------------------------------------------------------------


def _patch_vad(monkeypatch, *, ort_present: bool, supported: bool, installed: bool = False) -> None:
    """Control onnxruntime importability + pack support/install for the panel."""
    import importlib.util as iu

    real_find_spec = iu.find_spec

    def fake_find_spec(name, *a, **kw):
        if name == "onnxruntime":
            return object() if ort_present else None
        return real_find_spec(name, *a, **kw)

    monkeypatch.setattr(iu, "find_spec", fake_find_spec)
    monkeypatch.setattr(f"{_PANEL_MOD}.onnx_pack_installer.onnx_pack_supported", lambda: supported)
    monkeypatch.setattr(f"{_PANEL_MOD}.onnx_pack_installer.is_installed", lambda root: installed)


def test_vad_button_hidden_when_onnxruntime_present(qtbot, tmp_path, monkeypatch):
    _patch_vad(monkeypatch, ort_present=True, supported=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(onnx_pack_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel.download_vad_button.isVisibleTo(panel)
    assert panel._vad_guidance_label.isVisibleTo(panel)


def test_vad_button_enabled_when_supported_not_installed(qtbot, tmp_path, monkeypatch):
    _patch_vad(monkeypatch, ort_present=False, supported=True, installed=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(onnx_pack_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert panel.download_vad_button.isEnabled()
    assert panel.download_vad_button.isVisibleTo(panel)
    assert "not installed" in panel.vad_status_label.text().lower()


def test_vad_status_installed_when_present_on_disk(qtbot, tmp_path, monkeypatch):
    _patch_vad(monkeypatch, ort_present=False, supported=True, installed=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(onnx_pack_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel.download_vad_button.isVisibleTo(panel)
    assert "installed" in panel.vad_status_label.text().lower()


def test_vad_button_hidden_when_unsupported(qtbot, tmp_path, monkeypatch):
    _patch_vad(monkeypatch, ort_present=False, supported=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(onnx_pack_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel.download_vad_button.isEnabled()
    assert not panel.download_vad_button.isVisibleTo(panel)
    assert panel._vad_guidance_label.isVisibleTo(panel)


def test_vad_download_click_emits_when_supported(qtbot, tmp_path, monkeypatch):
    _patch_vad(monkeypatch, ort_present=False, supported=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(onnx_pack_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    received: list[None] = []
    panel.vad_pack_download_requested.connect(lambda: received.append(None))
    panel.download_vad_button.click()

    assert len(received) == 1
    assert not panel.download_vad_button.isEnabled()  # disabled in flight


def test_vad_download_click_noop_when_unsupported(qtbot, tmp_path, monkeypatch):
    _patch_vad(monkeypatch, ort_present=False, supported=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(onnx_pack_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    received: list[None] = []
    panel.vad_pack_download_requested.connect(lambda: received.append(None))
    panel._on_vad_pack_download_clicked()
    _wait_state_settled(qtbot, panel)

    assert received == []


def test_vad_in_flight_guard_lifecycle(qtbot, tmp_path, monkeypatch):
    """Click disables + flags in flight; a refresh mid-flight keeps it disabled;
    notify clears it."""
    _patch_vad(monkeypatch, ort_present=False, supported=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(onnx_pack_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    panel.download_vad_button.click()
    assert panel._vad_pack_active
    assert not panel.download_vad_button.isEnabled()

    # A reload (config refresh) mid-download must keep it disabled.
    panel.load_from_config(AnkiMinerConfig(onnx_pack_root=tmp_path))
    assert not panel.download_vad_button.isEnabled()

    panel.notify_vad_pack_download_finished(tmp_path)
    _wait_state_settled(qtbot, panel)
    assert not panel._vad_pack_active
    assert panel.download_vad_button.isEnabled()


def test_set_vad_pack_status_sets_label(qtbot):
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_vad_pack_status("Downloading…")
    assert panel.vad_status_label.text() == "Downloading…"


# ---------------------------------------------------------------------------
# Vulkan model download — button presence, gating, signal, installed probe
# ---------------------------------------------------------------------------


def _patch_vulkan(monkeypatch, *, ggml: bool, vad: bool) -> None:
    """Stub the ggml/VAD presence probes used by the Vulkan installed state.

    Also forces ``whisper_cpp_available`` True so the Vulkan button/option are
    offerable (CI has no libggml-vulkan); callers still pin a non-macOS platform.
    """
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.whisper_cpp_available", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.ggml_model_installer.is_ggml_downloaded", lambda name, root: ggml)
    monkeypatch.setattr(f"{_PANEL_MOD}.ggml_model_installer.is_vad_downloaded", lambda root: vad)


def test_vulkan_button_present_when_offerable(qtbot, monkeypatch):
    """The Vulkan download button exists when Vulkan is offerable."""
    _enable_vulkan(monkeypatch)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    assert panel.download_vulkan_button is not None


def test_vulkan_button_absent_on_macos(qtbot, monkeypatch):
    """The Vulkan download button is omitted on macOS (Vulkan unsupported)."""
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform("darwin"))
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    assert panel.download_vulkan_button is None


def test_vulkan_button_absent_without_backend(qtbot, monkeypatch):
    """Non-macOS but no whisper.cpp Vulkan backend → the download button is
    omitted (no point fetching ggml weights the engine can't load)."""
    _enable_vulkan(monkeypatch, available=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    assert panel.download_vulkan_button is None


def test_vulkan_download_click_emits_with_model_name(qtbot, tmp_path, monkeypatch):
    """Clicking the Vulkan button emits the request carrying the selected model."""
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform("linux"))
    _patch_vulkan(monkeypatch, ggml=False, vad=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_model="small", asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    received: list[str] = []
    panel.vulkan_model_download_requested.connect(received.append)
    panel.download_vulkan_button.click()

    assert received == ["small"]
    assert panel._vulkan_active
    assert not panel.download_vulkan_button.isEnabled()  # disabled in flight


def test_vulkan_installed_probe_requires_both_ggml_and_vad(qtbot, tmp_path, monkeypatch):
    """Installed state is is_ggml_downloaded AND is_vad_downloaded."""
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform("linux"))
    _patch_vulkan(monkeypatch, ggml=True, vad=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert "installed" in panel.vulkan_status_label.text().lower()
    assert "not" not in panel.vulkan_status_label.text().lower()
    assert not panel.download_vulkan_button.isVisibleTo(panel)


def test_vulkan_not_installed_when_vad_missing(qtbot, tmp_path, monkeypatch):
    """ggml present but VAD missing → not installed (AND, not OR)."""
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform("linux"))
    _patch_vulkan(monkeypatch, ggml=True, vad=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert "not installed" in panel.vulkan_status_label.text().lower()


def test_vulkan_not_installed_when_ggml_missing(qtbot, tmp_path, monkeypatch):
    """VAD present but ggml missing → not installed (AND, not OR)."""
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform("linux"))
    _patch_vulkan(monkeypatch, ggml=False, vad=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert "not installed" in panel.vulkan_status_label.text().lower()


def test_notify_vulkan_download_finished_updates_status_and_cache(qtbot, tmp_path, monkeypatch):
    """A successful finish re-probes: the status, installed cache and hidden
    button reflect the model now on disk."""
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform("linux"))
    _patch_vulkan(monkeypatch, ggml=False, vad=False)
    on_disk = {"ggml": False}
    monkeypatch.setattr(f"{_PANEL_MOD}.ggml_model_installer.is_ggml_downloaded", lambda name, root: on_disk["ggml"])
    monkeypatch.setattr(f"{_PANEL_MOD}.ggml_model_installer.is_vad_downloaded", lambda root: on_disk["ggml"])
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    panel.download_vulkan_button.click()
    assert panel._vulkan_active
    assert not panel.download_vulkan_button.isEnabled()

    on_disk["ggml"] = True
    panel.notify_vulkan_download_finished(True, "Vulkan model installed.")
    _wait_state_settled(qtbot, panel)

    assert not panel._vulkan_active
    assert panel.vulkan_status_label.text().lower() == "installed"
    assert panel._vulkan_installed_cache is True
    assert not panel.download_vulkan_button.isVisibleTo(panel)


def test_vulkan_finish_after_model_switch_describes_the_selected_model(qtbot, tmp_path, monkeypatch):
    """Switching models mid-download: the finish must not mark the new pick installed."""
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform("linux"))
    _patch_vulkan(monkeypatch, ggml=False, vad=True)
    on_disk = {"large-v3": False, "small": False}
    monkeypatch.setattr(f"{_PANEL_MOD}.ggml_model_installer.is_ggml_downloaded", lambda name, root: on_disk[name])
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_model="large-v3", asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    panel.download_vulkan_button.click()
    panel.set_model("small")
    _wait_state_settled(qtbot, panel)

    on_disk["large-v3"] = True
    panel.notify_vulkan_download_finished(True, "Vulkan model installed.")
    _wait_state_settled(qtbot, panel)

    assert panel.get_model() == "small"
    assert panel._vulkan_installed_cache is False
    assert panel.download_vulkan_button.isVisibleTo(panel)
    assert panel.download_vulkan_button.isEnabled()


def test_notify_vulkan_download_finished_failure_clears_guard(qtbot, tmp_path, monkeypatch):
    """A failed finish clears the in-flight guard and marks not-installed."""
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform("linux"))
    _patch_vulkan(monkeypatch, ggml=False, vad=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    panel.download_vulkan_button.click()
    panel.notify_vulkan_download_finished(False, "download failed")
    _wait_state_settled(qtbot, panel)

    assert not panel._vulkan_active
    assert panel.vulkan_status_label.text() == "download failed"
    assert panel._vulkan_installed_cache is False
    assert panel.download_vulkan_button.isEnabled()
    assert panel.download_vulkan_button.isVisibleTo(panel)


def test_vulkan_in_flight_guard_survives_reload(qtbot, tmp_path, monkeypatch):
    """A reload mid-download keeps the Vulkan button disabled."""
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform("linux"))
    _patch_vulkan(monkeypatch, ggml=False, vad=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    panel.download_vulkan_button.click()
    assert not panel.download_vulkan_button.isEnabled()

    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    assert not panel.download_vulkan_button.isEnabled()


def test_set_vulkan_status_no_op_on_macos(qtbot, monkeypatch):
    """set_vulkan_status / notify are safe no-ops when the button is omitted."""
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform("darwin"))
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    # Must not raise even though the button/label do not exist.
    panel.set_vulkan_status("Downloading…")
    panel.notify_vulkan_download_finished(True, "done")


# ---------------------------------------------------------------------------
# Visible help text — section regrouping + per-download description lines
# ---------------------------------------------------------------------------


def _help_texts(panel) -> list[str]:
    """Texts of every visible-style helper-text label in the panel."""
    return [w.text() for w in panel.findChildren(QLabel) if w.objectName() == "helper-text"]


def test_addons_section_heading_present(qtbot):
    """The optional downloads live under their own section heading."""
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    headings = [w.text() for w in panel.findChildren(QLabel)]
    assert "Transcription add-ons (optional)" in headings


def test_gpu_download_rows_sit_directly_under_the_device_row(qtbot, monkeypatch):
    """CUDA pack + Vulkan model downloads move under the device choice (T12).

    FormPanel.add_section opens a new QFormLayout per section, so both rows
    living in the SAME layout as the device row (not the addons section's own
    layout) plus contiguous row indices is the proof they moved, not just that
    the widgets exist somewhere on the page.
    """
    from PyQt6.QtWidgets import QFormLayout

    _enable_vulkan(monkeypatch)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)

    layouts = panel.findChildren(QFormLayout)
    home = next(layout for layout in layouts if layout.indexOf(panel.device_combo) >= 0)

    device_row, _ = home.getWidgetPosition(panel.device_combo)
    cuda_row, _ = home.getWidgetPosition(panel.download_cuda_button.parentWidget())
    assert cuda_row == device_row + 1

    # The CUDA help line (_cuda_help_label) is its own full-width row right
    # after the CUDA row (see _add_help); Vulkan follows that, still with no
    # unrelated row (e.g. the whisper-model download) between the device row
    # and Vulkan.
    cuda_help_row, _ = home.getWidgetPosition(panel._cuda_help_label)
    assert cuda_help_row == cuda_row + 1

    assert panel.download_vulkan_button is not None
    vulkan_row, _ = home.getWidgetPosition(panel.download_vulkan_button.parentWidget())
    assert vulkan_row == cuda_help_row + 1


def test_addons_section_holds_only_silence_removal(qtbot, monkeypatch):
    """The "Transcription add-ons (optional)" heading keeps just VAD (T12):
    CUDA and Vulkan moved out to sit under the device row instead."""
    from PyQt6.QtWidgets import QFormLayout

    _enable_vulkan(monkeypatch)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)

    layouts = panel.findChildren(QFormLayout)
    addons_layout = next(layout for layout in layouts if layout.indexOf(panel.download_vad_button.parentWidget()) >= 0)
    assert addons_layout.indexOf(panel.download_cuda_button.parentWidget()) == -1
    assert addons_layout.indexOf(panel.download_vulkan_button.parentWidget()) == -1


def test_help_lines_present(qtbot, monkeypatch):
    """The CUDA/VAD state-carrier description lines render as helper-text; the
    section intros and the pure tooltip-duplicate rows were removed."""
    _enable_vulkan(monkeypatch)
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    texts = _help_texts(panel)
    for expected in (
        "Faster transcription on NVIDIA GPUs (CUDA).",
        "Skips music and silence so they are not transcribed as garbage.",
    ):
        assert expected in texts
    for removed in (
        "Generate subtitles from audio when a file has none.",
        "Optional. Speed and accuracy extras — skip if unsure.",
        "Retime existing subtitles to match the audio.",
        "Required before subtitle generation can run.",
        "Faster transcription on AMD, Intel, or NVIDIA GPUs (Vulkan).",
        "Needed for retiming unless alass is already on your PATH.",
    ):
        assert removed not in texts


def test_cuda_help_line_hidden_when_unsupported(qtbot, tmp_path, monkeypatch):
    """No GPU-pack support → guidance shows, the description line hides (exclusive)."""
    _patch_cuda(monkeypatch, supported=False, gpu_count=0)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel._cuda_help_label.isVisibleTo(panel)
    assert panel._cuda_guidance_label.isVisibleTo(panel)


def test_cuda_help_line_hidden_when_no_gpu(qtbot, tmp_path, monkeypatch):
    """Supported but no NVIDIA GPU → button stays visible+disabled, guidance shows,
    description line hides (the branch the help-line/guidance double-render bug lived in)."""
    _patch_cuda(monkeypatch, supported=True, gpu_count=0)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel._cuda_help_label.isVisibleTo(panel)
    assert panel._cuda_guidance_label.isVisibleTo(panel)
    assert panel.download_cuda_button.isVisibleTo(panel)
    assert not panel.download_cuda_button.isEnabled()


def test_cuda_help_line_shown_when_gpu_present(qtbot, tmp_path, monkeypatch):
    """Supported + GPU → description line shows, guidance hides."""
    _patch_cuda(monkeypatch, supported=True, gpu_count=1)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert panel._cuda_help_label.isVisibleTo(panel)
    assert not panel._cuda_guidance_label.isVisibleTo(panel)


def test_vad_help_line_hidden_when_importable(qtbot, tmp_path, monkeypatch):
    """onnxruntime present ([asr] install) → guidance shows, description line hides."""
    _patch_vad(monkeypatch, ort_present=True, supported=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(onnx_pack_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel._vad_help_label.isVisibleTo(panel)
    assert panel._vad_guidance_label.isVisibleTo(panel)


def test_vad_help_line_shown_when_supported(qtbot, tmp_path, monkeypatch):
    """Supported + not importable → description line shows, guidance hides."""
    _patch_vad(monkeypatch, ort_present=False, supported=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(onnx_pack_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert panel._vad_help_label.isVisibleTo(panel)
    assert not panel._vad_guidance_label.isVisibleTo(panel)


def test_vad_help_line_hides_on_state_flip(qtbot, tmp_path, monkeypatch):
    """A reload that flips to onnxruntime-importable hides the line in lockstep —
    proving the line tracks state, not just its construction-time default."""
    _patch_vad(monkeypatch, ort_present=False, supported=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(onnx_pack_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    assert panel._vad_help_label.isVisibleTo(panel)
    assert not panel._vad_guidance_label.isVisibleTo(panel)

    _patch_vad(monkeypatch, ort_present=True, supported=True)
    panel.load_from_config(AnkiMinerConfig(onnx_pack_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    assert not panel._vad_help_label.isVisibleTo(panel)
    assert panel._vad_guidance_label.isVisibleTo(panel)


def test_vulkan_help_line_absent_on_macos(qtbot, monkeypatch):
    """macOS omits the Vulkan row + its line; GPU/silence lines stay present."""
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform("darwin"))
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    texts = _help_texts(panel)
    assert not any("Vulkan" in t for t in texts)
    assert "Faster transcription on NVIDIA GPUs (CUDA)." in texts
    assert "Skips music and silence so they are not transcribed as garbage." in texts


def test_vad_guidance_shares_row_with_label(qtbot):
    """The VAD guidance sits in the button/status container, so when the button is
    hidden it renders in the field column beside the "Silence removal" label
    instead of dropping to a full-width row below it. Regression for the
    label-on-top-of-status stacking bug."""
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    assert panel._vad_guidance_label.parent() is panel.download_vad_button.parent()


def test_cuda_guidance_shares_row_with_label(qtbot):
    """Same inline-field-column placement for the GPU acceleration guidance."""
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    assert panel._cuda_guidance_label.parent() is panel.download_cuda_button.parent()


# ---------------------------------------------------------------------------
# Manga OCR (mokuro) moved off this panel entirely (Task 13): it now sets up
# from its own tab, Utilities → Manga OCR. This panel keeps no trace of it.
# ---------------------------------------------------------------------------


def test_panel_has_no_mokuro_controls(qtbot):
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    assert not hasattr(panel, "mokuro_selector")
    assert not hasattr(panel, "install_mokuro_button")
    assert not hasattr(panel, "mokuro_status_label")
    assert not hasattr(panel, "mokuro_install_requested")
    # Not just the widgets: the anchor the old "mokuro install" row registered
    # (and any other mokuro anchor) must not survive in the panel's own
    # registered anchor ids either — that's what settings search indexes.
    anchor_ids = {anchor.stable_id for anchor in panel.setting_anchors()}
    assert "subtitles.mokuro_install" not in anchor_ids
    assert not any("mokuro" in anchor_id for anchor_id in anchor_ids)


def test_contribute_does_not_touch_mokuro_location(qtbot, tmp_path):
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    original = AnkiMinerConfig(mokuro_location=tmp_path / "mokuro")
    assert panel.contribute(original).mokuro_location == tmp_path / "mokuro"


# ---------------------------------------------------------------------------
# Transcription engine (ASR pack) row
# ---------------------------------------------------------------------------


def _patch_engine_pack(
    monkeypatch, *, available: bool, supported: bool, installed: bool = False, frozen: bool = False
) -> None:
    """Control engine importability + pack support/install + frozen-ness for the panel."""
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: available)
    monkeypatch.setattr(f"{_PANEL_MOD}.asr_pack_installer.asr_pack_supported", lambda: supported)
    monkeypatch.setattr(f"{_PANEL_MOD}.asr_pack_installer.is_installed", lambda: installed)
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", lambda name, root: False)
    monkeypatch.setattr("sys.frozen", frozen, raising=False)


def test_engine_button_hidden_and_status_installed_when_the_engine_is_importable(qtbot, tmp_path, monkeypatch):
    """pip [asr] users, and packaged users after the download: no button, no help
    line, the row label stays so the settings-search index built at construction
    still points at something (judge m6 — the VAD row's shape)."""
    _patch_engine_pack(monkeypatch, available=True, supported=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel.download_engine_button.isVisibleTo(panel)
    assert not panel._engine_guidance_label.isVisibleTo(panel)
    assert panel.engine_status_label.text() == "Installed"
    assert not panel._asr_engine_guidance.isVisibleTo(panel)


def test_engine_row_offers_the_download_when_supported_and_not_installed(qtbot, tmp_path, monkeypatch):
    _patch_engine_pack(monkeypatch, available=False, supported=True, installed=False, frozen=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert panel.download_engine_button.isEnabled()
    assert panel.download_engine_button.isVisibleTo(panel)
    assert panel.download_engine_button.text().startswith("Set up speech-to-text")
    assert "not installed" in panel.engine_status_label.text().lower()
    assert not panel._asr_engine_guidance.isVisibleTo(panel)


def test_engine_row_says_installed_when_the_pack_is_on_disk_but_not_yet_importable(qtbot, tmp_path, monkeypatch):
    _patch_engine_pack(monkeypatch, available=False, supported=True, installed=True, frozen=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel.download_engine_button.isVisibleTo(panel)
    assert panel.engine_status_label.text() == "Installed"


def test_engine_download_click_emits_and_disables_in_flight(qtbot, tmp_path, monkeypatch):
    _patch_engine_pack(monkeypatch, available=False, supported=True, frozen=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    received: list[None] = []
    panel.asr_pack_download_requested.connect(lambda: received.append(None))
    panel.download_engine_button.click()

    assert len(received) == 1
    assert panel._asr_pack_active
    assert not panel.download_engine_button.isEnabled()
    # A reload mid-download keeps it disabled.
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    assert not panel.download_engine_button.isEnabled()


def test_engine_download_click_noop_when_unsupported(qtbot, tmp_path, monkeypatch):
    _patch_engine_pack(monkeypatch, available=False, supported=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    received: list[None] = []
    panel.asr_pack_download_requested.connect(lambda: received.append(None))
    panel._on_asr_pack_download_clicked()
    _wait_state_settled(qtbot, panel)

    assert received == []


def test_engine_notify_success_clears_the_guard_and_forgets_the_cached_probes(qtbot, tmp_path, monkeypatch):
    _patch_engine_pack(monkeypatch, available=False, supported=True, frozen=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    panel.download_engine_button.click()
    assert panel._engine_available_cache is False

    # The pack landed and joined sys.path: the next probe must see it.
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    panel.notify_asr_pack_download_finished(True)
    _wait_state_settled(qtbot, panel)

    assert not panel._asr_pack_active
    assert panel._engine_available_cache is True
    assert not panel.download_engine_button.isVisibleTo(panel)
    assert panel.engine_status_label.text() == "Installed"
    assert not panel.download_model_button.isEnabled()  # C11: the model download started by itself


def test_engine_notify_failure_keeps_the_error_text_and_does_not_reprobe(qtbot, tmp_path, monkeypatch):
    """The documented 'click did nothing' bug (judge M4): a re-probe would
    overwrite the worker's error with 'Not installed' milliseconds later."""
    _patch_engine_pack(monkeypatch, available=False, supported=True, frozen=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    panel.download_engine_button.click()
    panel.set_asr_pack_status("checksum mismatch")

    panel.notify_asr_pack_download_finished(False)
    _wait_state_settled(qtbot, panel)
    qtbot.wait(50)

    assert not panel._asr_pack_active
    assert panel.download_engine_button.isEnabled()
    assert panel.engine_status_label.text() == "checksum mismatch"
    assert panel._engine_available_cache is False  # nothing was re-probed


def test_engine_notify_while_a_probe_is_in_flight_does_not_restore_a_stale_cache(qtbot, tmp_path, monkeypatch):
    """Judge m4: a probe dispatched BEFORE the pack landed carries engine_available=False;
    when it lands after notify it must not re-store that value, and the pending
    re-dispatch must probe afresh."""
    gate = threading.Event()

    def _slow_available() -> bool:
        gate.wait(5)
        return False

    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", _slow_available)
    monkeypatch.setattr(f"{_PANEL_MOD}.asr_pack_installer.asr_pack_supported", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.asr_pack_installer.is_installed", lambda: False)
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", lambda name, root: False)
    monkeypatch.setattr("sys.frozen", True, raising=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))  # probe 1 in flight, blocked on gate
    assert panel._state_in_flight

    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)  # the pack is importable now
    panel.notify_asr_pack_download_finished(True)  # cache cleared; refresh queued behind probe 1
    gate.set()  # probe 1 lands with the stale False
    _wait_state_settled(qtbot, panel)  # ... and the queued probe 2 runs with the new True

    assert panel._engine_available_cache is True
    assert panel.engine_status_label.text() == "Installed"


def test_engine_notify_while_a_probe_is_in_flight_and_that_probe_fails_keeps_the_next_good_caches(
    qtbot, tmp_path, monkeypatch
):
    """Error-path variant: the in-flight probe raises after notify(True); the
    one-shot flag must be consumed there too, or the re-dispatched (good)
    probe's caches would be discarded once."""
    from anki_miner.gui.widgets.panels import subtitles_settings_panel as panel_mod

    gate = threading.Event()
    real_state = panel_mod._AsrState
    exploded: list[None] = []

    def _gated_state(**fields):
        # Every per-service probe inside _probe degrades its own failure to a
        # default (engine -> False, packs -> missing), so the only way to fail
        # the WHOLE probe and reach _on_state_error is the snapshot built at
        # its end. Probe 1 blocks on the gate, then dies; later probes build
        # the real snapshot.
        if not exploded:
            exploded.append(None)
            gate.wait(5)
            raise RuntimeError("probe died")
        return real_state(**fields)

    monkeypatch.setattr(f"{_PANEL_MOD}._AsrState", _gated_state)
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: False)
    monkeypatch.setattr(f"{_PANEL_MOD}.asr_pack_installer.asr_pack_supported", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.asr_pack_installer.is_installed", lambda: False)
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", lambda name, root: False)
    monkeypatch.setattr("sys.frozen", True, raising=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    errors: list[str] = []
    real_on_error = panel._on_state_error
    monkeypatch.setattr(panel, "_on_state_error", lambda msg: (errors.append(msg), real_on_error(msg)))
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    assert panel._state_in_flight

    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    panel.notify_asr_pack_download_finished(True)
    gate.set()
    _wait_state_settled(qtbot, panel)

    assert len(errors) == 1  # probe 1 really went through _on_state_error
    assert not panel._discard_next_probe_caches
    assert panel._engine_available_cache is True


def test_frozen_build_without_pack_support_says_so_in_the_row(qtbot, tmp_path, monkeypatch):
    _patch_engine_pack(monkeypatch, available=False, supported=False, frozen=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel.download_engine_button.isVisibleTo(panel)
    assert panel._engine_guidance_label.isVisibleTo(panel)
    assert "not available" in panel._engine_guidance_label.text().lower()
    assert not panel._asr_engine_guidance.isVisibleTo(panel)


def test_source_install_without_pack_support_keeps_the_pip_guidance(qtbot, tmp_path, monkeypatch):
    _patch_engine_pack(monkeypatch, available=False, supported=False, frozen=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel.download_engine_button.isVisibleTo(panel)
    assert not panel._engine_guidance_label.isVisibleTo(panel)
    assert panel.engine_status_label.text() == ""
    assert panel._asr_engine_guidance.isVisibleTo(panel)


def test_source_install_with_pack_support_still_gets_the_pip_guidance(qtbot, tmp_path, monkeypatch):
    """A pip install on the bundle's Python without [asr] is offered the extra, not the pack."""
    _patch_engine_pack(monkeypatch, available=False, supported=True, frozen=False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert not panel.download_engine_button.isVisibleTo(panel)
    assert panel._asr_engine_guidance.isVisibleTo(panel)

    received: list[None] = []
    panel.asr_pack_download_requested.connect(lambda: received.append(None))
    panel._on_asr_pack_download_clicked()
    _wait_state_settled(qtbot, panel)
    assert received == []


def test_set_asr_pack_status_sets_label(qtbot):
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_asr_pack_status("Downloading…")
    assert panel.engine_status_label.text() == "Downloading…"


def test_install_status_labels_are_neutral_unless_installed(qtbot, monkeypatch):
    """C04: "Not installed" used to reuse the green settings-save-status style."""
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: True)
    panel = SubtitlesSettingsPanel(suppress_optional_startup=False)
    qtbot.addWidget(panel)
    labels = [
        panel.engine_status_label,
        panel.model_status_label,
        panel.cuda_status_label,
        panel.vad_status_label,
        panel.alass_status_label,
    ]
    assert all(label.objectName() == "validation-status" for label in labels)

    panel.set_model_status(panel.tr("Not installed"))
    panel.set_alass_status(panel.tr("Installed"))

    assert panel.model_status_label.property("status") == "info"
    assert panel.alass_status_label.property("status") == "success"


def test_technical_rows_have_plain_labels(qtbot):
    """C16: ASR model / ASR device / alass download read as what they are."""
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    texts = {label.text() for label in panel.findChildren(QLabel)}
    assert {"Transcription model:", "Run transcription on:"} <= texts
    assert not {"ASR model:", "ASR device:", "alass download:"} & texts


def test_alass_path_row_is_gone_where_the_download_exists(qtbot, monkeypatch, tmp_path):
    """D15 item 4: Windows and Linux download alass in-app; a path is config-only there."""
    from dataclasses import replace

    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    assert not hasattr(panel, "alass_selector")
    labels = {label.text() for label in panel.findChildren(QLabel)}
    assert "Subtitle aligner:" in labels
    config = replace(AnkiMinerConfig(), alass_location=tmp_path / "alass")
    panel.load_from_config(config)
    _wait_state_settled(qtbot, panel)
    assert panel.contribute(config).alass_location == tmp_path / "alass"


def test_macos_keeps_the_alass_path_row(qtbot, monkeypatch):
    """A Finder-launched app does not see /opt/homebrew/bin, so the path stays."""
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    assert panel.alass_selector is not None


def test_setup_is_one_button_that_names_the_whole_size(qtbot, tmp_path, monkeypatch):
    """C11: engine and model are two downloads that are useless apart."""
    _patch_engine_pack(monkeypatch, available=False, supported=True, frozen=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)

    assert panel.download_engine_button.text() == "Set up speech-to-text (about 3180 MB)"
    assert not panel.download_model_button.isVisibleTo(panel)


def test_the_model_button_names_the_selected_models_size(qtbot, tmp_path):
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path, asr_model="small"))
    _wait_state_settled(qtbot, panel)
    assert panel.download_model_button.text() == "Download model (about 480 MB)"

    panel.model_combo.setCurrentText("large-v3")

    assert panel.download_model_button.text() == "Download model (about 3090 MB)"
    _wait_state_settled(qtbot, panel)


def test_the_model_download_follows_the_engine_by_itself(qtbot, tmp_path, monkeypatch):
    _patch_engine_pack(monkeypatch, available=False, supported=True, frozen=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    models: list[str] = []
    panel.asr_download_requested.connect(models.append)

    panel.download_engine_button.click()
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    panel.notify_asr_pack_download_finished(True)
    _wait_state_settled(qtbot, panel)

    assert models == ["large-v3"]
    assert panel.download_model_button.isVisibleTo(panel)
    assert not panel.download_model_button.isEnabled()  # in flight


def test_a_failed_engine_download_does_not_chain_the_model(qtbot, tmp_path, monkeypatch):
    _patch_engine_pack(monkeypatch, available=False, supported=True, frozen=True)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    models: list[str] = []
    panel.asr_download_requested.connect(models.append)

    panel.download_engine_button.click()
    panel.notify_asr_pack_download_finished(False)
    _wait_state_settled(qtbot, panel)

    assert models == []
    assert not panel._model_after_engine


def test_the_chained_model_is_the_one_selected_when_the_engine_lands(qtbot, tmp_path, monkeypatch):
    """Edge3: the flag was read from the cache of the model selected at click time."""
    _patch_engine_pack(monkeypatch, available=False, supported=True, frozen=True)
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", lambda name, root: name == "large-v3")
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_model="large-v3", asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    models: list[str] = []
    panel.asr_download_requested.connect(models.append)

    panel.download_engine_button.click()  # large-v3 is on disk: nothing to chain yet
    panel.set_model("small")  # ...but the model picked during the download is not
    _wait_state_settled(qtbot, panel)
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    panel.notify_asr_pack_download_finished(True)
    _wait_state_settled(qtbot, panel)

    assert models == ["small"]


def test_picking_another_model_re_probes_its_install_state(qtbot, tmp_path, monkeypatch):
    """The status beside Download describes the model now selected, not the loaded one."""
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.cuda_device_count_isolated", lambda: 0)
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", lambda name, root: name == "large-v3")
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_model="large-v3", asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    assert "not installed" not in panel.model_status_label.text().lower()

    panel.set_model("small")
    _wait_state_settled(qtbot, panel)

    assert panel.get_model() == "small"
    assert "not installed" in panel.model_status_label.text().lower()


def test_switching_to_a_missing_model_brings_its_download_button_back(qtbot, tmp_path, monkeypatch):
    """An installed model has no Download button; picking one that is not on disk
    offers it again, but only once the probe answers, never while it is in flight."""
    gate = threading.Event()
    gate.set()

    def _is_downloaded(name, root):
        gate.wait(5)
        return name == "large-v3"

    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}._engine.cuda_device_count_isolated", lambda: 0)
    monkeypatch.setattr(f"{_PANEL_MOD}.model_manager.is_downloaded", _is_downloaded)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_model="large-v3", asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    assert not panel.download_model_button.isVisibleTo(panel)

    gate.clear()
    panel.set_model("small")
    assert panel._state_in_flight
    assert not panel.download_model_button.isVisibleTo(panel)  # no flicker while probing
    gate.set()
    _wait_state_settled(qtbot, panel)
    assert panel.download_model_button.isVisibleTo(panel)
    assert panel.download_model_button.isEnabled()

    panel.set_model("large-v3")
    _wait_state_settled(qtbot, panel)
    assert not panel.download_model_button.isVisibleTo(panel)


def test_vulkan_button_tracks_the_selected_models_install_state(qtbot, tmp_path, monkeypatch):
    """The ggml weights are per model: switching to one without them offers the download again."""
    monkeypatch.setattr(f"{_PANEL_MOD}.sys", _FakePlatform("linux"))
    _patch_vulkan(monkeypatch, ggml=True, vad=True)
    monkeypatch.setattr(f"{_PANEL_MOD}.ggml_model_installer.is_ggml_downloaded", lambda name, root: name == "large-v3")
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_model="large-v3", asr_models_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    assert not panel.download_vulkan_button.isVisibleTo(panel)

    panel.set_model("small")
    _wait_state_settled(qtbot, panel)
    assert panel.download_vulkan_button.isVisibleTo(panel)


def test_a_pack_install_recounts_cuda_in_a_new_child(qtbot, tmp_path, monkeypatch):
    """The panel counts CUDA devices in a child process with no memo underneath
    (perf: the in-process count held the GIL while the window was built). After
    an engine-pack install the panel drops its cached count, and the re-probe
    must spawn a NEW child, whose answer is what the panel shows."""
    import subprocess

    from anki_miner.services.asr import _engine

    # Undo the conftest stub: this test is about the real child-process seam.
    monkeypatch.setattr(_engine, "cuda_device_count_isolated", _real_cuda_count_isolated)
    _patch_engine_pack(monkeypatch, available=False, supported=True, frozen=False)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.cuda_pack_supported", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.cuda_pack_installer.is_installed", lambda root: False)
    probe_argv = [sys.executable, "-m", "anki_miner.services.asr._cuda_probe"]
    answers = iter(["0\n", "1\n"])
    children: list[list[str]] = []
    real_run = subprocess.run

    def _run(argv, *args, **kwargs):
        if argv != probe_argv:
            return real_run(argv, *args, **kwargs)
        children.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=next(answers), stderr="")

    monkeypatch.setattr(subprocess, "run", _run)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_models_root=tmp_path, cuda_libs_root=tmp_path))
    _wait_state_settled(qtbot, panel)
    assert children == [probe_argv]
    assert panel._cuda_device_count_cache == 0
    assert not panel.download_cuda_button.isEnabled()

    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", lambda: True)
    panel.notify_asr_pack_download_finished(True)
    _wait_state_settled(qtbot, panel)

    assert children == [probe_argv, probe_argv]
    assert panel._cuda_device_count_cache == 1
    assert panel.download_cuda_button.isEnabled()


# ---------------------------------------------------------------------------
# A failed or refused pack download keeps its message
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("row", ["alass", "cuda", "vad"])
def test_a_failed_download_keeps_its_message_on_the_row(qtbot, tmp_path, monkeypatch, row):
    """A re-probe after a failure would replace the reason with "Not installed" at once."""
    from anki_miner.gui import app as app_module

    _patch_vad(monkeypatch, ort_present=False, supported=True)
    _patch_cuda(monkeypatch, supported=True, gpu_count=1)
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_installer.alass_install_supported", lambda: True)
    monkeypatch.setattr(f"{_PANEL_MOD}.alass_resolver.alass_available", lambda loc, root: False)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    config = AnkiMinerConfig(bin_root=tmp_path, cuda_libs_root=tmp_path, onnx_pack_root=tmp_path)
    panel.load_from_config(config)
    _wait_state_settled(qtbot, panel)

    message = "Download failed: connection reset"

    def _fail(_root, _on_status, on_finished) -> None:
        on_finished(False, message)

    connect, button, label = {
        "alass": (app_module._connect_alass_download, panel.download_alass_button, panel.alass_status_label),
        "cuda": (app_module._connect_cuda_pack_download, panel.download_cuda_button, panel.cuda_status_label),
        "vad": (app_module._connect_vad_pack_download, panel.download_vad_button, panel.vad_status_label),
    }[row]
    window = SimpleNamespace(
        get_config=lambda: config,
        background_tasks=SimpleNamespace(
            start_alass_download=_fail, start_cuda_pack_download=_fail, start_vad_pack_download=_fail
        ),
    )
    settings_tab = SimpleNamespace(
        subtitles_panel=panel,
        alass_download_requested=panel.alass_download_requested,
        cuda_pack_download_requested=panel.cuda_pack_download_requested,
        vad_pack_download_requested=panel.vad_pack_download_requested,
        set_alass_status=panel.set_alass_status,
        set_cuda_pack_status=panel.set_cuda_pack_status,
        set_vad_pack_status=panel.set_vad_pack_status,
    )
    connect(window, settings_tab)

    button.click()
    _wait_state_settled(qtbot, panel)

    assert label.text() == message
    assert button.isEnabled()


def test_a_model_change_during_the_first_probe_keeps_the_gpu_pack_installed(qtbot, tmp_path, monkeypatch):
    """The queued second probe must ask about the configured pack folder, not None."""
    _patch_cuda(monkeypatch, supported=True, gpu_count=1, installed=True)
    release = threading.Event()

    def _slow_available() -> bool:
        release.wait(5)
        return True

    monkeypatch.setattr(f"{_PANEL_MOD}._engine.available", _slow_available)
    panel = SubtitlesSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(AnkiMinerConfig(asr_model="small", cuda_libs_root=tmp_path))
    assert panel._state_in_flight

    panel.set_model("large-v3")
    release.set()
    qtbot.waitUntil(lambda: not panel._state_in_flight and panel._pending_state_request is None, timeout=5000)

    assert panel.cuda_status_label.text() == "Installed"
    assert not panel.download_cuda_button.isVisibleTo(panel)
