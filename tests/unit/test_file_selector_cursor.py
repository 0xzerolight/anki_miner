"""Regression tests: long paths render from the start, not scrolled off-screen."""

from __future__ import annotations

import pytest

from anki_miner.gui.widgets.enhanced.file_selector import FileSelector

LONG_PATH = "/home/zerolight/Downloads/Code Geass - Roze of the Recapture S01 1080p Dual Audio WEBRip DD+ x265-EMBER/[EMBER] Code Geass - Dakkan no Roze - 01.mkv"


@pytest.fixture
def widget(qtbot):
    w = FileSelector(label="Video File")
    qtbot.addWidget(w)
    yield w
    w.deleteLater()


def test_set_path_resets_cursor_to_start(widget: FileSelector):
    widget.set_path(LONG_PATH)
    assert widget.input.cursorPosition() == 0
    assert widget.input.text() == LONG_PATH


def test_set_path_sets_tooltip(widget: FileSelector):
    widget.set_path(LONG_PATH)
    assert widget.input.toolTip() == LONG_PATH


def test_tooltip_follows_the_text_not_the_last_pick(widget: FileSelector):
    widget.set_path(LONG_PATH)
    widget.input.setText("/media/other.mkv")
    assert widget.input.toolTip() == "/media/other.mkv"

    widget.clear()
    assert widget.input.toolTip() == ""


def test_status_label_does_not_wrap(widget: FileSelector):
    assert widget.status_label.wordWrap() is False
