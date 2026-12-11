"""i18n smoke-tests for EpisodeProcessor presenter strings.

Verifies that the QCoreApplication.translate() wrappers in episode_processor.py
render correctly under the default English translator (no .qm loaded), and that
the tr_format() placeholder helper substitutes correctly.
"""

from PyQt6.QtCore import QCoreApplication

from anki_miner.utils.i18n import tr_format


def test_unique_words_plural_renders(qapp):
    """%n in Found %n unique word(s) is replaced by the count at runtime."""
    msg = QCoreApplication.translate("EpisodeProcessor", "Found %n unique word(s)", "", 3)
    assert msg == "Found 3 unique word(s)"


def test_subtitle_source_arg_renders(qapp):
    """%1 in the parse-stage source line is substituted via tr_format()."""
    msg = tr_format(
        QCoreApplication.translate("EpisodeProcessor", "Subtitles: %1"),
        "episode01.ass",
    )
    assert msg == "Subtitles: episode01.ass"


def test_stage_line_renders_position_and_name(qapp):
    """The stage line states the position; the number is no longer baked in."""
    msg = tr_format(
        QCoreApplication.translate("GUIPresenter", "Stage %1 of %2 — %3"),
        3,
        5,
        "Extracting media",
    )
    assert msg == "Stage 3 of 5 — Extracting media"


def test_known_word_db_synced_multi_arg_renders(qapp):
    """%1 and %2 in the known-word-DB sync message are both replaced."""
    msg = tr_format(
        QCoreApplication.translate("EpisodeProcessor", "Known word DB synced: %1 new words (%2 total)"),
        5,
        200,
    )
    assert msg == "Known word DB synced: 5 new words (200 total)"


def test_comprehension_float_arg_renders(qapp):
    """Formatted float is passed as string arg for the comprehension message."""
    msg = tr_format(
        QCoreApplication.translate("EpisodeProcessor", "Comprehension: %1% of words already known"),
        f"{87.3:.1f}",
    )
    assert msg == "Comprehension: 87.3% of words already known"


def test_created_cards_plural_renders(qapp):
    """%n in 'Created %n card(s)' renders with count (A8-25 bans "Successfully")."""
    msg = QCoreApplication.translate("EpisodeProcessor", "Created %n card(s)", "", 42)
    assert msg == "Created 42 card(s)"


def test_error_arg_renders(qapp):
    """The typed exception message stands alone — no banned "Error:" prefix."""
    msg = tr_format(QCoreApplication.translate("EpisodeProcessor", "%1"), "AnkiConnect timeout")
    assert msg == "AnkiConnect timeout"


def test_i_plus_n_four_arg_renders(qapp):
    """Four-placeholder i+N filter message renders all substitutions."""
    msg = tr_format(
        QCoreApplication.translate("EpisodeProcessor", "i+%1 filter: kept %2/%3 words (%4%)"),
        2,
        8,
        15,
        "53",
    )
    assert msg == "i+2 filter: kept 8/15 words (53%)"


def test_script_filter_kind_names_are_translated():
    """Every profile's kind names must be translatable, not English spliced mid-sentence.

    ``Script-type filter: removed %1 %2 words`` is a translated sentence whose
    %2 is assembled from the enabled kinds, so a bare literal there leaves every
    non-English user reading a translated clause with English fragments in it.
    Asserted against the extracted source rather than a runtime call, which
    would echo whatever literal it was handed.
    """
    from pathlib import Path

    import anki_miner.orchestration.episode_processor as module

    source = Path(module.__file__).read_text(encoding="utf-8")
    for kind in ("hiragana-only", "katakana-only", "hangul-only", "hanja-containing"):
        assert f'QT_TRANSLATE_NOOP("EpisodeProcessor", "{kind}")' in source
