"""Tests for SettingsTab ASR + alass wiring — signal forwarding and save-path.

Both ASR and alass settings now live on the single merged ``subtitles_panel``;
there is no separate "ASR" sub-tab.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.widgets.settings_tab import SettingsTab


class TestSettingsTabAsrWiring:
    """Pin ASR + alass wiring on the merged Subtitles panel in SettingsTab."""

    def test_subtitles_panel_in_save_panels(self, test_config: AnkiMinerConfig, qtbot):
        """The merged Subtitles panel is included in the save-path fold."""
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)
        assert tab.subtitles_panel in tab._save_panels

    def test_no_separate_asr_destination(self, test_config: AnkiMinerConfig, qtbot):
        """ASR settings are merged into Subtitles — no standalone ASR destination.

        Asserted on the navigator's stable keys, not its displayed names: the
        page reads "Transcription & Alignment" and translates, ``"subtitles"``
        does not.
        """
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)
        assert "asr" not in tab._subtab_index
        assert "subtitles" in tab._subtab_index

    def test_download_button_emits_asr_download_requested(self, test_config: AnkiMinerConfig, qtbot, monkeypatch):
        """Clicking the model download button re-emits asr_download_requested."""
        # The button is gated on engine availability; force it available so the
        # click path runs in CI (where faster-whisper is not installed).
        monkeypatch.setattr(
            "anki_miner.gui.widgets.panels.subtitles_settings_panel._engine.available",
            lambda: True,
        )
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)
        qtbot.waitUntil(lambda: not tab.subtitles_panel._state_in_flight, timeout=5000)

        received: list[str] = []
        tab.asr_download_requested.connect(received.append)

        tab.subtitles_panel.download_model_button.click()

        assert len(received) == 1
        assert received[0] == tab.subtitles_panel.get_model()

    def test_download_alass_button_emits_alass_download_requested(self, test_config: AnkiMinerConfig, qtbot):
        """Clicking the alass download button re-emits alass_download_requested."""
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)
        if not tab.subtitles_panel._alass_supported:
            pytest.skip("alass in-app download unsupported on this platform")
        qtbot.waitUntil(lambda: not tab.subtitles_panel._state_in_flight, timeout=5000)

        received: list[None] = []
        tab.alass_download_requested.connect(lambda: received.append(None))

        tab.subtitles_panel.download_alass_button.click()

        assert len(received) == 1

    def test_set_asr_model_status_forwards_to_panel(self, test_config: AnkiMinerConfig, qtbot):
        """set_asr_model_status() forwards text to the Subtitles panel status label."""
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)

        tab.set_asr_model_status("Download complete")
        assert tab.subtitles_panel.model_status_label.text() == "Download complete"

    def test_set_alass_status_forwards_to_panel(self, test_config: AnkiMinerConfig, qtbot):
        """set_alass_status() forwards text to the Subtitles panel alass status label."""
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)
        if not tab.subtitles_panel._alass_supported:
            pytest.skip("alass in-app download unsupported on this platform")

        tab.set_alass_status("Download complete")
        assert tab.subtitles_panel.alass_status_label.text() == "Download complete"

    @staticmethod
    def _force_engine_available(monkeypatch):
        monkeypatch.setattr(
            "anki_miner.gui.widgets.panels.subtitles_settings_panel._engine.available",
            lambda: True,
        )

    def test_model_button_disabled_after_click(self, test_config: AnkiMinerConfig, qtbot, monkeypatch):
        """Clicking Download model disables the button (no repeat clicks in flight)."""
        self._force_engine_available(monkeypatch)
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)
        panel = tab.subtitles_panel
        qtbot.waitUntil(lambda: not panel._state_in_flight, timeout=5000)
        assert panel.download_model_button.isEnabled()

        panel.download_model_button.click()

        assert not panel.download_model_button.isEnabled()

    def test_model_button_stays_disabled_on_config_reload_during_download(
        self, test_config: AnkiMinerConfig, qtbot, monkeypatch
    ):
        """A config reload mid-download must NOT re-enable the button or clobber status."""
        self._force_engine_available(monkeypatch)
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)
        panel = tab.subtitles_panel
        qtbot.waitUntil(lambda: not panel._state_in_flight, timeout=5000)

        panel.download_model_button.click()
        assert panel.model_status_label.text() == "Downloading…"

        # Simulate an external config change reloading the panel (theme refresh,
        # update banner, JMdict-migration finish, etc.).
        panel.load_from_config(test_config)
        qtbot.waitUntil(lambda: not panel._state_in_flight, timeout=5000)

        assert not panel.download_model_button.isEnabled()
        assert panel.model_status_label.text() == "Downloading…"

    def test_model_button_reenabled_after_finish(self, test_config: AnkiMinerConfig, qtbot, monkeypatch):
        """notify_asr_download_finished clears the in-flight state and re-enables."""
        self._force_engine_available(monkeypatch)
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)
        panel = tab.subtitles_panel
        qtbot.waitUntil(lambda: not panel._state_in_flight, timeout=5000)
        panel.download_model_button.click()
        assert not panel.download_model_button.isEnabled()

        panel.notify_asr_download_finished(panel.get_model(), test_config.asr_models_root)
        qtbot.waitUntil(lambda: not panel._state_in_flight, timeout=5000)

        assert panel.download_model_button.isEnabled()

    def test_alass_button_in_flight_lifecycle(self, test_config: AnkiMinerConfig, qtbot):
        """alass Download button: disabled on click, re-enabled only on finish."""
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)
        panel = tab.subtitles_panel
        if not panel._alass_supported:
            pytest.skip("alass in-app download unsupported on this platform")
        qtbot.waitUntil(lambda: not panel._state_in_flight, timeout=5000)

        panel.download_alass_button.click()
        assert not panel.download_alass_button.isEnabled()

        # Reload mid-download must keep it disabled.
        panel.load_from_config(test_config)
        qtbot.waitUntil(lambda: not panel._state_in_flight, timeout=5000)
        assert not panel.download_alass_button.isEnabled()

        panel.notify_alass_download_finished()
        qtbot.waitUntil(lambda: not panel._state_in_flight, timeout=5000)
        assert panel.download_alass_button.isEnabled()

    def test_asr_model_round_trips_through_save(self, test_config: AnkiMinerConfig, qtbot, monkeypatch):
        """Selecting 'small' and saving results in config.asr_model == 'small'."""
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)

        tab.subtitles_panel.model_combo.setCurrentText("small")

        saved_configs: list[AnkiMinerConfig] = []
        tab.config_changed.connect(saved_configs.append)

        tab.commit_settings()

        assert len(saved_configs) >= 1
        assert saved_configs[-1].asr_model == "small"

        # Join the styling worker save spawned so it can't outlive the tab.
        tab.shutdown()
        for w in tab.iter_close_workers():
            if w is not None:
                w.wait(3000)
        qtbot.wait(10)


class TestSettingsTabCudaPackWiring:
    """Pin GPU-pack download wiring on the merged Subtitles panel in SettingsTab."""

    @staticmethod
    def _force_cuda_available(monkeypatch):
        mod = "anki_miner.gui.widgets.panels.subtitles_settings_panel"
        monkeypatch.setattr(f"{mod}.cuda_pack_installer.cuda_pack_supported", lambda: True)
        monkeypatch.setattr(f"{mod}.cuda_pack_installer.is_installed", lambda root: False)
        monkeypatch.setattr(f"{mod}._engine.cuda_device_count_isolated", lambda: 1)

    def test_panel_emits_makes_tab_emit_and_sets_status(self, test_config: AnkiMinerConfig, qtbot, monkeypatch):
        """Panel's cuda_pack_download_requested → tab re-emits + sets 'Downloading…'."""
        self._force_cuda_available(monkeypatch)
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)
        qtbot.waitUntil(lambda: not tab.subtitles_panel._state_in_flight, timeout=5000)

        received: list[None] = []
        tab.cuda_pack_download_requested.connect(lambda: received.append(None))

        tab.subtitles_panel.download_cuda_button.click()

        assert len(received) == 1
        assert tab.subtitles_panel.cuda_status_label.text() == "Downloading…"

    def test_set_cuda_pack_status_forwards_to_panel(self, test_config: AnkiMinerConfig, qtbot):
        """set_cuda_pack_status() forwards text to the Subtitles panel status label."""
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)

        tab.set_cuda_pack_status("Installed")
        assert tab.subtitles_panel.cuda_status_label.text() == "Installed"


class TestSettingsTabVulkanWiring:
    """Pin Vulkan model download wiring on the merged Subtitles panel."""

    def test_panel_emits_makes_tab_emit_and_sets_status(self, test_config: AnkiMinerConfig, qtbot):
        """Panel's vulkan_model_download_requested → tab re-emits (carrying the
        model name) + sets 'Downloading…'."""
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)
        panel = tab.subtitles_panel
        if panel.download_vulkan_button is None:
            pytest.skip("Vulkan download unsupported on this platform (macOS)")
        qtbot.waitUntil(lambda: not panel._state_in_flight, timeout=5000)

        received: list[str] = []
        tab.vulkan_model_download_requested.connect(received.append)

        panel.download_vulkan_button.click()

        assert received == [panel.get_model()]
        assert panel.vulkan_status_label.text() == "Downloading…"

    def test_set_vulkan_status_forwards_to_panel(self, test_config: AnkiMinerConfig, qtbot):
        """set_vulkan_status() forwards text to the Subtitles panel status label."""
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)
        panel = tab.subtitles_panel
        if panel.download_vulkan_button is None:
            pytest.skip("Vulkan download unsupported on this platform (macOS)")

        tab.set_vulkan_status("Installed")
        assert panel.vulkan_status_label.text() == "Installed"


class TestSettingsTabAsrPackWiring:
    """Pin the transcription-engine pack wiring on the merged Subtitles panel."""

    def test_panel_emits_makes_tab_emit_and_sets_status(self, test_config: AnkiMinerConfig, qtbot, monkeypatch):
        """Panel's asr_pack_download_requested -> tab re-emits + sets 'Downloading…'."""
        panel_mod = "anki_miner.gui.widgets.panels.subtitles_settings_panel"
        monkeypatch.setattr(f"{panel_mod}._engine.available", lambda: False)
        monkeypatch.setattr(f"{panel_mod}.asr_pack_installer.asr_pack_supported", lambda: True)
        monkeypatch.setattr(f"{panel_mod}.asr_pack_installer.is_installed", lambda: False)
        monkeypatch.setattr("sys.frozen", True, raising=False)
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)
        panel = tab.subtitles_panel
        qtbot.waitUntil(lambda: not panel._state_in_flight, timeout=5000)

        received: list[None] = []
        tab.asr_pack_download_requested.connect(lambda: received.append(None))

        panel.download_engine_button.click()

        assert received == [None]
        assert panel.engine_status_label.text() == "Downloading…"

    def test_set_asr_pack_status_forwards_to_panel(self, test_config: AnkiMinerConfig, qtbot):
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)

        tab.set_asr_pack_status("Installed")
        assert tab.subtitles_panel.engine_status_label.text() == "Installed"

    def test_notify_forwards_ok_and_reindexes_search(self, test_config: AnkiMinerConfig, qtbot, monkeypatch):
        tab = SettingsTab(test_config)
        qtbot.addWidget(tab)
        calls: list[object] = []
        monkeypatch.setattr(
            tab.subtitles_panel, "notify_asr_pack_download_finished", lambda ok: calls.append(("notify", ok))
        )
        monkeypatch.setattr(tab, "refresh_setting_search_index", lambda: calls.append("reindex"))

        tab.notify_asr_pack_download_finished(False)

        assert calls == [("notify", False), "reindex"]
