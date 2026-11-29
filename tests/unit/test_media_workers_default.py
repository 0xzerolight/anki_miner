"""Card media's default worker count: one ffmpeg per core, at most twelve (owner ruling 2026-11-29).

A saved ``max_parallel_workers`` of exactly the old default 6 moves to the new
default on every load and settings import, the rule ``_refresh_cleanup_default``
set for old defaults. An API run file's explicit 6 is the caller's own and stays.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest

from anki_miner.cli.api.settings import apply_overlay
from anki_miner.config import AnkiMinerConfig
from anki_miner.config.config import MEDIA_WORKERS_CAP, PREVIOUS_MEDIA_WORKERS_DEFAULT, default_media_workers
from anki_miner.gui.utils.config_manager import GUIConfigManager

_SHIM = "refresh_media_workers_default"


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "gui_config.json"
    monkeypatch.setattr(GUIConfigManager, "CONFIG_FILE", path)
    return path


@pytest.fixture
def cores(monkeypatch):
    def set_cores(count: int | None) -> None:
        monkeypatch.setattr("os.cpu_count", lambda: count)

    return set_cores


def _load(config_file: Path, value: object, caplog) -> tuple[object, bool]:
    """Load a saved config holding *value*; return the loaded value and whether the shim ran."""
    config_file.write_text(json.dumps({"max_parallel_workers": value}), encoding="utf-8")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="anki_miner.gui.utils.config_manager"):
        loaded = GUIConfigManager.load_config()
    return loaded.max_parallel_workers, any(_SHIM in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(("count", "expected"), [(None, 1), (1, 1), (4, 4), (6, 6), (12, 12), (32, 12)])
def test_default_is_one_per_core_up_to_twelve(cores, count, expected):
    cores(count)

    assert default_media_workers() == expected
    assert AnkiMinerConfig().max_parallel_workers == expected


def test_the_constants_say_what_the_ruling_says():
    assert (PREVIOUS_MEDIA_WORKERS_DEFAULT, MEDIA_WORKERS_CAP) == (6, 12)


@pytest.mark.parametrize(("count", "expected"), [(32, 12), (8, 8), (4, 4)])
def test_a_saved_old_default_loads_as_the_new_default_with_a_receipt(config_file, cores, caplog, count, expected):
    cores(count)

    assert _load(config_file, 6, caplog) == (expected, True)


def test_a_saved_six_on_a_six_core_machine_loads_silently(config_file, cores, caplog):
    cores(6)

    assert _load(config_file, 6, caplog) == (6, False)


@pytest.mark.parametrize("value", [5, 7, 16])
def test_a_value_the_user_chose_is_kept(config_file, cores, caplog, value):
    cores(32)

    assert _load(config_file, value, caplog) == (value, False)


@pytest.mark.parametrize("value", [6.0, "6", True])
def test_other_spellings_of_six_load_as_they_did(config_file, cores, caplog, monkeypatch, value):
    """Only an int 6 moves; the rest reach _decode_field_types untouched."""
    cores(32)
    loaded, shimmed = _load(config_file, value, caplog)
    monkeypatch.setattr(GUIConfigManager, "_refresh_media_workers_default", staticmethod(lambda values, shims: None))
    before, _ = _load(config_file, value, caplog)

    assert not shimmed
    assert loaded == before


def test_the_move_is_idempotent_across_a_save(config_file, cores, caplog):
    cores(32)
    config_file.write_text(json.dumps({"max_parallel_workers": 6}), encoding="utf-8")
    GUIConfigManager.save_config(GUIConfigManager.load_config())

    assert json.loads(config_file.read_text(encoding="utf-8"))["max_parallel_workers"] == 12
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="anki_miner.gui.utils.config_manager"):
        assert GUIConfigManager.load_config().max_parallel_workers == 12
    assert not any(_SHIM in record.getMessage() for record in caplog.records)


def test_a_saved_default_round_trips(config_file, cores, caplog):
    cores(32)
    GUIConfigManager.save_config(AnkiMinerConfig())

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="anki_miner.gui.utils.config_manager"):
        assert GUIConfigManager.load_config().max_parallel_workers == default_media_workers() == 12
    assert not any(_SHIM in record.getMessage() for record in caplog.records)


def test_a_settings_import_carrying_six_is_moved(tmp_path, cores):
    cores(32)
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"max_parallel_workers": 6, "anki_deck_name": "Imported"}), encoding="utf-8")
    current = replace(AnkiMinerConfig(), max_parallel_workers=3)

    imported = GUIConfigManager.import_config(path, current).config

    assert (imported.max_parallel_workers, imported.anki_deck_name) == (12, "Imported")


def test_a_settings_import_without_the_key_keeps_the_current_value(tmp_path, cores):
    cores(32)
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"anki_deck_name": "Imported"}), encoding="utf-8")

    imported = GUIConfigManager.import_config(path, replace(AnkiMinerConfig(), max_parallel_workers=6)).config

    assert imported.max_parallel_workers == 6


def test_an_api_run_files_six_stays_six(cores):
    """The caller of the API named the value; its overlay is not a stored old default."""
    cores(32)

    assert apply_overlay(AnkiMinerConfig(), {"max_parallel_workers": 6}).max_parallel_workers == 6
