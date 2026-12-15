"""Layout-floor regression tests for the word curation dialog.

The curator shipped with its filter/bulk toolbar inside the left splitter pane.
A ``QSplitter`` honours a child's ``minimumSizeHint`` absolutely, and that row
cannot shrink -- a pinned search field, four full-text verbs and, originally,
the counter -- so the pane carried a ~1254px floor and the media column beside
it was pinned at its own ~200px minimum at every window size. The floor is
font-sized rather than screen-sized, which is why maximising never helped.

Nothing in the suite measured a minimum, which is why the bug was invisible to
it. These tests measure. They are deliberately written against *floors and
proportions*, not against pixel counts, so a font change moves them together.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QPoint, QRect, Qt
from PyQt6.QtGui import QScreen
from PyQt6.QtWidgets import QSplitter, QWidget

from anki_miner.gui.widgets.dialogs.word_curation_dialog import WordCurationDialog


def _lookup(term: str) -> list[tuple[str, str]]:
    return [("JMdict", f"a definition of {term}")]


@pytest.fixture()
def dialog(qtbot, make_tokenized_words):
    """A curator with a second column: table left, definition browser right.

    Uses the dictionary pane rather than the player: the player tests swap
    ``player_widget`` for a ``MagicMock``, so a layout test that used one would
    be measuring the mock.
    """
    dlg = WordCurationDialog(make_tokenized_words(5), lookup_fn=_lookup)
    qtbot.addWidget(dlg)
    return dlg


def _main_splitter(dlg: WordCurationDialog) -> QSplitter:
    splitters = [s for s in dlg.findChildren(QSplitter) if s.orientation() == Qt.Orientation.Horizontal]
    assert splitters, "the curator should split the table from its side panes"
    return splitters[0]


def _table_pane(dlg: WordCurationDialog) -> QWidget:
    pane = _main_splitter(dlg).widget(0)
    assert pane is not None
    return pane


class TestToolbarIsNotInsideThePane:
    def test_the_search_field_is_not_a_descendant_of_the_table_pane(self, dialog):
        """The row that cannot shrink must not be the thing sizing the pane."""
        assert not _table_pane(dialog).isAncestorOf(dialog.search_input)

    def test_every_bulk_verb_is_out_of_the_pane_too(self, dialog):
        pane = _table_pane(dialog)
        for button in (
            dialog.select_all_button,
            dialog.deselect_all_button,
            dialog.include_highlighted_button,
            dialog.add_known_button,
        ):
            assert not pane.isAncestorOf(button)

    def test_the_counter_is_out_of_the_pane(self, dialog):
        assert not _table_pane(dialog).isAncestorOf(dialog.word_count_label)

    def test_the_table_pane_can_shrink_to_something_reasonable(self, dialog):
        """Was 1254px. The table itself asks for well under a fifth of that."""
        assert _table_pane(dialog).minimumSizeHint().width() < 250


class TestKeyHintsDoNotFloorThePane:
    def test_the_hint_line_wraps(self, dialog):
        """An unwrapped QLabel demands its whole text width as a minimum."""
        assert dialog.key_hint_label.wordWrap() is True

    def test_the_hint_line_asks_for_almost_nothing(self, dialog):
        assert dialog.key_hint_label.minimumSizeHint().width() < 200


class TestTheSplitIsAPolicy:
    @pytest.mark.parametrize("width", [1000, 1280, 1500, 1913])
    def test_the_side_column_keeps_a_real_share_at_every_width(self, dialog, width):
        """The defect in one assertion: the side column used to hold ~13%."""
        dialog.resize(width, 800)
        dialog.show()
        left, right = _main_splitter(dialog).sizes()
        assert 0.3 < right / (left + right) < 0.5

    def test_neither_column_can_be_dragged_away_entirely(self, dialog):
        assert _main_splitter(dialog).childrenCollapsible() is False

    def test_the_side_column_is_a_container_not_a_bare_pane(self, dialog):
        """A minimum set on the pane itself would follow it into the subtitle
        viewer, which shares ``SubtitlePlayerWidget``.
        """
        side = _main_splitter(dialog).widget(1)
        assert side is not None
        assert side is not dialog.definition_view
        assert side.isAncestorOf(dialog.definition_view)


class TestTheDialogFitsOnARealScreen:
    def test_it_never_opens_larger_than_the_screen(self, dialog, qapp):
        """Was a flat resize(1500, 760): on a 1366x768 laptop that put the
        Confirm button under the taskbar.

        A window still cannot go below its own layout minimum, so the width
        assertion allows for a screen narrower than that -- there is nothing
        honest to do in that case, and Qt would refuse anyway.
        """
        available = (dialog.screen() or qapp.primaryScreen()).availableGeometry()
        floor = max(dialog.minimumWidth(), dialog.minimumSizeHint().width())
        assert dialog.width() <= max(available.width(), floor)
        assert dialog.height() <= available.height()

    def test_it_can_be_narrower_than_a_1024_screen(self, dialog):
        """Was 1506px wide -- unfittable in the 1536 logical px of a 1080p
        screen at 125% scaling, which is the configuration that produced the
        original report.
        """
        assert dialog.minimumSizeHint().width() <= 1024

    def test_no_flat_pixel_minimum_dominates_the_floor(self, dialog):
        """The one part of the floor that answered to no font.

        The toolbar row *is* this dialog's width floor, and the rest of that
        row -- a label, four verbs -- is text, so the floor moves with the
        rendered face. The search field's flat 200px minimum was a quarter of
        the whole floor here and refused to move with it, which left nothing
        spare for a face 20% wider than the one the 1024px budget was set on:
        a CI runner resolving ``Sans Serif`` to such a face measured 1039px.
        """
        assert dialog.search_input.minimumWidth() < dialog.minimumSizeHint().width() / 6

    def test_the_toolbar_row_sets_the_window_minimum_width(self, qtbot, make_tokenized_words, monkeypatch):
        """Z.5 (UI audit 2026-09-29): shrunk to its minimum at 1024x768, the
        curator was 900px wide and cut "Add to Known Words" off at its right
        edge. An explicit ``setMinimumWidth`` on a window replaces its layout's
        minimum instead of flooring it, so a toolbar wider than the flat number
        was clipped. A wider row (a longer label, a wider face) must widen the
        window's minimum with it, on a screen that has the room.
        """
        monkeypatch.setattr(QScreen, "availableGeometry", lambda self: QRect(0, 0, 1920, 1080))
        dialog = WordCurationDialog(make_tokenized_words(5), lookup_fn=_lookup)
        qtbot.addWidget(dialog)
        dialog.add_known_button.setMinimumWidth(1400)
        dialog.show()
        qtbot.waitExposed(dialog)
        dialog.resize(1, 1)
        qtbot.wait(20)
        button = dialog.add_known_button
        right_edge = button.mapTo(dialog, button.rect().topRight()).x()
        assert dialog.minimumWidth() >= 1400
        assert right_edge < dialog.width()

    def test_a_row_wider_than_the_screen_never_makes_the_window_wider(self, qtbot, make_tokenized_words, monkeypatch):
        """Even stacked, the verbs want more than a 400px desktop has. The window
        keeps to the screen (Confirm stays reachable) and only then cuts the
        row's right end.
        """
        monkeypatch.setattr(QScreen, "availableGeometry", lambda self: QRect(0, 0, 400, 800))
        dialog = WordCurationDialog(make_tokenized_words(5), lookup_fn=_lookup)
        qtbot.addWidget(dialog)
        layout = dialog.layout()
        assert layout is not None
        assert layout.totalMinimumSize().width() > 400
        assert dialog.minimumWidth() == 400
        assert dialog.width() <= 400

    def test_a_row_too_wide_for_the_screen_stacks_the_verbs_under_search(
        self, qtbot, make_tokenized_words, monkeypatch
    ):
        """Z.5 residual: fr, id, ru and vi want more than a 1024px screen in one
        row. Stacked, the whole toolbar shows and the window still fits."""
        monkeypatch.setattr(QScreen, "availableGeometry", lambda self: QRect(0, 0, 4000, 1080))
        roomy = WordCurationDialog(make_tokenized_words(5), lookup_fn=_lookup)
        qtbot.addWidget(roomy)
        # Measured shown, so the number is the real one-row floor whatever the
        # code under test measured before its first show.
        roomy.show()
        qtbot.waitExposed(roomy)
        roomy_layout = roomy.layout()
        assert roomy_layout is not None
        roomy_layout.activate()
        narrow = roomy_layout.totalMinimumSize().width() - 1
        monkeypatch.setattr(QScreen, "availableGeometry", lambda self: QRect(0, 0, narrow, 1080))

        dialog = WordCurationDialog(make_tokenized_words(5), lookup_fn=_lookup)
        qtbot.addWidget(dialog)
        # Asserted as the dialog builds and opens, before anything resizes it: a
        # manual resize would hide a window left at its one-row width.
        assert dialog.width() <= narrow
        dialog.show()
        qtbot.waitExposed(dialog)

        button = dialog.add_known_button
        assert dialog.width() <= narrow
        assert button.mapTo(dialog, button.rect().topRight()).x() < dialog.width()
        assert button.mapTo(dialog, QPoint(0, 0)).y() > dialog.search_input.mapTo(dialog, QPoint(0, 0)).y()

    def test_a_row_that_fits_stays_one_row(self, qtbot, make_tokenized_words, monkeypatch):
        monkeypatch.setattr(QScreen, "availableGeometry", lambda self: QRect(0, 0, 4000, 1080))
        dialog = WordCurationDialog(make_tokenized_words(5), lookup_fn=_lookup)
        qtbot.addWidget(dialog)
        dialog.show()
        qtbot.waitExposed(dialog)

        search_mid = dialog.search_input.geometry().center().y()
        button_mid = dialog.add_known_button.geometry().center().y()
        assert abs(search_mid - button_mid) < dialog.add_known_button.height() / 2


class TestTheCounterSitsWithConfirm:
    def test_it_shares_the_footer_row(self, dialog, qtbot):
        """The title row it used to sit in cost a 768px screen a row of the side column."""
        dialog.show()
        qtbot.waitExposed(dialog)
        counter, confirm = dialog.word_count_label.geometry(), dialog.confirm_button.geometry()
        assert confirm.top() <= counter.center().y() <= confirm.bottom()
        assert counter.right() < dialog.cancel_button.geometry().left()


def _pane_floor(pane: QWidget) -> int:
    """What a QSplitter enforces: an explicit minimum replaces the layout's."""
    return pane.minimumHeight() or pane.minimumSizeHint().height()


def _video_curator(qtbot, monkeypatch, tmp_path, make_tokenized_word, *, work_height: int) -> WordCurationDialog:
    """A full video curator (real player pane, mpv faked) on a 1366px-wide work area."""
    from anki_miner.gui.widgets import subtitle_player_widget as player_module
    from anki_miner.gui.widgets.dialogs.word_curation_dialog import CurationMediaContext
    from anki_miner.gui.widgets.mpv_video_widget import MpvVideoWidget

    monkeypatch.setattr(QScreen, "availableGeometry", lambda self: QRect(0, 0, 1366, work_height))
    player = MagicMock(name="mpv.MPV")
    player.pause = True
    player.track_list = []
    player.time_pos = None
    player.event_callback.return_value = lambda fn: fn
    monkeypatch.setattr(player_module, "mpv_available", lambda: True)
    monkeypatch.setattr(player_module, "create_mpv_player", lambda *args, **kwargs: player)
    monkeypatch.setattr(player_module.SubtitlePlayerWidget, "video_surface_available", property(lambda self: True))
    # Showing the widget would hand the fake core to a real render context.
    monkeypatch.setattr(MpvVideoWidget, "_create_render_context", lambda self: None)
    video = tmp_path / "episode.mkv"
    video.write_bytes(b"\x00")
    words, entries = [], []
    for index in range(5):
        start = 10.0 + 20 * index
        word = make_tokenized_word(
            surface=f"語{index}", lemma=f"語{index}", sentence="鍵が閉まったまま開かない", start_time=start
        )
        other = make_tokenized_word(
            surface=f"語{index}", lemma=f"語{index}", sentence="二つ目の文", start_time=start + 5
        )
        word.sentence_candidates.extend([word, other])
        words.append(word)
        entries += [(start, start + 2.0, word.sentence), (start + 5, start + 7.0, other.sentence)]
    ctx = CurationMediaContext(video_file=video, subtitle_entries=entries)
    dlg = WordCurationDialog(words, media_context=ctx, lookup_fn=_lookup)
    qtbot.addWidget(dlg)
    dlg.show()
    qtbot.waitExposed(dlg)
    return dlg


def _assert_every_side_pane_gets_its_floor(dlg: WordCurationDialog) -> None:
    side = [s for s in dlg.findChildren(QSplitter) if s.orientation() == Qt.Orientation.Vertical][0]
    assert side.count() == 3  # player, sentences, dictionary
    for index, size in enumerate(side.sizes()):
        pane = side.widget(index)
        assert pane is not None
        assert size >= _pane_floor(pane), f"pane {index} squeezed below its floor"


class TestA1366x768Laptop:
    """Every pane sat at its floor here, so the handles had nothing to trade
    and the sentence list was crushed to one row (a user's laptop)."""

    @pytest.fixture()
    def dlg(self, qtbot, monkeypatch, tmp_path, make_tokenized_word):
        return _video_curator(qtbot, monkeypatch, tmp_path, make_tokenized_word, work_height=728)

    def test_every_side_pane_gets_its_floor(self, dlg):
        _assert_every_side_pane_gets_its_floor(dlg)

    def test_the_column_fits_without_scrolling(self, dlg):
        bar = dlg._side_scroll.verticalScrollBar()
        assert bar is not None
        assert bar.maximum() == 0


class TestAShorterScreen:
    """Zoom 125% on a 768px screen leaves about 580px: Qt shrank the video and
    crushed the sentence list over its own handle."""

    @pytest.fixture()
    def dlg(self, qtbot, monkeypatch, tmp_path, make_tokenized_word):
        return _video_curator(qtbot, monkeypatch, tmp_path, make_tokenized_word, work_height=520)

    def test_the_column_scrolls_instead_of_squeezing_a_pane(self, dlg):
        _assert_every_side_pane_gets_its_floor(dlg)
        bar = dlg._side_scroll.verticalScrollBar()
        assert bar is not None
        assert bar.maximum() > 0

    def test_the_window_stays_on_the_screen(self, dlg):
        assert dlg.minimumHeight() <= 520
        assert dlg.height() <= 520

    def test_the_column_keeps_its_width_floor(self, dlg):
        """A plain scroll area asks for almost no width, which would let the
        table squeeze the video and the buttons under it."""
        side = _main_splitter(dlg).widget(1)
        assert side is not None
        assert side.width() >= dlg.player_pane.minimumSizeHint().width()
