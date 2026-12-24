"""Tests for the Word Curator's Audio column (FUTURE_IDEAS item 4)."""

from __future__ import annotations

from PyQt6.QtCore import Qt

from anki_miner.gui.widgets.dialogs.word_curation_dialog import AUDIO_COLUMN, WordCurationDialog
from anki_miner.models import TokenizedWord


def _word(lemma: str = "食べる", available: bool | None = None) -> TokenizedWord:
    word = TokenizedWord(
        surface=lemma,
        lemma=lemma,
        reading="たべる",
        sentence=f"{lemma}のテスト",
        start_time=0.0,
        end_time=1.0,
        duration=1.0,
    )
    word.expression_audio_available = available
    return word


def _fetch(_word, _cancelled_check=None) -> bool:
    return True


def test_column_is_hidden_without_expression_audio(qtbot):
    dlg = WordCurationDialog([_word()])
    qtbot.addWidget(dlg)

    assert dlg.table.columnCount() == 12
    assert dlg.table.isColumnHidden(AUDIO_COLUMN)
    assert AUDIO_COLUMN not in dlg._column_menu_actions()


def test_column_is_shown_when_the_run_mines_expression_audio(qtbot):
    dlg = WordCurationDialog([_word()], expression_audio_fetch_fn=_fetch)
    qtbot.addWidget(dlg)

    assert not dlg.table.isColumnHidden(AUDIO_COLUMN)
    assert AUDIO_COLUMN in dlg._column_menu_actions()
    assert dlg.table.horizontalHeaderItem(AUDIO_COLUMN).text() == "Audio"


def test_the_column_is_hideable_from_the_header_menu(qtbot):
    dlg = WordCurationDialog([_word()], expression_audio_fetch_fn=_fetch)
    qtbot.addWidget(dlg)

    dlg._column_menu_actions()[AUDIO_COLUMN].setChecked(False)

    assert dlg.table.isColumnHidden(AUDIO_COLUMN)


def test_the_header_carries_an_explanatory_tooltip(qtbot):
    dlg = WordCurationDialog([_word()], expression_audio_fetch_fn=_fetch)
    qtbot.addWidget(dlg)

    assert "✓" in dlg.table.horizontalHeaderItem(AUDIO_COLUMN).toolTip()


def test_three_states_render_three_glyphs(qtbot):
    dlg = WordCurationDialog(
        [_word("食べる", True), _word("猫", False), _word("犬", None)],
        expression_audio_fetch_fn=_fetch,
    )
    qtbot.addWidget(dlg)

    assert [dlg.table.item(row, AUDIO_COLUMN).text() for row in range(3)] == ["✓", "✗", "-"]


def test_found_sorts_before_missing_and_unknown_sorts_last(qtbot):
    from anki_miner.gui.utils.qt_helpers import SORT_ROLE

    dlg = WordCurationDialog(
        [_word("食べる", True), _word("猫", False), _word("犬", None)],
        expression_audio_fetch_fn=_fetch,
    )
    qtbot.addWidget(dlg)

    keys = [dlg.table.item(row, AUDIO_COLUMN).data(SORT_ROLE) for row in range(3)]
    assert keys[0] < keys[1] < keys[2]


def test_every_cell_carries_its_own_tooltip(qtbot):
    dlg = WordCurationDialog([_word("食べる", True)], expression_audio_fetch_fn=_fetch)
    qtbot.addWidget(dlg)

    assert dlg.table.item(0, AUDIO_COLUMN).toolTip() == "Pronunciation audio found"


def test_set_state_repaints_the_cell_and_stamps_the_word(qtbot):
    words = [_word("食べる", None)]
    dlg = WordCurationDialog(words, expression_audio_fetch_fn=_fetch)
    qtbot.addWidget(dlg)

    dlg.set_expression_audio_state(0, True)

    assert dlg.table.item(0, AUDIO_COLUMN).text() == "✓"
    assert words[0].expression_audio_available is True


def test_set_state_finds_the_row_after_a_re_sort(qtbot):
    words = [_word("食べる", None), _word("猫", None)]
    dlg = WordCurationDialog(words, expression_audio_fetch_fn=_fetch)
    qtbot.addWidget(dlg)
    dlg.table.sortItems(1, Qt.SortOrder.DescendingOrder)

    dlg.set_expression_audio_state(1, True)

    row = dlg._visual_row_for_index(1)
    assert dlg.table.item(row, AUDIO_COLUMN).text() == "✓"


def test_answers_land_on_their_own_rows_while_sorted_by_audio(qtbot):
    """Each answer can move its row, so the next one must still find its own."""
    words = [_word(lemma) for lemma in ("食べる", "猫", "犬", "鳥")]
    dlg = WordCurationDialog(words, expression_audio_fetch_fn=_fetch)
    qtbot.addWidget(dlg)
    dlg.table.sortItems(AUDIO_COLUMN, Qt.SortOrder.AscendingOrder)

    for index, found in enumerate((False, True, False, True)):
        dlg.set_expression_audio_state(index, found)

    shown = {
        dlg.table.item(row, 0).data(Qt.ItemDataRole.UserRole): dlg.table.item(row, AUDIO_COLUMN).text()
        for row in range(4)
    }
    assert shown == {0: "✗", 1: "✓", 2: "✗", 3: "✓"}


def test_set_state_is_a_no_op_once_the_dialog_is_closing(qtbot):
    words = [_word("食べる", None)]
    dlg = WordCurationDialog(words, expression_audio_fetch_fn=_fetch)
    qtbot.addWidget(dlg)
    dlg._closing = True

    dlg.set_expression_audio_state(0, True)

    assert dlg.table.item(0, AUDIO_COLUMN).text() == "-"


def test_a_run_without_expression_audio_does_not_save_its_gate(qtbot):
    no_audio = WordCurationDialog([_word()])
    qtbot.addWidget(no_audio)
    no_audio.accept()  # done() saves the header arrangement

    dlg = WordCurationDialog([_word()], expression_audio_fetch_fn=_fetch)
    qtbot.addWidget(dlg)

    assert not dlg.table.isColumnHidden(AUDIO_COLUMN)


def test_a_users_own_hide_survives_a_run_without_expression_audio(qtbot):
    first = WordCurationDialog([_word()], expression_audio_fetch_fn=_fetch)
    qtbot.addWidget(first)
    first._column_menu_actions()[AUDIO_COLUMN].setChecked(False)
    first.accept()
    no_audio = WordCurationDialog([_word()])
    qtbot.addWidget(no_audio)
    no_audio.accept()

    dlg = WordCurationDialog([_word()], expression_audio_fetch_fn=_fetch)
    qtbot.addWidget(dlg)

    assert dlg.table.isColumnHidden(AUDIO_COLUMN)


def _edited(surface: str) -> TokenizedWord:
    word = _word(surface)
    word.mined_form_override = surface
    return word


def test_an_edit_to_another_word_is_not_checked_yet(qtbot):
    dlg = WordCurationDialog([_word("時給", True)], expression_audio_fetch_fn=_fetch)
    qtbot.addWidget(dlg)

    dlg._apply_sentence_edit(0, _edited("持久"))

    cell = dlg.table.item(0, AUDIO_COLUMN)
    assert (cell.text(), cell.toolTip()) == ("-", "Not checked yet")

    dlg._reset_sentence_edit(0)
    assert dlg.table.item(0, AUDIO_COLUMN).text() == "✓"


def test_a_late_check_of_the_old_word_does_not_paint_an_edited_row(qtbot):
    words = [_word("時給", None)]
    dlg = WordCurationDialog(words, expression_audio_fetch_fn=_fetch)
    qtbot.addWidget(dlg)
    dlg._apply_sentence_edit(0, _edited("持久"))

    dlg.set_expression_audio_state(0, True)

    assert dlg.table.item(0, AUDIO_COLUMN).text() == "-"
    dlg._reset_sentence_edit(0)
    assert dlg.table.item(0, AUDIO_COLUMN).text() == "✓"


def test_an_edit_that_keeps_the_word_keeps_its_audio_state(qtbot):
    dlg = WordCurationDialog([_word("時給", True)], expression_audio_fetch_fn=_fetch)
    qtbot.addWidget(dlg)

    dlg._apply_sentence_edit(0, _edited("時給"))

    assert dlg.table.item(0, AUDIO_COLUMN).text() == "✓"
