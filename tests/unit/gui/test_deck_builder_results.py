"""A12 + D20 item 4: Deck Builder's results appear with the preview, decisions first."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtWidgets import QGridLayout, QLabel

from anki_miner.models.deck_build import DeckCorpus


@pytest.fixture
def tab(qtbot, test_config):
    from anki_miner.gui.widgets.deck_builder_tab import DeckBuilderTab

    widget = DeckBuilderTab(config=test_config, presenter=MagicMock(), progress_callback=MagicMock())
    qtbot.addWidget(widget)
    return widget


def _corpus() -> DeckCorpus:
    return DeckCorpus(
        counts={"a": 5, "b": 3, "c": 2},
        row_lemmas=(frozenset({"a"}), frozenset({"b"}), frozenset({"c"})),
        episodes=2,
    )


def _results_grid(tab) -> QGridLayout:
    layout = tab._results_section.layout()
    return next(
        grid for index in range(layout.count()) if isinstance(grid := layout.itemAt(index).layout(), QGridLayout)
    )


def _cell(grid: QGridLayout, row: int, column: int) -> QLabel:
    label = grid.itemAtPosition(row, column).widget()
    assert isinstance(label, QLabel)
    return label


def _row_labels(tab) -> list[str]:
    """The captions in reading order: down each pair, then the next pair."""
    grid = _results_grid(tab)
    return [_cell(grid, row, column).text() for column in (0, 3, 6) for row in (0, 1)]


def test_the_results_card_waits_for_a_preview(tab):
    assert tab._results_section.isHidden()

    tab._corpus = _corpus()
    tab._refresh_preview()

    assert not tab._results_section.isHidden()


def test_changing_an_input_hides_the_results_again(tab, tmp_path):
    tab._corpus = _corpus()
    tab._refresh_preview()

    tab.video_folder_selector.set_path(str(tmp_path))

    assert tab._results_section.isHidden()


def test_the_decisions_come_first_and_the_words_are_plain(tab):
    assert _row_labels(tab) == [
        "Cards to create:",
        "Projected coverage:",
        "Candidate words:",
        "Already known (skipped):",
        "Words in the season:",
        "Different words:",
    ]


def test_values_sit_beside_their_labels(tab):
    """The width left over goes past the last value, never between a caption and its number."""
    grid = _results_grid(tab)
    for column in range(8):
        assert grid.columnStretch(column) == 0
    assert _cell(grid, 0, 1) is tab._result_labels["card_count"]
