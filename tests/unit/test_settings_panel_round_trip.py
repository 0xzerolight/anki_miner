"""Round-trip equality test for the Save-path panel config-marshalling contract.

Spec (task-22a-brief.md §CRITICAL):
  Build a config with non-default values for every Save-path field, call
  ``load_from_config`` on all panels, then fold ``contribute`` over a base
  config, and assert the result EQUALS the original for all Save-path fields.

This is the regression net for OVH-019 / OVH-020: if any field is dropped,
added, mistyped, or re-encoded differently, this test fails.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.widgets.panels.anki_settings_panel import AnkiSettingsPanel
from anki_miner.gui.widgets.panels.filtering_settings_panel import FilteringSettingsPanel
from anki_miner.gui.widgets.panels.media_settings_panel import MediaSettingsPanel
from anki_miner.gui.widgets.panels.mining_language_settings_panel import MiningLanguageSettingsPanel
from anki_miner.gui.widgets.panels.sentences_settings_panel import SentencesSettingsPanel
from anki_miner.gui.widgets.panels.subtitles_settings_panel import SubtitlesSettingsPanel
from anki_miner.gui.widgets.panels.youtube_settings_panel import YouTubeSettingsPanel

# ---------------------------------------------------------------------------
# A config object with non-default values for every Save-path field.
# ---------------------------------------------------------------------------


def _non_default_save_config(tmp_path: Path) -> AnkiMinerConfig:
    """Return an AnkiMinerConfig where every Save-path field differs from default."""
    cookies_txt = tmp_path / "cookies.txt"
    cookies_txt.write_text("# Netscape HTTP Cookie File\n")
    bl = tmp_path / "blacklist.txt"
    bl.write_text("a\n")
    wl = tmp_path / "whitelist.txt"
    wl.write_text("b\n")

    return AnkiMinerConfig(
        # --- AnkiSettingsPanel ---
        anki_deck_name="TestDeck",
        anki_note_type="TestNoteType",
        ankiconnect_url="http://127.0.0.1:9999",
        anki_tags="tag1 tag2",
        anki_fields={
            "word": "Word",
            "sentence": "Sent",
            "definition": "Def",
            "glossary": "Gloss",
            "picture": "Pic",
            "audio": "Audio",
            "expression_audio": "ExprAudio",
            "expression_furigana": "ExprFuri",
            "expression_reading": "ExprRead",
            "sentence_furigana": "SentFuri",
            "sentence_reading": "SentRead",
            "pitch_position": "PitchPos",
            "pitch_category": "PitchCat",
            "frequency": "Freq",
            "frequency_sort": "FreqSort",
            "source": "Source",
            "pitch_graph": "PitchGraph",
            "pitch_text": "PitchText",
            "sentence_translation": "SentTrans",
            "language": "Lang",
        },
        pitch_category_format="romaji",
        card_type="click",
        card_type_marker_fields={
            "word_and_sentence": "WS",
            "click": "CK",
            "sentence": "SN",
            "audio": "AU",
        },
        strict_card_order=False,  # T10: moved here from FilteringSettingsPanel; default is True
        auto_open_anki=False,  # default is True
        sync_anki_after_run=True,  # AI-03; default is False
        # --- MediaSettingsPanel ---
        audio_format="opus",
        audio_bitrate=128,  # default is 96
        audio_padding=0.5,
        normalize_audio_loudness=False,  # default is True
        reading_tts_enabled=True,
        reading_tts_google_enabled=False,
        reading_tts_papago_enabled=True,
        screenshot_offset=2.0,
        crop_manga_to_text=False,  # default is True
        screenshot_animated=True,
        screenshot_animated_format="webp",
        screenshot_animated_clip_duration=3.0,
        screenshot_animated_match_audio=True,
        screenshot_animated_fps=15,
        screenshot_animated_height=480,
        screenshot_animated_quality=60,
        # --- FilteringSettingsPanel ---
        min_frequency_rank=500,
        max_frequency_rank=5000,
        frequency_keep_unranked=True,
        use_known_words_db=True,
        known_from_reviewed_cards=True,  # F-01; default is False
        known_words_match_kana_variants=False,  # default is True
        excluded_decks=("Deck A", "Deck B"),
        ignore_suspended_cards=True,  # default is False
        excluded_wordsets=("surnames", "given-names"),
        blacklist_path=bl,
        use_blacklist=True,
        whitelist_path=wl,
        use_whitelist=True,
        # The sentence_rule combo has 3 states, not 4: (True, True) collapses
        # to "i_plus_one" (i+1 wins) same as (False, True), so it isn't
        # round-trip-stable. dedup=True picks the "dedup" item instead.
        deduplicate_sentences=True,  # default is False
        exclude_hiragana_only_words=True,
        exclude_katakana_only_words=True,
        mine_number_counters=True,  # default is False
        mine_grammar_points=False,  # default is True
        mine_interjections=True,  # default is False
        mine_person_names=True,  # default is False
        mine_te_auxiliaries=False,  # default is True
        use_i_plus_one_filter=False,
        # Read only while i+N is on; the "dedup" item above writes the default.
        sentence_rule_max_unknown=1,
        max_sentence_duration_seconds=8.0,
        max_sentence_chars=50,
        reading_min_occurrence=7,
        # --- SentencesSettingsPanel ---
        subtitle_regex_filter=r"\([^)]*\)",
        subtitle_regex_replacement="",
        use_subtitle_regex_filter=False,  # default is True
        secondary_subtitle_enabled=True,
        merge_incomplete_cues=True,
        skip_opening_ending=False,  # default is True (F-08, fresh installs)
        bold_target_in_sentence=False,  # default is True
        pick_best_sentence=False,  # default is True (F-07)
        # --- YouTubeSettingsPanel ---
        # C10: a file and a browser are one choice; the file wins, so a config carrying both is not round-trip-stable.
        youtube_cookies_from_browser=None,
        youtube_cookies_file=cookies_txt,
        youtube_max_duration_s=3600,
        youtube_playlist_max=50,
        youtube_align_captions=True,
    )


# The Save-path fields covered by the save-path panels.  Any field in this set that
# doesn't round-trip is a regression the test must catch.
_SAVE_PATH_FIELDS = frozenset(
    {
        # AnkiSettingsPanel
        "anki_deck_name",
        "anki_note_type",
        "ankiconnect_url",
        "anki_tags",
        "anki_fields",
        "pitch_category_format",
        "card_type",
        "card_type_marker_fields",
        "strict_card_order",  # T10: moved here from FilteringSettingsPanel
        "auto_open_anki",
        "sync_anki_after_run",
        # MediaSettingsPanel
        "audio_format",
        "audio_bitrate",
        "audio_padding",
        "normalize_audio_loudness",
        "reading_tts_enabled",
        "reading_tts_google_enabled",
        "reading_tts_papago_enabled",
        "screenshot_offset",
        "crop_manga_to_text",
        "screenshot_animated",
        "screenshot_animated_format",
        "screenshot_animated_clip_duration",
        "screenshot_animated_match_audio",
        "screenshot_animated_fps",
        "screenshot_animated_height",
        "screenshot_animated_quality",
        # FilteringSettingsPanel
        "min_frequency_rank",
        "max_frequency_rank",
        "frequency_keep_unranked",
        "use_known_words_db",
        "known_from_reviewed_cards",
        "known_words_match_kana_variants",
        "excluded_decks",
        "ignore_suspended_cards",
        "excluded_wordsets",
        "blacklist_path",
        "use_blacklist",
        "whitelist_path",
        "use_whitelist",
        "exclude_hiragana_only_words",
        "exclude_katakana_only_words",
        "mine_number_counters",
        "mine_grammar_points",
        "mine_interjections",
        "mine_person_names",
        "mine_te_auxiliaries",
        "reading_min_occurrence",
        # SentencesSettingsPanel
        "subtitle_regex_filter",
        "subtitle_regex_replacement",
        "use_subtitle_regex_filter",
        "secondary_subtitle_enabled",
        "merge_incomplete_cues",
        "bold_target_in_sentence",
        "skip_opening_ending",
        "deduplicate_sentences",
        "use_i_plus_one_filter",
        "sentence_rule_max_unknown",
        "max_sentence_duration_seconds",
        "max_sentence_chars",
        "pick_best_sentence",
        # YouTubeSettingsPanel
        "youtube_cookies_from_browser",
        "youtube_cookies_file",
        "youtube_max_duration_s",
        "youtube_playlist_max",
        "youtube_align_captions",
    }
)


class TestSavePathRoundTrip:
    """load_from_config → contribute must produce a byte-identical result."""

    def test_all_save_path_fields_round_trip(self, tmp_path, qtbot):
        """The canonical regression net for OVH-019/OVH-020.

        1. Build a config with non-default values for every Save-path field.
        2. Load it into every save-path panel.
        3. Fold contribute() over a *default* base config.
        4. Assert every Save-path field on the result equals the original.
        """
        original = _non_default_save_config(tmp_path)

        # Construct panels (qtbot manages teardown).
        anki_panel = AnkiSettingsPanel()
        qtbot.addWidget(anki_panel)
        media_panel = MediaSettingsPanel()
        qtbot.addWidget(media_panel)
        # T10: takes part in the Save round-trip (script_variant), like
        # SettingsTab._save_panels. The shared config below carries no
        # language-gated value for it (see
        # test_mining_language_panel_round_trips_the_variant), so its fold
        # here is a no-op; present for structural parity with prod.
        mining_language_panel = MiningLanguageSettingsPanel()
        qtbot.addWidget(mining_language_panel)
        filtering_panel = FilteringSettingsPanel()
        qtbot.addWidget(filtering_panel)
        sentences_panel = SentencesSettingsPanel()
        qtbot.addWidget(sentences_panel)
        youtube_panel = YouTubeSettingsPanel()
        qtbot.addWidget(youtube_panel)
        # suppress_optional_startup: this panel's availability probes run
        # off-thread and are irrelevant to the marshalling contract; suppressing
        # them keeps the round-trip deterministic and thread-free.
        subtitles_panel = SubtitlesSettingsPanel(suppress_optional_startup=True)
        qtbot.addWidget(subtitles_panel)

        panels = [
            anki_panel,
            media_panel,
            mining_language_panel,
            filtering_panel,
            sentences_panel,
            youtube_panel,
            subtitles_panel,
        ]

        # Step 2: load.
        for panel in panels:
            panel.load_from_config(original)

        # Step 3: fold contribute() over a default base config.
        # The base config must NOT already have non-default Save-path values so
        # we can confirm the fold writes them in (rather than them just being
        # leftover from the base).
        base = AnkiMinerConfig()
        result = base
        for panel in panels:
            result = panel.contribute(result)

        # Step 4: compare every Save-path field.
        failures = []
        for field_name in sorted(_SAVE_PATH_FIELDS):
            expected = getattr(original, field_name)
            got = getattr(result, field_name)
            if expected != got:
                failures.append(f"  {field_name}: expected {expected!r}, got {got!r}")

        if failures:
            raise AssertionError("Round-trip broke for the following Save-path fields:\n" + "\n".join(failures))

    def test_anki_panel_load_and_contribute(self, tmp_path, qtbot):
        """AnkiSettingsPanel round-trip in isolation."""
        original = _non_default_save_config(tmp_path)
        panel = AnkiSettingsPanel()
        qtbot.addWidget(panel)

        panel.load_from_config(original)
        result = panel.contribute(AnkiMinerConfig())

        for field_name in (
            "anki_deck_name",
            "anki_note_type",
            "ankiconnect_url",
            "anki_tags",
            "anki_fields",
            "pitch_category_format",
            "card_type",
            "card_type_marker_fields",
            "strict_card_order",
            "auto_open_anki",
            "sync_anki_after_run",
        ):
            assert getattr(result, field_name) == getattr(original, field_name), field_name

    def test_anki_panel_round_trips_the_tone_colour_row(self, qtbot):
        """reading_tone_color is gated on tone_color (zh/yue); load under zh to show it."""
        cfg = AnkiMinerConfig(language="zh", reading_tone_color=True)
        panel = AnkiSettingsPanel()
        qtbot.addWidget(panel)

        panel.load_from_config(cfg)
        result = panel.contribute(AnkiMinerConfig())

        assert result.reading_tone_color is True

    def test_a_ja_anki_panel_never_writes_reading_tone_color(self, qtbot):
        panel = AnkiSettingsPanel()
        qtbot.addWidget(panel)

        panel.load_from_config(AnkiMinerConfig())
        result = panel.contribute(AnkiMinerConfig(reading_tone_color=True))

        assert result.reading_tone_color is True  # unchanged: the row was hidden

    def test_media_panel_load_and_contribute(self, tmp_path, qtbot):
        """MediaSettingsPanel round-trip in isolation."""
        original = _non_default_save_config(tmp_path)
        panel = MediaSettingsPanel()
        qtbot.addWidget(panel)

        panel.load_from_config(original)
        result = panel.contribute(AnkiMinerConfig())

        for field_name in (
            "audio_format",
            "audio_bitrate",
            "audio_padding",
            "normalize_audio_loudness",
            "reading_tts_enabled",
            "reading_tts_google_enabled",
            "reading_tts_papago_enabled",
            "screenshot_offset",
            "crop_manga_to_text",
            "screenshot_animated",
            "screenshot_animated_format",
            "screenshot_animated_clip_duration",
            "screenshot_animated_match_audio",
            "screenshot_animated_fps",
            "screenshot_animated_height",
            "screenshot_animated_quality",
        ):
            assert (
                getattr(result, field_name) == pytest.approx(getattr(original, field_name))
                if isinstance(getattr(original, field_name), float)
                else getattr(result, field_name) == getattr(original, field_name)
            ), field_name

    def test_filtering_panel_load_and_contribute(self, tmp_path, qtbot):
        """FilteringSettingsPanel round-trip in isolation."""
        original = _non_default_save_config(tmp_path)
        panel = FilteringSettingsPanel()
        qtbot.addWidget(panel)

        panel.load_from_config(original)
        result = panel.contribute(AnkiMinerConfig())

        for field_name in (
            "min_frequency_rank",
            "max_frequency_rank",
            "frequency_keep_unranked",
            "use_known_words_db",
            "known_from_reviewed_cards",
            "known_words_match_kana_variants",
            "excluded_decks",
            "ignore_suspended_cards",
            "excluded_wordsets",
            "blacklist_path",
            "use_blacklist",
            "whitelist_path",
            "use_whitelist",
            "exclude_hiragana_only_words",
            "exclude_katakana_only_words",
            "mine_number_counters",
            "mine_grammar_points",
            "mine_interjections",
            "mine_person_names",
            "mine_te_auxiliaries",
            "reading_min_occurrence",
        ):
            assert getattr(result, field_name) == getattr(original, field_name), field_name

    @pytest.mark.parametrize(
        ("language", "value"),
        [("zh", "traditional"), ("pt", "pt")],
    )
    def test_mining_language_panel_round_trips_the_variant(self, qtbot, language, value):
        """script_variant is gated (script_variants/regional_variants); load
        under a language that shows one of the two combos."""
        cfg = AnkiMinerConfig(language=language, script_variant=value)
        panel = MiningLanguageSettingsPanel()
        qtbot.addWidget(panel)

        panel.load_from_config(cfg)
        result = panel.contribute(AnkiMinerConfig())

        assert result.script_variant == value

    def test_a_ja_mining_language_panel_never_writes_script_variant(self, qtbot):
        panel = MiningLanguageSettingsPanel()
        qtbot.addWidget(panel)

        panel.load_from_config(AnkiMinerConfig())
        result = panel.contribute(AnkiMinerConfig(script_variant="traditional"))

        assert result.script_variant == "traditional"  # unchanged: both combos hidden

    def test_sentences_panel_load_and_contribute(self, tmp_path, qtbot):
        """SentencesSettingsPanel round-trip in isolation."""
        original = _non_default_save_config(tmp_path)
        panel = SentencesSettingsPanel()
        qtbot.addWidget(panel)

        panel.load_from_config(original)
        result = panel.contribute(AnkiMinerConfig())

        for field_name in (
            "subtitle_regex_filter",
            "subtitle_regex_replacement",
            "use_subtitle_regex_filter",
            "secondary_subtitle_enabled",
            "merge_incomplete_cues",
            "bold_target_in_sentence",
            "skip_opening_ending",
            "deduplicate_sentences",
            "use_i_plus_one_filter",
            "sentence_rule_max_unknown",
            "max_sentence_duration_seconds",
            "max_sentence_chars",
            "pick_best_sentence",
        ):
            assert getattr(result, field_name) == getattr(original, field_name), field_name

    def test_youtube_panel_load_and_contribute(self, tmp_path, qtbot):
        """YouTubeSettingsPanel round-trip in isolation."""
        original = _non_default_save_config(tmp_path)
        panel = YouTubeSettingsPanel()
        qtbot.addWidget(panel)

        panel.load_from_config(original)
        result = panel.contribute(AnkiMinerConfig())

        for field_name in (
            "youtube_cookies_from_browser",
            "youtube_cookies_file",
            "youtube_max_duration_s",
            "youtube_playlist_max",
            "youtube_align_captions",
        ):
            assert getattr(result, field_name) == getattr(original, field_name), field_name

    def test_none_blacklist_whitelist_round_trips_as_none(self, qtbot):
        """None word-list paths survive load → contribute as None (T-11 guard)."""
        cfg = AnkiMinerConfig(blacklist_path=None, whitelist_path=None)
        panel = FilteringSettingsPanel()
        qtbot.addWidget(panel)

        panel.load_from_config(cfg)
        result = panel.contribute(AnkiMinerConfig())

        assert result.blacklist_path is None
        assert result.whitelist_path is None

    def test_none_youtube_cookies_file_round_trips_as_none(self, qtbot):
        """None cookies_file survives load → contribute as None."""
        cfg = AnkiMinerConfig(youtube_cookies_file=None)
        panel = YouTubeSettingsPanel()
        qtbot.addWidget(panel)

        panel.load_from_config(cfg)
        result = panel.contribute(AnkiMinerConfig())

        assert result.youtube_cookies_file is None
