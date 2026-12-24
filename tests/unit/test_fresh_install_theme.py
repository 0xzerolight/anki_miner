"""A fresh install opens on the Dark theme; a saved theme is never touched."""

from __future__ import annotations

import json
from dataclasses import replace

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.utils.config_manager import GUIConfigManager


def test_a_fresh_install_starts_on_the_dark_theme(tmp_path, monkeypatch):
    monkeypatch.setattr(GUIConfigManager, "CONFIG_FILE", tmp_path / "gui_config.json")
    assert GUIConfigManager.load_config().theme == "dark"


def test_a_saved_light_theme_stays_light(tmp_path, monkeypatch):
    config_file = tmp_path / "gui_config.json"
    monkeypatch.setattr(GUIConfigManager, "CONFIG_FILE", config_file)
    GUIConfigManager.save_config(replace(AnkiMinerConfig(), theme="light"))
    assert json.loads(config_file.read_text(encoding="utf-8"))["theme"] == "light"
    assert GUIConfigManager.load_config().theme == "light"


def test_a_config_from_before_the_theme_setting_stays_light(tmp_path, monkeypatch):
    config_file = tmp_path / "gui_config.json"
    monkeypatch.setattr(GUIConfigManager, "CONFIG_FILE", config_file)
    GUIConfigManager.save_config(AnkiMinerConfig())
    stored = json.loads(config_file.read_text(encoding="utf-8"))
    del stored["theme"]
    config_file.write_text(json.dumps(stored), encoding="utf-8")
    assert GUIConfigManager.load_config().theme == "light"
