"""Tests for AnkiSettingsPanel — Glossary field wiring."""

from __future__ import annotations

from dataclasses import replace

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QComboBox

from anki_miner.gui.widgets.panels import anki_settings_panel as panel_mod
from anki_miner.gui.widgets.panels.anki_settings_panel import AnkiSettingsPanel
from anki_miner.services.note_presets import preset_by_id


def test_ankiconnect_url_getter_strips_surrounding_whitespace(qtbot, test_config):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_ankiconnect_url("  http://127.0.0.1:9999  ")

    assert panel.get_ankiconnect_url() == "http://127.0.0.1:9999"
    assert panel.contribute(test_config).ankiconnect_url == "http://127.0.0.1:9999"


def test_a_cleared_ankiconnect_url_means_the_default_it_shows(qtbot, test_config):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_ankiconnect_url("http://127.0.0.1:9999")

    panel.ankiconnect_url_input.clear()

    shown = panel.ankiconnect_url_input.placeholderText()
    assert shown == "http://127.0.0.1:8765"
    assert panel.get_ankiconnect_url() == shown
    assert panel.contribute(test_config).ankiconnect_url == shown


def test_deck_and_notetype_are_strict_combos(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    assert isinstance(panel.deck_combo, QComboBox)
    assert isinstance(panel.notetype_combo, QComboBox)
    assert not panel.deck_combo.isEditable()
    assert not panel.notetype_combo.isEditable()


def test_one_refresh_button_replaces_test_connection_and_both_refreshes(qtbot):
    """C03: one connection row; Refresh re-tests and reloads both lists."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)

    assert panel.refresh_button.text() == "Refresh"
    assert panel.refresh_button.toolTip().strip()
    assert panel.refresh_button.maximumWidth() >= panel.refresh_button.sizeHint().width()
    for gone in ("deck_sync_button", "notetype_sync_button", "test_connection_button"):
        assert not hasattr(panel, gone), gone


def test_refresh_retests_the_connection_and_asks_for_both_lists(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    with qtbot.waitSignals([panel.test_connection_requested, panel.name_lists_requested], timeout=1000):
        panel.refresh_button.click()
    assert panel.connection_status.status == "checking"


def test_rows_run_deck_note_type_tags_connection_then_url(qtbot):
    from PyQt6.QtCore import QPoint

    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.resize(900, 1400)
    panel.show()
    qtbot.waitExposed(panel)

    def top(widget):
        return widget.mapTo(panel, QPoint(0, 0)).y()

    assert (
        top(panel.deck_combo)
        < top(panel.notetype_combo)
        < top(panel.anki_tags_input)
        < top(panel.refresh_button)
        < top(panel.auto_open_anki_checkbox)
        < top(panel.ankiconnect_url_input)
    )


def test_only_a_problem_is_shown_and_only_one_at_a_time(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)

    panel.set_deck_status(True, "3 decks loaded")
    panel.set_notetype_status(None, "Loading note types from Anki…")
    assert panel.anki_status.text() == ""
    assert panel.anki_status.isHidden()

    panel.set_notetype_status(False, "Note type 'X' is not in Anki — pick one below.")
    panel.set_deck_status(False, "Deck 'Y' is not in Anki — pick one below.")
    assert panel.anki_status.text() == "Deck 'Y' is not in Anki — pick one below."

    panel.set_connection_status("disconnected")
    assert panel.anki_status.text() == "Anki isn't reachable. Start Anki (with AnkiConnect) and press Refresh."
    assert not panel.anki_status.isHidden()

    panel.set_connection_status("connected")
    assert panel.anki_status.text() == "Deck 'Y' is not in Anki — pick one below."


def test_saved_value_survives_when_anki_is_unreachable(qtbot):
    """Loading a config with Anki closed must not blank the saved names."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_deck_name("JP::Mining")
    panel.set_note_type("Lapis")
    assert panel.get_deck_name() == "JP::Mining"
    assert panel.get_note_type() == "Lapis"


def test_refreshing_the_list_keeps_the_current_selection(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_deck_name("JP::Mining")
    panel.set_available_decks(["Default", "JP::Mining", "JP::Sentences"])
    assert panel.get_deck_name() == "JP::Mining"
    assert panel.deck_combo.count() == 3


def test_refreshing_keeps_a_selection_absent_from_anki(qtbot):
    """A saved deck Anki no longer has stays selected rather than vanishing."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_deck_name("Deleted Deck")
    panel.set_available_decks(["Default"])
    assert panel.get_deck_name() == "Deleted Deck"
    assert panel.deck_combo.count() == 2


def test_a_phantom_entry_is_marked(qtbot):
    """A name Anki does not have carries the not-in-Anki tooltip; a real one does not."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_deck_name("Ghost")
    panel.set_available_decks(["Default"])
    ghost = panel.deck_combo.findText("Ghost")
    real = panel.deck_combo.findText("Default")
    assert panel.deck_combo.itemData(ghost, Qt.ItemDataRole.ToolTipRole)
    assert panel.deck_combo.itemData(real, Qt.ItemDataRole.ToolTipRole) is None
    # The item text is the config value and must stay byte-exact.
    assert panel.deck_combo.itemText(ghost) == "Ghost"


def test_empty_fetch_leaves_the_current_selection_alone(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_deck_name("JP::Mining")
    panel.set_available_decks([])
    assert panel.get_deck_name() == "JP::Mining"


def test_repeated_loads_do_not_duplicate_items(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_deck_name("JP::Mining")
    panel.set_deck_name("JP::Mining")
    assert panel.deck_combo.count() == 1


def test_picking_a_real_deck_clears_the_not_in_anki_warning(qtbot):
    """The warning must not outlive the problem it describes."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_deck_name("Ghost")
    panel.set_available_decks(["Default", "JP::Mining"])
    panel.set_deck_status(False, "Deck 'Ghost' is not in Anki — pick one below.")
    panel.deck_combo.setCurrentIndex(panel.deck_combo.findText("JP::Mining"))
    assert panel.anki_status.text() == ""


def test_setting_an_empty_name_clears_the_selection(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_note_type("Lapis")
    panel.set_note_type("")
    assert panel.get_note_type() == ""


def test_glossary_field_get_set_roundtrip(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)

    panel.set_card_fields(
        {
            "word": "Expression",
            "sentence": "Sentence",
            "definition": "MainDefinition",
            "glossary": "Glossary",
            "picture": "Picture",
            "audio": "SentenceAudio",
            "expression_furigana": "ExpressionFurigana",
            "expression_reading": "",
            "sentence_furigana": "SentenceFurigana",
            "sentence_reading": "",
            "pitch_position": "",
            "pitch_category": "",
            "frequency": "",
        }
    )

    out = panel.get_card_fields()
    assert out["glossary"] == "Glossary"


def test_glossary_field_default_blank(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    # Setter called with no glossary key — widget should default to "".
    panel.set_card_fields({})
    assert panel.get_card_fields()["glossary"] == ""


def test_populate_from_field_list_matches_glossary(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.populate_from_field_list(["Expression", "Sentence", "MainDefinition", "Glossary"])
    assert panel.get_card_fields()["glossary"] == "Glossary"


def test_get_card_fields_includes_source(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.source_field_input.setText("MySource")
    assert panel.get_card_fields()["source"] == "MySource"


def test_set_card_fields_populates_source(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_card_fields({"source": "MySource"})
    assert panel.source_field_input.text() == "MySource"


def test_source_field_get_set_roundtrip(qtbot):
    """Regression guard: source must survive set -> get (else dropped on save)."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_card_fields({"source": "Origin"})
    out = panel.get_card_fields()
    assert out["source"] == "Origin"


def test_source_field_default_blank(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_card_fields({})
    assert panel.get_card_fields()["source"] == ""


def test_populate_from_field_list_matches_source(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.populate_from_field_list(["Expression", "Sentence", "Source"])
    assert panel.get_card_fields()["source"] == "Source"


def test_expression_audio_field_get_set_roundtrip(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_card_fields({"expression_audio": "ExpressionAudio"})
    assert panel.get_card_fields()["expression_audio"] == "ExpressionAudio"


def test_expression_audio_field_default_blank(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_card_fields({})
    assert panel.get_card_fields()["expression_audio"] == ""


def test_populate_from_field_list_matches_expression_audio(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.populate_from_field_list(["Expression", "SentenceAudio", "ExpressionAudio"])
    fields = panel.get_card_fields()
    assert fields["expression_audio"] == "ExpressionAudio"
    # Sentence audio mapping must not be hijacked by the new keyword.
    assert fields["audio"] == "SentenceAudio"


def test_expression_audio_has_no_enable_checkbox(qtbot):
    """The dedicated enable checkbox was removed; the field name is the switch."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    assert not hasattr(panel, "expression_audio_checkbox")
    assert not hasattr(panel, "get_expression_audio_enabled")
    assert not hasattr(panel, "set_expression_audio_enabled")


def test_expression_audio_field_defaults_empty_and_roundtrips(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    assert panel.get_card_fields()["expression_audio"] == ""
    panel.set_card_fields({"expression_audio": "ExpressionAudio"})
    assert panel.get_card_fields()["expression_audio"] == "ExpressionAudio"


# === Card styling (Issue #44) ===


def test_no_styling_buttons_or_checkbox(qtbot):
    """Card styling is self-contained per card — no note-type sync UI on the panel."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    for attr in (
        "apply_styling_button",
        "remove_styling_button",
        "apply_styling_requested",
        "remove_styling_requested",
        "manage_styling_checkbox",
        # Custom CSS field removed — lock against reintroduction.
        "custom_css_edit",
        "get_custom_css",
        "set_custom_css",
    ):
        assert not hasattr(panel, attr)


# ---------------------------------------------------------------------------
# Fill in automatically (D13) + _FIELD_KEYWORDS constant
# ---------------------------------------------------------------------------


def test_editing_the_url_hides_the_fill_result(qtbot):
    """The fill line described the previous address."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_fill_status(True, "Lapis recognised.")
    assert not panel.fill_status.isHidden()

    panel.ankiconnect_url_input.setText("http://127.0.0.1:9999")

    assert panel.fill_status.isHidden()
    assert panel.fill_status.text() == ""


def test_fill_button_says_what_it_does_and_is_secondary(qtbot):
    """D13: one secondary "Fill in automatically", not a full-width accent bar."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    assert panel.fetch_fields_button.text() == "Fill in automatically"
    assert panel.fetch_fields_button.objectName() == "secondary"


def test_the_preset_row_is_gone(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    for gone in ("preset_combo", "preset_apply_button", "preset_status"):
        assert not hasattr(panel, gone), gone


def test_fill_applies_lapis_when_its_fields_are_reported(qtbot, test_config):
    from anki_miner.services.note_presets import LAPIS

    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(test_config)
    panel.set_pitch_category_format("jp")

    preset, filled = panel.fill_from_field_list(sorted(LAPIS.signature))

    assert preset is LAPIS
    assert filled == 15
    assert panel.get_card_fields()["pitch_category"] == "PitchCategories"
    assert panel.get_pitch_category_format() == "romaji"


def test_fill_applies_anki_miner_note_in_chinese_with_its_own_fields(qtbot, test_config):
    from dataclasses import replace

    from anki_miner.services.note_presets import ANKI_MINER_NOTE
    from tests.unit.amn_fields import AMN_FIELDS

    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(replace(test_config, language="zh"))

    preset, filled = panel.fill_from_field_list(list(AMN_FIELDS))

    assert preset is ANKI_MINER_NOTE
    # 13 from the preset (zh leaves its furigana and pitch fields unmapped) plus
    # Pinyin, Traditional and MeasureWord.
    assert filled == 16
    fields = panel.get_card_fields()
    assert fields["expression_pinyin"] == "Pinyin"
    assert fields["measure_word"] == "MeasureWord"
    assert fields["language"] == "Language"
    assert panel.get_pitch_category_format() == "romaji"


_JAPANESE_ONLY_KEYS = ("expression_furigana", "sentence_furigana", "pitch_position", "pitch_category")
# The note type from a user report: Anki Miner Note's preset had left its four
# Japanese-only names behind the rows zh hides.
_CUSTOM_ZH_FIELDS = ["word", "pinyin", "meaning", "sentence", "SentencePinyin", "WordAudio", "SentenceAudio"]


def _mapping_error(config) -> str | None:
    from anki_miner.services.anki_note_builder import (
        always_filled_targets,
        configured_target_field_names,
        field_mapping_error,
    )

    return field_mapping_error(
        config.anki_note_type, _CUSTOM_ZH_FIELDS, configured_target_field_names(config), always_filled_targets(config)
    )


def test_chinese_fill_after_anki_miner_note_leaves_nothing_hidden_to_remap(qtbot, test_config):
    """Filling Anki Miner Note, then a custom note type, used to block mining in zh:
    the pre-run check named furigana and pitch fields whose rows zh hides."""
    from anki_miner.languages.switching import switch_language
    from tests.unit.amn_fields import AMN_FIELDS

    zh = switch_language(test_config, "zh")
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(zh)
    panel.set_note_type("Anki Miner Note")
    panel.fill_from_field_list(list(AMN_FIELDS))
    panel.set_note_type("chinese mining hug")

    panel.fill_from_field_list(_CUSTOM_ZH_FIELDS)

    config = panel.contribute(zh)
    assert {key: config.anki_fields[key] for key in _JAPANESE_ONLY_KEYS} == dict.fromkeys(_JAPANESE_ONLY_KEYS, "")
    assert _mapping_error(config) is None


def test_one_fill_clears_hidden_mappings_a_saved_config_already_carries(qtbot, test_config):
    """The way out for a config saved with those names: the pre-run check fails on a
    mapped field the note type lacks whether its row shows or not."""
    from anki_miner.languages.switching import switch_language

    zh = switch_language(test_config, "zh")
    stale = {
        **zh.anki_fields,
        "expression_furigana": "ExpressionFurigana",
        "sentence_furigana": "SentenceFurigana",
        "pitch_position": "PitchPosition",
        "pitch_category": "PitchCategories",
    }
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(replace(zh, anki_note_type="chinese mining hug", anki_fields=stale))

    preset, cleared = panel.fill_from_field_list(_CUSTOM_ZH_FIELDS)

    config = panel.contribute(zh)
    assert preset is None
    assert {key: config.anki_fields[key] for key in _JAPANESE_ONLY_KEYS} == dict.fromkeys(_JAPANESE_ONLY_KEYS, "")
    # Picture, plus the four hidden rows.
    assert cleared == 5
    assert _mapping_error(config) is None


def test_fill_runs_the_keyword_pass_for_an_unknown_note_type(qtbot, test_config):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(test_config)

    preset, cleared = panel.fill_from_field_list(["Word", "Sentence"])

    assert preset is None
    assert panel.get_card_fields()["word"] == "Word"
    assert cleared >= 1  # MainDefinition, Picture, ... are not on this note type


def test_fetch_fields_button_emits_signal(qtbot):
    """Clicking the button must still emit fetch_fields_requested after the move."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    with qtbot.waitSignal(panel.fetch_fields_requested, timeout=1000):
        panel.fetch_fields_button.click()


def test_field_keywords_constant_importable():
    """_FIELD_KEYWORDS must be importable at module level."""
    from anki_miner.gui.widgets.panels.anki_settings_panel import _FIELD_KEYWORDS  # noqa: PLC0415

    assert isinstance(_FIELD_KEYWORDS, dict)
    # Check a representative sample of keys and keywords
    assert "word" in _FIELD_KEYWORDS
    assert "expression" in _FIELD_KEYWORDS["word"]
    assert "sentence" in _FIELD_KEYWORDS
    assert "sentence" in _FIELD_KEYWORDS["sentence"]


def test_populate_from_field_list_uses_field_keywords(qtbot):
    """populate_from_field_list must still auto-map using the extracted constant."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    # Use names that match via _FIELD_KEYWORDS lookup
    panel.populate_from_field_list(
        [
            "Expression",
            "Sentence",
            "MainDefinition",
            "Glossary",
            "Picture",
            "SentenceAudio",
            "ExpressionAudio",
            "ExpressionFurigana",
            "ExpressionReading",
            "SentenceFurigana",
            "SentenceReading",
            "PitchPosition",
            "PitchCategory",
            "Frequency",
            "Source",
        ]
    )
    fields = panel.get_card_fields()
    assert fields["word"] == "Expression"
    assert fields["sentence"] == "Sentence"
    assert fields["definition"] == "MainDefinition"
    assert fields["glossary"] == "Glossary"
    assert fields["source"] == "Source"


# ---------------------------------------------------------------------------
# Task 3: pure auto_map_fields helper (Qt-free)
# ---------------------------------------------------------------------------


def test_auto_map_fields_importable_and_returns_all_keys():
    """auto_map_fields is a module-level pure function returning every key."""
    from anki_miner.gui.widgets.panels.anki_settings_panel import (  # noqa: PLC0415
        _FIELD_KEYWORDS,
        auto_map_fields,
    )

    result = auto_map_fields([])
    assert set(result.keys()) == set(_FIELD_KEYWORDS.keys())
    # Nothing matched → every value is empty string.
    assert all(v == "" for v in result.values())


def test_auto_map_fields_matches_common_lapis_fields():
    """The helper maps a typical Lapis-style field list exactly like the old inline logic."""
    from anki_miner.gui.widgets.panels.anki_settings_panel import auto_map_fields  # noqa: PLC0415

    result = auto_map_fields(
        [
            "Expression",
            "Sentence",
            "MainDefinition",
            "Glossary",
            "Picture",
            "SentenceAudio",
            "ExpressionAudio",
            "ExpressionFurigana",
            "ExpressionReading",
            "SentenceFurigana",
            "SentenceReading",
            "PitchPosition",
            "PitchCategory",
            "Frequency",
            "Source",
        ]
    )
    assert result["word"] == "Expression"
    assert result["sentence"] == "Sentence"
    assert result["definition"] == "MainDefinition"
    assert result["glossary"] == "Glossary"
    assert result["picture"] == "Picture"
    assert result["audio"] == "SentenceAudio"
    assert result["expression_audio"] == "ExpressionAudio"
    assert result["source"] == "Source"


def test_auto_map_fields_normalizes_spaces_and_underscores_case_insensitive():
    """Matching strips spaces/underscores from the field name, case-insensitive.

    The WHOLE normalized field name must equal a keyword (exact prior behavior):
    "main_definition" → "maindefinition" matches; "pitch accent" → "pitchaccent"
    matches; an unrelated prefix like "my expression" → "myexpression" does NOT.
    """
    from anki_miner.gui.widgets.panels.anki_settings_panel import auto_map_fields  # noqa: PLC0415

    result = auto_map_fields(["EXPRESSION", "main_definition", "Pitch Accent"])
    assert result["word"] == "EXPRESSION"
    assert result["definition"] == "main_definition"
    assert result["pitch_position"] == "Pitch Accent"

    # A field name that is not exactly a keyword (after normalization) must not match.
    assert auto_map_fields(["my expression"])["word"] == ""


def test_auto_map_fields_first_match_wins_per_key():
    """First field that matches a key's keywords wins (loop order over field_names)."""
    from anki_miner.gui.widgets.panels.anki_settings_panel import auto_map_fields  # noqa: PLC0415

    # Both "Expression" and "Vocab" match the word key; the first in the list wins.
    result = auto_map_fields(["Expression", "Vocab"])
    assert result["word"] == "Expression"
    result2 = auto_map_fields(["Vocab", "Expression"])
    assert result2["word"] == "Vocab"


def test_auto_map_fields_does_not_hijack_sentence_audio_for_expression_audio():
    """SentenceAudio maps to audio, ExpressionAudio to expression_audio (no cross-talk)."""
    from anki_miner.gui.widgets.panels.anki_settings_panel import auto_map_fields  # noqa: PLC0415

    result = auto_map_fields(["SentenceAudio", "ExpressionAudio"])
    assert result["audio"] == "SentenceAudio"
    assert result["expression_audio"] == "ExpressionAudio"


def test_auto_map_fields_maps_a_chinese_note_type_word_field():
    """Chinese Support Redux / HSK field lists map their word field."""
    from anki_miner.gui.widgets.panels.anki_settings_panel import auto_map_fields  # noqa: PLC0415

    hanzi = auto_map_fields(["Hanzi", "Traditional", "Pinyin", "Meaning", "Audio", "Sentence"])
    assert hanzi["word"] == "Hanzi"
    assert hanzi["sentence"] == "Sentence"

    simplified = auto_map_fields(["Simplified", "Traditional", "Pinyin", "Meaning", "Example"])
    assert simplified["word"] == "Simplified"
    assert simplified["sentence"] == "Example"


def test_auto_map_fields_maps_chinese_spelled_word_field_names():
    """The Chinese spellings of "word" map too, not only the romanized ones."""
    from anki_miner.gui.widgets.panels.anki_settings_panel import auto_map_fields  # noqa: PLC0415

    for name in ("汉字", "漢字", "中文", "单词", "词语"):
        assert auto_map_fields([name])["word"] == name


def test_auto_map_fields_never_takes_traditional_as_the_word_field():
    """Traditional has its own card field; it must never become the card front."""
    from anki_miner.gui.widgets.panels.anki_settings_panel import auto_map_fields  # noqa: PLC0415

    # Traditional sorts first on some note types -- Simplified still wins.
    assert auto_map_fields(["Traditional", "Simplified", "Pinyin", "Meaning"])["word"] == "Simplified"
    assert auto_map_fields(["Traditional", "Pinyin", "Meaning"])["word"] == ""


def test_frequency_sort_field_get_set_roundtrip(qtbot):
    """Regression guard: frequency_sort must survive set -> get.

    The bug this guards: get_card_fields() omitting the key drops it from
    config.anki_fields on every Save, making the FreqSort field unreachable.
    """
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_card_fields({"frequency_sort": "FrequencySort"})
    out = panel.get_card_fields()
    assert out["frequency_sort"] == "FrequencySort"


def test_frequency_sort_field_default_blank(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_card_fields({})
    assert panel.get_card_fields()["frequency_sort"] == ""


def test_frequency_sort_independent_of_frequency(qtbot):
    """The breakdown (frequency) and sort (frequency_sort) fields map separately."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_card_fields({"frequency": "Frequency", "frequency_sort": "FrequencySort"})
    out = panel.get_card_fields()
    assert out["frequency"] == "Frequency"
    assert out["frequency_sort"] == "FrequencySort"


def test_auto_map_fields_frequency_sort_no_collision():
    """FrequencySort maps to frequency_sort and does NOT hijack the frequency key."""
    from anki_miner.gui.widgets.panels.anki_settings_panel import auto_map_fields  # noqa: PLC0415

    result = auto_map_fields(["Frequency", "FrequencySort"])
    assert result["frequency"] == "Frequency"
    assert result["frequency_sort"] == "FrequencySort"
    # FreqSort alias also matches.
    assert auto_map_fields(["FreqSort"])["frequency_sort"] == "FreqSort"


def test_card_type_get_set_roundtrip(qtbot):
    """The card-type dropdown round-trips its id; an unknown id falls back to ''."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)

    panel.set_card_type("audio")
    assert panel.get_card_type() == "audio"

    panel.set_card_type("nonsense")
    assert panel.get_card_type() == ""


def test_card_type_marker_fields_default_and_collapsed(qtbot):
    """Marker names prefill to JPMN defaults; the editor group starts collapsed."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)

    assert panel.get_card_type_marker_fields() == {
        "word_and_sentence": "IsWordAndSentenceCard",
        "click": "IsClickCard",
        "sentence": "IsSentenceCard",
        "audio": "IsAudioCard",
    }
    assert panel.card_type_names_group.isCheckable()
    assert not panel.card_type_names_group.isChecked()
    assert not panel._card_type_names_body.isVisible()


def test_card_type_marker_group_toggle_reveals_body(qtbot):
    """Checking the group reveals the marker-name editors."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.show()

    panel.card_type_names_group.setChecked(True)
    assert panel._card_type_names_body.isVisible()


def test_card_type_marker_fields_setter_defaults_missing_keys(qtbot):
    """A partial mapping fills only the given keys; the rest keep JPMN defaults."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)

    panel.set_card_type_marker_fields({"click": "Custom"})
    out = panel.get_card_type_marker_fields()
    assert out["click"] == "Custom"
    assert out["audio"] == "IsAudioCard"


# ---------------------------------------------------------------------------
# Pitch graph/overline field inputs (shipped opt-in keys) and unknown-key
# preservation across a Save round-trip.
# ---------------------------------------------------------------------------

_NEW_FIELD_KEYS = (
    "pitch_graph",
    "pitch_text",
)


@pytest.mark.parametrize("key", _NEW_FIELD_KEYS)
def test_new_field_get_set_roundtrip(qtbot, key):
    """Each opt-in field key survives set_card_fields -> get_card_fields."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)

    panel.set_card_fields({key: "MyField"})
    assert panel.get_card_fields()[key] == "MyField"


@pytest.mark.parametrize("key", _NEW_FIELD_KEYS)
def test_new_field_default_blank(qtbot, key):
    """Each opt-in field key defaults to "" when absent from the mapping."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)

    panel.set_card_fields({})
    assert panel.get_card_fields()[key] == ""


@pytest.mark.parametrize("key", _NEW_FIELD_KEYS)
def test_new_field_has_labeled_input_widget(qtbot, key):
    """Every new key has a dedicated QLineEdit input on the panel."""
    from PyQt6.QtWidgets import QLineEdit  # noqa: PLC0415

    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)

    widget = getattr(panel, f"{key}_field_input")
    assert isinstance(widget, QLineEdit)


def test_get_card_fields_preserves_unknown_keys(qtbot):
    """Keys the panel does not own survive a set -> get round-trip.

    Regression guard: a user who opted into a future/unexposed key via
    gui_config.json must not have it wiped on the next Settings Save.
    """
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)

    panel.set_card_fields({"word": "Expression", "future_unknown_key": "SomeField"})
    out = panel.get_card_fields()
    assert out["future_unknown_key"] == "SomeField"
    # Owned keys still come from the inputs.
    assert out["word"] == "Expression"


def test_get_card_fields_no_unknown_keys_when_none_loaded(qtbot):
    """A fresh panel with no prior load contributes only owned keys."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)

    out = panel.get_card_fields()
    assert "future_unknown_key" not in out
    # Sanity: the owned + new keys are all present.
    for key in _NEW_FIELD_KEYS:
        assert key in out


def test_unknown_key_survives_full_save_round_trip(qtbot):
    """An opt-in key set in config survives load_from_config -> contribute (Save)."""
    from dataclasses import replace  # noqa: PLC0415

    from anki_miner.config import AnkiMinerConfig  # noqa: PLC0415

    base = AnkiMinerConfig()
    original = replace(base, anki_fields={**dict(base.anki_fields), "future_unknown_key": "SomeField"})

    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(original)
    result = panel.contribute(AnkiMinerConfig())

    assert result.anki_fields["future_unknown_key"] == "SomeField"


def test_load_from_config_clears_a_status_from_the_previous_selection(qtbot, test_config):
    """A settings import or profile switch must not leave a stale green count.

    ``set_deck_name`` inserts a name Anki does not report as a phantom, and
    ``_on_deck_selection_changed`` stays silent for exactly that case, so the
    count written by the last refresh would sit above a deck that will fail
    the run.
    """
    from dataclasses import replace

    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_available_decks(["Default", "JP::Mining"])
    panel.set_available_note_types(["Lapis"])
    panel.set_deck_status(False, "Deck 'JP::Gone' is not in Anki — pick one below.")
    panel.set_notetype_status(False, "Note type 'Gone' is not in Anki — pick one below.")

    panel.load_from_config(replace(test_config, anki_deck_name="JP::Old", anki_note_type="Ghost"))

    assert panel.anki_status.text() == ""


# ---------------------------------------------------------------------------
# Note-type preset row
# ---------------------------------------------------------------------------


def test_applying_lapis_fills_the_mapping_and_the_pitch_format(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_pitch_category_format("jp")

    panel.apply_note_type_preset(preset_by_id("lapis"), preset_by_id("lapis").fields)

    fields = panel.get_card_fields()
    assert fields["word"] == "Expression"
    assert fields["pitch_category"] == "PitchCategories"
    assert fields["source"] == "MiscInfo"
    assert fields["frequency_sort"] == "FreqSort"
    assert fields["sentence_reading"] == ""
    assert panel.get_pitch_category_format() == "romaji"
    assert panel.get_card_type_marker_fields()["sentence"] == "IsSentenceCard"


def test_applying_senren_rewrites_the_markers_and_drops_an_unsupported_card_type(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_card_type("click")

    panel.apply_note_type_preset(preset_by_id("senren"), preset_by_id("senren").fields)

    markers = panel.get_card_type_marker_fields()
    assert markers["sentence"] == "sentenceCard"
    assert markers["audio"] == "audioCard"
    assert markers["click"] == ""
    # Senren has no click card, so the selection cannot survive.
    assert panel.get_card_type() == ""
    assert panel.get_card_fields()["pitch_text"] == "pitchAccents"


def test_applying_a_preset_keeps_a_supported_card_type(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_card_type("sentence")

    panel.apply_note_type_preset(preset_by_id("senren"), preset_by_id("senren").fields)

    assert panel.get_card_type() == "sentence"


def test_applying_a_preset_preserves_keys_the_panel_does_not_own(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_card_fields({"word": "Expression", "future_key": "Whatever"})

    panel.apply_note_type_preset(preset_by_id("lapis"), preset_by_id("lapis").fields)

    assert panel.get_card_fields()["future_key"] == "Whatever"


def test_apply_fills_an_empty_note_type_but_never_overwrites_one(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_note_type("")

    panel.apply_note_type_preset(preset_by_id("kiku"), preset_by_id("kiku").fields)
    assert panel.get_note_type() == "Kiku"

    panel.set_note_type("Lapis-modified")
    panel.apply_note_type_preset(preset_by_id("kiku"), preset_by_id("kiku").fields)
    assert panel.get_note_type() == "Lapis-modified"


def test_auto_map_matches_the_plural_names_the_real_note_types_use():
    """The keyword pass is the fallback for FORKS of Lapis / Kiku / Senren."""
    from anki_miner.gui.widgets.panels.anki_settings_panel import auto_map_fields

    mapped = auto_map_fields(["PitchCategories", "MiscInfo", "pitchPositions", "frequencies", "pitchAccents"])

    assert mapped["pitch_category"] == "PitchCategories"
    assert mapped["source"] == "MiscInfo"
    assert mapped["pitch_position"] == "pitchPositions"
    assert mapped["frequency"] == "frequencies"
    assert mapped["pitch_text"] == "pitchAccents"


def test_auto_map_still_prefers_the_singular_when_both_exist():
    from anki_miner.gui.widgets.panels.anki_settings_panel import auto_map_fields

    mapped = auto_map_fields(["PitchPosition", "pitchPositions"])

    assert mapped["pitch_position"] == "PitchPosition"


def test_sentence_translation_field_round_trips_and_auto_maps(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    assert panel.get_card_fields()["sentence_translation"] == ""
    panel.set_card_fields({"sentence_translation": "SentenceTranslation"})
    assert panel.get_card_fields()["sentence_translation"] == "SentenceTranslation"
    panel.populate_from_field_list(["Expression", "Sentence", "Translation"])
    assert panel.get_card_fields()["sentence_translation"] == "Translation"
    assert panel.get_card_fields()["sentence"] == "Sentence"


@pytest.mark.parametrize("language", ["ja", "de"])
def test_language_field_round_trips_auto_maps_and_is_never_gated(qtbot, test_config, language):
    from dataclasses import replace

    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(replace(test_config, language=language))
    assert panel.language_field_input.isVisibleTo(panel)
    assert panel.get_card_fields()["language"] == ""
    panel.set_card_fields({"language": "Language"})
    assert panel.get_card_fields()["language"] == "Language"
    panel.populate_from_field_list(["Expression", "Sentence", "Lang"])
    assert panel.get_card_fields()["language"] == "Lang"


#: A mapping with nothing the auto-map defaults would quietly re-seed, so each
#: test below states every name it expects to survive or be cleared.
def _mapping(**overrides: str) -> dict[str, str]:
    base = dict.fromkeys(
        (
            "word",
            "sentence",
            "definition",
            "glossary",
            "picture",
            "audio",
            "expression_audio",
            "expression_furigana",
            "expression_reading",
            "sentence_furigana",
            "sentence_reading",
        ),
        "",
    )
    base.update(overrides)
    return base


def test_auto_map_clears_a_mapping_the_note_type_has_no_field_for(qtbot):
    """Switching language leaves names like MainDefinition behind, showing red."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_card_fields(
        _mapping(word="Expression", sentence="Sentence", definition="MainDefinition", picture="Picture")
    )

    cleared = panel.populate_from_field_list(["Expression", "Sentence"])

    fields = panel.get_card_fields()
    assert fields["definition"] == ""
    assert fields["picture"] == ""
    assert fields["word"] == "Expression"
    assert cleared == 2


def test_auto_map_changes_nothing_when_every_mapping_exists(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    names = ["Expression", "Sentence", "MainDefinition", "Picture", "SentenceAudio"]
    panel.set_card_fields(
        _mapping(
            word="Expression",
            sentence="Sentence",
            definition="MainDefinition",
            picture="Picture",
            audio="SentenceAudio",
        )
    )
    before = panel.get_card_fields()

    cleared = panel.populate_from_field_list(names)

    assert cleared == 0
    assert panel.get_card_fields() == before


def test_auto_map_keeps_a_key_the_panel_does_not_own(qtbot):
    """get_card_fields promises hand-typed gui_config.json keys survive a Save."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_card_fields(_mapping(word="Expression", future_key="HandTyped"))

    panel.populate_from_field_list(["Expression"])

    assert panel.get_card_fields()["future_key"] == "HandTyped"


def test_auto_map_clears_a_row_the_language_gate_hid(qtbot, test_config):
    """A ja user's stored zh mapping is off screen, but the pre-run check still
    reads it, so a field the note type lacks is cleared all the same."""
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(
        replace(test_config, anki_fields={**_mapping(word="Expression"), "measure_word": "MeasureWord"})
    )

    cleared = panel.populate_from_field_list(["Expression"])

    assert not panel.measure_word_field_input.isVisibleTo(panel)
    assert panel.get_card_fields()["measure_word"] == ""
    assert cleared == 1


def test_auto_map_keeps_a_hidden_row_whose_field_the_note_type_has(qtbot, test_config):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.load_from_config(
        replace(test_config, anki_fields={**_mapping(word="Expression"), "measure_word": "MeasureWord"})
    )

    cleared = panel.populate_from_field_list(["Expression", "MeasureWord"])

    assert panel.get_card_fields()["measure_word"] == "MeasureWord"
    assert cleared == 0


def test_auto_map_clears_only_the_active_card_types_marker(qtbot):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_card_fields(_mapping(word="Expression"))
    panel.set_card_type("click")
    panel.set_card_type_marker_fields(
        {
            "word_and_sentence": "IsWordAndSentenceCard",
            "click": "IsClickCard",
            "sentence": "IsSentenceCard",
            "audio": "IsAudioCard",
        }
    )

    cleared = panel.populate_from_field_list(["Expression"])

    markers = panel.get_card_type_marker_fields()
    assert markers["click"] == ""
    assert markers["word_and_sentence"] == "IsWordAndSentenceCard"
    assert markers["sentence"] == "IsSentenceCard"
    assert markers["audio"] == "IsAudioCard"
    assert cleared == 1


def test_auto_open_anki_round_trips(qtbot, test_config, monkeypatch):
    monkeypatch.setattr(panel_mod, "anki_launch_command", lambda: ["anki"])
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)

    panel.load_from_config(replace(test_config, auto_open_anki=True))
    assert panel.auto_open_anki_checkbox.isChecked()
    assert panel.contribute(test_config).auto_open_anki is True

    panel.auto_open_anki_checkbox.setChecked(False)
    assert panel.contribute(test_config).auto_open_anki is False


def test_auto_open_disabled_when_anki_not_found(qtbot, monkeypatch):
    monkeypatch.setattr(panel_mod, "anki_launch_command", lambda: None)
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)

    assert not panel.auto_open_anki_checkbox.isEnabled()
    assert panel.auto_open_anki_checkbox.toolTip()


def test_auto_open_enabled_when_anki_found(qtbot, monkeypatch):
    monkeypatch.setattr(panel_mod, "anki_launch_command", lambda: ["anki"])
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)

    assert panel.auto_open_anki_checkbox.isEnabled()
