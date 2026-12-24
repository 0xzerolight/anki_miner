"""Tab moves through every screen in reading order (D48-B).

"Keep tabbing sane" is one of the four things D48-B authorises, and the way it
stays sane is measured rather than declared: this walks each screen's real focus
chain and compares it against the order the controls are actually painted in.

That is the guarantee worth having, because the failure it caught is one no
per-screen ``setTabOrder`` call could have prevented -- it *was* a
``setTabOrder`` call. Single Episode chained Mine Episode after the offset
field, which was correct until D6 reparented that button into the pinned action
bar at the foot of the page; from then on Tab jumped from the offset field down
to the bar and back up again. An explicit order that names a widget somebody
else may move is a liability, so most screens deliberately carry none and let
construction order -- which the pinned bar builds in reading order -- stand.
"""

from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QWidget

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.widgets.audiobook_tab import AudiobookTab
from anki_miner.gui.widgets.backfill_tab import CardBackfillTab
from anki_miner.gui.widgets.batch_processing_tab import BatchProcessingTab
from anki_miner.gui.widgets.booksync_tab import BookSyncTab
from anki_miner.gui.widgets.condense_tab import CondenseTab
from anki_miner.gui.widgets.deck_builder_tab import DeckBuilderTab
from anki_miner.gui.widgets.deck_filter_tab import DeckFilterTab
from anki_miner.gui.widgets.download_tab import DownloadTab
from anki_miner.gui.widgets.mokuro_tab import MokuroTab
from anki_miner.gui.widgets.readability_tab import ReadabilityTab
from anki_miner.gui.widgets.reading_manga_tab import ReadingMangaTab
from anki_miner.gui.widgets.reading_novels_tab import ReadingNovelsTab
from anki_miner.gui.widgets.reading_subtitles_tab import ReadingSubtitlesTab
from anki_miner.gui.widgets.reading_text_tab import ReadingTextTab
from anki_miner.gui.widgets.single_episode_tab import SingleEpisodeTab
from anki_miner.gui.widgets.subtitle_creation_tab import SubtitleCreationTab
from anki_miner.gui.widgets.subtitle_retime_tab import SubtitleRetimeTab
from anki_miner.gui.widgets.tracks_tab import TracksTab
from anki_miner.gui.widgets.video_ocr_tab import VideoOcrTab
from anki_miner.gui.widgets.volume_tab import VolumeTab
from anki_miner.gui.widgets.youtube_tab import YouTubeTab

#: Rows within this many pixels count as the same line, so a label and the
#: control beside it are compared left-to-right rather than by a 1px offset.
_ROW_TOLERANCE = 8


def _presenter() -> MagicMock:
    presenter = MagicMock(name="Presenter")
    for signal in ("info_signal", "success_signal", "warning_signal", "error_signal"):
        getattr(presenter, signal).connect = MagicMock()
    return presenter


def _progress_callback() -> MagicMock:
    callback = MagicMock(name="ProgressCallback")
    for signal in ("stage_signal", "start_signal", "progress_signal", "complete_signal", "error_signal"):
        getattr(callback, signal).connect = MagicMock()
    return callback


def _build(name: str, config: AnkiMinerConfig) -> QWidget:
    if name == "single":
        return SingleEpisodeTab(config, _presenter(), _progress_callback())
    if name == "batch":
        return BatchProcessingTab(config, _presenter(), _progress_callback())
    if name == "youtube":
        return YouTubeTab(config, MagicMock(), MagicMock(), MagicMock())
    if name == "audiobook":
        return AudiobookTab(config, MagicMock(), MagicMock())
    if name == "backfill":
        return CardBackfillTab(config)
    if name == "deckbuilder":
        return DeckBuilderTab(config, _presenter(), _progress_callback())
    if name == "deckfilter":
        return DeckFilterTab(config)
    if name == "download":
        return DownloadTab(config, suppress_optional_startup=True)
    if name == "mokuro":
        return MokuroTab(config, suppress_optional_startup=True)
    if name == "booksync":
        return BookSyncTab(config, suppress_optional_startup=True)
    if name == "readability":
        return ReadabilityTab(config, suppress_optional_startup=True)
    if name == "tracks":
        return TracksTab(config, suppress_optional_startup=True)
    if name == "videoocr":
        return VideoOcrTab(config, suppress_optional_startup=True)
    if name == "volume":
        return VolumeTab(config)
    if name in {"condense", "generate", "retime"}:
        return {"condense": CondenseTab, "generate": SubtitleCreationTab, "retime": SubtitleRetimeTab}[name](config)
    return {
        "manga": ReadingMangaTab,
        "novels": ReadingNovelsTab,
        "subtitles": ReadingSubtitlesTab,
        "text": ReadingTextTab,
    }[name](config, MagicMock(), MagicMock())


SCREENS = [
    "single",
    "batch",
    "youtube",
    "audiobook",
    "manga",
    "novels",
    "subtitles",
    "text",
    "condense",
    "generate",
    "retime",
    "backfill",
    "deckbuilder",
    "deckfilter",
    "download",
    "mokuro",
    "booksync",
    "readability",
    "tracks",
    "videoocr",
    "volume",
]


def _focusables(root: QWidget) -> set[QWidget]:
    """Every Tab stop under ``root``.

    A widget with a focus proxy is not one: Tab skips it, as it skips a spin
    box's inner line edit. Counting that edit compared its top edge, 3px under
    the spin box's, against the row's -- under DejaVu metrics the two landed
    either side of a row boundary and read as out of order.
    """
    return {
        widget
        for widget in root.findChildren(QWidget)
        if widget.focusPolicy() != Qt.FocusPolicy.NoFocus
        and widget.focusProxy() is None
        and widget.isVisibleTo(root)
        and widget.isEnabled()
    }


def _chain_order(root: QWidget) -> list[QWidget]:
    """The focusable widgets of ``root``, in the order Tab will reach them."""
    allowed = _focusables(root)
    ordered: list[QWidget] = []
    node = root
    for _ in range(5000):
        node = node.nextInFocusChain()
        if node is root:
            break
        if node in allowed and node not in ordered:
            ordered.append(node)
    return ordered


def _reading_order(chain: list[QWidget], root: QWidget) -> list[QWidget]:
    """``chain`` top to bottom, then left to right inside a row.

    A row is a run of tops no further apart than the tolerance. Fixed bands of
    that height would cut a row in two wherever a band edge falls between two
    tops a pixel apart, which depends on the font of the machine.
    """
    tops = {w: w.mapTo(root, w.rect().topLeft()) for w in chain}
    row_of: dict[QWidget, int] = {}
    row, previous = 0, None
    for w in sorted(chain, key=lambda w: tops[w].y()):
        if previous is not None and tops[w].y() - previous > _ROW_TOLERANCE:
            row += 1
        row_of[w], previous = row, tops[w].y()
    return sorted(chain, key=lambda w: (row_of[w], tops[w].x()))


def _describe(widget: QWidget) -> str:
    """A label a failure message can be read from, not an identity."""
    reader = getattr(widget, "text", None)
    text = reader() if callable(reader) else ""
    if not isinstance(text, str):
        text = ""
    return f"{type(widget).__name__}({widget.objectName() or '-'}|{text[:20]})"


@pytest.fixture(params=SCREENS)
def screen(request, qtbot, test_config: AnkiMinerConfig):
    """One shown screen, wide enough that nothing wraps into a false row order.

    The stubs stay open for the whole test, not just for construction: Card
    Backfill asks Anki for its decks from ``showEvent``, so a patch closed after
    ``_build`` would let the fetch reach a real socket and trip the tripwire.
    """
    with ExitStack() as stack:
        stack.enter_context(patch("anki_miner.gui.utils.service_factory.create_episode_processor", MagicMock()))
        stack.enter_context(patch("anki_miner.gui.widgets.backfill_tab.AnkiService"))
        stack.enter_context(patch("anki_miner.gui.widgets.backfill_tab.FetchDecksWorker"))
        stack.enter_context(patch("anki_miner.gui.widgets.deck_filter_tab.AnkiService"))
        stack.enter_context(patch("anki_miner.gui.widgets.deck_filter_tab.FetchDecksWorker"))
        stack.enter_context(patch("anki_miner.gui.widgets.volume_tab.AnkiService"))
        stack.enter_context(patch("anki_miner.gui.widgets.volume_tab.FetchDecksWorker"))
        widget = _build(request.param, test_config)
        qtbot.addWidget(widget)
        widget.resize(1000, 800)
        widget.show()
        qtbot.waitExposed(widget)
        yield request.param, widget


def test_tab_follows_reading_order(screen):
    """Top to bottom, left to right -- including into the pinned action bar."""
    name, widget = screen
    chain = _chain_order(widget)
    assert chain, f"{name} exposes nothing to the keyboard"

    reading = _reading_order(chain, widget)

    assert [_describe(w) for w in chain] == [_describe(w) for w in reading], f"{name} tabs out of reading order"


def test_the_primary_action_is_reached_last(screen):
    """The run button closes the page, so it closes the tab chain too.

    Only when it is reachable at all: most screens start with the primary
    disabled until an input is chosen, and a disabled button is correctly
    skipped by Tab rather than being a chain-order defect.
    """
    name, widget = screen
    bar = getattr(widget, "action_bar", None)
    if bar is None:
        pytest.skip(f"{name} pins no action bar")
    primary = bar.current_primary()
    if primary is None or primary.focusPolicy() == Qt.FocusPolicy.NoFocus:
        pytest.skip(f"{name} has no focusable primary action")
    if not primary.isEnabled():
        pytest.skip(f"{name} starts with its primary action disabled")

    chain = _chain_order(widget)
    assert chain[-1] is primary, f"{name} does not finish on its primary action, but on {_describe(chain[-1])}"


def test_single_with_a_picked_video_tabs_in_reading_order(qtbot, test_config: AnkiMinerConfig, tmp_path):
    """Idle Single hides Card Source and "Audio track…"; a picked video shows both,
    so the chain through them is measured too (B1.5)."""
    video = tmp_path / "ep01.mkv"
    video.touch()
    with patch("anki_miner.gui.utils.service_factory.create_episode_processor", MagicMock()):
        widget = _build("single", test_config)
        qtbot.addWidget(widget)
        widget.video_selector.set_path(str(video))
        widget.resize(1000, 800)
        widget.show()
        qtbot.waitExposed(widget)
        chain = _chain_order(widget)

    assert widget.card_source_edit in chain
    assert widget.tracks_button in chain
    reading = _reading_order(chain, widget)
    assert [_describe(w) for w in chain] == [_describe(w) for w in reading], "single tabs out of reading order"
