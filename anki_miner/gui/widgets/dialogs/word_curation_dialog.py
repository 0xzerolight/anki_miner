"""Dialog for curating words before card creation."""

from __future__ import annotations

import contextlib
import dataclasses
import html
import logging
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cached_property, partial
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PyQt6.QtGui import QPainter

    from anki_miner.gui.widgets.subtitle_player_widget import SubtitlePlayerWidget
    from anki_miner.models.reading import ImageRef, ReadingUnit

from PyQt6.QtCore import QByteArray, QItemSelectionModel, QModelIndex, QPoint, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import (
    QAction,
    QCloseEvent,
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QPalette,
    QPixmap,
    QResizeEvent,
    QShowEvent,
)
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QBoxLayout,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QSplitter,
    QStyle,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils import session_state
from anki_miner.gui.utils.content_text import (
    ContentCellDelegate,
    apply_content_direction,
    apply_content_font,
    content_cell_font,
    content_phrase_wrap,
)
from anki_miner.gui.utils.fonts import JAPANESE_BODY, make_scaled_font
from anki_miner.gui.utils.key_bindings import display_text, resolve_bindings
from anki_miner.gui.utils.keyboard_shortcuts import (
    disown_default_buttons,
    primary_action_display,
    primary_action_shortcut,
    scoped_shortcut,
)
from anki_miner.gui.utils.qt_helpers import (
    COPY_ROLE,
    CellRole,
    add_min_max_buttons,
    configure_data_view,
    fit_window_minimum,
    install_copy_rows,
    make_table_item,
    update_table_item,
)
from anki_miner.gui.utils.run_off_thread import join_tracked_workers, run_off_thread
from anki_miner.gui.widgets.audio_clip_editor import MAX_CLIP_SECONDS, AudioClipEditor
from anki_miner.gui.widgets.base import ScreenIssue, ScreenIssueHost, VerticalScrollArea
from anki_miner.gui.widgets.base.sizing import metric_row_height
from anki_miner.gui.widgets.clip_audio_player import ClipAudioPlayer
from anki_miner.gui.widgets.dialogs.sentence_edit_dialog import SentenceEditDialog
from anki_miner.gui.widgets.enhanced import ModernButton
from anki_miner.gui.widgets.page_image_view import PageImageView, load_page_qimage
from anki_miner.gui.workers.base_worker import SingleCallWorker
from anki_miner.languages.profile import ContentTextStyle, SentenceRules
from anki_miner.languages.registry import get_profile
from anki_miner.models import SentenceEdit, TokenizedWord
from anki_miner.services.cue_merge import auto_line_expansion, merge_budget_seconds
from anki_miner.services.dictionary.preview_html import PREVIEW_CSS, to_preview_html
from anki_miner.services.media_extractor import resolve_screenshot_time
from anki_miner.services.secondary_subtitles import SecondaryCues
from anki_miner.services.word_filter import MergedLineWindow, find_cue_index, merge_cue_window
from anki_miner.utils.audio_track_detector import JAPANESE_LANGUAGE_CODES, TitleLanguage
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.mpv_loader import mpv_available

logger = logging.getLogger(__name__)

# Decoded-page LRU cap. A full-res manga page is ~13-22 MB as RGBA, so cap 4
# bounds the cache at ~90 MB worst case — a deliberate memory/simplicity
# tradeoff (vs. downscale-on-load + box rescale); consecutive words usually
# share a page, so 4 pages of backtrack covers real navigation.
_PAGE_CACHE_CAP = 4
_PAGE_CACHE_MAX_BYTES = 64 * 1024 * 1024

#: The secondary-language line; hidden unless the run has a second track.
TRANSLATION_COLUMN = 9

#: Whether the run's audio sources have pronunciation audio for the word;
#: hidden unless the run mines expression audio.
AUDIO_COLUMN = 10

#: Where the word sits in what is being mined: a HH:MM:SS timestamp on a video
#: run, the reading unit's own page/chapter label otherwise. Always shown — the
#: stamp covers every mining path (Issue #129).
POSITION_COLUMN = 11

#: Data columns hidden when every row's cell is empty or "-" (A07): Reading (3),
#: Freq. Rank (5) and Unknowns in line (7). A new user with no frequency list
#: saw a whole column of "-". Gated like Audio: force-hidden, and left out of
#: the header menu, so an empty column can neither show nor be "lost".
_EMPTY_GATED_COLUMNS = (3, 5, 7)

#: The two prose columns, and the least width one gets before the table scrolls
#: sideways: a dozen characters of a Japanese line.
_PROSE_COLUMNS = (4, TRANSLATION_COLUMN)
_PROSE_MIN_WIDTH = 200

#: "Form in text": the raw surface as it appeared.
_FORM_COLUMN = 2

#: Columns a first-time user starts without (D5). Form in text is folded into
#: the Word column (grey, only when it differs); the two sentence signals are a
#: header-menu click away, and whatever the user chooses is saved.
_DEFAULT_HIDDEN_COLUMNS = (_FORM_COLUMN, 7, 8)

#: Item role on a Word cell holding the text form to show after the word, or ""
#: when it matches. Above SORT_ROLE/COPY_ROLE (UserRole + 1/+2).
_FORM_ROLE = Qt.ItemDataRole.UserRole + 4

#: Table column : side column, as stretch factors. Also the ratio the split
#: opens at, so the first frame and every resize after it agree.
_MAIN_SPLIT_STRETCH = (3, 2)


class _WordFormDelegate(ContentCellDelegate):
    """Paint the text form in grey after the mined word, when they differ (D5).

    Only while the Form in text column is hidden: with it shown, the same
    words would be on screen twice. The cell's text, sort key and copy value
    stay the mined form; this is paint only.

    Lays out like every content cell (:class:`ContentCellDelegate`): in an rtl
    run the word takes the right edge and its form follows it to the left.
    """

    def __init__(self, table: QTableWidget, style: Callable[[], ContentTextStyle]) -> None:
        super().__init__(table, style)
        self._table = table

    def _form(self, index: QModelIndex) -> str:
        if not self._table.isColumnHidden(_FORM_COLUMN):
            return ""
        form = index.data(_FORM_ROLE)
        return form if isinstance(form, str) else ""

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        form = self._form(index)
        if not form or painter is None:
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        word = opt.text or ""
        opt.text = ""
        widget = opt.widget
        style = widget.style() if widget is not None else QApplication.style()
        if style is None:
            super().paint(painter, option, index)
            return
        # Background, selection and focus exactly as every other cell.
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, widget)
        # The same inset Qt gives item text, so this word lines up with the
        # plain rows above and below it.
        margin = style.pixelMetric(QStyle.PixelMetric.PM_FocusFrameHMargin, None, widget) + 1
        text_rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, widget).adjusted(
            margin, 0, -margin, 0
        )
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        metrics = QFontMetrics(opt.font)
        flags = int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        rtl = opt.direction == Qt.LayoutDirection.RightToLeft
        advance = metrics.horizontalAdvance(word + " ")
        painter.save()
        # AlignLeft is the LEADING edge: on an rtl painter Qt mirrors it and lays
        # each run out right to left, so the word sits on the right and its form
        # follows it leftwards. Pinned both ways: an ltr word in a right-to-left
        # UI would otherwise take the painter's (chrome) direction and land on
        # the right while `rest` still starts from the left.
        painter.setLayoutDirection(opt.direction)
        painter.setFont(opt.font)
        painter.setPen(opt.palette.color(QPalette.ColorRole.HighlightedText if selected else QPalette.ColorRole.Text))
        painter.drawText(text_rect, flags, word)
        rest = text_rect.adjusted(0, 0, -advance, 0) if rtl else text_rect.adjusted(advance, 0, 0, 0)
        grey = QPalette.ColorRole.HighlightedText if selected else QPalette.ColorRole.PlaceholderText
        painter.setPen(opt.palette.color(grey))
        painter.drawText(rest, flags, metrics.elidedText(form, Qt.TextElideMode.ElideRight, max(0, rest.width())))
        painter.restore()

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802 - Qt override
        hint = super().sizeHint(option, index)
        form = self._form(index)
        if form:
            opt = QStyleOptionViewItem(option)
            self.initStyleOption(opt, index)
            hint.setWidth(hint.width() + QFontMetrics(opt.font).horizontalAdvance(" " + form))
        return hint


@dataclass(frozen=True)
class CurationMediaContext:
    """Media context for the word curation dialog's preview panes.

    Video mining: carries the video source and pre-parsed subtitle entries so
    the dialog can seek to the correct frame when the user focuses a word row.

    Manga mining: carries ``page_units`` — the reading document's units keyed
    by ``unit.index`` (== ``int(word.start_time)``) — so the dialog can show
    the focused word's page image with its mokuro block highlighted.
    """

    video_file: Path | None
    subtitle_entries: list[tuple[float, float, str]]  # parsed, offset-zeroed
    offset: float = 0.0
    audio_track_override: int | None = None
    #: Mining-language audio-track codes for the player's auto-selection. A
    #: defaulted field, like ``audio_track_override``: the dialog is built
    #: without a config, so the construction sites pass the profile's value.
    audio_track_codes: frozenset[str] = JAPANESE_LANGUAGE_CODES
    #: The same language's track-title names (``registry.audio_title_language``),
    #: so the player picks the track extraction picks. None reads tags only.
    audio_track_titles: TitleLanguage | None = None
    page_units: Mapping[int, ReadingUnit] | None = None  # manga: unit.index -> ReadingUnit
    #: ``config.audio_padding`` — what the default clip window widens the
    #: subtitle line by on each side. Carried here rather than handed to the
    #: dialog separately: this is already the frozen carrier for media facts,
    #: built where the config is in scope. The audio clip strip needs it to
    #: show the user the window that would be cut without an edit.
    audio_padding: float = 0.3
    #: ``config.screenshot_animated`` — whether this run mines animated
    #: screenshots. Carried for the same reason as ``audio_padding``: the
    #: dialog is built without a config. The frame-pick buttons hide when it is
    #: True, because an animated screenshot's window comes from the audio clip
    #: (which the strip already edits), not from a single instant.
    screenshot_animated: bool = False
    #: ``config.screenshot_offset`` — how far after the line's start the static
    #: screenshot is grabbed. Carried for the same reason as ``audio_padding``:
    #: the dialog is built without a config. The preview parks on the frame this
    #: resolves to, so what the pane shows is the frame the card gets.
    screenshot_offset: float = 1.0
    #: The mining language's sentence rules when the full-sentence merge is on
    #: (``config.merge_incomplete_cues``), else None. One field carries both
    #: facts: a sentence pick re-runs ``auto_line_expansion`` for the cue it
    #: chose whenever the run's merge is on, and nothing else here needs a flag
    #: of its own. The run's i+N refusal (a merge that would take the line
    #: past N unknown words) is not repeated for a line the user picked.
    auto_merge_rules: SentenceRules | None = None
    # Secondary-language track (F7): raw cues parsed at a ZERO offset like
    # subtitle_entries, plus the offset the run was started with. Empty on
    # every path but Video -> Single with the feature on. Feeds the player's
    # second strip and the Translation column; the card text comes from the
    # processor, which runs the same SecondaryCues.match over the same cues.
    secondary_entries: list[tuple[float, float, str]] = dataclasses.field(default_factory=list)
    secondary_offset: float = 0.0
    #: Season curation (batch tab): resolves another episode's video to its own
    #: media context so the player can follow cross-episode word focus. Pure
    #: and thread-safe over a snapshot (never the live worker) — the dialog
    #: calls it off the GUI thread. ``None`` (every single-episode caller)
    #: keeps the player pinned to ``video_file``.
    context_resolver: Callable[[Path], CurationMediaContext | None] | None = None
    #: Reading → Anki Deck: ``page_units`` are the deck's cards, each with its
    #: own picture, not a volume's pages, so the picture pane's notices speak
    #: of a card. Set by the one construction site that knows the run's source.
    page_units_are_cards: bool = False
    #: ``config.crop_manga_to_text`` (F-11): the page view outlines the part of
    #: the page a manga card keeps. Carried for the same reason as
    #: ``audio_padding``: the dialog is built without a config.
    crop_manga_to_text: bool = False

    @cached_property
    def secondary_cues(self) -> SecondaryCues:
        """``secondary_entries`` sorted once for the Translation column's per-row lookups."""
        return SecondaryCues(self.secondary_entries)


def auto_translation_of(processor: object | None, video: Path | None) -> list[tuple[float, float, str]]:
    """The translation cues the run picked itself for ``video`` (F-04), or [].

    ``processor`` is a worker's ``curation_processor``. Anything that is not a
    real pick (no processor, a stand-in without the method, a mock's return
    value) reads as no pick, so a test double never paints a Translation column.
    """
    lookup = getattr(processor, "auto_translation_entries", None)
    if video is None or not callable(lookup):
        return []
    entries = lookup(video)
    return entries if isinstance(entries, list) else []


def with_auto_translation(
    context: CurationMediaContext | None,
    entries: list[tuple[float, float, str]],
    chosen: Path | None,
) -> CurationMediaContext | None:
    """``context`` carrying the run's auto-picked translation when the user chose no file (F-04).

    A chosen file (``chosen``) always wins. The picked track sits on the
    video's own timeline, so it carries offset 0.0, as the processor attaches
    it; the column and the cards then agree by construction.
    """
    if context is None or chosen is not None or not entries:
        return context
    return dataclasses.replace(context, secondary_entries=list(entries), secondary_offset=0.0)


class _WordTable(QTableWidget):
    """The word table, saying when its view changes size (see ``_fit_prose_columns``)."""

    view_resized = pyqtSignal()

    def resizeEvent(self, e: QResizeEvent | None) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(e)
        self.view_resized.emit()


class WordCurationDialog(ScreenIssueHost, QDialog):
    """Dialog for selecting which words to include in card creation.

    Shows a table of words with checkboxes. Users search/filter, include or
    exclude in bulk, and confirm. It is a primary interactive surface, not a
    confirmation step: the app automates the mining mechanics, and a user
    frequently picks the words by hand, so every bulk verb names and counts its
    own target and a counter states position/included/shown.

    When ``media_context`` is supplied and its video file exists, an embedded
    ``SubtitlePlayerWidget`` is shown in the right pane so the user can preview
    the scene for each word. When it carries ``page_units`` (manga mining), a
    ``PageImageView`` shows the focused word's manga page with its mokuro
    block highlighted. When ``lookup_fn`` is supplied, a ``QTextBrowser``
    below shows offline dictionary entries for the focused word.
    All panes are optional and backward-compatible; existing callers that pass
    only ``words`` receive the same pure-table behaviour as before.
    """

    def __init__(
        self,
        words: list[TokenizedWord],
        parent=None,
        *,
        commit_known_callback: Callable[[set[str]], int] | None = None,
        media_context: CurationMediaContext | None = None,
        lookup_fn: Callable[..., list[tuple[str, str]]] | None = None,
        content_style: ContentTextStyle | None = None,
        parse_sentence_fn: Callable[[str], list[TokenizedWord]] | None = None,
        expression_audio_fetch_fn: Callable[[TokenizedWord, Callable[[], bool] | None], bool] | None = None,
        key_bindings: Mapping[str, str] | None = None,
    ):
        super().__init__(parent)
        self._words = words
        # Expressions, readings and sentences are mined content: face and
        # soft-wrap both come from the mining language's profile. None keeps
        # today's Japanese face and BudouX phrase wrapping.
        self._content_style = content_style or get_profile("ja").content_style
        # Keys from Settings -> Keyboard (config.key_bindings, overrides only),
        # resolved ONCE: the curator is rebuilt for every queue item, so a
        # rebinding applies from the next one and an open window keeps the keys
        # it was built with.
        self._keys = resolve_bindings(key_bindings or {})
        # Known Words are STAGED, not written (D34-B). Add to Known Words marks
        # rows "Known · pending"; only a successful Confirm calls this callback,
        # and it is called ON A WORKER THREAD. Cancel, Esc, the window X, the
        # tab's Cancel button, run teardown and app shutdown all discard the
        # stage, so no exit that abandons the review leaves a durable trace.
        # This reverses the immediate write documented against Issue #42.
        self._commit_known_callback = commit_known_callback
        self._pending_known_forms: set[str] = set()
        # Check state each row carried before it was staged known, keyed by the
        # ORIGINAL word index (col-0 UserRole) so it survives a re-sort.
        # Unstaging restores what the user had rather than assuming Checked: a
        # row they deliberately excluded and then marked known must not come
        # back included.
        self._known_prior_check: dict[int, Qt.CheckState] = {}
        # Stale-guard for the commit: cancel() silences a worker only if it wins
        # the race against an already-queued result signal, so every callback
        # also checks its generation. Bumped by force_reject and by teardown.
        self._known_commit_gen = 0
        self._known_commit_running = False
        self._known_commit_worker: SingleCallWorker | None = None
        self._media_context = media_context
        self._lookup_fn = lookup_fn

        # Determine whether each optional pane should be shown.
        ctx = media_context
        self._show_player = ctx is not None and ctx.video_file is not None and ctx.video_file.exists()
        # Season curation (context_resolver set): the episode the player is
        # currently showing, a cache of resolved per-episode contexts, and a
        # generation counter guarding off-thread resolves. The cache holds
        # plain subtitle-entry tuples for at most a season's worth of episodes
        # — a few hundred KB — so unlike the page-image cache it needs no LRU.
        self._displayed_media_video: Path | None = ctx.video_file if ctx is not None else None
        self._media_ctx_cache: dict[Path, CurationMediaContext] = {}
        if ctx is not None and ctx.video_file is not None:
            self._media_ctx_cache[ctx.video_file] = ctx
        self._show_dict = lookup_fn is not None
        # Expression-audio availability (FUTURE_IDEAS item 4). The parameter is
        # the run's own chained fetcher — the tab, not the window, drives it —
        # so only its presence is kept: it is None exactly when the run maps no
        # expression-audio field, which is the Audio column's gate.
        self._has_expression_audio = expression_audio_fetch_fn is not None
        self._empty_columns: frozenset[int] = frozenset()  # filled by _populate_table (A07)
        # The user's own hidden/shown choice for each gated column (A07, Audio), which
        # done() puts back before saving the header, so a per-run gate hide is
        # never remembered as the user's arrangement.
        self._pre_gate_hidden: dict[int, bool] = {}
        # Manga page pane: gated on page_units exactly like the player gates
        # on video_file. Cache holds converted QPixmaps (GUI-thread only);
        # _page_request_gen is the stale-guard for off-thread loads and
        # _closing blocks any dispatch once teardown has run (see _stop_player).
        self._page_units = ctx.page_units if ctx is not None else None
        self._show_image = bool(self._page_units)
        self._units_are_cards = ctx is not None and ctx.page_units_are_cards
        # Anki-deck runs: units carry their card's own clip, played from a
        # button under the picture (the player pane seeks one source by time,
        # which a clip-per-card deck does not have).
        self._clip_audio: ClipAudioPlayer | None = None
        if self._page_units and any(u.audio_ref for u in self._page_units.values()) and mpv_available():
            self._clip_audio = ClipAudioPlayer()
            # Last-resort release, the player pane's twin (_build_player_pane): a
            # window destroyed without finishing never reaches _stop_player. The
            # handler stays Qt-free (release is pure python-mpv) and holds the
            # player, never the dialog. Nothing is needed for an __init__ that
            # raises: the core is built on the first play, so it has none yet.
            clip_audio = self._clip_audio
            self.destroyed.connect(lambda *_: clip_audio.release())
        self._focused_unit_index: int | None = None
        self._page_cache: OrderedDict[ImageRef, tuple[QPixmap, int]] = OrderedDict()
        self._page_request_gen = 0
        self._closing = False
        # Sentence picker: shown when at least one word has alternative example
        # sentences (it appears on >= 2 subtitle lines). The chosen variant per
        # word index lives in self._chosen; get_selected_words falls back to the
        # original word when the user never picks an alternative.
        self._has_candidates = any(len(w.sentence_candidates) > 1 for w in words)
        self._chosen: dict[int, TokenizedWord] = {}
        # Per-word audio clip windows the user edited, keyed by original word
        # index exactly like _chosen. Applied in get_selected_words; empty for
        # every run where nobody touched the strip, which is the common case.
        self._clip_overrides: dict[int, tuple[float, float]] = {}
        # The word the audio clip strip is currently showing, so an edit lands
        # on the right index no matter how the table has been sorted.
        self._clip_index: int | None = None
        # Per-word subtitle-line expansion (prev_count, next_count), keyed by
        # original word index exactly like _chosen/_clip_overrides (Issue
        # #120). Stamped onto the selection as TokenizedWord.line_expansion;
        # the processor materializes the merged sentence/timings.
        # Seeded from the words themselves: the automatic cue merge
        # (config.merge_incomplete_cues) arrives as exactly this intent, and
        # the row must open on it — otherwise Reset could not undo it and any
        # other per-row edit would silently wipe it in get_selected_words.
        self._line_expansions: dict[int, tuple[int, int]] = {
            index: word.line_expansion for index, word in enumerate(words) if word.line_expansion != (0, 0)
        }
        # Season curation: sentence picks whose automatic merge could not be
        # re-derived because their episode's cues had not loaded yet, by
        # original word index. The episode's landing restamps them (an edited
        # word waits until its edit is reset); a new pick or an explicit
        # +line/Reset drops the index.
        self._unstamped_picks: set[int] = set()
        # Per-word screenshot frames the user picked off the player, keyed by
        # original word index exactly like _clip_overrides. Stamped onto the
        # selection as TokenizedWord.screenshot_override; empty for every run
        # where nobody clicked, which is the common case.
        self._screenshot_overrides: dict[int, float] = {}
        # Per-word "edit word and sentence" results, keyed by original word
        # index exactly like the other overrides. The value is the parsed token
        # the user picked in the editor (its ``sentence`` is the normalised
        # edited text, its span the word) — the row repaints from it and
        # get_selected_words stamps its text + span as SentenceEdit intent.
        # Absent without a parser: the curator is unchanged for every run that
        # cannot offer the editor.
        self._parse_sentence_fn = parse_sentence_fn
        self._sentence_edits: dict[int, TokenizedWord] = {}
        self._sentence_editor: SentenceEditDialog | None = None
        # Context for the candidate list while a row is focused: the focused
        # word's index + its candidate variants. Guards programmatic
        # repopulation from being mistaken for a user pick.
        self._candidate_list_index: int | None = None
        self._candidate_list_words: list[TokenizedWord] = []
        self._populating_candidates = False

        # Lookup result cache keyed by (term, scope_lemma, pos) (empty results are
        # cached too). scope_lemma (see _scope_lemma) is part of the key, not
        # just an input: two curator rows can share a mined_form but differ in
        # lemma (kana front ゆう from 言う vs from 結う — upstream dedups by
        # lemma, word_filter.py, so both survive as distinct rows), and a
        # term-only key would serve one row's lemma-scoped entry to the
        # other — the exact wrong-homograph pane bug Rule A' exists to fix.
        # The token's POS is keyed for the same reason: it ranks the rows
        # (a wty verb opens on its verb row), and a picked sentence can carry
        # another POS than the row's first one. The miss-only fallback-term
        # retry is always unscoped and unranked, so it caches under
        # (fallback_term, None, None). The fetch itself runs off the GUI
        # thread: at most one request is in flight, the newest queued request
        # replaces any older one, and every callback is checked against
        # _lookup_gen so a fast scroll can never paint an entry the user has
        # already scrolled past.
        self._lookup_cache: dict[tuple[str, str | None, str | None], list[tuple[str, str]]] = {}
        self._lookup_gen = 0
        self._lookup_inflight = False
        self._pending_lookup: tuple[str, str | None, str | None] | None = None
        # F-10: per-word "use this dictionary on the card" picks, keyed by
        # original word index like the other overrides. The value keeps the card
        # front the pick was made for: a sentence pick or edit that changes the
        # front makes it lapse in get_selected_words, so no explicit drop is
        # needed. Empty for every run where nobody clicked.
        self._dictionary_picks: dict[int, tuple[str, str]] = {}
        # The word index the dictionary pane describes, and what it last painted
        # (term, entries), so a pick link can repaint without a new lookup.
        self._definition_index: int | None = None
        self._shown_definition: tuple[str, list[tuple[str, str]]] | None = None

        # Debounce timer for row-focus changes (avoid hammering lookup on arrow-key scroll).
        self._focus_timer = QTimer(self)
        self._focus_timer.setSingleShot(True)
        self._focus_timer.setInterval(120)
        self._focus_timer.timeout.connect(self._on_focus_timer_fired)
        self._pending_word: TokenizedWord | None = None
        self._pending_index: int | None = None

        # What _refresh_summary last counted. A row move changes neither, and
        # sorting only reorders, so _on_row_focus_changed reads them as they are.
        self._visible_count = 0
        self._included_count = 0
        #: Each word's Audio cell by original index, refilled by every populate;
        #: a cell moves with its row when the table is sorted.
        self._audio_cells: list[QTableWidgetItem] = []

        # Debounce search keystrokes so a fast typist doesn't run setRowHidden
        # N times for N characters typed.  150 ms keeps typing latency invisible.
        self._search_debounce_timer = QTimer(self)
        self._search_debounce_timer.setSingleShot(True)
        self._search_debounce_timer.setInterval(150)
        self._search_debounce_timer.timeout.connect(self._apply_search)

        # Layout state (D: remembered between queue items). The side key names
        # the pane composition, so a manga curator never restores a video
        # curator's sizes; a table-only dialog composes none and saves none.
        self._split_ratios_applied = False
        self._main_split_restored = False
        self._side_split_restored = False
        self._layout_state_saved = False
        self._side_key = ""
        self._side_stretch: list[int] = []
        # A raise anywhere below leaves the caller with `dialog = None` and no
        # way to release the player it already built: there is no dialog to
        # close, so `finished` never fires, and the half-built window stays
        # parented to the tab with a live mpv core decoding inside it. The
        # release is idempotent, so the normal path pays nothing.
        try:
            self._setup_ui()
            self._populate_table()
            self._refresh_summary()
            # After _refresh_summary: the verbs measure with their real labels.
            self._fit_toolbar_to_screen()
            # Connected FIRST, deliberately: MiningTabBase connects its curation
            # resolver to the same signal afterwards, and Qt runs direct connections
            # in connection order, so the mpv core / page decode / dictionary workers
            # are always released before the tab reads the selection and schedules
            # this window for deletion. Do not reorder these two connections.
            self.finished.connect(self._stop_player)
            add_min_max_buttons(self)
            self._configure_as_owned_window()
            # Last, because both calls above go through setWindowFlag, which resets
            # a window's geometry on some platforms.
            self._restore_layout_state()
            # A06: open on the first word, so the frame, clip and definition
            # are there when the window appears rather than after a click.
            # After the restore, which may re-sort the rows.
            self._focus_first_row()
        except BaseException:
            # getattr twice: the player may not exist yet (the raise came before
            # the pane was built, or there is no player pane at all), and a test
            # stub may not carry release. Never let this cleanup replace the
            # exception the caller has to see.
            release = getattr(getattr(self, "player_widget", None), "release", None)
            if release is not None:
                try:
                    release()
                except Exception:
                    logger.warning("player_widget.release() failed during __init__ cleanup", exc_info=True)
            raise

    def _configure_as_owned_window(self) -> None:
        """Present the curator as a non-modal window owned by its tab (D33).

        Word curation is a primary interactive surface, not a confirmation step:
        the mining item waits for the user's decision, but the rest of Anki
        Miner must stay usable while they read, search and preview. A parented
        ``QDialog`` is already a non-modal top-level window; these two calls
        state that contract explicitly so a later ``setModal(True)`` cannot
        quietly take it away.

        The remaining half is the caller's: ``MiningTabBase`` shows this window
        with ``show()``. ``exec()`` would force application modality back on
        regardless of anything set here.
        """
        self.setWindowFlag(Qt.WindowType.Window, True)
        self.setWindowModality(Qt.WindowModality.NonModal)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _setup_ui(self) -> None:
        self.setWindowTitle(self.tr("Word Curation"))
        # The width floor is the toolbar row's own minimum, which the layout
        # enforces on its own. The row spans the dialog: a longer locale widens
        # the window instead of starving the media column, which is what it did
        # while the row lived inside the left splitter pane. No explicit
        # minimum width: on a window it REPLACES the layout's minimum instead
        # of flooring it, so a flat 900 let the window shrink below the row and
        # cut "Add to Known Words" off at the right edge (Z.5).
        # Capped at the work area: a floor taller than the screen is a trap
        # (Zoom 125% on a 768px screen leaves about 580px).
        screen = self.screen() or QApplication.primaryScreen()
        available = screen.availableGeometry().size() if screen is not None else QSize(0, 600)
        self.setMinimumHeight(fit_window_minimum(QSize(0, 600), available).height())
        if self._show_player or self._show_image or self._show_dict or self._has_candidates:
            # Taller than it used to be, and for a stated reason: a side column
            # holding a 16:9 frame, a picker and a dictionary entry wants about
            # 720px before anything has to scroll. Clamped, so the gain is only
            # taken where the screen has it.
            self._resize_within_screen(1500, 860)
        else:
            self._resize_within_screen(1100, 700)

        # Vertical room is what a short screen runs out of first: at 1366x768
        # every side pane sat at its floor, so the margins are md, not lg, and
        # there is no title row (the window title already names the screen).
        layout = QVBoxLayout()
        layout.setSpacing(SPACING.sm)
        layout.setContentsMargins(SPACING.md, SPACING.md, SPACING.md, SPACING.md)

        # The filter/bulk toolbar spans the whole dialog rather than living in
        # the left splitter pane. Its row cannot shrink -- a 200px search field,
        # four full-text verbs and the counter measured a 1254px floor -- and a
        # QSplitter honours a child's minimumSizeHint absolutely, so inside the
        # pane it pinned the media column at its own ~200px minimum at every
        # window size. The floor is font-sized, not screen-sized, which is why
        # maximising never widened the media column. Keep this row out here.
        layout.addLayout(self._build_toolbar_row())

        # Build the left pane (table + key hints)
        left_pane = self._build_left_pane()

        if self._show_player or self._show_image or self._show_dict or self._has_candidates:
            # Horizontal splitter: left = word table, right = player/page + sentences + dict
            self._main_splitter = QSplitter(Qt.Orientation.Horizontal)
            self._main_splitter.addWidget(left_pane)
            self._main_splitter.addWidget(self._build_right_pane())
            # The ratio is a decision, not a leftover: the table reads wide and
            # the side column has to hold a legible video frame and a
            # dictionary entry. Stretch factors are what survive a resize --
            # the previous setSizes([700, 800]) said nothing about growth, and
            # said it about a 1500px window the dialog no longer opens at.
            self._main_splitter.setStretchFactor(0, _MAIN_SPLIT_STRETCH[0])
            self._main_splitter.setStretchFactor(1, _MAIN_SPLIT_STRETCH[1])
            self._main_splitter.setChildrenCollapsible(False)
            self._main_splitter.setHandleWidth(SPACING.md)
            layout.addWidget(self._main_splitter, 1)
        else:
            layout.addWidget(left_pane, 1)

        # Footer (outside the splitter — always visible): the counter beside the
        # verb it counts for. It never elides: it is the only statement of
        # position/included/shown on the screen (D32).
        self.word_count_label = QLabel()
        self.word_count_label.setFont(self._make_font(12, QFont.Weight.Medium))
        footer_layout = QHBoxLayout()
        footer_layout.addWidget(self.word_count_label)
        footer_layout.addStretch()

        self.cancel_button = ModernButton(self.tr("Cancel"), variant="secondary")
        # Reject cancels the worker and breaks the queue, while Confirm with
        # nothing ticked skips only this item (_mining_tab_base._resolve_curation).
        # The two verbs are indistinguishable from the outside without this (A8-22).
        self.cancel_button.setToolTip(self.tr("Cancels the whole run, not just this item."))
        self.cancel_button.clicked.connect(self.reject)
        self.cancel_button.setMinimumWidth(100)
        footer_layout.addWidget(self.cancel_button)

        self.confirm_button = ModernButton(self.tr("Confirm Selection"), variant="primary")
        self.confirm_button.clicked.connect(self.accept)
        self.confirm_button.setMinimumWidth(140)
        footer_layout.addWidget(self.confirm_button)

        layout.addLayout(footer_layout)
        self.setLayout(layout)
        # A failed Known Words write is recoverable — the user retries Confirm or
        # cancels — so it belongs in a banner, never a modal.
        self.install_issue_banner(layout)
        self._disown_default_button()
        self._setup_shortcuts()

    def _disown_default_button(self) -> None:
        """Leave this dialog with no default button at all.

        Delegates to the shared D49 primitive, which also re-strips the flags on
        every show — Qt re-promotes a default button from its own show handlers.
        Confirmation is Ctrl+Return instead (see :meth:`_setup_shortcuts`); every
        button here stays reachable by mouse and by Space.
        """
        disown_default_buttons(self)

    def _build_toolbar_row(self) -> QHBoxLayout:
        """Build the search field and the bulk verbs, full dialog width.

        One row wherever it fits; on a narrower screen
        :meth:`_fit_toolbar_to_screen` moves the verbs onto a row of their own.
        """
        controls_layout = QHBoxLayout()
        self._toolbar_row = controls_layout
        controls_layout.setSpacing(SPACING.sm)

        search_label = QLabel(self.tr("Search:"))
        controls_layout.addWidget(search_label)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText(self.tr("Filter by any field..."))
        self.search_input.textChanged.connect(self._on_search_changed)
        # The field takes a share of the row's surplus instead of demanding a
        # flat 200px. This row IS the dialog's width floor, and everything else
        # in it -- the label, the four verbs -- is text, so the floor tracks the
        # rendered face: 815px here, 991px on a CI runner whose 'Sans Serif'
        # resolves ~20% wider, which put the whole curator past a 1024px screen
        # without a line of layout changing. A flat 200 was the one part of that
        # floor answering to nothing, so it is measured through the font too and
        # the field grows with the window instead.
        # The cap keeps a filter box from spanning half a maximised window once
        # it is allowed to grow at all.
        self.search_input.setMinimumWidth(self.fontMetrics().height() * 5)
        self.search_input.setMaximumWidth(self.fontMetrics().height() * 16)
        controls_layout.addWidget(self.search_input, 1)

        controls_layout.addSpacing(16)

        # Three bulk verbs, each with ONE fixed target named in its own label and
        # counted live by _refresh_bulk_labels. Nothing here changes meaning with
        # the selection, so no tooltip is needed to disambiguate — and the
        # "Exclude highlighted" verb is the include/exclude key (S by default),
        # which is on the hint line.
        self.select_all_button = ModernButton(variant="secondary")
        self.select_all_button.clicked.connect(self._select_all)
        controls_layout.addWidget(self.select_all_button)

        self.deselect_all_button = ModernButton(variant="secondary")
        self.deselect_all_button.clicked.connect(self._deselect_all)
        controls_layout.addWidget(self.deselect_all_button)

        self.include_highlighted_button = ModernButton(variant="secondary")
        self.include_highlighted_button.clicked.connect(self._include_highlighted)
        controls_layout.addWidget(self.include_highlighted_button)

        # Stage rows for the local known/ignore list, or take the mark back off
        # them. Acts on the highlighted rows, or the current row when nothing is
        # highlighted — deliberately NOT all visible rows, to avoid ignoring the
        # whole list by accident.
        #
        # This is the one verb in the row that changes meaning with the
        # selection, and it has to: an undo the user cannot see is not an undo.
        # _refresh_known_button re-derives the label and tooltip on every
        # selection change, so the button always names the click it is about to
        # perform instead of leaving the user to infer it.
        self.add_known_button = ModernButton(variant="secondary")
        self.add_known_button.clicked.connect(self._on_add_to_known)
        # The width is pinned to the wider of the two faces, measured through the
        # rendered button. This row IS the dialog's width floor (see the search
        # field above), so a label that flips must not reflow the toolbar under
        # the user's cursor halfway through a review.
        widest = 0
        for label in self._known_button_labels():
            self.add_known_button.setText(label)
            widest = max(widest, self.add_known_button.sizeHint().width())
        self.add_known_button.setMinimumWidth(widest)
        # The table does not exist yet — this row is built before
        # _build_left_pane — so the real label comes from the _refresh_summary in
        # the constructor tail. Seed the add face rather than leaving whichever
        # one the measuring loop set last.
        self.add_known_button.setText(self._known_button_labels()[0])
        # Nowhere to commit means the verb would silently stage marks that can
        # never be written, so it is a dead control rather than a lie.
        self.add_known_button.setEnabled(self._commit_known_callback is not None)
        controls_layout.addWidget(self.add_known_button)

        controls_layout.addStretch()
        return controls_layout

    def _build_left_pane(self) -> QWidget:
        """Build the left pane: the word table and the key hints beneath it."""
        container = QWidget()
        vbox = QVBoxLayout(container)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(SPACING.sm)

        # Table
        self.table = _WordTable()
        self.table.setColumnCount(12)
        # Coalesced: one populate resizes every content-sized column in turn.
        self._prose_timer = QTimer(self)
        self._prose_timer.setSingleShot(True)
        self._prose_timer.setInterval(0)
        self._prose_timer.timeout.connect(self._fit_prose_columns)
        self.table.view_resized.connect(self._prose_timer.start)
        self.table.setHorizontalHeaderLabels(
            [
                "",
                self.tr("Word (mined)"),
                self.tr("Form in text"),
                self.tr("Reading"),
                self.tr("Sentence"),
                self.tr("Freq. Rank"),
                self.tr("Occurrences"),
                self.tr("Unknowns in line"),
                self.tr("Sentence length"),
                self.tr("Translation"),
                self.tr("Audio"),
                self.tr("Position"),
            ]
        )
        # Occurrences and the Sentences picker count different things, and a user
        # who reads the first as "example sentences I can pick" reports the gap as
        # a bug. Occurrences counts every appearance, including several on one
        # line; the picker offers one option per line, minus the lines whose
        # inflection would change the card's Word.
        occurrences_header = self.table.horizontalHeaderItem(6)
        if occurrences_header is not None:
            occurrences_header.setToolTip(
                self.tr(
                    "How many times this word appears in the text being mined.\n\n"
                    "The “Sentences” picker usually lists fewer: one option per line, "
                    "and only lines whose form matches the card’s Word."
                )
            )
        # The two sentence signals. They are columns rather than filters
        # deliberately: the i+1 and sentence-length filters answer the same
        # questions by DROPPING words, and sorting keeps every word minable.
        unknowns_header = self.table.horizontalHeaderItem(7)
        if unknowns_header is not None:
            unknowns_header.setToolTip(
                self.tr(
                    "How many words you do not know yet appear on this word’s own "
                    "line.\n\n"
                    "Sort ascending to put i+1 lines first — the ones whose only "
                    "unknown word is this one. “-” means the line could not be counted."
                )
            )
        length_header = self.table.horizontalHeaderItem(8)
        if length_header is not None:
            length_header.setToolTip(self.tr("Characters in the example sentence. Sort ascending for the shortest."))
        translation_header = self.table.horizontalHeaderItem(TRANSLATION_COLUMN)
        if translation_header is not None:
            translation_header.setToolTip(
                self.tr(
                    "The secondary-language subtitle line for this sentence. It follows a sentence pick or a +line."
                )
            )
        audio_header = self.table.horizontalHeaderItem(AUDIO_COLUMN)
        if audio_header is not None:
            audio_header.setToolTip(
                self.tr(
                    "Whether your audio sources have pronunciation audio for this word.\n\n"
                    "✓ found, ✗ not found, - not checked yet. Words are checked while this "
                    "window is open, so a word you keep already has its audio ready. The "
                    "check never changes which words you can mine."
                )
            )
        position_header = self.table.horizontalHeaderItem(POSITION_COLUMN)
        if position_header is not None:
            position_header.setToolTip(
                self.tr(
                    "Where this word appears in what you are mining: a timestamp for "
                    "video, a page or chapter for reading.\n\n"
                    "Sort by it to work through a long recording in order — then "
                    "highlight the rows up to where you stopped and include those."
                )
            )

        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self.table.setSortingEnabled(True)

        self._apply_header_resize_modes()
        # Mined content lays out in the mining language's direction (an Arabic
        # sentence is a right-to-left paragraph): the columns that carry
        # content_cell_font. Translation is the second track's language and
        # stays as it is. The style is fixed for this window's life.
        style = self._content_style
        content_cells = ContentCellDelegate(self.table, lambda: style)
        for column in (_FORM_COLUMN, 3, 4):
            self.table.setItemDelegateForColumn(column, content_cells)
        # D5: the Word column shows the text form in grey when it differs.
        self.table.setItemDelegateForColumn(1, _WordFormDelegate(self.table, lambda: style))
        # The Translation column is meaningful only for a run with a second
        # track: forced hidden otherwise, and kept out of the header menu, so
        # an empty column never shows and cannot be "lost" by hiding it. Its
        # visibility is never taken from the saved header state (see
        # _restore_layout_state) -- a run with a track always shows it.
        self._has_translations = bool(self._media_context is not None and self._media_context.secondary_entries)
        self._apply_translation_column_gate()
        self._apply_audio_column_gate()
        header_view = self.table.horizontalHeader()
        if header_view:
            # Columns are the user's to arrange: drag to reorder, right-click to
            # hide the ones this learner never reads. Indices stay LOGICAL, so
            # every item(row, N) below is untouched by either.
            header_view.setSectionsMovable(True)
            header_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            header_view.customContextMenuRequested.connect(self._on_header_context_menu)
            header_view.sectionResized.connect(self._on_section_resized)

        self._apply_data_surface()
        install_copy_rows(self.table)

        self.table.itemChanged.connect(self._on_item_changed)

        # Row-focus wiring — independent of checkbox state. Always connected: the
        # target/position summary exists even on a plain table-only dialog, and
        # _on_row_focus_changed is what keeps it truthful.
        #
        # BOTH signals are needed, and neither implies the other:
        #   * currentCellChanged is the cursor. It fires even when the selection
        #     does not change — including when the cursor is cleared while a
        #     modifier is held, because Qt derives the selection command from
        #     QGuiApplication::keyboardModifiers().
        #   * itemSelectionChanged is the highlight, which the "Include
        #     highlighted (N)" count reads and which can change without the
        #     cursor moving (Ctrl+Click).
        self.table.currentCellChanged.connect(lambda *_: self._on_row_focus_changed())
        self.table.itemSelectionChanged.connect(self._on_row_focus_changed)
        if header_view:
            # Sorting relocates the focused word without changing the selection,
            # so itemSelectionChanged alone would leave a stale "Word N of M".
            header_view.sortIndicatorChanged.connect(lambda *_: self._refresh_summary())

        # Right-click context menu (always present; useful for #43)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_table_context_menu)
        # Double-click opens the sentence editor for that row (no-op without a
        # parser); the checkbox column is excluded, see _on_cell_double_clicked.
        self.table.cellDoubleClicked.connect(self._on_cell_double_clicked)

        # Nothing between the table and the hint line. A detail strip used to sit
        # here restating the focused row's mined form, reading and sentence
        # (decision D45-B); all three are already columns 1, 3 and 4, so it cost
        # ~90px of the one pane the screen is actually for. The untruncated
        # sentence it alone showed stays reachable on the cell's own tooltip,
        # right-click → Copy sentence, and the Sentences pane.
        vbox.addWidget(self.table, 1)
        vbox.addWidget(self._build_key_hints())
        return container

    def _build_key_hints(self) -> QLabel:
        """One quiet line naming the keys this screen answers to."""
        # "visible" is the word the bulk buttons use, because Ctrl+A/Ctrl+D ARE
        # those buttons: _select_all/_deselect_all act on every visible row, not
        # on the focused one. A bare "include/exclude" read as a per-row verb and
        # went outright false once Search narrowed the list. Keep the two in step.
        #
        # One literal tr() per action: pylupdate6 extracts only a literal
        # argument, so the template can never be built or passed through a
        # helper. An unbound action is left out rather than printed keyless.
        pieces: list[str] = []
        if key := self._key_text("curator.toggle_include"):
            pieces.append(tr_format(self.tr("%1 include/exclude"), key))
        # An Anki-deck run's key plays the focused card's own clip.
        if (self._show_player or self._clip_audio is not None) and (key := self._key_text("curator.play_pause")):
            pieces.append(tr_format(self.tr("%1 play/pause"), key))
        if key := self._key_text("curator.mark_known"):
            pieces.append(tr_format(self.tr("%1 mark known"), key))
        if key := self._key_text("curator.include_visible"):
            pieces.append(tr_format(self.tr("%1 include visible"), key))
        if key := self._key_text("curator.exclude_visible"):
            pieces.append(tr_format(self.tr("%1 exclude visible"), key))
        if key := self._key_text("curator.next_word"):
            pieces.append(tr_format(self.tr("%1 next word"), key))
        if key := self._key_text("curator.previous_word"):
            pieces.append(tr_format(self.tr("%1 previous word"), key))
        pieces.append(tr_format(self.tr("%1 confirm"), primary_action_display()))
        self.key_hint_label = QLabel(" · ".join(pieces))
        self.key_hint_label.setObjectName("curator-key-hints")
        self.key_hint_label.setFont(self._make_font(11))
        # Wraps because an unwrapped QLabel demands its full text width as a
        # MINIMUM -- 581px measured for the player variant, and more in a longer
        # locale. Inside a splitter pane that is a hard floor on the pane, which
        # is the same defect that kept the media column at 200px.
        self.key_hint_label.setWordWrap(True)
        return self.key_hint_label

    def _key_text(self, action_id: str) -> str:
        """The key bound to ``action_id`` as the user reads it; "" when unbound."""
        return display_text(self._keys[action_id])

    def showEvent(self, a0: QShowEvent | None) -> None:  # noqa: N802 - Qt override
        """Set the opening split ratios once, against real geometry.

        Not from ``_setup_ui``: a splitter that has never been laid out reports
        zero width, so a ratio computed there divides nothing. First show is
        the earliest moment the numbers mean anything, and doing it once leaves
        every later drag alone.
        """
        super().showEvent(a0)
        if self._split_ratios_applied:
            return
        self._split_ratios_applied = True
        if not self._main_split_restored:
            self._apply_main_split_ratio()
        if not self._side_split_restored:
            self._apply_side_split_ratio()

    def _apply_main_split_ratio(self) -> None:
        """Open the split at the same ratio the stretch factors defend.

        Sized from the splitter's own width rather than from a pair of
        constants: ``setSizes([700, 800])`` described a window this dialog does
        not open at, and its numbers survived nothing. Anything the layout
        cannot honour (a pane's minimum) is clamped by Qt, which is intended.
        """
        if not hasattr(self, "_main_splitter"):
            return
        left, right = _MAIN_SPLIT_STRETCH
        usable = self._main_splitter.width()
        self._main_splitter.setSizes([usable * left // (left + right), usable * right // (left + right)])

    # ------------------------------------------------------------------
    # Remembered window and split positions
    # ------------------------------------------------------------------

    def _restore_layout_state(self) -> None:
        """Re-apply the window size and split positions from the last review.

        The curator is rebuilt for every item in a mining queue, so without
        this a user who widens the video column widens it again per word.

        Order matters: geometry first, because the split blobs are pixel sizes
        and Qt clamps them to the window they land in.
        """
        geometry, main_split, side_split = session_state.load_curator_layout(self._side_key)
        if geometry is not None and self.restoreGeometry(geometry) and not self._is_on_a_live_screen():
            # restoreGeometry relocates a window whose screen is GONE, but not
            # one whose screen merely shrank, so a rect saved on a larger
            # monitor can land entirely off the current one.
            self._apply_default_geometry()
        self._main_split_restored = self._restore_split(getattr(self, "_main_splitter", None), main_split)
        self._side_split_restored = self._restore_split(getattr(self, "_side_splitter", None), side_split)
        # Columns last, and only here: _populate_table has already run, and
        # restoreState re-sorts, which needs real rows to sort.
        columns = session_state.load_curator_columns_for(self.table.columnCount())
        header_view = self.table.horizontalHeader()
        restored = columns is not None and header_view is not None and header_view.restoreState(columns)
        if restored:
            self._apply_header_resize_modes()
        else:
            # D5: no saved arrangement yet, so start from the calmer default;
            # the header menu brings any column back and the choice is saved.
            for column in _DEFAULT_HIDDEN_COLUMNS:
                self.table.setColumnHidden(column, True)
        # Read before the gates run. Without a saved state the table still
        # carries _populate_table's gate hide, so the intent is the D5 default.
        self._pre_gate_hidden = {
            column: self.table.isColumnHidden(column) if restored else column in _DEFAULT_HIDDEN_COLUMNS
            for column in self._gated_columns()
        }
        self._apply_translation_column_gate()
        self._apply_audio_column_gate()
        self._apply_empty_column_gate()

    def _is_on_a_live_screen(self) -> bool:
        """True when the window's centre sits on a screen that exists."""
        return QApplication.screenAt(self.frameGeometry().center()) is not None

    def _fit_toolbar_to_screen(self) -> None:
        """Keep the toolbar whole on a screen narrower than its one row (Z.5).

        The row is this window's width floor. Where the screen has the room it
        stays one row and the window floor follows it. Where it does not (French,
        Indonesian, Russian or Vietnamese on 1024px) the four verbs move onto a
        row of their own under Search; only if even that is wider than the
        screen is the floor capped there, cutting the row's right end.

        Measured after polishing: before the first show the children are
        unstyled and the layout's cached sizes stale (655px against a real 930
        on English), which is how the cap this replaced never fired.
        """
        screen = self.screen() or QApplication.primaryScreen()
        layout = self.layout()
        if screen is None or layout is None:
            return
        available = screen.availableGeometry().width()
        self.ensurePolished()
        if self._layout_floor(layout) > available:
            self._stack_toolbar_verbs()
            if self._layout_floor(layout) > available:
                self.setMinimumWidth(available)

    @staticmethod
    def _layout_floor(layout: QLayout) -> int:
        """The layout's minimum width, re-measured rather than read from its cache.

        ``invalidate`` only, never ``activate``: activating a window's layout
        before the first show sets the window's minimum to the one-row floor and
        grows the window to it, and stacking afterwards lowers the minimum
        without ever shrinking the width back.
        """
        layout.invalidate()
        return layout.totalMinimumSize().width()

    def _stack_toolbar_verbs(self) -> None:
        """Move the four verbs off the Search row onto a row of their own."""
        layout = self.layout()
        if not isinstance(layout, QBoxLayout):
            return
        verbs_row = QHBoxLayout()
        verbs_row.setSpacing(SPACING.sm)
        for button in (
            self.select_all_button,
            self.deselect_all_button,
            self.include_highlighted_button,
            self.add_known_button,
        ):
            self._toolbar_row.removeWidget(button)
            verbs_row.addWidget(button)
        verbs_row.addStretch()
        layout.insertLayout(layout.indexOf(self._toolbar_row) + 1, verbs_row)

    def _apply_default_geometry(self) -> None:
        """Shrink to fit the current screen. Position is left to Qt."""
        self._resize_within_screen(self.width(), self.height())

    def _resize_within_screen(self, width: int, height: int) -> None:
        """Resize, but never to more than the screen can show.

        The curator opened at a flat 1500x760 whatever it was opening on, so a
        1366x768 laptop got a window taller than its own desktop with the
        Confirm button under the taskbar.
        """
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            width = min(width, available.width())
            height = min(height, available.height())
        self.resize(width, height)

    def _restore_split(self, splitter: QSplitter | None, blob: QByteArray | None) -> bool:
        """Restore ``splitter`` from ``blob``; answer whether it took.

        ``restoreState`` carries ``childrenCollapsible`` and the stretch
        factors along with the sizes, so a blob written before those were set
        would quietly undo them -- they are re-applied afterwards, always.

        A restored size below a pane's own minimum is rejected wholesale rather
        than clamped: the point of the blob is a layout the user chose, and a
        half-honoured one is not that. The collapsed Sentences pane is the
        exception, the one pane allowed to collapse: the user chose that too.
        """
        if splitter is None or blob is None:
            return False
        if not splitter.restoreState(blob) or len(splitter.sizes()) != splitter.count():
            self._reassert_split_policy(splitter)
            return False
        for index, size in enumerate(splitter.sizes()):
            pane = splitter.widget(index)
            if pane is None or (size == 0 and pane is getattr(self, "sentence_pane", None)):
                continue
            floor = pane.minimumSizeHint()
            if size < (floor.height() if splitter.orientation() == Qt.Orientation.Vertical else floor.width()):
                self._reassert_split_policy(splitter)
                return False
        self._reassert_split_policy(splitter)
        return True

    def _reassert_split_policy(self, splitter: QSplitter) -> None:
        """Re-apply what ``restoreState`` is allowed to have overwritten."""
        splitter.setChildrenCollapsible(False)
        if splitter is getattr(self, "_main_splitter", None):
            splitter.setStretchFactor(0, _MAIN_SPLIT_STRETCH[0])
            splitter.setStretchFactor(1, _MAIN_SPLIT_STRETCH[1])
            # restoreState carries the handle width too, from before the gutter.
            splitter.setHandleWidth(SPACING.md)
        elif splitter is getattr(self, "_side_splitter", None):
            for index, stretch in enumerate(self._side_stretch):
                splitter.setStretchFactor(index, stretch)

    def done(self, a0: int) -> None:  # noqa: D102 - Qt override, documented below
        # Every exit funnels through QDialog::done -- accept, reject, Esc, the
        # window X and force_reject -- and it runs while the window is still
        # visible, so the geometry read here is the one the user is looking at.
        # `finished` would be too late (it fires after hide) and its connection
        # order is frozen by the teardown contract in __init__.
        #
        # Suppressed rather than trusted: a mining queue item is waiting on
        # this dialog closing, and remembering a splitter position is not worth
        # holding it open for.
        if not self._layout_state_saved:
            self._layout_state_saved = True
            main = getattr(self, "_main_splitter", None)
            side = getattr(self, "_side_splitter", None)
            with contextlib.suppress(Exception):
                session_state.save_curator_layout(
                    self.saveGeometry(),
                    main.saveState() if main is not None else None,
                    side.saveState() if side is not None else None,
                    side_key=self._side_key,
                )
                header_view = self.table.horizontalHeader()
                if header_view:
                    # Save the user's arrangement, not this run's A07 or Audio
                    # gate: a column empty today may hold data next run, and the
                    # next run may mine expression audio.
                    for column, hidden in self._pre_gate_hidden.items():
                        self.table.setColumnHidden(column, hidden)
                    try:
                        session_state.save_curator_columns(header_view.saveState(), self.table.columnCount())
                    finally:
                        self._apply_audio_column_gate()
                        self._apply_empty_column_gate()
        super().done(a0)

    def _apply_header_resize_modes(self) -> None:
        """Pin each column's resize mode.

        Called on build and again after restoring a saved header state:
        ``QHeaderView.saveState()`` carries resize modes, so a blob written by
        an older arrangement could otherwise pin ``Stretch`` onto the wrong
        column. Nothing the user can set is lost by re-pinning -- both modes
        used here ignore a drag anyway.
        """
        header_view = self.table.horizontalHeader()
        if not header_view:
            return
        # The include column normally holds one check indicator and its cell
        # padding, so it is measured from its contents rather than pinned at
        # 40px -- the indicator grows with the platform and with the text
        # scale. It also has to fit the "Known · pending" label a staged row
        # puts there, which is why it is not Fixed: the column widens only
        # while a stage exists and shrinks back when the marks are discarded.
        header_view.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        for column in (
            1,
            2,
            3,
            5,
            6,
            7,
            8,
            AUDIO_COLUMN,
            POSITION_COLUMN,
        ):  # mined form, surface, reading, rank, count, signals, audio, position
            header_view.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        for column in _PROSE_COLUMNS:  # sentence, translation
            header_view.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
        self._fit_prose_columns()

    def _fit_prose_columns(self) -> None:
        """Share what the other columns leave between Sentence and Translation.

        Not Stretch: a stretched section falls to a few characters as soon as
        the table is wider than its view, and a content-sized Translation made
        it wider in every run with a second track.
        """
        header_view = self.table.horizontalHeader()
        viewport = self.table.viewport()
        if header_view is None or viewport is None:
            return
        shown = [column for column in _PROSE_COLUMNS if not header_view.isSectionHidden(column)]
        if not shown:
            return
        others = sum(
            header_view.sectionSize(column) for column in range(header_view.count()) if column not in _PROSE_COLUMNS
        )
        width = max((viewport.width() - others) // len(shown), _PROSE_MIN_WIDTH)
        for column in shown:
            header_view.resizeSection(column, width)

    def _on_section_resized(self, column: int, old: int, new: int) -> None:
        # A prose column going to or from zero was hidden or shown.
        if column not in _PROSE_COLUMNS or not (old and new):
            self._prose_timer.start()

    def _column_menu_actions(self) -> dict[int, QAction]:
        """One checkable action per hideable column, keyed by LOGICAL index.

        Column 0 is deliberately absent: it carries the row's check state and
        its original-word index, so hiding it would leave the dialog with no
        way to include or exclude a word. Factored out of the menu so the
        behaviour is testable without exec'ing one.
        """
        actions: dict[int, QAction] = {}
        for column in range(1, self.table.columnCount()):
            if column == TRANSLATION_COLUMN and not self._has_translations:
                continue
            if column == AUDIO_COLUMN and not self._has_expression_audio:
                continue
            if column in self._empty_columns:
                continue
            header_item = self.table.horizontalHeaderItem(column)
            action = QAction(header_item.text() if header_item is not None else str(column), self)
            action.setCheckable(True)
            action.setChecked(not self.table.isColumnHidden(column))
            action.toggled.connect(partial(self._set_column_shown, column))
            actions[column] = action
        return actions

    def _set_column_shown(self, column: int, shown: bool) -> None:
        self.table.setColumnHidden(column, not shown)

    def _on_header_context_menu(self, pos: QPoint) -> None:
        header_view = self.table.horizontalHeader()
        if not header_view:
            return
        menu = QMenu(self)
        # The actions are parented to the dialog rather than the menu, so a
        # toggle survives the exec that raised it.
        for action in self._column_menu_actions().values():
            menu.addAction(action)
        menu.addSeparator()
        reset = menu.addAction(self.tr("Reset columns"))
        if reset is not None:
            reset.triggered.connect(self._reset_columns)
        menu.exec(header_view.mapToGlobal(pos))

    def _reset_columns(self) -> None:
        """Put the columns back to the first-run arrangement (D5).

        Logical order, every column shown but the D5 defaults, then this run's
        gates. The recovery path for an arrangement the user cannot undo by
        hand: a hidden column has no header section left to right-click.
        """
        header_view = self.table.horizontalHeader()
        for column in range(self.table.columnCount()):
            self.table.setColumnHidden(column, column in _DEFAULT_HIDDEN_COLUMNS)
            if header_view:
                header_view.moveSection(header_view.visualIndex(column), column)
        # The intent _restore_layout_state records for a first run, so the save
        # in done() writes the D5 default rather than this run's gate.
        self._pre_gate_hidden = {column: column in _DEFAULT_HIDDEN_COLUMNS for column in self._gated_columns()}
        self._apply_header_resize_modes()
        self._apply_translation_column_gate()
        self._apply_audio_column_gate()
        self._apply_empty_column_gate()

    def _gated_columns(self) -> tuple[int, ...]:
        """The columns a one-directional gate force-hides this run, whose saved state done() keeps."""
        audio = () if self._has_expression_audio else (AUDIO_COLUMN,)
        return (*self._empty_columns, *audio)

    def _apply_translation_column_gate(self) -> None:
        self.table.setColumnHidden(TRANSLATION_COLUMN, not self._has_translations)

    def _apply_audio_column_gate(self) -> None:
        """Force the Audio column hidden for a run that mines no expression audio.

        One-directional, unlike :meth:`_apply_translation_column_gate`: an
        active Audio column is the user's to hide from the header menu, and
        that choice has to survive the saved header state, so this only ever
        hides. Its own hide is never saved: done() puts back ``_pre_gate_hidden``.
        """
        if not self._has_expression_audio:
            self.table.setColumnHidden(AUDIO_COLUMN, True)

    def _all_empty_columns(self) -> frozenset[int]:
        """The gated data columns whose every cell is empty or "-" (A07)."""
        empty: set[int] = set()
        for column in _EMPTY_GATED_COLUMNS:
            cell_texts = []
            for table_row in range(self.table.rowCount()):
                cell = self.table.item(table_row, column)
                cell_texts.append(cell.text().strip() if cell is not None else "")
            if cell_texts and all(cell_text in ("", "-") for cell_text in cell_texts):
                empty.add(column)
        return frozenset(empty)

    def _apply_empty_column_gate(self) -> None:
        """Force-hide a data column with nothing in it (A07). One-directional, like Audio."""
        for column in self._empty_columns:
            self.table.setColumnHidden(column, True)

    def _build_right_pane(self) -> QWidget:
        """Build the right pane from whichever optional sub-panes are enabled.

        Stacks (top→bottom) the player or page image, the Sentences pane, and
        the definition browser — the Sentences pane always, the others only
        when enabled, so the list is one to three panes long. Always returns a
        container, never a bare sub-pane: the panes are shared widgets
        (``SubtitlePlayerWidget`` is also the subtitle viewer's,
        ``PageImageView`` carries its own minimum), and a wrapper is what lets
        this screen size its own column without reaching into them.

        Stretch and minimum height ride the tuple rather than the position,
        because the composition varies: manga is image + sentences +
        dictionary, and positional factors would hand the dictionary another
        pane's.
        """
        # (name, widget, stretch, minimum height). The names compose the key a
        # saved side-column position is stored under -- see save_curator_layout.
        panes: list[tuple[str, QWidget, int, int]] = []
        row = metric_row_height(self)

        if self._show_player:
            # The audio clip strip rides WITH the player rather than beside it:
            # it edits the clip the player previews, and a splitter pane of its
            # own would give a collapsed one-line disclosure a draggable handle
            # and a share of the column. Wrapping also keeps the pane named
            # "player", so every side-split layout saved before this feature
            # existed still restores (see _side_key below).
            #
            # _build_player_pane is the SOLE construction site and is what sets
            # self.player_widget — hence pane first, stretch read off it after.
            # Building a player here too left a second one parented to the
            # dialog with no layout: Qt painted it at (0, 0) over the header and
            # _stop_player, which releases only self.player_widget, left its mpv
            # core decoding after the dialog was gone.
            pane = self._build_player_pane()
            # Stretch 3: the frame is the reason this column exists, and its
            # own 16:9 floor keeps it honest when the window is short. With no
            # video surface (preview off) the pane is transport controls and a
            # one-line notice, so it must not keep hogging the column — but the
            # pane STAYS, and so does _side_key, which is what lets every saved
            # splitter layout restore unchanged either way.
            # getattr: tests substitute a bare QWidget for the player, and a
            # stub with no surface to report should keep the normal layout.
            stretch = 3 if getattr(self.player_widget, "video_surface_available", True) else 1
            panes.append(("player", pane, stretch, 0))

        if self._show_image:
            # Mutually exclusive with the player in practice (manga has no
            # video), but the panes-list pattern composes either way.
            self.page_image_view = PageImageView()
            self.page_image_view.set_crop_preview(bool(self._media_context and self._media_context.crop_manga_to_text))
            image_pane: QWidget = self.page_image_view
            if self._clip_audio is not None:
                # Same pane name either way, so _side_key and every saved
                # splitter layout stay put.
                image_pane = QWidget()
                image_box = QVBoxLayout(image_pane)
                image_box.setContentsMargins(0, 0, 0, 0)
                image_box.setSpacing(SPACING.xs)
                image_box.addWidget(self.page_image_view, 1)
                self.play_clip_button = ModernButton(self.tr("Play card audio"), variant="ghost")
                self.play_clip_button.setToolTip(self.tr("Play this card's own sentence audio from the deck."))
                self.play_clip_button.setEnabled(False)
                # A click must not take focus from the table: every key but
                # confirm is scoped to it, so a focused button would leave them
                # dead. The play/pause key plays the clip, and the hint line names it.
                self.play_clip_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                self.play_clip_button.clicked.connect(self._play_focused_clip)
                play_row = QHBoxLayout()
                play_row.addWidget(self.play_clip_button)
                play_row.addStretch(1)
                image_box.addLayout(play_row)
            panes.append(("image", image_pane, 3, 0))

        # Always, not only when some word has alternatives: the pane's top is
        # where a word's sentence reads in full (the table cell cuts it at 47
        # characters), merged lines and edits included. Stretch 0: extra height
        # belongs to the frame and the definition. The minimum is the title and
        # two lines of sentence, each measured on its own label: the sentence
        # is in the content face, whose lines run taller than the interface
        # rows `row` measures. The run that has candidates opens three list
        # rows taller (see _apply_side_split_ratio). The one pane that
        # collapses: the column can do without it, never without the others.
        sentence_pane = self._build_sentence_pane()
        sentence_minimum = (
            self.sentence_pane_label.sizeHint().height()
            + SPACING.xs
            + 2 * self.chosen_sentence_label.fontMetrics().lineSpacing()
        )
        opening = sentence_minimum + (3 * row if self._has_candidates else 0)
        if self._has_candidates:
            # The explicit minimum REPLACES the pane's layout minimum, so it
            # has to count the list too: without it a short window crushed the
            # list to one row or a sliver, and the second sentence could not
            # be reached at all (a 1366x768 laptop).
            sentence_minimum += SPACING.xs + self._two_candidate_rows()
        self._sentence_pane_opening = max(opening, sentence_minimum)
        panes.append(("sentences", sentence_pane, 0, sentence_minimum))

        if self._show_dict:
            self.definition_view = QTextBrowser()
            self.definition_view.setObjectName("curator-definition")
            self.definition_view.setReadOnly(True)
            self.definition_view.setOpenExternalLinks(False)
            # F-10: the pane's own links pick a dictionary; nothing in it navigates.
            self.definition_view.setOpenLinks(False)
            self.definition_view.anchorClicked.connect(self._on_definition_anchor)
            # Glossary markup is authored for a browser; Qt's rich-text engine
            # implements a small CSS subset, so the card's stylesheet is inert here
            # and the pane rendered raw. See services/dictionary/preview_html.py for
            # what Qt does and does not support. Must precede every setHtml().
            document = self.definition_view.document()
            if document is not None:
                document.setDefaultStyleSheet(PREVIEW_CSS)
                # The inset is the text's, not the frame's: padding on the view
                # moved its scroll bar in from the edge along with the text.
                document.setDocumentMargin(SPACING.sm)
            panes.append(("dict", self.definition_view, 2, 4 * row))

        self._side_key = "+".join(name for name, _, _, _ in panes)

        container = QWidget()
        vbox = QVBoxLayout(container)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        if len(panes) == 1:
            vbox.addWidget(panes[0][1])
            return container

        self._side_splitter = QSplitter(Qt.Orientation.Vertical)
        self._side_stretch = [stretch for _, _, stretch, _ in panes]
        for index, (name, widget, stretch, minimum) in enumerate(panes):
            if minimum:
                widget.setMinimumHeight(minimum)
            self._side_splitter.addWidget(widget)
            self._side_splitter.setStretchFactor(index, stretch)
            # Stated for every pane, not only the one that collapses: an unset
            # pane does follow setChildrenCollapsible(False) below, but
            # isCollapsible() still reports it True.
            self._side_splitter.setCollapsible(index, name == "sentences")
        self._side_splitter.setChildrenCollapsible(False)
        # The column scrolls rather than squeezing a pane below its floor: on a
        # window shorter than the floors together (Zoom 125% on a 768px screen,
        # a 1080p laptop at 150%) Qt otherwise shrank the video and crushed the
        # sentence list over its own handle. The splitter fills the viewport
        # whenever it fits, so the handles behave as before; the scroll area
        # asks for the column's full width, so the width floor survives.
        scroll = VerticalScrollArea()
        scroll.setObjectName("curator-side-scroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Every curator key but confirm is scoped to the panes; a focusable
        # scroller would take arrow keys and Space for itself.
        scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        scroll.setWidget(self._side_splitter)
        if viewport := scroll.viewport():
            # Named so the stylesheet can stop it painting the window-background
            # colour inside the surface-coloured dialog.
            viewport.setObjectName("curator-side-scroll-viewport")
        self._side_scroll = scroll
        vbox.addWidget(scroll)
        return container

    def _two_candidate_rows(self) -> int:
        """The candidate list's height at two rows: the least that still offers a choice.

        Measured on a probe row in the content font the real rows get, through
        the list's own delegate and sheet, then removed. Signals are blocked so
        the probe can never read as a pick.
        """
        self.sentence_list.ensurePolished()
        self.sentence_list.blockSignals(True)
        try:
            probe = QListWidgetItem("x")
            probe.setFont(content_cell_font(self._content_style))
            self.sentence_list.addItem(probe)
            row = self.sentence_list.sizeHintForRow(0)
            self.sentence_list.clear()
        finally:
            self.sentence_list.blockSignals(False)
        return 2 * row + 2 * self.sentence_list.frameWidth()

    def _apply_side_split_ratio(self) -> None:
        """Open the side column at the ratio its stretch factors defend.

        Stretch factors govern a *resize*; the first frame comes from each
        pane's own sizeHint, and a ``QListWidget`` asks for more than the video
        frame it sits under. So the opening sizes are stated: a stretch-0 pane
        opens at its minimum (the Sentences pane at its own opening height,
        which leaves room for the candidate list in a run that has one) and
        the rest share what is left by weight.
        """
        if not hasattr(self, "_side_splitter"):
            return
        fixed: dict[int, int] = {}
        for index, stretch in enumerate(self._side_stretch):
            pane = self._side_splitter.widget(index)
            if stretch == 0 and pane is not None:
                fixed[index] = self._sentence_pane_opening if pane is self.sentence_pane else pane.minimumHeight()
        weights = sum(self._side_stretch)
        spare = max(self._side_splitter.height() - sum(fixed.values()), 0)
        self._side_splitter.setSizes(
            [
                fixed.get(index, spare * stretch // weights if weights else 0)
                for index, stretch in enumerate(self._side_stretch)
            ]
        )

    def _build_player_pane(self) -> QWidget:
        """Build the player pane: the video frame plus the audio clip strip.

        The strip is one row — a slider and a play button — and stays open: it
        is small enough that a disclosure only cost a click and hid it.
        """
        self.player_widget = self._create_player_widget()
        # Last-resort release: `finished -> _stop_player` covers every path the
        # user can take, but not a dialog deleted without ever finishing (a tab
        # destroyed outside the shutdown flow) nor an `__init__` that raises
        # after this line. Either leaves a live mpv core whose event thread
        # keeps firing observe_property callbacks into a dead widget.
        #
        # SAFETY CONSTRAINT — the handler must stay Qt-free. By the time
        # `destroyed` is emitted, ~QWidget has ALREADY deleted the children, so
        # a Qt call on the player here is a call on a deleted C++ object. It is
        # safe only because `release()`/`_teardown_player` touches no Qt on this
        # path: the GL render context was already freed by the
        # `aboutToBeDestroyed` net in mpv_video_widget (so `detach()` early-
        # returns instead of calling makeCurrent), and `terminate_mpv_player` is
        # pure python-mpv. Keep it that way; do not grow this into a teardown.
        #
        # The closure captures the WIDGET's own bound method, never `self` — a
        # lambda holding the dialog would keep the object it is meant to be
        # cleaning up after alive. `release()` is idempotent, so a normal
        # `finished` release makes this a free no-op.
        #
        # getattr for the same reason the stretch factor above uses it: tests
        # substitute a bare QWidget for the player. It also keeps the handler
        # total — an exception raised out of a `destroyed` slot reaches the app
        # excepthook mid-destruction, which is strictly worse than the leak.
        release = getattr(self.player_widget, "release", None)
        if release is not None:
            self.destroyed.connect(lambda *_: release())
        self.clip_editor = AudioClipEditor()
        self.clip_editor.clip_changed.connect(self._on_clip_changed)
        self.clip_editor.clip_reset.connect(self._on_clip_reset)
        self.clip_editor.play_requested.connect(self._on_clip_play_requested)
        self.clip_editor.stop_requested.connect(self._on_clip_stop_requested)
        self.clip_editor.start_here_requested.connect(lambda: self._set_clip_edge_at_playhead(out=False))
        self.clip_editor.end_here_requested.connect(lambda: self._set_clip_edge_at_playhead(out=True))
        # The player owns the stop: it fires range_finished when the clip ends
        # AND when anything else takes playback over, so the button cannot be
        # left showing "playing" after a Space press moved the user elsewhere.
        # getattr for the same reason the stretch factor above uses it: tests
        # substitute a bare QWidget for the player.
        range_finished = getattr(self.player_widget, "range_finished", None)
        if range_finished is not None:
            range_finished.connect(lambda: self.clip_editor.set_playing(False))
        # Without libmpv there is nothing to play and no playhead to read; the
        # slider still trims. getattr for the same bare-QWidget test stubs.
        if not getattr(self.player_widget, "backend_available", True):
            for button in (
                self.clip_editor.play_button,
                self.clip_editor.start_here_button,
                self.clip_editor.end_here_button,
            ):
                button.setEnabled(False)
        # Nothing focused yet; the first row-focus seeds it.
        self.clip_editor.clear_word()

        # Named because the Space play/pause shortcut hangs off THIS container,
        # not off self.player_widget: the clip strip and the expansion buttons
        # below are the player's siblings, so a shortcut scoped to the player
        # never reached them and a focused button ate Space instead (#120).
        self.player_pane = QWidget()
        container = self.player_pane
        vbox = QVBoxLayout(container)
        vbox.setContentsMargins(0, 0, 0, 0)
        # xxs, not xs: on a 768px screen this pane's rows are what left the
        # sentence list and the dictionary at their floors.
        vbox.setSpacing(SPACING.xxs)
        vbox.addWidget(self.player_widget, 1)
        vbox.addWidget(self.clip_editor)
        # The line expansion and the frame pick share ONE row: each used to have
        # its own, and the second row was the height a 768px screen did not
        # have. The cost is width: the row is this pane's width floor (a
        # button row's width is a hard floor on a splitter pane), about 380px,
        # and about 600 while both Reset buttons show.
        actions_row = QHBoxLayout()
        actions_row.setContentsMargins(0, 0, 0, 0)
        actions_row.setSpacing(SPACING.xs)
        # Prev/next subtitle-line expansion (Issue #120). Inside this pane on
        # purpose: a new top-level pane would change _side_key and orphan every
        # saved splitter layout. Entry-less contexts (manga, reading) never
        # build these buttons.
        if self._media_context is not None and self._media_context.subtitle_entries:
            self.expand_prev_button = ModernButton(self.tr("+ Previous line"), variant="ghost")
            self.expand_next_button = ModernButton(self.tr("+ Next line"), variant="ghost")
            self.expand_reset_button = ModernButton(self.tr("Reset lines"), variant="ghost")
            self.expand_prev_button.setToolTip(
                tr_format(
                    self.tr(
                        "Merge the previous subtitle line into this word's sentence and media clip. "
                        "Disabled when there is no earlier line or the combined clip would exceed %1 seconds."
                    ),
                    int(MAX_CLIP_SECONDS),
                )
            )
            self.expand_next_button.setToolTip(
                tr_format(
                    self.tr(
                        "Merge the next subtitle line into this word's sentence and media clip. "
                        "Disabled when there is no later line or the combined clip would exceed %1 seconds."
                    ),
                    int(MAX_CLIP_SECONDS),
                )
            )
            self.expand_reset_button.setToolTip(
                self.tr("Restore this word's original single-line sentence and clip window.")
            )
            self.expand_prev_button.clicked.connect(lambda: self._on_expand_line(-1))
            self.expand_next_button.clicked.connect(lambda: self._on_expand_line(1))
            self.expand_reset_button.clicked.connect(self._on_expand_reset)
            for expand_button in (self.expand_prev_button, self.expand_next_button, self.expand_reset_button):
                expand_button.setEnabled(False)
                actions_row.addWidget(expand_button)
            self.expand_reset_button.hide()  # A08: shown only while there is an expansion to undo
        # Screenshot frame pick. Gated on an actual picture — an animated
        # screenshot's window comes from the audio clip, and a preview-disabled
        # (audio-only) player has no frame to grab.
        surface = getattr(self.player_widget, "video_surface_available", True)
        animated = self._media_context is not None and self._media_context.screenshot_animated
        if self._show_player and surface and not animated:
            if actions_row.count():
                # Two groups, not five peers: the gap says which reset is whose.
                actions_row.addSpacing(SPACING.md)
            self.use_frame_button = ModernButton(self.tr("Use current frame"), variant="ghost")
            self.frame_reset_button = ModernButton(self.tr("Reset frame"), variant="ghost")
            self.use_frame_button.setToolTip(
                self.tr(
                    "Take this word's screenshot from the frame the player is showing, "
                    "instead of the configured offset from the line's start."
                )
            )
            self.frame_reset_button.setToolTip(self.tr("Restore this word's default screenshot frame."))
            self.use_frame_button.clicked.connect(self._on_use_current_frame)
            self.frame_reset_button.clicked.connect(self._on_frame_reset)
            for frame_button in (self.use_frame_button, self.frame_reset_button):
                frame_button.setEnabled(False)
                actions_row.addWidget(frame_button)
            self.frame_reset_button.hide()  # A08: shown only while a frame is picked
        if actions_row.count():
            actions_row.addStretch(1)
            vbox.addLayout(actions_row)
        return container

    # ------------------------------------------------------------------
    # Audio clip strip
    # ------------------------------------------------------------------

    def _seed_clip_editor(self, word: TokenizedWord | None, idx: int | None) -> None:
        """Point the audio clip strip at ``word`` (or nothing when None)."""
        if not hasattr(self, "clip_editor"):
            return
        self._clip_index = idx
        if word is None or idx is None:
            self.clip_editor.clear_word()
            return
        assert self._media_context is not None  # the strip exists only with one
        start, end = word.start_time, word.end_time
        window = self._expanded_window(word, idx)
        if window is not None:
            # Line expansion active: the strip edits the merged window.
            start, end = window.start, window.end
        self.clip_editor.set_word(
            start,
            end,
            self._media_context.audio_padding,
            self._clip_overrides.get(idx),
        )

    def _on_clip_changed(self, start: float, end: float) -> None:
        if self._clip_index is not None:
            self._clip_overrides[self._clip_index] = (start, end)

    def _on_clip_reset(self) -> None:
        if self._clip_index is not None:
            self._clip_overrides.pop(self._clip_index, None)

    def _on_clip_play_requested(self, start: float, end: float) -> None:
        if not self._show_player or not hasattr(self, "player_widget"):
            return
        if not self._chosen_episode_displayed():
            # Season curation: the source swap for the chosen episode is still
            # in flight — playing now would audition this clip window against
            # the previous episode's video.
            self.clip_editor.set_playing(False)
            return
        self.clip_editor.set_playing(True)
        self.player_widget.play_range(start, end)

    def _on_clip_stop_requested(self) -> None:
        if self._show_player and hasattr(self, "player_widget"):
            self.player_widget.pause()  # cancels the range, which resets the button

    def _set_clip_edge_at_playhead(self, *, out: bool) -> None:
        """Put the focused word's clip start (or, with ``out``, its end) at the playhead.

        The strip's start-here/end-here buttons and their keys. The edit goes
        through clip_changed -> _on_clip_changed like a drag, so it lands in
        _clip_overrides with no channel of its own.

        Never pauses, unlike the frame pick: an end is set while listening, and
        the press must not stop the line the user is timing it against. The
        player's ``current_seconds`` is mpv's own position, read now, not the
        last slider tick.
        """
        word, idx = self._pending_word, self._pending_index
        if word is None or idx is None or not hasattr(self, "clip_editor") or not hasattr(self, "player_widget"):
            return
        if not self.clip_editor.start_here_button.isEnabled():
            # The keys are gated as the clicks are: no playhead without libmpv.
            return
        if idx != self._clip_index:
            # Inside the row-focus debounce: the strip (whose clip_changed
            # writes to _clip_index) and the playhead still belong to the word
            # the cursor left.
            return
        if not self._chosen_episode_displayed():
            # Season curation: the source swap for the chosen episode is still
            # in flight, so the playhead is in the PREVIOUS one.
            return
        self.clip_editor.set_edge(float(self.player_widget.current_seconds), out=out)

    def _reset_clip(self) -> None:
        """The reset-clip key: the slider's double-click, for the focused word only.

        clip_reset drops _clip_index's override, which inside the row-focus
        debounce is still the word the cursor left.
        """
        if self._clip_index == self._pending_index:
            self.clip_editor.reset()

    # ------------------------------------------------------------------
    # Prev/next subtitle-line expansion (Issue #120)
    # ------------------------------------------------------------------

    def _expansion_entries(self, chosen: TokenizedWord) -> tuple[list[tuple[float, float, str]], float] | None:
        """``(cue entries, offset)`` for the chosen variant's episode, or None.

        Season curation: a variant from another episode resolves through
        ``_media_ctx_cache``; a miss (the context swap is still in flight)
        disables the buttons until ``_apply_media_context`` lands and
        refreshes them.
        """
        ctx = self._media_context
        if ctx is None:
            return None
        video = chosen.video_file or ctx.video_file
        active = ctx if video is None or ctx.video_file == video else self._media_ctx_cache.get(video)
        if active is None or not active.subtitle_entries:
            return None
        return active.subtitle_entries, active.offset

    def _expanded_window(self, chosen: TokenizedWord, idx: int | None) -> MergedLineWindow | None:
        """``idx``'s active expansion as a VIDEO-timeline window, or None when
        inactive or unresolvable (no entries yet, cue unmatched)."""
        if idx is None:
            return None
        expansion = self._line_expansions.get(idx, (0, 0))
        if expansion == (0, 0):
            return None
        resolved = self._expansion_entries(chosen)
        if resolved is None:
            return None
        entries, offset = resolved
        cue = find_cue_index(entries, chosen.start_time, chosen.sentence, offset=offset)
        if cue is None:
            return None
        window = merge_cue_window(entries, cue, *expansion)
        # Entries are raw-timeline (the context parser zeroes the offset);
        # word timings are raw+offset, with the same max(0, ...) clamp.
        return MergedLineWindow(
            start=max(0.0, window.start + offset),
            end=max(0.0, window.end + offset),
            text=window.text,
            prefix_len=window.prefix_len,
        )

    def _restamp_auto_expansion(self, chosen: TokenizedWord, idx: int) -> None:
        """Re-derive the automatic cue merge for a freshly picked sentence.

        The pick moved the word to another cue, so the run's stamp died with it
        (``_swap_word_to_line`` clears the intent). Re-running the same pure
        rule here is what keeps a picked sentence as complete as the default
        one; with the setting off there is nothing to re-derive.
        """
        ctx = self._media_context
        if ctx is None or ctx.auto_merge_rules is None:
            return
        self._unstamped_picks.discard(idx)
        resolved = self._expansion_entries(chosen)
        if resolved is None:
            if chosen.video_file is not None and chosen.video_file not in self._media_ctx_cache:
                self._unstamped_picks.add(idx)
            return
        entries, offset = resolved
        cue = find_cue_index(entries, chosen.start_time, chosen.sentence, offset=offset)
        if cue is None:
            return
        expansion = auto_line_expansion(
            entries,
            cue,
            ctx.auto_merge_rules,
            max_seconds=merge_budget_seconds(ctx.audio_padding),
        )
        if expansion != (0, 0):
            self._line_expansions[idx] = expansion

    def _on_expand_line(self, direction: int) -> None:
        word, idx = self._pending_word, self._pending_index
        if word is None or idx is None:
            return
        chosen = self._chosen.get(idx, word)
        self._unstamped_picks.discard(idx)
        prev_count, next_count = self._line_expansions.get(idx, (0, 0))
        if direction < 0:
            prev_count += 1
        else:
            next_count += 1
        self._line_expansions[idx] = (prev_count, next_count)
        self._apply_expansion(chosen, idx, snap=direction < 0)

    def _on_expand_reset(self) -> None:
        word, idx = self._pending_word, self._pending_index
        if word is None or idx is None:
            return
        self._unstamped_picks.discard(idx)
        self._line_expansions.pop(idx, None)
        self._apply_expansion(self._chosen.get(idx, word), idx, snap=True)

    def _apply_expansion(self, chosen: TokenizedWord, idx: int, *, snap: bool) -> None:
        """Shared add/reset tail: drop the stale clip override (the
        sentence-pick precedent — it was measured against the old window),
        reseed the strip, repaint the sentence cell, refresh button states,
        and optionally snap the preview to the (new) start."""
        self._clip_overrides.pop(idx, None)
        # The shown text changes under a sentence edit; +line is disabled while
        # one exists (see _refresh_expansion_buttons), so this is the Reset path.
        self._sentence_edits.pop(idx, None)
        self._seed_clip_editor(chosen, idx)
        self._apply_pick_to_row(idx, self._shown_line(idx))
        self._refresh_expansion_buttons()
        if snap:
            window = self._expanded_window(chosen, idx)
            start = window.start if window is not None else chosen.start_time
            video = chosen.video_file
            frame = self._screenshot_instant(chosen, idx, window)
            # Defer: clicked handlers run mid-event — see _on_candidate_chosen.
            QTimer.singleShot(0, lambda: self._preview_scene(start, video, frame_time=frame))

    def _refresh_expansion_buttons(self) -> None:
        """Recompute the three expansion buttons' enabled states.

        A direction disables when no cue exists that way or when the would-be
        merged window plus audio padding would exceed the clip strip's
        MAX_CLIP_SECONDS — the single guardrail against merging across a long
        cue gap. Enforced only here, at stamp time: the processor materializes
        the stamped counts verbatim, so what the preview promised is what the
        card gets. Reset shows only while this word has an expansion: a visible
        reset means an edit is in effect (A08).
        """
        if not hasattr(self, "expand_prev_button"):
            return
        word, idx = self._pending_word, self._pending_index
        prev_ok = next_ok = reset_ok = False
        if word is not None and idx is not None and self._media_context is not None:
            reset_ok = self._line_expansions.get(idx, (0, 0)) != (0, 0)
            chosen = self._chosen.get(idx, word)
            resolved = self._expansion_entries(chosen)
            if resolved is not None:
                entries, offset = resolved
                cue = find_cue_index(entries, chosen.start_time, chosen.sentence, offset=offset)
                if cue is not None:
                    prev_count, next_count = self._line_expansions.get(idx, (0, 0))
                    padding = self._media_context.audio_padding
                    budget = merge_budget_seconds(padding)
                    if cue - (prev_count + 1) >= 0:
                        window = merge_cue_window(entries, cue, prev_count + 1, next_count)
                        prev_ok = window.end - window.start <= budget
                    if cue + next_count + 1 < len(entries):
                        window = merge_cue_window(entries, cue, prev_count, next_count + 1)
                        next_ok = window.end - window.start <= budget
        if idx is not None and idx in self._sentence_edits:
            # An edit is written against the shown text; merging a neighbour
            # would leave the card saying one thing and the clip another.
            prev_ok = next_ok = False
        self.expand_prev_button.setEnabled(prev_ok)
        self.expand_next_button.setEnabled(next_ok)
        self.expand_reset_button.setEnabled(reset_ok)
        self.expand_reset_button.setVisible(reset_ok)

    # ------------------------------------------------------------------
    # Screenshot frame pick
    # ------------------------------------------------------------------

    def _on_use_current_frame(self) -> None:
        """Stamp the frame the player is showing as this word's screenshot frame."""
        word, idx = self._pending_word, self._pending_index
        if word is None or idx is None or not hasattr(self, "player_widget"):
            return
        if not self._chosen_episode_displayed():
            # Season curation: the source swap for the chosen episode is still
            # in flight, so the frame on screen belongs to the PREVIOUS one.
            return
        # Pause BEFORE reading, never after: the stamped instant has to be the
        # frame that stays on screen, or the only confirmation the user gets is
        # of a frame the picture has already left behind. Picking out of a
        # running playback is the normal gesture, and a reaction-time frame or
        # two is then correctable with the player's frame steppers.
        self.player_widget.pause()
        self._screenshot_overrides[idx] = max(0.0, float(self.player_widget.current_seconds))
        self._refresh_frame_buttons()

    def _on_frame_reset(self) -> None:
        word, idx = self._pending_word, self._pending_index
        if word is None or idx is None:
            return
        self._screenshot_overrides.pop(idx, None)
        self._refresh_frame_buttons()
        # The word is unpicked again, so the preview has to move back to its
        # computed frame or the pane shows one thing and the card gets another.
        # Deferred for the reason _on_candidate_chosen documents: this runs
        # inside a clicked handler, where an in-event seek does not reliably
        # present the new frame.
        chosen = self._chosen.get(idx, word)
        window = self._expanded_window(chosen, idx)
        start = chosen.start_time if window is None else window.start
        video = chosen.video_file
        frame = self._screenshot_instant(chosen, idx, window)
        QTimer.singleShot(0, lambda: self._preview_scene(start, video, frame_time=frame))

    def _refresh_frame_buttons(self) -> None:
        """Recompute the frame buttons' enabled states and the reset tooltip.

        Picking needs a focused word whose own episode is the one on screen;
        resetting needs a live override — the same "a visible reset means an
        edit is in effect (A08)" convention the expansion row uses. The tooltip names
        the stamped second, the only visible confirmation the click landed.
        """
        if not hasattr(self, "use_frame_button"):
            return
        word, idx = self._pending_word, self._pending_index
        picked = None if idx is None else self._screenshot_overrides.get(idx)
        self.use_frame_button.setEnabled(word is not None and idx is not None and self._chosen_episode_displayed())
        self.frame_reset_button.setEnabled(picked is not None)
        self.frame_reset_button.setVisible(picked is not None)
        self.frame_reset_button.setToolTip(
            self.tr("Restore this word's default screenshot frame.")
            if picked is None
            else tr_format(self.tr("Restore this word's default screenshot frame (now %1 s)."), f"{picked:.2f}")
        )

    def _screenshot_instant(self, chosen: TokenizedWord, idx: int | None, window: MergedLineWindow | None) -> float:
        """The second the card's screenshot will be grabbed at, for the preview.

        The preview used to park on the line's start while extraction grabbed
        ``screenshot_offset`` seconds later, so the frame on screen and the frame
        on the card were never the same picture. Both branches route through
        ``media_extractor.resolve_screenshot_time`` — the extraction phase's own
        resolver — rather than restating the rule here, and the merged window is
        what is measured when a line expansion is active, because
        ``expand_word_lines`` rewrites the word's timings to that window before
        extraction ever sees it.
        """
        ctx = self._media_context
        if ctx is None:
            return chosen.start_time
        start = chosen.start_time if window is None else window.start
        end = chosen.end_time if window is None else window.end
        picked = None if idx is None else self._screenshot_overrides.get(idx)
        stamped = chosen if picked is None else dataclasses.replace(chosen, screenshot_override=picked)
        return resolve_screenshot_time(stamped, start, max(0.0, end - start), ctx.screenshot_offset)

    def _build_sentence_pane(self) -> QWidget:
        """Build the "Sentences" pane: title, the chosen sentence, candidate list.

        The chosen sentence is the focused word's, in full: what its card will
        carry, widened by any line expansion and replaced by any edit (see
        :meth:`_refresh_chosen_sentence`). The list below it is repopulated on
        row focus with the focused word's candidate sentences and shows only
        for a word that has two or more; selecting one rewrites which
        sentence/scene gets mined.

        The title carries the option count because the list is unbounded and
        scrolls: without it, a word offering 30 lines looks like it offers the
        five that happen to fit the pane.
        """
        # Named because the player keys hang off THIS container: one
        # install covers the list, and the pane exists whenever the side
        # column does (see _install_pane_keys).
        self.sentence_pane = QWidget()
        container = self.sentence_pane
        vbox = QVBoxLayout(container)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(SPACING.xs)

        self.sentence_pane_label = QLabel(self.tr("Sentences"))
        self.sentence_pane_label.setFont(self._make_font(12, QFont.Weight.Medium))
        vbox.addWidget(self.sentence_pane_label)

        # Plain text: a subtitle line is data, and "<i>" in one must print as
        # typed. No focus, ever: every curator key but confirm is scoped to the
        # table. Content face and direction, as the list rows below have --
        # but through apply_content_font, not setFont: on a widget the app
        # sheet's QWidget font rule beats setFont, which only item fonts escape.
        self.chosen_sentence_label = QLabel()
        self.chosen_sentence_label.setTextFormat(Qt.TextFormat.PlainText)
        self.chosen_sentence_label.setWordWrap(True)
        self.chosen_sentence_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.chosen_sentence_label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        apply_content_font(self.chosen_sentence_label, self._content_style, role=JAPANESE_BODY)
        vbox.addWidget(self.chosen_sentence_label)

        self.sentence_list = QListWidget()
        self.sentence_list.setWordWrap(True)
        # Same surface as the word table beside it (D42). Candidates stay in
        # occurrence order, so sorting is not enabled; copy lifts the sentence.
        configure_data_view(self.sentence_list)
        # Every row is a mined sentence: the list flips whole for an rtl
        # language, like the subtitle viewer's line list (S21).
        apply_content_direction(self.sentence_list, self._content_style)
        # The gutter stays reserved: candidate counts swing per focused word, and
        # a scrollbar that comes and goes changes the viewport width, re-wrapping
        # every word-wrapped row left/right on each focus change.
        self.sentence_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        install_copy_rows(self.sentence_list)
        self.sentence_list.setToolTip(self.tr("Pick which sentence gets mined for this word."))
        self.sentence_list.currentRowChanged.connect(self._on_candidate_chosen)
        vbox.addWidget(self.sentence_list, 1)
        # Until a focused word offers a choice (_populate_candidate_list).
        self.sentence_list.hide()
        # Takes the height the hidden list leaves, which the two labels above
        # would otherwise share out and drift apart in; a shown list's stretch
        # outranks it.
        vbox.addStretch()
        return container

    def _refresh_chosen_sentence(self) -> None:
        """Show the focused word's sentence in full at the top of the Sentences pane.

        What the card will carry: the edit when there is one, else the pick
        widened by any line expansion (:meth:`_shown_line`). Called from every
        place that text changes -- row focus, :meth:`_apply_pick_to_row` (a
        candidate pick, a line expansion or its reset, an edit or its reset)
        and :meth:`_repaint_expanded_rows` -- and always paints the FOCUSED
        word, whichever row the change was made on. Empty with nothing focused.
        """
        if not hasattr(self, "chosen_sentence_label"):
            return
        idx = self._pending_index
        if idx is None:
            self.chosen_sentence_label.clear()
            return
        edit = self._sentence_edits.get(idx)
        shown = edit if edit is not None else self._shown_line(idx)
        self.chosen_sentence_label.setText(content_phrase_wrap(shown.sentence, self._content_style))

    def _create_player_widget(self) -> SubtitlePlayerWidget:
        """Instantiate and configure the SubtitlePlayerWidget."""
        # Import here to keep the module importable in headless test environments
        # where the player backend may need patching.
        from anki_miner.gui.widgets.subtitle_player_widget import SubtitlePlayerWidget

        # Subtitles over the picture, as in Anki Miner for Android: the strips
        # under the video would take their reserved lines from the pane's height.
        widget = SubtitlePlayerWidget(self, content_style=self._content_style, subtitle_overlay=True)
        # Remembered across curators: a queue rebuilds one per episode, and a
        # series with burned-in subtitles wants them off every time. Connected
        # after the restore, so opening the curator writes nothing.
        widget.subtitles_button.setChecked(session_state.load_curator_subtitles_shown())
        widget.subtitles_button.toggled.connect(session_state.save_curator_subtitles_shown)
        ctx = self._media_context
        assert ctx is not None  # guarded by self._show_player
        widget.audio_track_codes = ctx.audio_track_codes
        widget.audio_track_titles = ctx.audio_track_titles
        # Offset is passed to set_source for subtitle overlay alignment only.
        # Seek calls use raw word.start_time (video timeline); see _on_focus_timer_fired.
        widget.set_source(
            ctx.video_file,  # type: ignore[arg-type]  # existence checked in _setup_ui
            ctx.subtitle_entries,
            ctx.offset,
            audio_track_override=ctx.audio_track_override,
            secondary_entries=ctx.secondary_entries,
            secondary_offset=ctx.secondary_offset,
        )
        return widget

    # ------------------------------------------------------------------
    # Keyboard shortcuts
    # ------------------------------------------------------------------

    def _install_pane_keys(self, widget: QWidget) -> None:
        """Install every widget-scoped PLAYER key on ``widget``: play/pause (Space
        unless rebound), play just this clip, the two frame steps, starting
        or ending the clip at the playhead, and subtitles on/off.

        ``WidgetWithChildrenShortcut`` so they only fire when ``widget`` (or one of
        its children) has focus — never the Search box. Installed on the table and
        on each preview pane the user clicks into (the player PANE, the Sentences
        pane, and the dictionary), so the keys keep reaching the player after
        focus leaves the table. A window-scoped shortcut can't be used: it would
        swallow the key typed in the Search box (Issue #55). One helper for every
        player key, so the install sites can only ever move together; a new
        player key is one more line here.

        For the player it must be the pane container, never ``self.player_widget``:
        the clip strip and the prev/next line buttons are the player's siblings, and
        a ``QPushButton`` that holds focus activates on Space unless a shortcut in
        scope claims the key first (#120). Never install on both — two matching
        WidgetWithChildren shortcuts in one ancestry chain fire
        ``activatedAmbiguously`` and nothing happens at all. The same holds for
        any key installed here AND anywhere else in a pane's ancestry, which is
        why the table-scoped keys in _setup_shortcuts are a separate set.
        """
        self._bind("curator.play_pause", widget, self._toggle_play_pause)
        self._bind("curator.play_clip", widget, self._play_clip)
        self._bind("curator.frame_back", widget, lambda: self._step_frame(-1))
        self._bind("curator.frame_forward", widget, lambda: self._step_frame(1))
        self._bind("curator.clip_start_here", widget, lambda: self._set_clip_edge_at_playhead(out=False))
        self._bind("curator.clip_end_here", widget, lambda: self._set_clip_edge_at_playhead(out=True))
        self._bind("curator.toggle_subtitles", widget, self._toggle_subtitles)

    def _setup_shortcuts(self) -> None:
        """Install the curator's keys from ``self._keys`` (Settings -> Keyboard).

        Every key but confirm is scoped to the table (WidgetWithChildren), so
        none fires from the Search box: a window-scoped letter would stage words
        while the user types (Issue #55). The player keys are the ones installed
        on more than one pane; see _install_pane_keys. An unbound action
        installs nothing. The arrow keys stay the table's own navigation and
        cannot be rebound (key_bindings reserves them).
        """
        # The player keys (Issue #55), on the table and on each interactive
        # preview pane: focus leaves the table the moment a sentence or scene
        # is clicked, so the table alone isn't enough.
        self._install_pane_keys(self.table)
        if self._show_player and hasattr(self, "player_pane"):
            # The PANE, not self.player_widget. Installing on both would put two
            # WidgetWithChildren shortcuts for one key in one ancestry chain,
            # which Qt resolves as activatedAmbiguously — neither fires.
            self._install_pane_keys(self.player_pane)
        if hasattr(self, "sentence_pane"):
            # The pane, not its list: one install per ancestry chain.
            self._install_pane_keys(self.sentence_pane)
        if self._show_dict and hasattr(self, "definition_view"):
            self._install_pane_keys(self.definition_view)

        # Toggle the highlighted rows (or the current row when none). Moved off
        # Space, which became play/pause (Issue #55).
        self._bind("curator.toggle_include", self.table, self._toggle_selected_rows)
        # The same verbs as the "Include/Exclude visible" buttons, so the two can
        # never disagree. Table-scoped so Ctrl+A still selects text in Search.
        self._bind("curator.include_visible", self.table, self._select_all)
        self._bind("curator.exclude_visible", self.table, self._deselect_all)
        # The "Add to Known Words" button's verb, which already decides the
        # direction and no-ops without a commit callback.
        self._bind("curator.mark_known", self.table, self._on_add_to_known)
        # Open the sentence editor for the focused word (F2 is Qt's edit key).
        self._bind("curator.edit_sentence", self.table, self._edit_focused_word)
        # What the arrow keys do, for a user who wants it on a left-hand key.
        self._bind("curator.next_word", self.table, lambda: self._move_focus(1))
        self._bind("curator.previous_word", self.table, lambda: self._move_focus(-1))
        # The preview panes' own buttons, by keyboard. Each key clicks its
        # button, so it is gated exactly as the click is: a disabled button
        # ignores click(), and a hidden reset button is a disabled one. A
        # control this run never built (manga, reading, an Anki deck, no
        # player or no picture) gets no key at all.
        if hasattr(self, "expand_prev_button"):
            self._bind("curator.expand_previous", self.table, self.expand_prev_button.click)
            self._bind("curator.expand_next", self.table, self.expand_next_button.click)
            self._bind("curator.reset_lines", self.table, self.expand_reset_button.click)
        if hasattr(self, "use_frame_button"):
            self._bind("curator.use_frame", self.table, self.use_frame_button.click)
            self._bind("curator.reset_frame", self.table, self.frame_reset_button.click)
        if hasattr(self, "clip_editor"):
            # The slider's double-click.
            self._bind("curator.reset_clip", self.table, self._reset_clip)
        # What a click on the neighbouring row of the sentence picker does.
        self._bind("curator.previous_sentence", self.table, lambda: self._step_sentence(-1))
        self._bind("curator.next_sentence", self.table, lambda: self._step_sentence(1))

        # Ctrl+Return (and the keypad's Ctrl+Enter): confirm the selection.
        # Fixed, not remappable. A bare Return can NOT be used here: this dialog
        # owns a Search field, and a Japanese input method commits a composition
        # with Return — the old window-scoped Return shortcut turned "accept this
        # kana" into "accept the entire review". Scoped to the dialog so it also
        # works from Search.
        primary_action_shortcut(self, self.accept)

    def _bind(self, action_id: str, owner: QWidget, slot: Callable[[], None]) -> None:
        """Scope ``action_id``'s key to ``owner``; nothing when the action is unbound."""
        key = self._keys[action_id]
        if not key.isEmpty():
            scoped_shortcut(owner, key, slot)

    def _move_focus(self, step: int) -> None:
        """Move the cursor ``step`` visible rows down (negative: up), as the arrow keys do.

        The selection flags are explicit because ``setCurrentCell`` derives them
        from the modifiers held at the time: with a Ctrl-bound key it would
        toggle rows into the highlight instead of moving it. Stops at either end
        like the arrows; with no focused row it starts at the first (or last)
        visible one.
        """
        rows = self._visible_rows()
        model = self.table.model()
        selection = self.table.selectionModel()
        if not rows or model is None or selection is None:
            return
        current = self.table.currentRow()
        if current in rows:
            position = rows.index(current) + step
            if not 0 <= position < len(rows):
                return
            target = rows[position]
        else:
            target = rows[0] if step > 0 else rows[-1]
        index = model.index(target, max(self.table.currentColumn(), 0))
        selection.setCurrentIndex(
            index,
            QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
        )
        self.table.scrollTo(index)

    def _focus_first_row(self) -> None:
        """Put the cursor and the highlight on the first visible word (A06).

        The same explicit selection flags :meth:`_move_focus` uses, never
        ``setCurrentCell``, whose flags follow whatever modifier keys happen to
        be held. Column 1 (the word), not the checkbox column.
        """
        rows = self._visible_rows()
        model = self.table.model()
        selection = self.table.selectionModel()
        if not rows or model is None or selection is None:
            return
        selection.setCurrentIndex(
            model.index(rows[0], 1),
            QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
        )

    def _toggle_play_pause(self) -> None:
        """The play/pause key: toggle player play/pause (no-op when the player pane is hidden,
        or while a season-curation source swap is still in flight). On an Anki-deck run it
        plays the focused card's own clip instead."""
        if self._show_player and hasattr(self, "player_widget") and self._chosen_episode_displayed():
            self.player_widget.toggle_play_pause()
        elif self._clip_audio is not None:
            self._play_focused_clip()

    def _play_clip(self) -> None:
        """The play-clip key: what the clip strip's play button does — play the
        trimmed window and stop, or stop a running preview. Unlike play/pause,
        which plays on from the line's start. On an Anki-deck run it plays the
        focused card's own clip, as play/pause does there."""
        if hasattr(self, "clip_editor"):
            self.clip_editor.toggle_play()
        elif self._clip_audio is not None:
            self._play_focused_clip()

    def _toggle_subtitles(self) -> None:
        """The subtitles key: the player's CC button, which exists only while the
        cue is drawn over a picture. getattr: tests substitute a bare QWidget
        for the player."""
        button = getattr(getattr(self, "player_widget", None), "subtitles_button", None)
        if button is not None and not button.isHidden():
            button.toggle()

    def _step_frame(self, direction: int) -> None:
        """The frame-step keys: the player's own steppers, which exist only with
        a picture. Gated like play/pause on the chosen episode being the one
        displayed (season curation)."""
        if (
            self._show_player
            and hasattr(self, "player_widget")
            and self.player_widget.video_surface_available
            and self._chosen_episode_displayed()
        ):
            self.player_widget.step_frame(direction)

    def _step_sentence(self, step: int) -> None:
        """Pick the sentence ``step`` rows away in the picker, as a click on it would.

        ``setCurrentRow`` fires ``currentRowChanged`` -> ``_on_candidate_chosen``,
        the click's own path. Stops at either end; nothing to pick from when the
        word has one sentence (the list is then empty and disabled). Nothing
        inside the row-focus debounce either: the list still holds the word the
        cursor left, and a pick there would drop that word's edits.
        """
        if not hasattr(self, "sentence_list") or self._candidate_list_index != self._pending_index:
            return
        count = self.sentence_list.count()
        row = self.sentence_list.currentRow() + step
        if count > 1 and 0 <= row < count:
            self.sentence_list.setCurrentRow(row)

    # ------------------------------------------------------------------
    # Table helpers
    # ------------------------------------------------------------------

    def _make_font(self, size: int, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
        # Thin wrapper over the shared scale-aware helper so this dialog's
        # header/count labels track the global UI font scale. Computed at
        # construction; the dialog is modal and recreated each open, so it
        # picks up the current scale on next open (no live re-scaling needed).
        return make_scaled_font(size, weight)

    def _apply_data_surface(self) -> None:
        """(Re-)apply the shared data-surface configuration to the word table.

        Called a second time after each populate because re-enabling sorting
        resets the vertical header's resize mode to Interactive, which drops the
        shared Fixed row height.
        """
        configure_data_view(self.table, number_columns=(5, 6, 7, 8, POSITION_COLUMN))
        audio_header = self.table.horizontalHeaderItem(AUDIO_COLUMN)
        if audio_header is not None:
            audio_header.setTextAlignment(Qt.AlignmentFlag.AlignCenter)  # over its centred marks

    def _populate_table(self) -> None:
        """Fill the table with words, all checked by default."""
        self.table.setSortingEnabled(False)
        self.table.blockSignals(True)
        self.table.setRowCount(len(self._words))
        self._audio_cells = []

        for row, word in enumerate(self._words):
            # Checkbox column
            check_item = make_table_item("", CellRole.STATE)
            check_item.setFlags(
                Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
            )
            check_item.setCheckState(Qt.CheckState.Checked)
            check_item.setData(Qt.ItemDataRole.UserRole, row)  # Store original index
            self.table.setItem(row, 0, check_item)

            # Word (mined), Form in text, Reading and Sentence all describe
            # one occurrence, so they are built from the single spec the
            # sentence picker also repaints through (_pick_cell_values). Nothing
            # is picked yet at populate time, so the word is its own variant.
            # _shown_line, not the word itself: a row can ARRIVE merged (the
            # automatic cue merge stamps line_expansion before curation).
            shown = self._shown_line(row)
            for column, text, tooltip, copy_text in self._pick_cell_values(word, shown):
                self.table.setItem(
                    row,
                    column,
                    self._make_readonly_item(text, tooltip=tooltip, copy_text=copy_text, japanese=True),
                )
            self._stamp_word_form(row, shown)

            for column, text, sort_value in self._rank_cell_values(word):
                self.table.setItem(
                    row, column, self._make_readonly_item(text, role=CellRole.NUMBER, sort_value=sort_value)
                )

            # Occurrences — times the word appears in the mined text; sort
            # numerically so 15 ranks above 2 (Issue #88).
            occ = word.occurrence_count
            self.table.setItem(
                row,
                6,
                self._make_readonly_item(str(occ), role=CellRole.NUMBER, sort_value=float(occ)),
            )

            # The two sentence signals, sortable rather than filtered. From the
            # shown line for the same reason _apply_pick_to_row uses it: the
            # length column counts the text on screen.
            for column, text, sort_value in self._signal_cell_values(shown):
                self.table.setItem(
                    row,
                    column,
                    self._make_readonly_item(text, role=CellRole.NUMBER, sort_value=sort_value),
                )

            for column, text, tooltip, copy_text in self._translation_cell_values(row):
                self.table.setItem(row, column, self._make_readonly_item(text, tooltip=tooltip, copy_text=copy_text))

            text, sort_value, tooltip = self._audio_cell_value(word.expression_audio_available)
            audio_cell = self._make_readonly_item(text, role=CellRole.STATE, sort_value=sort_value, tooltip=tooltip)
            self.table.setItem(row, AUDIO_COLUMN, audio_cell)
            self._audio_cells.append(audio_cell)

            # Its own tooltip name: the loops above bind ``tooltip`` as a plain
            # str, and only a season row carries one here.
            for column, text, sort_value, episode in self._position_cell_values(word, shown):
                self.table.setItem(
                    row,
                    column,
                    self._make_readonly_item(text, role=CellRole.NUMBER, sort_value=sort_value, tooltip=episode),
                )

        self.table.blockSignals(False)
        self.table.setSortingEnabled(True)

        # Re-apply AFTER sorting is re-enabled: re-enabling sorting resets the
        # vertical-header resize mode to Interactive, which drops the shared
        # Fixed row height. Re-applying here keeps it in effect.
        self._apply_data_surface()

        # A07: decided once, on the rows as they arrive.
        self._empty_columns = self._all_empty_columns()
        self._apply_empty_column_gate()

    def _make_readonly_item(
        self,
        text: str,
        *,
        role: CellRole = CellRole.TEXT,
        sort_value: float | str | None = None,
        tooltip: str | None = None,
        copy_text: str | None = None,
        japanese: bool = False,
    ) -> QTableWidgetItem:
        """Build a non-editable cell on the shared data-surface contract.

        ``japanese`` gives the cell the mined language's face and nothing else:
        an item font carrying no size resolves against the view's own, so kanji
        take Japanese rather than Chinese glyph shapes while the row stays
        exactly as tall as the shared data-surface rule made it. No cell may pin
        a size — the density is what makes this table scannable.
        """
        item = make_table_item(text, role, sort_value=sort_value, copy_text=copy_text, tooltip=tooltip)
        item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        if japanese:
            item.setFont(content_cell_font(self._content_style))
        return item

    @staticmethod
    def _rank_cell_values(chosen: TokenizedWord) -> tuple[tuple[int, str, float], ...]:
        """``(column, text, sort_value)`` for Freq. Rank (issue #6: numeric sort;
        unranked carries inf so it stays last ascending). One spec for
        :meth:`_populate_table` and :meth:`_apply_pick_to_row`, so an edited row
        — whose parsed token carries no rank until the processor re-ranks it —
        prints "-" the way every unranked word does."""
        rank = chosen.frequency_rank
        return ((5, "-" if rank is None else str(rank), float("inf") if rank is None else float(rank)),)

    def _signal_cell_values(self, chosen: TokenizedWord) -> tuple[tuple[int, str, float], ...]:
        """``(column, text, sort_value)`` for the two sentence-signal columns.

        Both describe the sentence, so both move with the picked variant --
        which is why they are one spec shared by :meth:`_populate_table` and
        :meth:`_apply_pick_to_row`, the way :meth:`_pick_cell_values` is for the
        columns beside them. They are not part of that spec because these two
        sort numerically and it carries no sort key.

        ``line_unknown_count`` 0 means "not computed", so it prints "-" and
        sorts last exactly like an unranked Freq. Rank: a 0 sorting above a real
        1 would read as better-than-i+1.

        A line-expanded row keeps its own line's unknown count -- the merged
        text spans cues whose lemma sets this dialog never sees -- while the
        length follows the text actually shown.
        """
        unknowns = chosen.line_unknown_count
        length = len(chosen.sentence)
        return (
            (7, "-" if unknowns <= 0 else str(unknowns), float("inf") if unknowns <= 0 else float(unknowns)),
            (8, str(length), float(length)),
        )

    @staticmethod
    def _position_cell_values(
        word: TokenizedWord, chosen: TokenizedWord
    ) -> tuple[tuple[int, str, float, str | None], ...]:
        """``(column, text, sort_value, tooltip)`` for the Position column.

        One spec for :meth:`_populate_table` and :meth:`_apply_pick_to_row`, like
        :meth:`_signal_cell_values` beside it — a sentence PICK is another line
        and therefore another position, so the cell has to move with it.

        Falls back to ``word`` when ``chosen`` carries no label. That is the
        sentence EDIT path: the editor hands back a freshly parsed token the
        processor never stamped, and an edit does not move the word off its own
        cue, so blanking the cell would lose the one fact this column exists to
        show. (Unlike Freq. Rank, which legitimately prints "-" there.)

        The tooltip names the episode on a season row, where one table pools
        several videos and a bare timestamp is ambiguous. The sort key stays the
        raw seconds: across episodes that groups "the first five minutes of
        every episode", which is the only thing a cross-episode time sort can
        mean, and the tooltip is what tells the rows apart.

        An unstamped word — the plain-ctor path, with no run behind it — prints
        "-" and carries ``inf`` so it sorts last ascending, exactly like an
        unranked Freq. Rank.
        """
        source = chosen if chosen.position_label else word
        label = source.position_label
        video = source.video_file
        return (
            (
                POSITION_COLUMN,
                label or "-",
                float(source.start_time) if label else float("inf"),
                video.name if video is not None else None,
            ),
        )

    def _audio_cell_value(self, state: bool | None) -> tuple[str, float, str]:
        """``(text, sort_value, tooltip)`` for one Audio cell.

        A bare triple, NOT the ``(column, …)`` tuple-of-tuples the neighbouring
        specs use: those cover several columns each, this covers exactly one,
        and reusing the shape here would put a four-field tuple next to
        :meth:`_translation_cell_values`' four-field tuple with the third and
        fourth fields meaning different things.

        One spec shared by :meth:`_populate_table` and
        :meth:`set_expression_audio_state`, so a cell the prefetch repaints
        cannot drift from one the initial probe painted.

        Three states, one glyph each, sorted found-first ascending; an unknown
        carries ``inf`` so it sits last exactly like an unranked Freq. Rank. A
        glyph says nothing on its own, so every cell also carries the sentence
        the header tooltip abbreviates.
        """
        if state is True:
            return ("✓", 0.0, self.tr("Pronunciation audio found"))
        if state is False:
            return ("✗", 1.0, self.tr("No pronunciation audio found"))
        return ("-", float("inf"), self.tr("Not checked yet"))

    def _audio_state(self, idx: int) -> bool | None:
        """The Audio cell's state for ``idx``: unknown once an edit mines another word.

        The probe and the prefetch both checked the original word.
        """
        word = self._words[idx]
        edit = self._sentence_edits.get(idx)
        if edit is not None and edit.mined_form != word.mined_form:
            return None
        return word.expression_audio_available

    def _translation_cell_values(self, idx: int) -> tuple[tuple[int, str, str, str], ...]:
        """``(column, text, tooltip, copy_text)`` for the Translation column.

        Computed from the media context's secondary cues with the same
        ``SecondaryCues.match`` the processor stamps onto the card, over the
        window the row currently shows: the chosen sentence variant, widened
        by any active line expansion. Reads the chosen variant off ``_chosen``
        rather than taking it as an argument because ``_apply_expansion``
        repaints through a display copy whose sentence is already merged, and
        the cue lookup needs the real one. Empty text when the run has no
        second track, which is also when the column is hidden.

        Season curation: the variant's own episode's track, resolved like
        ``_expansion_entries``; an episode not resolved yet shows an empty cell
        until ``_repaint_translation_cells`` runs for it.
        """
        ctx = self._media_context
        if ctx is None or not self._has_translations:
            return ((TRANSLATION_COLUMN, "", "", ""),)
        chosen = self._chosen.get(idx, self._words[idx])
        video = chosen.video_file or ctx.video_file
        active = ctx if video is None or ctx.video_file == video else self._media_ctx_cache.get(video)
        if active is None or not active.secondary_entries:
            return ((TRANSLATION_COLUMN, "", "", ""),)
        window = self._expanded_window(chosen, idx)
        start, end = (window.start, window.end) if window is not None else (chosen.start_time, chosen.end_time)
        text = active.secondary_cues.match(start, end, offset=active.secondary_offset)
        return ((TRANSLATION_COLUMN, self._sentence_display(text, 1), text, text),)

    def _pick_cell_values(self, word: TokenizedWord, chosen: TokenizedWord) -> tuple[tuple[int, str, str, str], ...]:
        """``(column, text, tooltip, copy_text)`` for every cell the pick decides.

        The single source of the row's display formulas: :meth:`_populate_table`
        builds cells from it and :meth:`_apply_pick_to_row` repaints cells from
        it, so the two can't drift.

        ``word`` is the primary occurrence — it owns ``sentence_candidates``, so
        the "(N)" badge is counted off it. ``chosen`` is the variant the user
        picked under "Sentences" (``word`` itself until they pick one), and every
        value the row prints comes off it: ``_swap_word_to_line`` rebuilds
        ``surface`` per candidate line, and for surface-mined POS (nouns)
        ``mined_form`` IS the surface, so both move with the pick.

        Column 3 prints ``expression_reading`` (the card's reading) and falls
        back to ``reading``; it follows the chosen variant like columns 1, 2 and
        4 so the row never goes half stale (Issue #108).
        """
        shown_reading = chosen.expression_reading or chosen.reading
        n_candidates = len(word.sentence_candidates)
        return (
            # Word (mined) — what becomes the Anki Expression (source-orthography
            # dictionary form for verbs/adjectives, surface for nouns).
            (1, chosen.mined_form, chosen.mined_form, chosen.mined_form),
            # Form in text — the raw surface as it appeared.
            (2, chosen.surface, chosen.surface, chosen.surface),
            # Reading: the one the card will carry (folded, overridden
            # expression_reading), else the token's own for languages that set
            # none (A14). The raw token reading of an inflected form (キ for
            # 来た) is not what the card shows.
            (3, shown_reading, shown_reading, shown_reading),
            # Sentence, truncated for the cell but copied and hovered in full.
            # A trailing "(N)" flags words with N alternative example sentences.
            (
                4,
                self._sentence_display(chosen.sentence, n_candidates),
                self._sentence_tooltip(chosen.sentence, n_candidates),
                chosen.sentence,
            ),
        )

    def _stamp_word_form(self, row: int, chosen: TokenizedWord) -> None:
        """Give the Word cell the text form the delegate shows when it differs (D5)."""
        cell = self.table.item(row, 1)
        if cell is not None:
            cell.setData(_FORM_ROLE, chosen.surface if chosen.surface != chosen.mined_form else "")

    @staticmethod
    def _sentence_display(sentence: str, n_candidates: int) -> str:
        """Truncated sentence for the table cell, with a candidate-count badge."""
        display = sentence if len(sentence) <= 50 else sentence[:47] + "..."
        return f"{display}  ({n_candidates})" if n_candidates > 1 else display

    def _sentence_tooltip(self, sentence: str, n_candidates: int) -> str:
        """Full sentence tooltip, hinting at the picker when alternatives exist."""
        if n_candidates > 1:
            return tr_format(
                self.tr("%1\n\n(%2 example sentences to pick from — focus the row, then choose one under “Sentences”)"),
                sentence,
                n_candidates,
            )
        return sentence

    # ------------------------------------------------------------------
    # Signal handlers — checkboxes and search
    # ------------------------------------------------------------------

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        """Called when any table item changes (e.g. checkbox toggled)."""
        if item.column() == 0:
            self._refresh_summary()

    def _on_search_changed(self, _text: str) -> None:
        """Restart the debounce timer on each keystroke.

        The actual row-visibility update runs in :meth:`_apply_search` after
        the 150 ms single-shot timer fires, so rapid typing collapses into one
        pass over the table instead of one per character.
        """
        self._search_debounce_timer.start()

    def _apply_search(self) -> None:
        """Filter visible rows based on the current search input text.

        Reads :attr:`search_input` directly (not the signal argument) so this
        method can be called both by the debounce timer and directly in tests.
        """
        text = self.search_input.text()
        text_lower = text.lower()
        for row in range(self.table.rowCount()):
            if not text:
                self.table.setRowHidden(row, False)
                continue

            # Check surface, lemma, reading, sentence, and (when shown) translation
            # columns. Sentence and translation cells' visible text is truncated;
            # COPY_ROLE holds the full text.
            columns = (1, 2, 3, 4) + ((TRANSLATION_COLUMN,) if self._has_translations else ())
            visible = False
            for col in columns:
                cell = self.table.item(row, col)
                value = cell.data(COPY_ROLE) if cell and col in (4, TRANSLATION_COLUMN) else cell.text() if cell else ""
                if text_lower in str(value).lower():
                    visible = True
                    break
            self.table.setRowHidden(row, not visible)

        # The filter is what "visible" means, so both the bulk target and the
        # counter change under it.
        self._refresh_summary()

    # ------------------------------------------------------------------
    # Signal handlers — row focus → player + dictionary
    # ------------------------------------------------------------------

    def _on_row_focus_changed(self) -> None:
        """Handle a cursor or highlight change — refresh the summary, debounce the panes.

        The target/position summary is pure string work, so it updates immediately:
        on the app's most keyboard-driven screen it must answer the arrow key, not
        the debounce timer. Only the expensive panes (player seek, page decode,
        dictionary lookup) go through the timer.

        MUST NOT read or write checkbox state; checkbox changes are handled by
        _on_item_changed (itemChanged signal) and kept independent.
        """
        self._refresh_summary_text()

        word, original_index = self._focused_word()
        if word is None or original_index is None:
            # Nothing focused: leave the timer alone rather than debouncing a
            # seek/lookup for a row that isn't there.
            return
        if original_index == self._pending_index:
            # Another cell of the same word's row (its include box, its
            # sentence): the panes already show it, or a pending tick will. A
            # re-run would re-seek and pause, stopping playback and losing a
            # hand-stepped frame.
            return

        self._pending_word = word
        self._pending_index = original_index
        # (Re)start the debounce timer — rapid arrow-key scrolling only fires once.
        self._focus_timer.start()

    def _focused_word(self) -> tuple[TokenizedWord | None, int | None]:
        """The word under the cursor and its original index, or ``(None, None)``.

        Resolves through :meth:`_index_for_row` (the col-0 ``UserRole`` index)
        because the table is sortable, so the visual row is not the word's index.
        """
        original_index = self._index_for_row(self.table.currentRow())
        if original_index is None:
            return None, None
        return self._words[original_index], original_index

    # ------------------------------------------------------------------
    # Edit word and sentence
    # ------------------------------------------------------------------

    @property
    def _can_edit_sentences(self) -> bool:
        return self._parse_sentence_fn is not None and not self._closing

    def _index_for_row(self, row: int) -> int | None:
        """The original word index behind a visual row, or ``None``."""
        if row < 0:
            return None
        check_item = self.table.item(row, 0)
        if check_item is None:
            return None
        original_index = check_item.data(Qt.ItemDataRole.UserRole)
        if original_index is None or not (0 <= original_index < len(self._words)):
            return None
        return int(original_index)

    def _shown_word(self, idx: int) -> TokenizedWord:
        """What the row prints: the edit, else the sentence pick, else the word."""
        edit = self._sentence_edits.get(idx)
        return edit if edit is not None else self._chosen.get(idx, self._words[idx])

    def _shown_line(self, idx: int) -> TokenizedWord:
        """The pick widened by any active line expansion — the editor's seed.

        Offsets shift by the merged prefix so the editor's nearest-start
        preselection lands on the same word; the card front match usually
        wins first anyway.
        """
        chosen = self._chosen.get(idx, self._words[idx])
        window = self._expanded_window(chosen, idx)
        if window is None:
            return chosen
        shift = window.prefix_len
        return dataclasses.replace(
            chosen,
            sentence=window.text,
            surface_start=chosen.surface_start + shift if chosen.surface_start >= 0 else -1,
            surface_end=chosen.surface_end + shift if chosen.surface_end >= 0 else -1,
            highlight_end=chosen.highlight_end + shift if chosen.highlight_end >= 0 else -1,
        )

    def _edit_focused_word(self) -> None:
        _word, idx = self._focused_word()
        if idx is not None:
            self._edit_word(idx)

    def _on_cell_double_clicked(self, row: int, column: int) -> None:
        # Column 0 is the checkbox: its first click already toggled the row, and
        # a second toggle is what the user asked for, not an editor.
        if column == 0:
            return
        idx = self._index_for_row(row)
        if idx is not None:
            self._edit_word(idx)

    def _edit_word(self, idx: int) -> None:
        """Open the sentence editor for ``idx`` (one at a time; window-modal)."""
        if not self._can_edit_sentences or self._sentence_editor is not None:
            return
        assert self._parse_sentence_fn is not None  # _can_edit_sentences
        seed = self._sentence_edits.get(idx)
        if seed is None:
            seed = self._shown_line(idx)
        editor = SentenceEditDialog(
            seed, parse_fn=self._parse_sentence_fn, content_style=self._content_style, parent=self
        )
        self._sentence_editor = editor
        editor.finished.connect(partial(self._on_sentence_editor_finished, idx, editor))
        editor.open()

    def _on_sentence_editor_finished(self, idx: int, editor: SentenceEditDialog, code: int) -> None:
        if self._sentence_editor is editor:
            self._sentence_editor = None
        token = editor.result_word() if code == QDialog.DialogCode.Accepted else None
        editor.deleteLater()
        if token is None or self._closing:
            return
        self._apply_sentence_edit(idx, token)

    def _apply_sentence_edit(self, idx: int, token: TokenizedWord) -> None:
        self._sentence_edits[idx] = token
        self._apply_pick_to_row(idx, token)
        row = self._visual_row_for_index(idx)
        if row is not None:
            rank_cell = self.table.item(row, 5)
            if rank_cell is not None:
                rank_cell.setToolTip(self.tr("Frequency is looked up again for the edited word when the card is made."))
        self._refresh_definition(token, idx)
        self._refresh_expansion_buttons()
        logger.info(
            "curator: sentence edit staged for word %d: %r -> %r", idx, self._words[idx].mined_form, token.mined_form
        )

    def _reset_sentence_edit(self, idx: int) -> None:
        """Drop the edit and repaint the row from the pick (widened by any expansion)."""
        if self._sentence_edits.pop(idx, None) is None:
            return
        if idx in self._unstamped_picks:
            # The pick's episode may have landed while the edit held its merge back.
            chosen = self._chosen[idx]
            self._restamp_auto_expansion(chosen, idx)
            if idx == self._clip_index:
                self._seed_clip_editor(chosen, idx)
        self._apply_pick_to_row(idx, self._shown_line(idx))
        self._refresh_definition(self._chosen.get(idx, self._words[idx]), idx)
        self._refresh_expansion_buttons()

    def _on_focus_timer_fired(self) -> None:
        """Debounced handler: refresh sentence picker, seek player, look up definition."""
        word = self._pending_word
        idx = self._pending_index
        if word is None or idx is None:
            return

        # Sentences pane: the focused word's sentence in full, and its
        # candidate sentences (a run where no word has two keeps the list
        # hidden). Done first so seeking uses the chosen candidate's timing below.
        self._refresh_chosen_sentence()
        if self._has_candidates:
            self._populate_candidate_list(word, idx)

        # The scene to preview follows the user's pick (defaults to the word).
        chosen = self._chosen.get(idx, word)

        # Player pane: seek to the chosen sentence's offset-adjusted video position
        # and pause (show the frame without autoplaying). start_time is already
        # raw+offset from the mining parse; ctx.offset only aligns the subtitle
        # overlay — see the set_source call in _create_player_widget. This handler
        # already runs from the debounce timer (outside any active event handler),
        # so the seek can be issued directly — see _on_candidate_chosen. An
        # active line expansion previews its merged window's start instead.
        window = self._expanded_window(chosen, idx)
        self._preview_scene(
            window.start if window is not None else chosen.start_time,
            chosen.video_file,
            frame_time=self._screenshot_instant(chosen, idx, window),
        )

        # Audio clip strip: the CHOSEN variant's window, for the same reason the
        # dictionary follows the pick — the strip edits the clip this row will
        # actually mine.
        self._seed_clip_editor(chosen, idx)

        # Dictionary pane: the CHOSEN variant, not the primary — for surface-mined
        # POS (nouns) the pick moves mined_form, so a word-keyed pane showed the
        # first occurrence's entry after the user picked another (Issue #108).
        # An edited row shows the edited word's entry, for the same reason.
        self._refresh_definition(self._sentence_edits.get(idx, chosen), idx)

        # Line-expansion and frame-pick buttons follow the focused word.
        self._refresh_expansion_buttons()
        self._refresh_frame_buttons()

    def _refresh_definition(self, word: TokenizedWord, idx: int | None = None) -> None:
        """Point the definition pane at ``word``'s card front.

        Looks up by ``mined_form`` (the card-front spelling, the same primary key
        Phase 4 uses) with a miss-only lemma retry — unidic's canonical lemma
        collapses kanji variants (殺る → 遣る), so a lemma-keyed pane showed the
        wrong homograph's entry. The token's part of speech ranks the rows, as
        it does on the card.

        Called from the focus debounce and, directly, from the sentence pick.
        The pick does not need a debounce of its own: :meth:`_lookup_and_render`
        already keeps one request in flight with only the newest queued behind
        it, and paints only the generation that is still current — so holding a
        key down in the picker cannot pile up or paint a superseded entry.

        ``idx`` is the original word index the pane now describes; its
        dictionary pick (F-10) is shown and changed against it.
        """
        self._definition_index = idx
        if self._show_dict and hasattr(self, "definition_view"):
            self._lookup_and_render(word.mined_form, word.lemma, word.pos or None)

    def _lookup_and_render(self, term: str, fallback_term: str | None = None, pos: str | None = None) -> None:
        """Show definition entries for ``term``, fetching them off the GUI thread.

        ``lookup_fn`` reaches a SQLite index (and, in the worst case, a chain of
        them), so it cannot run here: this is the app's most keyboard-driven
        screen, and a query on the GUI thread stalls the arrow key that asked
        for it. The 120 ms focus debounce already collapses a scroll into one
        request; this adds the two guarantees a debounce cannot give —

        * at most one request in flight, with only the NEWEST queued behind it,
          so holding the down arrow never queues a backlog of dead lookups;
        * a generation stamp on every request, so a result that arrives after
          the user has moved on is cached but never painted.

        ``fallback_term`` (the token's lemma) does double duty. First, it
        SCOPES the primary ``term`` lookup (Rule A′): when it differs from
        ``term``, it is threaded to ``lookup_fn`` as the lemma so a kana front
        (mined_form ゆう, lemma 言う) keeps its own lexeme's entry instead of
        every same-reading homograph (有/夕/結う) — matching the card's own
        ``get_definitions_batch(lemma_context=...)`` scope, so the pane beside
        the card agrees with it. Second, it is the MISS-only retry: unidic's
        canonical lemma collapses kanji variants (殺る → 遣る), so on a ``term``
        miss it is looked up as its own (unscoped) term. Both terms are
        fetched inside the one background job, keeping both off the GUI
        thread.

        ``pos`` (the token's part of speech) ranks the rows of ``term``'s own
        lookup, matching the card's ``get_definitions_batch(pos_context=...)``
        rank: a wty verb's pane opens on the verb row its card opens on. The
        miss-only retry stays unranked, as the card's miss ladder is.
        """
        if self._closing or not self._show_dict:
            return

        # Bump on EVERY request, cache hit included: a newer request must
        # supersede whatever is in flight, or a slower earlier miss would repaint
        # over the row the user is actually looking at.
        self._lookup_gen += 1

        entries = self._cached_entries(term, fallback_term, pos)
        if entries is not None:
            self._pending_lookup = None
            self._render_definitions(term, entries)
            return

        if self._lookup_inflight:
            self._pending_lookup = (term, fallback_term, pos)
            return

        self._dispatch_lookup(term, fallback_term, pos, self._lookup_gen)

    @staticmethod
    def _scope_lemma(term: str, fallback_term: str | None) -> str | None:
        """The Rule A′ scope for ``term``'s own lookup: ``fallback_term`` (the
        token's lemma) when it differs from ``term``, else ``None`` — the
        non-empty convention every lemma-threading call site in this codebase
        shares, so a word whose mined_form already IS its lemma passes
        ``lookup_fn`` no lemma, exactly as before. Also a ``_lookup_cache``
        key discriminant (see its declaration in ``__init__``).
        """
        return fallback_term if fallback_term and fallback_term != term else None

    def _cached_entries(self, term: str, fallback_term: str | None, pos: str | None) -> list[tuple[str, str]] | None:
        """Entries resolvable from the cache alone, or ``None`` if a fetch is needed.

        An empty list is a real answer (a cached miss), which is why the
        "unresolved" signal is ``None`` rather than falsiness.
        """
        key = (term, self._scope_lemma(term, fallback_term), pos)
        if key not in self._lookup_cache:
            return None
        entries = self._lookup_cache[key]
        if entries or not fallback_term or fallback_term == term:
            return entries
        fallback_key = (fallback_term, None, None)
        if fallback_key not in self._lookup_cache:
            return None
        return self._lookup_cache[fallback_key]

    def _dispatch_lookup(self, term: str, fallback_term: str | None, pos: str | None, gen: int) -> None:
        """Run the (possibly two-term) query on a worker thread."""
        lookup_fn = self._lookup_fn
        assert lookup_fn is not None  # guarded by self._show_dict
        self._lookup_inflight = True

        def work() -> dict[tuple[str, str | None, str | None], list[tuple[str, str]]]:
            scope_lemma = self._scope_lemma(term, fallback_term)
            key = (term, scope_lemma, pos)
            # Lemma and POS are each passed only when set: a bare term stays lookup_fn(term).
            args = (term, scope_lemma) if scope_lemma else (term,)
            fetched = {key: lookup_fn(*args, pos=pos) if pos else lookup_fn(*args)}
            if not fetched[key] and fallback_term and fallback_term != term:
                fetched[(fallback_term, None, None)] = lookup_fn(fallback_term)
            return fetched

        run_off_thread(
            self,
            work,
            lambda fetched: self._on_lookup_done(gen, term, fallback_term, pos, fetched),
            lambda message: self._on_lookup_failed(gen, term, message),
        )

    def _on_lookup_done(
        self,
        gen: int,
        term: str,
        fallback_term: str | None,
        pos: str | None,
        fetched: object,
    ) -> None:
        """GUI-thread landing point for a completed lookup."""
        # _closing is the teardown gate: reject before mutating state; gen staleness alone must still clear/drain below.
        is_gen_current = gen == self._lookup_gen
        if self._closing:
            return
        self._lookup_inflight = False
        # Cache even a superseded result: it was a correct answer for its term,
        # and scrolling back to that row must not re-query.
        if isinstance(fetched, dict):
            self._lookup_cache.update(fetched)
        if is_gen_current:
            self._render_definitions(term, self._cached_entries(term, fallback_term, pos) or [])
        self._drain_pending_lookup()

    def _on_lookup_failed(self, gen: int, term: str, message: str) -> None:
        """GUI-thread landing point for a failed lookup."""
        self._lookup_inflight = False
        logger.warning("definition lookup failed for %s: %s", term, message)
        if gen == self._lookup_gen:
            self._render_definitions(term, [])
        self._drain_pending_lookup()

    def _drain_pending_lookup(self) -> None:
        """Start the newest request that arrived while one was in flight."""
        pending = self._pending_lookup
        self._pending_lookup = None
        if pending is not None and not self._closing:
            self._lookup_and_render(*pending)

    def _render_definitions(self, term: str, entries: list[tuple[str, str]]) -> None:
        """Paint ``entries`` into the definition pane (GUI thread only)."""
        if self._closing or not hasattr(self, "definition_view"):
            return
        self._shown_definition = (term, entries)
        if not entries:
            escaped = html.escape(term)
            self.definition_view.setHtml(f'<p style="color:gray">No offline dictionary entry for <b>{escaped}</b></p>')
            return

        self.definition_view.setHtml(self._definition_html(term, entries))

    def _definition_html(self, term: str, entries: list[tuple[str, str]]) -> str:
        """The pane body: with two or more dictionaries, each group gets its pick line (F-10).

        ``entries`` arrive grouped by dictionary in chain order
        (``lookup_all_offline``: each provider's exact hit, then its ladder
        hits), so grouping by name keeps their order. One dictionary has
        nothing to choose between and renders exactly as before.
        """
        names = list(dict.fromkeys(name for name, _html in entries))
        if len(names) < 2 or self._definition_index is None:
            return to_preview_html(entries)
        pick = self._dictionary_picks.get(self._definition_index)
        picked = pick[1] if pick is not None and pick[0] == term else None
        parts: list[str] = []
        for position, name in enumerate(names):
            parts.append(self._pick_line(position, on_card=name == picked))
            parts.append(to_preview_html([entry for entry in entries if entry[0] == name]))
        return "".join(parts)

    def _pick_line(self, position: int, *, on_card: bool) -> str:
        """The link above one dictionary's entries: choose it, or (when chosen) go back."""
        if on_card:
            used = html.escape(self.tr("Used on the card"))
            back = html.escape(self.tr("Back to the first match"))
            return f'<p><i>{used}</i> · <a href="am-dict:clear">{back}</a></p>'
        use = html.escape(self.tr("Use this dictionary on the card"))
        return f'<p><a href="am-dict:{position}">{use}</a></p>'

    def _on_definition_anchor(self, url: QUrl) -> None:
        """A pick link in the dictionary pane: store or clear this word's dictionary (F-10)."""
        idx, shown = self._definition_index, self._shown_definition
        if url.scheme() != "am-dict" or idx is None or shown is None:
            return
        term, entries = shown
        target = url.path()
        if target == "clear":
            self._dictionary_picks.pop(idx, None)
        else:
            names = list(dict.fromkeys(name for name, _html in entries))
            if not target.isdigit() or int(target) >= len(names):
                return
            self._dictionary_picks[idx] = (term, names[int(target)])
        logger.info("curator: dictionary pick for word %d (%r): %s", idx, term, self._dictionary_picks.get(idx))
        self._render_definitions(term, entries)

    def _populate_candidate_list(self, word: TokenizedWord, idx: int) -> None:
        """Fill the sentence picker for the focused word and select its current pick.

        Repopulation is programmatic, so signals are blocked to avoid the
        ``currentRowChanged`` handler treating it as a user pick. Words with no
        alternatives clear and hide the list: the pane's top already shows
        their one sentence, and an empty box above it would read as a fault.
        """
        if not hasattr(self, "sentence_list"):
            return
        candidates = word.sentence_candidates
        self._populating_candidates = True
        self.sentence_list.blockSignals(True)
        self.sentence_list.clear()
        self._candidate_list_index = idx
        self._candidate_list_words = candidates

        if len(candidates) > 1:
            chosen = self._chosen.get(idx, word)
            # Season curation: when candidates span several episodes, prefix
            # each row with its episode's filename stem so the user can tell
            # which episode a line (and its scene) comes from.
            multi_episode = len({c.video_file for c in candidates if c.video_file is not None}) > 1
            selected_row = 0
            for i, cand in enumerate(candidates):
                text = cand.sentence
                if multi_episode and cand.video_file is not None:
                    text = f"[{cand.video_file.stem}] {cand.sentence}"
                # Display text carries the language's soft-wrap marks (ja: BudouX
                # word joiners) so the row wraps at phrase boundaries; COPY_ROLE
                # and the tooltip keep the pristine string so Ctrl+C never lifts
                # an invisible character.
                list_item = QListWidgetItem(content_phrase_wrap(text, self._content_style))
                list_item.setToolTip(text)
                list_item.setData(COPY_ROLE, text)
                list_item.setFont(content_cell_font(self._content_style))
                self.sentence_list.addItem(list_item)
                if self._same_pick(cand, chosen):
                    selected_row = i
            self.sentence_list.setCurrentRow(selected_row)
            self.sentence_list.show()
            self._set_sentence_pane_count(len(candidates))
        else:
            self.sentence_list.hide()
            self._set_sentence_pane_count(0)

        self.sentence_list.blockSignals(False)
        self._populating_candidates = False

    def _set_sentence_pane_count(self, count: int) -> None:
        """Title the picker with how many lines it is offering (blank when off)."""
        if not hasattr(self, "sentence_pane_label"):
            return
        if count > 1:
            self.sentence_pane_label.setText(tr_format(self.tr("Sentences (%1)"), count))
        else:
            self.sentence_pane_label.setText(self.tr("Sentences"))

    @staticmethod
    def _same_pick(a: TokenizedWord, b: TokenizedWord) -> bool:
        """Whether two variants refer to the same example line.

        Sentence + timing + episode: season curation can hold identical lines
        at identical timestamps in different episodes (OP/ED lyrics), and the
        episode is what tells them apart.
        """
        return a.sentence == b.sentence and a.start_time == b.start_time and a.video_file == b.video_file

    def _on_candidate_chosen(self, list_row: int) -> None:
        """Apply the user's sentence pick: record it, refresh the row, seek the scene."""
        if self._populating_candidates or list_row < 0:
            return
        idx = self._candidate_list_index
        if idx is None or not (0 <= list_row < len(self._candidate_list_words)):
            return
        chosen = self._candidate_list_words[list_row]
        self._chosen[idx] = chosen

        # A clip window was measured against the OLD line's timings, so the pick
        # invalidates it: dropping the override and reseeding from the new
        # variant's default is the only reading that cannot mine a window
        # belonging to a different scene. A line expansion was counted against
        # the old cue for the same reason, so it dies with the pick too — and so
        # does a picked screenshot frame, chosen while looking at the old scene.
        self._clip_overrides.pop(idx, None)
        self._line_expansions.pop(idx, None)
        self._restamp_auto_expansion(chosen, idx)
        self._screenshot_overrides.pop(idx, None)
        # And a sentence edit, written against the old line's text.
        self._sentence_edits.pop(idx, None)
        self._seed_clip_editor(chosen, idx)

        # Everything that describes the occurrence follows the pick, not just the
        # sentence: the mined word, the form in the subtitle, what a row copy
        # yields (the COPY_ROLE payload, Issue #95 on the row-copy path), and the
        # definition beside it (Issue #108).
        self._apply_pick_to_row(idx, self._shown_line(idx))
        self._refresh_definition(chosen, idx)
        self._refresh_expansion_buttons()
        self._refresh_frame_buttons()

        # Preview the chosen scene. Defer the seek to the next event-loop tick:
        # this handler runs synchronously inside the list's currentRowChanged
        # emission (mid mouse-press), and an in-event setPosition+pause doesn't
        # reliably present the new frame — it took a couple of clicks to land.
        # The word-focus path already seeks from a (debounce) timer, i.e. outside
        # any active event handler; deferring here makes the two paths identical.
        # From the re-derived merge's start when one landed, as the ± buttons do.
        window = self._expanded_window(chosen, idx)
        start_time = chosen.start_time if window is None else window.start
        chosen_video = chosen.video_file
        frame_time = self._screenshot_instant(chosen, idx, window)
        QTimer.singleShot(0, lambda: self._preview_scene(start_time, chosen_video, frame_time=frame_time))

    def set_expression_audio_state(self, index: int, found: bool) -> None:
        """Repaint one row's Audio cell from the background prefetch (GUI thread).

        ``index`` is the ORIGINAL word index (the col-0 ``UserRole``), not a
        visual row: the table is sortable, so the row moves. The cell comes from
        ``_audio_cells``, not a search down the table: there is one answer per
        word, and a novel has thousands. The word itself is
        stamped too, so a later repaint of the row cannot disagree with the cell.

        Connected across threads to the prefetch worker, therefore delivered
        queued on the GUI thread. Qt drops a queued delivery to a destroyed
        receiver; ``_closing`` covers the window between teardown starting and
        the deferred delete.

        No sorting suspension, unlike :meth:`_apply_pick_to_row`: that method
        writes several cells and has to pin the row across the batch, while
        this writes one. Qt re-sorts off ``dataChanged`` only when the changed
        column is the sort column, so a row moves here exactly when the user
        asked for that by sorting on Audio.
        """
        if self._closing or not (0 <= index < len(self._words)):
            return
        self._words[index].expression_audio_available = found
        text, sort_value, tooltip = self._audio_cell_value(self._audio_state(index))
        update_table_item(self._audio_cells[index], text, sort_value=sort_value, tooltip=tooltip)

    def _write_pick_cells(self, row: int, idx: int, chosen: TokenizedWord) -> None:
        """Write every pick-dependent cell of visual ``row`` from ``chosen``.

        The caller has already suspended sorting and blocked the table's
        signals (see :meth:`_apply_pick_to_row` for why both are load-bearing).
        """
        word = self._words[idx]
        for column, text, tooltip, copy_text in self._pick_cell_values(word, chosen):
            item = self.table.item(row, column)
            if item is not None:
                update_table_item(item, text, tooltip=tooltip, copy_text=copy_text)
        self._stamp_word_form(row, chosen)
        # The sort indicator may sit on a signal column too, and these describe
        # the sentence the pick just changed.
        for column, text, sort_value in self._signal_cell_values(chosen):
            item = self.table.item(row, column)
            if item is not None:
                update_table_item(item, text, sort_value=sort_value)
        for column, text, tooltip, copy_text in self._translation_cell_values(idx):
            item = self.table.item(row, column)
            if item is not None:
                update_table_item(item, text, tooltip=tooltip, copy_text=copy_text)
        audio_item = self.table.item(row, AUDIO_COLUMN)
        if audio_item is not None:
            text, sort_value, audio_tooltip = self._audio_cell_value(self._audio_state(idx))
            update_table_item(audio_item, text, sort_value=sort_value, tooltip=audio_tooltip)
        # A candidate variant inherits the primary's rank, so this is a
        # no-op for a sentence pick; an edited row's token has none yet.
        for column, text, sort_value in self._rank_cell_values(chosen):
            item = self.table.item(row, column)
            if item is not None:
                update_table_item(item, text, sort_value=sort_value)
        # The unstamped token of an edit falls back to the picked line, not the
        # word's first occurrence: the pick is what was edited.
        for column, text, sort_value, episode in self._position_cell_values(self._chosen.get(idx, word), chosen):
            item = self.table.item(row, column)
            if item is not None:
                update_table_item(item, text, sort_value=sort_value, tooltip=episode)

    def _apply_pick_to_row(self, idx: int, chosen: TokenizedWord) -> None:
        """Repaint every pick-dependent cell of ``idx``'s row from ``chosen``.

        The row is found by original index, not by position: the table is
        sortable, so the visual row is not ``idx``.

        Sorting is SUSPENDED for the batch, not merely signal-blocked, and that
        is load-bearing. Blocking the table's signals does not stop the re-sort —
        ``ensureSorted`` runs off the *model's* ``dataChanged`` — so if the sort
        indicator sits on one of these columns, the first of the four writes
        moves the row and the remaining three land on whatever word slid into the
        old position. Suspending sorting pins the row for the batch and re-sorts
        once, on the final values.

        The signal block is released only AFTER sorting is restored: the
        relocation's ``currentCellChanged`` would otherwise restart the focus
        debounce, whose handler clears and rebuilds the very ``sentence_list``
        the user is standing in. The two things the block costs us — scroll
        visibility and the position counter — are restored explicitly below.

        Note the search filter is deliberately NOT re-run: ``_apply_search``
        reads these same columns, so re-running it would hide or reveal rows
        under the user mid-pick. A momentarily stale filter self-corrects on the
        next keystroke; a row vanishing under the cursor does not.
        """
        row = self._visual_row_for_index(idx)
        if row is None:
            return
        sorting = self.table.isSortingEnabled()
        self.table.blockSignals(True)
        self.table.setSortingEnabled(False)
        try:
            self._write_pick_cells(row, idx, chosen)
        finally:
            if sorting:
                self.table.setSortingEnabled(True)
                # Re-enabling sorting resets the vertical header's resize mode to
                # Interactive, which drops the shared Fixed row height — same
                # reason _populate_table re-applies it after its own toggle.
                self._apply_data_surface()
            self.table.blockSignals(False)

        # The re-sort may have moved the row. Qt remaps persistent indexes, so
        # the cursor is still on this word; only the scroll position and the
        # counter need catching up, their signals having been swallowed above.
        moved_to = self._visual_row_for_index(idx)
        if moved_to is not None and moved_to != row:
            anchor = self.table.item(moved_to, 0)
            if anchor is not None:
                self.table.scrollToItem(anchor, QAbstractItemView.ScrollHint.EnsureVisible)
        self._refresh_summary()
        # The pane's full sentence is the one display the cells above cut short.
        self._refresh_chosen_sentence()

    def _preview_scene(
        self, start_time: float, video_file: Path | None = None, *, frame_time: float | None = None
    ) -> None:
        """Preview the scene for ``start_time``: seek the player / show the page.

        The single funnel for both the debounced focus path and the sentence
        candidate pick path — for manga, ``int(start_time)`` is the reading
        unit index (the parser stamps ``start_time = float(unit.index)``).

        ``frame_time`` is the instant the player parks on: the frame the card's
        screenshot will be grabbed at (:meth:`_screenshot_instant`). A separate
        keyword rather than a pre-adjusted ``start_time`` ON PURPOSE — the page
        path below reads ``int(start_time)`` as a unit index, not a time, so no
        screenshot arithmetic may ever reach it. A caller that omits it parks on
        ``start_time``, which is the old behaviour, never a broken page index.

        ``video_file`` is the chosen variant's episode (season curation): when
        it differs from the displayed one the player source is swapped first.
        ``_ensure_player_source`` returning False means an off-thread context
        resolve is in flight and will re-fire this preview itself.
        """
        if self._closing:
            return
        if self._show_player and hasattr(self, "player_widget"):
            if self._ensure_player_source(video_file):
                self.player_widget.seek_seconds(start_time if frame_time is None else frame_time)
                self.player_widget.pause()
                # Parked on the card's frame, but Play hears the line from its start.
                self.player_widget.set_play_from(start_time)
            else:
                # The episode the cursor left must not play on until the swap
                # lands: the play/pause key is gated off until then.
                self.player_widget.pause()
        if self._show_image:
            self._focused_unit_index = int(start_time)
            if self._clip_audio is not None:
                # A new card: the previous card's line stops, and Play follows
                # this card's own clip (disabled when it has none).
                self._clip_audio.stop()
                self.play_clip_button.setEnabled(self._focused_clip() is not None)
            self._request_page_image(int(start_time))

    def _focused_clip(self) -> Path | None:
        """The focused card's own audio file (Anki-deck runs), if it is on disk."""
        if self._focused_unit_index is None or self._page_units is None:
            return None
        unit = self._page_units.get(self._focused_unit_index)
        clip = unit.audio_ref if unit is not None else None
        return clip if clip is not None and clip.is_file() else None

    def _play_focused_clip(self) -> None:
        """Play the focused card's own clip from its start."""
        clip = self._focused_clip()
        if self._closing or self._clip_audio is None or clip is None:
            return
        self._clip_audio.play(clip)

    def _ensure_player_source(self, video_file: Path | None) -> bool:
        """Point the player at ``video_file``'s episode (season curation).

        True → the player already shows (or is now synchronously loading) the
        right episode; the caller may seek immediately, because
        ``seek_seconds`` self-defers a pre-file-loaded seek via its pending-
        seek mechanism. False → an off-thread resolve is in flight; its
        callback re-fires the preview. Single-episode dialogs (no resolver)
        always return True.
        """
        ctx = self._media_context
        if video_file is None or ctx is None or ctx.context_resolver is None:
            return True
        if video_file == self._displayed_media_video:
            return True
        cached = self._media_ctx_cache.get(video_file)
        if cached is not None:
            self._apply_media_context(cached)
            return True
        resolver = ctx.context_resolver

        def on_done(result: object) -> None:
            new_ctx = result if isinstance(result, CurationMediaContext) else None
            # A second resolve of the same episode (dispatched before the first
            # landed) has nothing to add, and its re-seek would stop playback.
            if self._closing or video_file in self._media_ctx_cache:
                return
            if new_ctx is None:
                # Table-only degradation for this word: keep the current
                # episode showing rather than blocking curation on media.
                logger.warning("Season curation: no media context for %s", video_file.name)
                return
            # Cached and booked even when the user has moved on: the restamp of
            # a pick from this episode runs only here. The player swap and the
            # preview follow the FOCUSED word, not the order resolves land in.
            self._media_ctx_cache[video_file] = new_ctx
            word, idx = self._pending_word, self._pending_index
            chosen = self._chosen.get(idx, word) if word is not None and idx is not None else None
            focused_here = chosen is not None and chosen.video_file == video_file
            if focused_here:
                self._apply_media_context(new_ctx)
            # The column shows as soon as any episode of the season has a
            # translation track, not only the first. Owner ruling of 2026-11-13.
            if new_ctx.secondary_entries and not self._has_translations:
                self._has_translations = True
                self._apply_translation_column_gate()
            self._repaint_translation_cells(video_file)
            # Not an edited pick: the edit was written against the unmerged line.
            for pick in [
                i
                for i in self._unstamped_picks
                if i not in self._sentence_edits and self._chosen.get(i, self._words[i]).video_file == video_file
            ]:
                self._restamp_auto_expansion(self._chosen[pick], pick)
            self._repaint_expanded_rows(video_file)
            if focused_here and chosen is not None and idx is not None:
                # Re-fire the preview for the still-focused word.
                window = self._expanded_window(chosen, idx)
                self._preview_scene(
                    chosen.start_time if window is None else window.start,
                    video_file,
                    frame_time=self._screenshot_instant(chosen, idx, window),
                )

        def on_error(message: str) -> None:
            logger.warning(
                "Season curation: media context build failed for %s: %s",
                video_file.name,
                message,
            )

        run_off_thread(self, lambda: resolver(video_file), on_done, on_error)
        return False

    def _apply_media_context(self, ctx: CurationMediaContext) -> None:
        """Swap the player to ``ctx``'s episode (source + subtitle overlay)."""
        self.player_widget.set_source(
            ctx.video_file,  # type: ignore[arg-type]  # resolver never maps to None videos
            ctx.subtitle_entries,
            ctx.offset,
            audio_track_override=ctx.audio_track_override,
            secondary_entries=ctx.secondary_entries,
            secondary_offset=ctx.secondary_offset,
        )
        self._displayed_media_video = ctx.video_file
        # The landed context may make the focused word's neighbors resolvable,
        # and it decides whether the frame on screen is the focused word's.
        self._refresh_expansion_buttons()
        self._refresh_frame_buttons()

    def _repaint_translation_cells(self, video_file: Path) -> None:
        """Paint ``video_file``'s rows' Translation cells from its own track, now that it landed.

        Until then ``_translation_cell_values`` leaves them empty rather than
        matching another episode's cues at the same timestamps.
        """
        if not self._has_translations:
            return
        sorting = self.table.isSortingEnabled()
        self.table.blockSignals(True)
        self.table.setSortingEnabled(False)
        try:
            for row in range(self.table.rowCount()):
                anchor = self.table.item(row, 0)
                if anchor is None:
                    continue
                idx = anchor.data(Qt.ItemDataRole.UserRole)
                if self._chosen.get(idx, self._words[idx]).video_file != video_file:
                    continue
                for column, text, tooltip, copy_text in self._translation_cell_values(idx):
                    item = self.table.item(row, column)
                    if item is not None:
                        update_table_item(item, text, tooltip=tooltip, copy_text=copy_text)
        finally:
            if sorting:
                self.table.setSortingEnabled(True)
                self._apply_data_surface()
            self.table.blockSignals(False)

    def _repaint_expanded_rows(self, video_file: Path) -> None:
        """Show ``video_file``'s merged rows now that its cues have landed.

        Season curation resolves each episode's media context lazily, and
        ``_expansion_entries`` has no cues for an unresolved one — so a row
        carrying the automatic merge's stamp paints its FRAGMENT until the
        context arrives, while ``get_selected_words`` still ships the stamp.
        This is the first moment the two can be made to agree; the focused row
        also reseeds the clip strip and the Sentences pane's full sentence,
        both shown from the same fragment.
        """
        targets = [
            idx
            for idx in range(len(self._words))
            if self._line_expansions.get(idx, (0, 0)) != (0, 0)
            and self._chosen.get(idx, self._words[idx]).video_file == video_file
        ]
        if not targets:
            return
        # One original-index -> visual-row map and ONE sort suspension for the
        # whole episode: _apply_pick_to_row's per-call suspension re-sorts the
        # entire table each time, which made a season-sized table freeze for
        # seconds when an episode with many merged rows landed.
        rows: dict[int, int] = {}
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None:
                rows[item.data(Qt.ItemDataRole.UserRole)] = row
        sorting = self.table.isSortingEnabled()
        self.table.blockSignals(True)
        self.table.setSortingEnabled(False)
        try:
            for idx in targets:
                visual = rows.get(idx)
                if visual is not None:
                    self._write_pick_cells(visual, idx, self._sentence_edits.get(idx) or self._shown_line(idx))
        finally:
            if sorting:
                self.table.setSortingEnabled(True)
                self._apply_data_surface()
            self.table.blockSignals(False)
        pending = self._pending_index
        if pending in targets:
            # The re-sort may have moved the focused row; its scroll signal was
            # swallowed above. The clip strip was seeded from the fragment.
            moved_to = self._visual_row_for_index(pending)
            anchor = self.table.item(moved_to, 0) if moved_to is not None else None
            if anchor is not None:
                self.table.scrollToItem(anchor, QAbstractItemView.ScrollHint.EnsureVisible)
            self._seed_clip_editor(self._chosen.get(pending, self._words[pending]), pending)
            self._refresh_chosen_sentence()
        self._refresh_summary()

    def _chosen_episode_displayed(self) -> bool:
        """Whether the player shows the focused word's episode.

        Always True for single-episode dialogs. Season curation gates the
        clip audition and Space play on this: while a source swap is still in
        flight, playing would audition the chosen clip window against the
        PREVIOUS episode's video.
        """
        word, idx = self._pending_word, self._pending_index
        if word is None or idx is None:
            return True
        chosen = self._chosen.get(idx, word)
        return chosen.video_file is None or chosen.video_file == self._displayed_media_video

    def _request_page_image(self, unit_index: int) -> None:
        """Show the page image (with block highlight) for ``unit_index``.

        Loads off-thread with a generation-counter stale-guard; decoded pages
        are LRU-cached so consecutive words on one page render instantly.
        """
        if self._closing or not hasattr(self, "page_image_view"):
            return
        # Bump on EVERY request (hit or miss): a newer request must supersede
        # any in-flight load, otherwise a cache hit could be clobbered by a
        # slower earlier miss that still carries the current generation.
        self._page_request_gen += 1
        gen = self._page_request_gen

        assert self._page_units is not None  # guarded by self._show_image
        unit = self._page_units.get(unit_index)
        if unit is None or unit.image_ref is None:
            caption = unit.location_label if unit is not None else ""
            missing = (
                self.tr("This card has no picture") if self._units_are_cards else self.tr("No page image for this word")
            )
            self.page_image_view.show_message(missing, caption)
            return
        ref = unit.image_ref
        box = unit.block_box
        caption = unit.location_label

        cached = self._page_cache.get(ref)
        if cached is not None:
            self._page_cache.move_to_end(ref)
            pixmap, _byte_count = cached
            self.page_image_view.show_page(pixmap, box, caption)
            return

        def on_done(image: object) -> None:
            # Gen check FIRST: it reads only a plain Python attribute, so a
            # late result after dialog teardown returns before touching any
            # Qt object (teardown bumps the generation).
            if gen != self._page_request_gen:
                return
            assert isinstance(image, QImage)
            pixmap = QPixmap.fromImage(image)
            self._page_cache[ref] = (pixmap, image.sizeInBytes())
            while (
                len(self._page_cache) > _PAGE_CACHE_CAP
                or sum(byte_count for _, byte_count in self._page_cache.values()) > _PAGE_CACHE_MAX_BYTES
            ):
                self._page_cache.popitem(last=False)
            self.page_image_view.show_page(pixmap, box, caption)

        def on_error(message: str) -> None:
            if gen != self._page_request_gen:
                return
            logger.warning("page image load failed for %s: %s", ref, message)
            failed = (
                self.tr("Could not load this card's picture")
                if self._units_are_cards
                else self.tr("Could not load page image")
            )
            self.page_image_view.show_message(failed, caption)

        # QImage decodes off-thread (thread-safe); QPixmap conversion happens
        # in on_done on the GUI thread (QPixmap is GUI-thread-only).
        run_off_thread(self, lambda: load_page_qimage(ref), on_done, on_error)

    def _visual_row_for_index(self, idx: int) -> int | None:
        """Find the table row whose col-0 UserRole holds original word index ``idx``."""
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == idx:
                return row
        return None

    def _stop_player(self) -> None:
        """Release preview resources when the dialog closes (any exit path).

        ``release`` (not ``stop``) so an in-flight ffprobe probe is joined: Qt
        does not forward the dialog's close to the child player widget, so a
        still-running probe worker would otherwise outlive it.

        Teardown ordering is load-bearing: the dialog is deleteLater()'d right
        after exec() returns, and destroying a running QThread child aborts the
        process. ``_closing`` is set FIRST so a pending ``_focus_timer`` tick or
        the uncancelable ``QTimer.singleShot(0)`` from ``_on_candidate_chosen``
        — either can fire after this drain but before the deferred delete — can
        no longer dispatch a fresh worker onto the dying dialog
        (``_request_page_image`` and ``_lookup_and_render`` early-return on it).

        The drain is UNCONDITIONAL. It used to run only for the manga-image
        pane, which was correct while that pane owned the only background work;
        dictionary lookups are dispatched the same way now, and a dialog with no
        tracked worker at all just drains an empty set.
        """
        self._closing = True
        editor = self._sentence_editor
        if editor is not None:
            # Window-modal child; it must not outlive the curator it edits for.
            self._sentence_editor = None
            editor.reject()
        self._focus_timer.stop()
        self._search_debounce_timer.stop()
        # Late results are dropped before touching any widget: every callback
        # checks its generation (a plain Python attribute) first.
        self._page_request_gen += 1
        self._lookup_gen += 1
        self._known_commit_gen += 1
        self._known_commit_running = False
        self._cancel_known_commit_worker()
        self._pending_lookup = None
        laggards = join_tracked_workers(self, timeout_ms=200)
        for worker in laggards:
            # Neither a PIL decode nor a dictionary query is cancelable mid-call;
            # detach laggards so the dialog's destruction never destroys a
            # running QThread. Detached workers finish harmlessly and the global
            # off-thread registry still reaps them at app close.
            worker.setParent(None)
        if self._show_player and hasattr(self, "player_widget"):
            self.player_widget.release()
        if self._clip_audio is not None:
            self._clip_audio.release()

    # ------------------------------------------------------------------
    # Right-click context menu (#43)
    # ------------------------------------------------------------------

    def _on_table_context_menu(self, pos: QPoint) -> None:
        """Show a context menu with copy actions for the focused row."""
        original_index = self._index_for_row(self.table.rowAt(pos.y()))
        if original_index is None:
            return

        menu = QMenu(self)
        # Copy verbs stay first: their positions are a contract the picker
        # tests drive the menu by. The edit verbs follow a separator.
        copy_word_action = menu.addAction(self.tr("Copy word"))
        copy_sentence_action = menu.addAction(self.tr("Copy sentence"))
        menu.addSeparator()
        edit_action = menu.addAction(self.tr("Edit word and sentence…"))
        if edit_action is not None:
            # Display-only shortcut hint: the table's own edit binding does the
            # work, and a live QAction shortcut would be a second key in the
            # same chain.
            edit_action.setShortcut(self._keys["curator.edit_sentence"])
            edit_action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
            edit_action.setEnabled(self._can_edit_sentences)
        reset_action = menu.addAction(self.tr("Reset word and sentence"))
        if reset_action is not None:
            reset_action.setEnabled(original_index in self._sentence_edits)

        vp = self.table.viewport()
        if vp is None:
            return
        action = menu.exec(vp.mapToGlobal(pos))
        if action is None:
            return
        if action == edit_action:
            self._edit_word(original_index)
            return
        if action == reset_action:
            self._reset_sentence_edit(original_index)
            return
        clipboard = QApplication.clipboard()
        if clipboard is None:
            return
        # BOTH copies read what the row shows: the edit, else the user's sentence
        # pick, else the default — the same resolution as get_selected_words.
        # Resolving it for the sentence alone is what left the menu handing back
        # the primary occurrence's word (Issue #95 on the sentence, then the same
        # leak on the word): for surface-mined POS (nouns) _swap_word_to_line
        # rebuilds surface per candidate line, and mined_form IS the surface, so
        # the pick moves column 1 too — see _pick_cell_values.
        shown = self._shown_word(original_index)
        if action == copy_word_action:
            # mined_form, not lemma: it is what column 1 shows and what becomes
            # the card front. unidic's lemma collapses kanji variants (想う→思う,
            # こと→事), so copying it handed back a different word than the one
            # being mined (Issue #107).
            clipboard.setText(shown.mined_form)
        elif action == copy_sentence_action:
            clipboard.setText(shown.sentence)

    # ------------------------------------------------------------------
    # Bulk-action helpers
    # ------------------------------------------------------------------

    def _visible_rows(self) -> list[int]:
        """Rows the search filter is currently showing, in visual order."""
        return [row for row in range(self.table.rowCount()) if not self.table.isRowHidden(row)]

    def _highlighted_rows(self) -> list[int]:
        """Visible rows in the table's selection (Ctrl/Shift+Click), in visual order."""
        selection_model = self.table.selectionModel()
        if selection_model is None:
            return []
        return sorted(
            {index.row() for index in selection_model.selectedRows() if not self.table.isRowHidden(index.row())}
        )

    def _select_all(self) -> None:
        """Include every visible row (decision D32).

        There is no longer a target *mode*. This verb, its exclude twin and
        :meth:`_include_highlighted` each own one fixed set, named and counted on
        their own button. The rule they replace — "highlighted rows if 2+, else
        all visible" — meant highlighting a single word and pressing a bulk
        button silently acted on the whole filtered list, and nothing on screen
        said which had happened.
        """
        self._set_check_state(self._visible_rows(), Qt.CheckState.Checked)

    def _deselect_all(self) -> None:
        """Exclude every visible row."""
        self._set_check_state(self._visible_rows(), Qt.CheckState.Unchecked)

    def _include_highlighted(self) -> None:
        """Include exactly the highlighted rows.

        The mirror verb — exclude the highlight — is the include/exclude key (S
        by default), which toggles it; with every row checked by default, that
        IS the exclude gesture, so a fourth button would only restate it.
        """
        self._set_check_state(self._highlighted_rows(), Qt.CheckState.Checked)

    def _set_check_state(self, rows: list[int], state: Qt.CheckState) -> None:
        self.table.blockSignals(True)
        for row in rows:
            item = self.table.item(row, 0)
            if item and self._is_checkable(item):
                item.setCheckState(state)
        self.table.blockSignals(False)
        self._refresh_summary()

    @staticmethod
    def _is_checkable(item: QTableWidgetItem) -> bool:
        """Whether a checkbox item still accepts toggling.

        Rows added to the known/ignore list have their checkable flag stripped so
        bulk actions and the include/exclude key can't re-include them (Issue #42).
        """
        return bool(item.flags() & Qt.ItemFlag.ItemIsUserCheckable)

    def _toggle_selected_rows(self) -> None:
        """Toggle checkboxes for highlighted rows, or the current row when none.

        If any target row is unchecked, all flip to Checked; otherwise all flip
        to Unchecked. Falls back to the focused row when the selection is empty
        so the include/exclude key on a single-cursor view still toggles that one row
        (Space is now play/pause — Issue #55).
        """
        rows = self._highlighted_rows()
        if not rows:
            current = self.table.currentRow()
            if current < 0 or self.table.isRowHidden(current):
                return
            rows = [current]

        items = [item for row in rows if (item := self.table.item(row, 0)) is not None and self._is_checkable(item)]
        if not items:
            return
        any_unchecked = any(item.checkState() != Qt.CheckState.Checked for item in items)
        new_state = Qt.CheckState.Checked if any_unchecked else Qt.CheckState.Unchecked

        self.table.blockSignals(True)
        for item in items:
            item.setCheckState(new_state)
        self.table.blockSignals(False)
        self._refresh_summary()

    _toggle_current_row = _toggle_selected_rows

    def _known_target_rows(self) -> list[int]:
        """Rows for "Add to Known Words": highlighted rows, else the current row.

        Unlike :meth:`_target_rows`, this never falls back to every visible row —
        ignoring an entire filtered list with one click would be too easy to
        trigger by accident.
        """
        highlighted = self._highlighted_rows()
        if highlighted:
            return highlighted
        current = self.table.currentRow()
        if current >= 0 and not self.table.isRowHidden(current):
            return [current]
        return []

    def _on_add_to_known(self) -> None:
        """Stage the target rows for the local known/ignore list, or unstage them (D34-B).

        Writes NOTHING in either direction. Staged rows are marked
        "Known · pending", greyed and excluded from this run; :meth:`accept`
        commits the stage, and every other exit throws it away with the rest of
        the review. The previous behaviour wrote immediately, so a Cancel that
        abandoned the run still excluded those words from every future one.

        The direction is decided by the target rows, not by a mode. Any row
        still active means "add", and a mixed selection stages the rest — the
        additive reading of a button whose label says Add. Only when EVERY
        target row is already staged does the click take the mark back, which is
        the moment the label flips (:meth:`_refresh_known_button` mirrors this
        rule; if the two drift the button lies about what it does).

        Undo has to live here because Cancel is not one: it discards the whole
        review, and MiningTabBase reads a rejected curator as "stop the run".
        """
        if self._commit_known_callback is None or self._known_commit_running:
            return
        targets = self._known_target_rows()
        active = [row for row in targets if self._row_is_active(row)]
        if active:
            self._stage_rows_known(active)
        elif targets:
            self._unstage_rows_known(targets)

    def _stage_rows_known(self, rows: list[int]) -> None:
        """Mark rows Known · pending and re-derive the stage."""
        self.table.blockSignals(True)
        for row in rows:
            self._mark_row_known(row)
        self.table.blockSignals(False)
        self._recompute_pending_known()
        self._refresh_summary()

    def _unstage_rows_known(self, rows: list[int]) -> None:
        """Take the Known · pending mark back off rows and re-derive the stage."""
        self.table.blockSignals(True)
        for row in rows:
            self._unmark_row_known(row)
        self.table.blockSignals(False)
        self._recompute_pending_known()
        self._refresh_summary()

    def pending_known_forms(self) -> set[str]:
        """Mined forms staged for the known list but not yet written."""
        return set(self._pending_known_forms)

    # ------------------------------------------------------------------
    # Confirm / Cancel — the Known Words stage commits here, or nowhere
    # ------------------------------------------------------------------

    def accept(self) -> None:
        """Commit the staged Known Words, then release the card selection (D34-B).

        With nothing staged this is the plain dialog accept. With a stage, the
        write happens FIRST and the dialog stays open until it succeeds: the
        selection must never reach the pipeline on the back of a write that
        failed, or the user would get cards for words they just declared known
        and lose the marks at the same time.
        """
        if self._known_commit_running:
            return  # a second Ctrl+Enter while the write is in flight
        forms = set(self._pending_known_forms)
        if not forms or self._commit_known_callback is None:
            super().accept()
            return
        self._begin_known_commit(forms)

    def reject(self) -> None:
        """Discard the staged marks along with the rest of the review.

        Blocked only while a commit is in flight, where the answer is neither
        "kept" nor "discarded" yet. Shutdown reaches past this through
        :meth:`force_reject`.
        """
        if self._known_commit_running:
            return
        super().reject()

    def closeEvent(self, a0: QCloseEvent | None) -> None:  # noqa: N802 - Qt override
        """Refuse the window X while a Known Words commit is in flight."""
        if self._known_commit_running:
            if a0 is not None:
                a0.ignore()
            return
        super().closeEvent(a0)

    def force_reject(self) -> None:
        """Reject even mid-commit — the forced path for teardown and shutdown.

        A write already running may still land (it is a single sqlite
        transaction with no cancellation point), but the review is abandoned
        and no card selection is released. Bumping the generation is what stops
        a late success from calling ``accept`` on a dialog nobody is waiting on.
        """
        self._known_commit_gen += 1
        self._known_commit_running = False
        self._cancel_known_commit_worker()
        self._set_decision_enabled(True)
        super().reject()

    def _cancel_known_commit_worker(self) -> None:
        """Silence the commit worker if it has not emitted yet. Detach is teardown's job."""
        worker = self._known_commit_worker
        self._known_commit_worker = None
        if worker is not None:
            with contextlib.suppress(RuntimeError):
                worker.cancel()

    def _set_decision_enabled(self, enabled: bool) -> None:
        """Enable/disable every control that would resolve or extend the review."""
        for button in (self.confirm_button, self.cancel_button):
            button.setEnabled(enabled)
        self.add_known_button.setEnabled(enabled and self._commit_known_callback is not None)

    def _begin_known_commit(self, forms: set[str]) -> None:
        """Write the staged forms off the GUI thread; accept only on success."""
        callback = self._commit_known_callback
        if callback is None:  # pragma: no cover - guarded by the caller
            return
        self.clear_screen_issue()
        self._known_commit_gen += 1
        self._known_commit_running = True
        self._set_decision_enabled(False)
        gen = self._known_commit_gen
        self._known_commit_worker = run_off_thread(
            self,
            lambda: callback(forms),
            partial(self._on_known_commit_done, gen),
            partial(self._on_known_commit_failed, gen),
        )

    def _on_known_commit_done(self, gen: int, _result: object) -> None:
        if gen != self._known_commit_gen or self._closing:
            return
        self._known_commit_worker = None
        self._known_commit_running = False
        self._pending_known_forms.clear()
        super().accept()

    def _on_known_commit_failed(self, gen: int, message: str) -> None:
        if gen != self._known_commit_gen or self._closing:
            return
        self._known_commit_worker = None
        self._known_commit_running = False
        self._set_decision_enabled(True)
        logger.error("Known Words commit failed, review left open: %s", message)
        self.show_screen_issue(
            ScreenIssue(
                summary=self.tr("Known Words could not be saved, so no cards were created. Confirm again to retry."),
                details=message,
            )
        )

    def _row_is_active(self, row: int) -> bool:
        """Whether a row hasn't already been marked known (checkbox still toggles)."""
        item = self.table.item(row, 0)
        return item is not None and self._is_checkable(item)

    def _mark_row_known(self, row: int) -> None:
        """Mark a row staged-known: labelled, struck through, grey, unchecked, locked."""
        check_item = self.table.item(row, 0)
        if check_item:
            # Remembered BEFORE the uncheck, so _unmark_row_known can put back
            # what the user chose instead of a default.
            self._known_prior_check[check_item.data(Qt.ItemDataRole.UserRole)] = check_item.checkState()
            check_item.setCheckState(Qt.CheckState.Unchecked)
            # Strip the checkable flag so bulk actions / the include/exclude key can't re-include it.
            check_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            # "pending" is the whole point: nothing has been written yet, and
            # Cancel will discard this. The include column is ResizeToContents,
            # so it widens to fit the label and shrinks back without it.
            check_item.setText(self.tr("Known · pending"))
        grey = QColor(128, 128, 128)
        for col in range(1, self.table.columnCount()):
            item = self.table.item(row, col)
            if item:
                font = item.font()
                font.setStrikeOut(True)
                item.setFont(font)
                item.setForeground(grey)

    def _unmark_row_known(self, row: int) -> None:
        """Undo :meth:`_mark_row_known` — the row rejoins the review.

        The exact inverse, cell for cell. The checkable flag comes back, so the
        bulk verbs and the include/exclude key can reach the row again; the "Known · pending"
        label goes, and column 0's ResizeToContents rule shrinks the column back
        on its own.

        The foreground is CLEARED rather than repainted a colour.
        ``make_table_item`` never sets one, so an empty ForegroundRole is the
        state a fresh row is in — and a hard-coded black would survive a theme
        change into an unreadable cell.
        """
        check_item = self.table.item(row, 0)
        if check_item:
            check_item.setFlags(
                Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
            )
            check_item.setText("")
            prior = self._known_prior_check.pop(check_item.data(Qt.ItemDataRole.UserRole), Qt.CheckState.Checked)
            check_item.setCheckState(prior)
        for col in range(1, self.table.columnCount()):
            item = self.table.item(row, col)
            if item:
                font = item.font()
                font.setStrikeOut(False)
                item.setFont(font)
                item.setData(Qt.ItemDataRole.ForegroundRole, None)

    def _recompute_pending_known(self) -> None:
        """Re-derive the stage from the table, which is its single source of truth.

        Stripping the checkable flag is what MAKES a row staged, so the marked
        rows ARE the stage. Re-reading them is cheaper to keep correct than
        reference-counting forms, and it means two rows printing the same mined
        form cannot have one unstage silently clear both.
        """
        forms: set[str] = set()
        for row in range(self.table.rowCount()):
            check_item = self.table.item(row, 0)
            if check_item is None or self._is_checkable(check_item):
                continue
            word_item = self.table.item(row, 1)  # "Word (mined)" column
            if word_item:
                forms.add(word_item.text())
        self._pending_known_forms = forms

    def _refresh_summary(self) -> None:
        """Re-derive everything on screen that describes the current state.

        Called after every sort, filter and checkbox change, because the
        bulk-button labels and the counter are the only places the user can read
        what a bulk action is about to do. A cursor or highlight move takes
        :meth:`_refresh_summary_text` alone: recounting a whole novel's words on
        each arrow key lags.
        """
        self._visible_count = len(self._visible_rows())
        self._included_count = sum(
            1
            for row in range(self.table.rowCount())
            if (item := self.table.item(row, 0)) and item.checkState() == Qt.CheckState.Checked
        )
        self._refresh_summary_text()

    def _refresh_summary_text(self) -> None:
        """Restate the position and the highlight against the counts already taken."""
        self._refresh_bulk_labels()
        self._update_word_count()

    def _refresh_bulk_labels(self) -> None:
        """Put each bulk verb's own live count on its own button."""
        visible = self._visible_count
        highlighted = len(self._highlighted_rows())
        for button, text in (
            (self.select_all_button, tr_format(self.tr("Include visible (%1)"), visible)),
            (self.deselect_all_button, tr_format(self.tr("Exclude visible (%1)"), visible)),
            (self.include_highlighted_button, tr_format(self.tr("Include highlighted (%1)"), highlighted)),
        ):
            button.setText(text)
            button.setAccessibleName(text)
        # A verb with an empty target is a dead control, not a silent no-op.
        self.include_highlighted_button.setEnabled(highlighted > 0)
        self._refresh_known_button()

    def _known_button_labels(self) -> tuple[str, str]:
        """The Known Words verb's two faces: ``(stage, unstage)``.

        One place, because the width pin in :meth:`_build_toolbar_row` measures
        both and :meth:`_refresh_known_button` picks between them.
        """
        return (self.tr("Add to Known Words"), self.tr("Remove from Known Words"))

    def _refresh_known_button(self) -> None:
        """Name the click this button is about to perform, for the current target.

        Mirrors :meth:`_on_add_to_known`'s rule exactly — any active target row
        means "add", every target already staged means "remove". The label is
        the only statement of which of the two a click will do, so the two rules
        are written to be read together.
        """
        add_label, remove_label = self._known_button_labels()
        targets = self._known_target_rows()
        removing = bool(targets) and not any(self._row_is_active(row) for row in targets)
        if removing:
            self.add_known_button.setText(remove_label)
            self.add_known_button.setToolTip(
                self.tr("Take the Known · pending mark back off the highlighted rows and return them to this review.")
            )
        else:
            self.add_known_button.setText(add_label)
            self.add_known_button.setToolTip(
                self.tr("Mark highlighted rows Known · pending. Confirm saves them; Cancel discards them.")
            )
        self.add_known_button.setAccessibleName(self.add_known_button.text())

    def _update_word_count(self) -> None:
        """Update the counter line: position, included total, filtered total."""
        included = self._included_count
        total = len(self._words)
        shown = self._visible_count
        current = self.table.currentRow()
        if current >= 0 and not self.table.isRowHidden(current):
            position = current + 1
            if shown != self.table.rowCount():
                position = sum(not self.table.isRowHidden(row) for row in range(position))
            text = tr_format(
                self.tr("Word %1 of %2 · %3 included · %4 shown of %5"),
                position,
                shown,
                included,
                shown,
                total,
            )
        else:
            text = tr_format(self.tr("%1 included · %2 shown of %3"), included, shown, total)
        self.word_count_label.setText(text)

    def get_selected_words(self) -> list[TokenizedWord]:
        """Return the checked words, each as the sentence variant the user picked.

        Falls back to the original word when no alternative sentence was chosen
        (the common case — single-occurrence words, or untouched multi-occurrence
        words keep their default pick).

        A word whose audio clip window was edited is returned as a COPY carrying
        that window, and likewise for a screenshot frame picked off the player.
        The copy matters: variants come from the shared ``sentence_candidates``
        list, and stamping an override onto one in place would attach this run's
        edit to an object the filter service still owns.
        """
        selected = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item and item.checkState() == Qt.CheckState.Checked:
                original_index = item.data(Qt.ItemDataRole.UserRole)
                if original_index is not None and 0 <= original_index < len(self._words):
                    word = self._chosen.get(original_index, self._words[original_index])
                    override = self._clip_overrides.get(original_index)
                    expansion = self._line_expansions.get(original_index, (0, 0))
                    frame = self._screenshot_overrides.get(original_index)
                    edited = self._sentence_edits.get(original_index)
                    # F-10: stamped only for the card front it was made for (an
                    # edit or a sentence pick that changed the front lapses it).
                    front = edited.mined_form if edited is not None else word.mined_form
                    pick = self._dictionary_picks.get(original_index)
                    dictionary = pick[1] if pick is not None and pick[0] == front else ""
                    # `expansion != word.line_expansion` rather than `!= (0, 0)`:
                    # a word may ARRIVE stamped (the automatic cue merge), and
                    # Reset has to be able to write the (0, 0) back over it.
                    if (
                        override is not None
                        or expansion != word.line_expansion
                        or frame is not None
                        or edited is not None
                        or dictionary
                    ):
                        word = dataclasses.replace(
                            word,
                            clip_override=override if override is not None else word.clip_override,
                            line_expansion=expansion,
                            screenshot_override=frame if frame is not None else word.screenshot_override,
                            # Intent, not the token: the processor re-tokenises the
                            # text after line expansions and re-ranks the result.
                            sentence_edit=(
                                SentenceEdit(edited.sentence, edited.surface_start, edited.surface_end)
                                if edited is not None
                                else word.sentence_edit
                            ),
                            dictionary_pick=dictionary or word.dictionary_pick,
                        )
                    selected.append(word)
        return selected
