"""Tests for OVH-007: update_config dirty-state guard.

A config refresh that differs ONLY in externally-managed fields (theme,
first-run flags, update-banner fields) must NOT call _load_config() and
therefore must NOT clobber in-progress widget edits.  A refresh that touches a
panel-relevant field (e.g. dicts_root) must call _load_config() as before.
"""

from __future__ import annotations

import inspect
import re
from dataclasses import replace
from pathlib import Path

import pytest

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.widgets import panels
from anki_miner.gui.widgets.settings_tab import SettingsTab

# One changed value for every option a work screen saves on its own.
WORK_SCREEN_OPTIONS = {
    "review_words_before_mining": True,
    "youtube_subtitle_source": "captions",
    "deck_builder_mode": "top_n",
    "deck_builder_top_n": 77,
    "deck_builder_coverage_pct": 55.0,
    "deck_builder_skip_known": False,
    "condenser_padding_ms": 123,
    "condenser_offset_ms": 45,
    "condenser_output_format": "opus",
    "condenser_write_subtitles": True,
    "condenser_tag_outputs": True,
    "condenser_merge_output": True,
    "downloader_format_preset": "audio",
    "downloader_custom_format": "bv+ba",
    "downloader_write_subtitles": True,
    "downloader_subtitle_langs": "en",
    "downloader_audio_lang": "en",
    "downloader_embed_thumbnail": True,
    "downloader_embed_metadata": True,
    "mokuro_use_gpu": False,
    "video_ocr_region": (0.1, 0.2, 0.3, 0.4),
    "backfill_field_groups": ("audio",),
}


@pytest.fixture
def tab(test_config: AnkiMinerConfig, qtbot):
    widget = SettingsTab(test_config)
    qtbot.addWidget(widget)
    yield widget
    widget.deleteLater()


class TestUpdateConfigGuard:
    """update_config must skip _load_config for external-only field changes."""

    def test_theme_only_change_preserves_unsaved_deck_edit(self, tab):
        """Editing a panel widget then calling update_config with theme-only diff
        must not reload the panel — the edit survives."""
        # Simulate unsaved edit: change the deck name widget directly.
        tab.anki_panel.set_deck_name("MY_UNSAVED_DECK")

        # Incoming config differs only in theme.
        new_config = replace(tab.config, theme="dark")
        tab.update_config(new_config)

        # Widget must still show the unsaved value.
        assert tab.anki_panel.get_deck_name() == "MY_UNSAVED_DECK"

    def test_theme_favorites_only_preserves_unsaved_edit(self, tab):
        tab.anki_panel.set_deck_name("UNSAVED")
        new_config = replace(tab.config, theme_favorites=("dark",))
        tab.update_config(new_config)
        assert tab.anki_panel.get_deck_name() == "UNSAVED"

    def test_skipped_update_version_only_preserves_unsaved_edit(self, tab):
        tab.anki_panel.set_deck_name("UNSAVED")
        new_config = replace(tab.config, skipped_update_version="1.2.3")
        tab.update_config(new_config)
        assert tab.anki_panel.get_deck_name() == "UNSAVED"

    def test_last_known_version_only_preserves_unsaved_edit(self, tab):
        tab.anki_panel.set_deck_name("UNSAVED")
        new_config = replace(tab.config, last_known_version="2.0.0")
        tab.update_config(new_config)
        assert tab.anki_panel.get_deck_name() == "UNSAVED"

    def test_first_run_shortcut_done_only_preserves_unsaved_edit(self, tab):
        tab.anki_panel.set_deck_name("UNSAVED")
        new_config = replace(tab.config, first_run_shortcut_done=True)
        tab.update_config(new_config)
        assert tab.anki_panel.get_deck_name() == "UNSAVED"

    def test_first_run_setup_done_only_preserves_unsaved_edit(self, tab):
        tab.anki_panel.set_deck_name("UNSAVED")
        new_config = replace(tab.config, first_run_setup_done=True)
        tab.update_config(new_config)
        assert tab.anki_panel.get_deck_name() == "UNSAVED"

    def test_multiple_external_fields_together_preserves_unsaved_edit(self, tab):
        """All external fields changing at once still skips reload."""
        tab.anki_panel.set_deck_name("UNSAVED")
        new_config = replace(
            tab.config,
            theme="dark",
            skipped_update_version="9.9.9",
            first_run_shortcut_done=True,
        )
        tab.update_config(new_config)
        assert tab.anki_panel.get_deck_name() == "UNSAVED"

    def test_noop_refresh_skips_load_config(self, tab):
        """Identical config (no diff) must not reload either."""
        tab.anki_panel.set_deck_name("UNSAVED")
        tab.update_config(tab.config)
        assert tab.anki_panel.get_deck_name() == "UNSAVED"

    def test_panel_field_change_triggers_reload(self, tab, tmp_path):
        """A config differing in a panel field (dicts_root) must call _load_config."""
        # Put something 'dirty' in the widget.
        tab.anki_panel.set_deck_name("UNSAVED")

        # dicts_root is NOT in _EXTERNAL_ONLY_FIELDS — expect reload.
        new_root = tmp_path / "new_dicts"
        new_root.mkdir()
        new_config = replace(
            tab.config,
            anki_deck_name=tab.config.anki_deck_name,
            dicts_root=new_root,
        )
        tab.update_config(new_config)

        # After reload, the deck combo should show the config value (not the unsaved edit).
        assert tab.anki_panel.get_deck_name() == tab.config.anki_deck_name

    def test_panel_field_plus_theme_change_triggers_reload(self, tab, tmp_path):
        """Mixed diff (external + panel field) must still reload."""
        tab.anki_panel.set_deck_name("UNSAVED")
        new_root = tmp_path / "new_dicts2"
        new_root.mkdir()
        new_config = replace(
            tab.config,
            theme="dark",
            dicts_root=new_root,
        )
        tab.update_config(new_config)
        assert tab.anki_panel.get_deck_name() == tab.config.anki_deck_name

    def test_external_zoom_change_still_reloads_panel_widgets(self, tab):
        tab.anki_panel.anki_tags_input.setText("UNSAVED")

        tab.update_config(replace(tab.config, ui_zoom=1.25))

        assert tab.anki_panel.get_anki_tags() == tab.config.anki_tags

    def test_update_config_always_stores_new_config(self, tab):
        """self.config is always updated regardless of whether _load_config runs."""
        new_config = replace(tab.config, theme="dark")
        tab.update_config(new_config)
        assert tab.config.theme == "dark"

    def test_load_config_called_with_panel_change(self, tab, tmp_path):
        """Verify _load_config is invoked by checking the call via a spy."""
        load_calls = []
        original = tab._load_config

        def spy_load():
            load_calls.append(1)
            original()

        tab._load_config = spy_load

        new_root = tmp_path / "spy_dicts"
        new_root.mkdir()
        new_config = replace(tab.config, dicts_root=new_root)
        tab.update_config(new_config)
        assert load_calls, "_load_config must be called for a panel field change"

    def test_load_config_not_called_with_external_only_change(self, tab):
        """Verify _load_config is NOT invoked for external-only changes."""
        load_calls = []
        original = tab._load_config

        def spy_load():
            load_calls.append(1)
            original()

        tab._load_config = spy_load

        new_config = replace(tab.config, theme="dark")
        tab.update_config(new_config)
        assert not load_calls, "_load_config must NOT be called for external-only change"


class TestWorkScreenOptions:
    """An option changed on a work screen must not reload the Settings pages."""

    @pytest.mark.parametrize("field", sorted(WORK_SCREEN_OPTIONS))
    def test_change_is_adopted_without_a_reload(self, tab, field):
        load_calls = []
        tab._load_config = lambda: load_calls.append(1)
        value = WORK_SCREEN_OPTIONS[field]
        assert getattr(tab.config, field) != value

        tab.update_config(replace(tab.config, **{field: value}))

        assert getattr(tab.config, field) == value
        assert load_calls == []

    def test_no_settings_page_shows_one_of_these_options(self):
        """A page that gains a control for one of them needs the reload back."""
        sources = [p.read_text(encoding="utf-8") for p in Path(panels.__file__).parent.rglob("*.py")]
        tab_source = Path(inspect.getfile(SettingsTab)).read_text(encoding="utf-8")
        start = tab_source.index("_EXTERNAL_ONLY_FIELDS: frozenset[str]")
        end = tab_source.index("_RESET_PRESERVE_UI", start)
        sources.append(tab_source[:start] + tab_source[end:])

        used = {field for field in WORK_SCREEN_OPTIONS for text in sources if re.search(rf"\b{field}\b", text)}
        assert used == set()
