"""Text sub-tab of the Reading tab: pasted-text mining.

Mines one pasted snippet per run — no file, no extracted audio (synthetic
sentence TTS, if enabled under Settings → Card Media → Text-to-speech, still
applies like any reading-sourced card) — through the shared reading pipeline. Pasted text has no
page of its own, so the one optional card picture the user picks here rides on
the ref as ``image_root`` and lands in the Picture field of every card from the
run (``services/reading/text_source.py``). Paste text,
**Mine** launches a single ephemeral :class:`ReadingQueueItem` carrying a
pathless ``kind="text"`` ref (the text is snapshotted at Mine time, so the
edit stays usable mid-run) through the shared
:class:`~anki_miner.gui.widgets._reading_mining_base._ReadingMiningTabBase`
lifecycle. Identity is deliberately constant ("Text"/"Text") — see
``services/reading/text_source.py``.

The worker OWNS the item lifecycle (it sets ``status``/``cards_created``/
``error_message`` on the item, on the worker thread, before emitting its
signals), so this tab's signal slots are READ-ONLY on item state.

No tab-level drag-drop overrides: QPlainTextEdit accepts text drops natively.
A dragged FILE is refused by :class:`_RefuseFileDrops` rather than inserted as
its own path (D50); a dragged picture becomes the card picture (A19). Text
curation is table-only (the base ``(None, lookup_fn)`` context — only manga
overrides ``_build_curation_context``).
"""

from __future__ import annotations

import contextlib
import functools
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, cast

from PyQt6.QtCore import QT_TRANSLATE_NOOP, QEvent, QObject, Qt
from PyQt6.QtGui import QDropEvent, QTextBlockFormat, QTextCursor, QTextDocument
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from anki_miner.gui.capabilities import CapabilityTarget
from anki_miner.gui.resources.styles import SPACING, TYPOGRAPHY
from anki_miner.gui.utils import file_dialogs, session_state
from anki_miner.gui.utils.content_text import apply_content_font
from anki_miner.gui.utils.dialog_paths import resolve_start_dir
from anki_miner.gui.utils.fonts import JAPANESE_BODY, apply_japanese_block_format
from anki_miner.gui.utils.run_off_thread import run_off_thread
from anki_miner.gui.widgets._reading_mining_base import _ReadingMiningTabBase
from anki_miner.gui.widgets.base import PageWidth, ScreenIssue, configure_card_layout
from anki_miner.gui.widgets.enhanced import ModernButton
from anki_miner.gui.widgets.log_widget import LogWidget
from anki_miner.gui.widgets.progress_widget import ProgressWidget
from anki_miner.languages.registry import config_language, get_profile
from anki_miner.models import MiningOutcome, result_error_text
from anki_miner.models.mining_queue import ReadyItemStatus
from anki_miner.models.reading import ReadingSourceRef
from anki_miner.models.reading_queue import ReadingQueueItem
from anki_miner.services.reading.images import validate_card_image
from anki_miner.services.reading.web_article import ArticleFetchError, WebArticle, fetch_articles, parse_url_lines
from anki_miner.utils.i18n import stop_once, tr_format

#: Suffixes the picker offers and accepts on a drop. ``prepare_card_image``
#: re-encodes everything to JPEG, so the list is about what Pillow can read.
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")
_IMAGE_FILTER_GLOB = " ".join(f"*{ext}" for ext in _IMAGE_EXTS)

#: Where the picture picker reopens (D7); the same key the old picker used.
_HISTORY_KEY = "reading.text.inputs"

#: F-14: the most addresses one Fetch takes. Fetch is an input step, not a
#: registry task with a Cancel, so this keeps the wait it can cause short.
#: The refusal string in ``_on_fetch_clicked`` names the same number.
_MAX_FETCH_ADDRESSES = 10

if TYPE_CHECKING:
    from anki_miner.config import AnkiMinerConfig
    from anki_miner.interfaces.presenter import PresenterProtocol
    from anki_miner.languages.profile import ContentTextStyle
    from anki_miner.orchestration import EpisodeProcessor


def _clear_block_leading(document: QTextDocument | None) -> None:
    """Undo :func:`apply_japanese_block_format`, back to Qt's own spacing.

    A switch away from Japanese has to reach the blocks already in the buffer:
    the leading rides on each QTextBlockFormat, so text pasted while ja was live
    keeps the ja leading until the format is merged back out.
    """
    if document is None:
        return
    # The mode argument is an int, not the enum -- same reason as the sibling
    # helper in gui/utils/fonts.py: passing the scoped member raises.
    single = cast(int, QTextBlockFormat.LineHeightTypes.SingleHeight.value)
    block_format = QTextBlockFormat()
    block_format.setLineHeight(0, single)
    cursor = QTextCursor(document)
    cursor.select(QTextCursor.SelectionType.Document)
    cursor.mergeBlockFormat(block_format)


class _RefuseFileDrops(QObject):
    """Let text land in an editor, and refuse a dragged file out loud (D50).

    ``QPlainTextEdit`` accepts a file drag and inserts its path as text, so the
    drop looks accepted and the user mines a file name. Installed on the editor
    and its viewport, this eats file drags at every stage -- so the cursor never
    promises a drop that would be wrong -- and reports the reason once, on
    release. Plain-text drags are untouched.
    """

    #: The three stages a file drag reaches. All three are eaten together, or
    #: the cursor says "yes" right up to the moment the drop is refused.
    _DRAG_STAGES = (QEvent.Type.DragEnter, QEvent.Type.DragMove, QEvent.Type.Drop)

    def __init__(
        self,
        parent: QObject,
        *,
        reason: str,
        report: Callable[[str], None],
        on_picture: Callable[[Path], None] | None = None,
    ) -> None:
        """Initialize the filter.

        Args:
            parent: Owner; keeps the filter alive as long as the editor.
            reason: The already-translated sentence shown on refusal.
            report: Where the reason goes -- the tab's Activity log.
            on_picture: Given a dragged picture file (A19); None refuses pictures like any file.
        """
        super().__init__(parent)
        self._reason = reason
        self._report = report
        self._on_picture = on_picture

    def eventFilter(self, obj: QObject | None, event: QEvent | None) -> bool:  # noqa: N802 - Qt override
        """Eat file drags; pass everything else, including text drags, through."""
        if event is None or event.type() not in self._DRAG_STAGES:
            return super().eventFilter(obj, event)
        mime = getattr(event, "mimeData", None)
        data = mime() if callable(mime) else None
        if data is None or not data.hasUrls():
            return super().eventFilter(obj, event)
        picture = self._dropped_picture(data)
        if picture is not None and self._on_picture is not None:
            # A19: the picture button replaced the old picture field, which took
            # drops. A dragged picture still lands as the card picture.
            cast(QDropEvent, event).acceptProposedAction()
            if event.type() == QEvent.Type.Drop:
                self._on_picture(picture)
            return True
        event.ignore()
        if event.type() == QEvent.Type.Drop:
            self._report(self._reason)
        return True

    def _dropped_picture(self, data) -> Path | None:
        """The one local picture file a drag carries, or None for anything else."""
        urls = data.urls()
        if len(urls) != 1 or not urls[0].isLocalFile():
            return None
        path = Path(urls[0].toLocalFile())
        return path if path.suffix.lower() in _IMAGE_EXTS and path.is_file() else None


class ReadingTextTab(_ReadingMiningTabBase):
    """Pasted-text mining sub-tab (one ephemeral item per run).

    Owns, via the base, at most one running
    :class:`~anki_miner.gui.workers.reading_queue_worker.ReadingQueueWorker`
    mining the pasted text. Button state is purely derived from the worker
    handle by :meth:`_recompute_buttons`: idle shows Mine, always enabled
    (blank text is refused in the banner, A04); a run swaps it for Cancel.

    Text curation has no media context but shows the definition pane: the
    base's ``_build_curation_context`` returns ``(None, lookup_fn)`` from the
    worker's ``curation_processor`` — this tab does NOT override it.
    """

    #: A label beside its control; a wider window buys gutters, not longer inputs.
    PAGE_WIDTH = PageWidth.PAGE

    #: Published so this screen's Cancel gets a live wait clock and the
    #: pinned bar gets a stage and a progress bar (D17, D22).
    TASK_ID = "queue.reading.text"
    TASK_OWNER = CapabilityTarget("reading", "text")
    #: Name this run carries away from this screen.
    TASK_TITLE = QT_TRANSLATE_NOOP("ReadingTab", "Text mining")

    def __init__(
        self,
        config: AnkiMinerConfig,
        processor: EpisodeProcessor | None = None,
        presenter: PresenterProtocol | None = None,
        parent: QWidget | None = None,
        stats_service: object | None = None,
    ) -> None:
        """Initialize the text sub-tab.

        Args:
            config: Frozen application configuration.
            processor: Episode processor (reused across runs within this tab).
                May be ``None`` so the tab can be constructed before the
                dictionary chain has loaded; the first run builds one lazily.
            presenter: Optional presenter for routing results.
            parent: Optional parent widget.
            stats_service: Optional ``StatsService`` reused across lazy
                processor rebuilds so reading mining sessions land in analytics.
        """
        super().__init__(config, processor, presenter, parent, stats_service)
        # F-14: the articles the last Fetch put in the box, and the box text it
        # wrote, so Mine can give each article its own Source (R17).
        self._fetching = False
        self._fetched: list[WebArticle] = []
        self._fetched_text = ""
        # The box's text before the latest edit, so one edit that replaced all
        # of it (select all, paste) is told apart from an edit of the article.
        self._box_text = ""
        self._setup_ui()
        self._recompute_buttons()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _setup_ui(self) -> None:
        """Build the tab layout: one Text card, checkbox, one bar, log."""
        scroll_area = QScrollArea()

        container = QWidget()
        layout = QVBoxLayout()
        layout.setSpacing(SPACING.sm)
        layout.setContentsMargins(SPACING.md, SPACING.md, SPACING.md, SPACING.md)

        # LogWidget: own header + Copy/Clear actions; install_workflow_shell
        # moves it into the Activity drawer (D6). Built before the card because
        # the card's controls report into it.
        self.log_widget = LogWidget(source=self.TASK_ID or type(self).__name__)

        layout.addWidget(self._create_text_card())

        # Issue #65: opt-in word curation popup (default off).
        self.review_words_checkbox = QCheckBox(self.tr("Review words before mining"))
        self._bind_review_words_checkbox()
        self.review_words_checkbox.setToolTip(self.tr("Show the word-selection popup before creating cards."))
        layout.addWidget(self.review_words_checkbox)

        # D1: the pinned bar is the one progress surface; this widget is the
        # run's hidden state holder and the receipt's anchor.
        self.overall_progress_widget = ProgressWidget()
        self.overall_progress_widget.hide()
        layout.addWidget(self.overall_progress_widget)
        # The durable end state of this same card (D20). Pasted text is always
        # one item, so the receipt never needs a noun to count.
        self._install_receipt(layout, self.overall_progress_widget)

        container.setLayout(layout)

        main_layout = QVBoxLayout()
        main_layout.setContentsMargins(0, 0, 0, 0)
        self._install_action_bar(
            main_layout,
            scroll_area,
            container,
            self.PAGE_WIDTH,
            primary=self.mine_button,
            secondary=(self.cancel_button,),
            log=self.log_widget,
        )
        self.setLayout(main_layout)

    def _create_text_card(self) -> QFrame:
        """Text card: paste area + Mine/Cancel."""
        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout()
        configure_card_layout(card_layout)

        # F-14 (R17): web addresses above the paste box. Fetch puts each page's
        # article text into the box for review; Mine then mines it with the
        # page's title and site as the card Source.
        self.url_edit = QPlainTextEdit()
        self.url_edit.setPlaceholderText(self.tr("Web addresses to fetch, one per line (https://…)"))
        self.url_edit.setAccessibleName(self.tr("Web addresses"))
        self.url_edit.setTabChangesFocus(True)
        self.url_edit.setMaximumHeight(72)
        self.fetch_button = ModernButton(self.tr("Fetch"), variant="secondary")
        self.fetch_button.setToolTip(
            self.tr("Put the article text of each web address in the box below, to check before mining.")
        )
        self.fetch_button.clicked.connect(self._on_fetch_clicked)
        url_row = QHBoxLayout()
        url_row.setSpacing(SPACING.xs)
        url_row.addWidget(self.url_edit, 1)
        url_row.addWidget(self.fetch_button, 0, Qt.AlignmentFlag.AlignTop)
        card_layout.addLayout(url_row)

        self.text_edit = QPlainTextEdit()
        self.text_edit.setPlaceholderText(
            self.tr("Paste the text you want to mine. Cards from pasted text have no sentence audio from a recording.")
        )
        self.text_edit.setMinimumHeight(140)
        # Text drops land natively; a dragged FILE used to be inserted as its
        # own path, which reads as "accepted" and mines a file name (D50). The
        # filter refuses those and says so in Activity.
        self._file_drop_filter = _RefuseFileDrops(
            self.text_edit,
            reason=self.tr("Drop or paste text here, or drop a picture for the cards; other files are not supported."),
            report=lambda reason: self.log_widget.append_warning(reason),
            on_picture=lambda path: self.set_card_picture(path),
        )
        self.text_edit.installEventFilter(self._file_drop_filter)
        viewport = self.text_edit.viewport()
        if viewport is not None:
            viewport.installEventFilter(self._file_drop_filter)
        # What the user pastes here is the text they came to mine, not interface
        # chrome: the mining language's face and a reading size (decision D45-B).
        # Applied through set_content_style so construction and an in-session
        # language switch can never disagree about what this buffer looks like.
        self._japanese_leading = False
        self.set_content_style(get_profile(config_language(self.config)).content_style)
        self.text_edit.textChanged.connect(self._recompute_buttons)
        # F-14: on the document, not textChanged, whose receivers the typography
        # tests count to prove the Japanese leading keeper is (un)wired.
        document = self.text_edit.document()
        if document is not None:
            document.contentsChange.connect(self._forget_fetch_if_replaced)
        card_layout.addWidget(self.text_edit)

        # Pasted text has no page of its own, so the one picture every card in
        # the run shares is a deliberate pick, not an extraction.
        # A19: the picture is an optional extra, so it starts as one quiet
        # button and becomes a file name with a small × once chosen. An empty
        # choice mines imageless cards exactly as before.
        self._picture_path: Path | None = None
        self.picture_button = ModernButton(self.tr("Add card picture…"), variant="secondary")
        self.picture_button.setToolTip(
            self.tr("Optional. This picture goes in the Picture field of every card from this text.")
        )
        self.picture_button.clicked.connect(self._on_add_picture_clicked)

        self.picture_row = QWidget()
        picture_layout = QHBoxLayout(self.picture_row)
        picture_layout.setContentsMargins(0, 0, 0, 0)
        picture_layout.setSpacing(SPACING.xs)
        self.picture_name_label = QLabel()
        picture_layout.addWidget(self.picture_name_label)
        self.picture_clear_button = ModernButton("✕", variant="ghost", square=True)
        self.picture_clear_button.setAccessibleName(self.tr("Remove the card picture"))
        self.picture_clear_button.setToolTip(self.tr("Remove the card picture"))
        self.picture_clear_button.clicked.connect(lambda: self.set_card_picture(None))
        picture_layout.addWidget(self.picture_clear_button)

        picture_line = QHBoxLayout()
        picture_line.setSpacing(SPACING.xs)
        picture_line.addWidget(self.picture_button)
        picture_line.addWidget(self.picture_row)
        picture_line.addStretch(1)
        card_layout.addLayout(picture_line)
        self.set_card_picture(None)

        # Mine and Cancel live in the pinned bar (D6), so a long paste cannot
        # push the run button off the screen.
        self.mine_button = ModernButton(self.tr("Mine"), variant="primary")
        self.mine_button.setToolTip(self.tr("Mine the pasted text into Anki cards."))
        self.mine_button.clicked.connect(self._on_mine_clicked)

        self.cancel_button = ModernButton(self.tr("Cancel"), variant="secondary")
        self.cancel_button.setToolTip(self.tr("Cancel the active run."))
        self.cancel_button.clicked.connect(self._on_cancel_clicked)
        self.cancel_button.hide()

        card.setLayout(card_layout)
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        return card

    def _on_add_picture_clicked(self) -> None:
        """Pick the optional card picture (reopens where the last one came from)."""

        def _on_picked(path: str) -> None:
            if path:
                session_state.remember_accepted_path(_HISTORY_KEY, path, file_mode=True)
                self.set_card_picture(Path(path))

        file_dialogs.pick_open_file(
            self,
            self.tr("Choose a card picture"),
            resolve_start_dir(None, file_mode=True, remembered_dir=session_state.remembered_directory(_HISTORY_KEY)),
            f"{self.tr('Images')} ({_IMAGE_FILTER_GLOB})",
            on_done=_on_picked,
        )

    def set_card_picture(self, path: Path | None) -> None:
        """Use ``path`` as every card's picture, or none (A19)."""
        self._picture_path = path
        self.picture_name_label.setText(path.name if path is not None else "")
        self.picture_name_label.setToolTip(str(path) if path is not None else "")
        self.picture_row.setVisible(path is not None)
        self.picture_button.setVisible(path is None)

    # ------------------------------------------------------------------
    # Web articles (F-14)
    # ------------------------------------------------------------------

    def _on_fetch_clicked(self) -> None:
        """Fetch every address in the URL box off the GUI thread (R17)."""
        if self._fetching:
            return
        self.clear_screen_issue()
        urls, rejected = parse_url_lines(self.url_edit.toPlainText())
        if rejected:
            self._report_refusal(
                self.tr("Each line must be a web address that starts with http:// or https://."),
                details="\n".join(rejected),
            )
            return
        if not urls:
            self._report_refusal(self.tr("Enter a web address first."))
            return
        if len(urls) > _MAX_FETCH_ADDRESSES:
            self._report_refusal(self.tr("Fetch takes up to 10 web addresses at a time."))
            return
        rules = get_profile(config_language(self.config)).sentence_rules
        self._fetching = True
        self.fetch_button.setEnabled(False)
        self.fetch_button.setText(self.tr("Fetching…"))
        run_off_thread(
            self,
            functools.partial(fetch_articles, urls, rules=rules),
            self._on_fetch_done,
            self._on_fetch_failed,
            on_finished=self._on_fetch_finished,
        )

    def _on_fetch_done(self, results: object) -> None:
        """Put the fetched articles in the box; log each page that failed and count them in the banner."""
        articles: list[WebArticle] = []
        failures: list[ArticleFetchError] = []
        for result in results if isinstance(results, list) else []:
            if isinstance(result, WebArticle):
                articles.append(result)
            elif isinstance(result, ArticleFetchError):
                failures.append(result)
        for failure in failures:
            self.log_widget.append_warning(
                tr_format(self.tr("Could not fetch %1: %2"), failure.url, self._fetch_failure_text(failure))
            )
        if not articles:
            if len(failures) == 1:
                summary = self._fetch_failure_text(failures[0])
            else:
                summary = self.tr("None of the pages could be fetched.")
            self.show_screen_issue(ScreenIssue(summary=summary, details="\n".join(str(f) for f in failures)))
            return
        if failures:
            self.show_screen_issue(
                ScreenIssue(
                    summary=tr_format(
                        self.tr("%1 of %2 pages could not be fetched."), len(failures), len(failures) + len(articles)
                    ),
                    details="\n".join(str(f) for f in failures),
                )
            )
        for article in articles:
            self.log_widget.append_success(tr_format(self.tr("Fetched %1."), article.source_label))
        # Replace through the cursor, not setPlainText, so Undo brings back
        # what the box held before.
        self.text_edit.selectAll()
        self.text_edit.insertPlainText("\n\n".join(article.text for article in articles))
        self._fetched = articles
        self._fetched_text = self.text_edit.toPlainText()

    def _on_fetch_failed(self, message: str) -> None:
        """An unexpected failure (not a page-level one) ends the fetch in the banner."""
        self._report_refusal(self.tr("The pages could not be fetched."), details=message)

    def _on_fetch_finished(self) -> None:
        """Every fetch outcome ends here: the button is usable again."""
        self._fetching = False
        self.fetch_button.setEnabled(True)
        self.fetch_button.setText(self.tr("Fetch"))

    def _fetch_failure_text(self, error: ArticleFetchError) -> str:
        """One translated sentence for a page that could not be fetched."""
        if error.reason == "network":
            return self.tr("The page could not be reached. Check the address and your connection.")
        if error.reason == "http_status":
            if error.status in (404, 410):
                return self.tr("This page does not exist. Check the address.")
            if error.transient:
                return self.tr("The site is not answering right now. Try again later.")
            return self.tr("The site did not send the page. Copy the text from your browser and paste it here.")
        if error.reason == "not_html":
            return self.tr("This address is not a web page.")
        if error.reason == "too_large":
            return self.tr("This page is too large to read.")
        if error.reason == "invalid_url":
            return self.tr("This is not a web address.")
        return self.tr("No article text found on this page. Copy the text from your browser and paste it here.")

    def _forget_fetch_if_replaced(self, position: int, removed: int, _added: int) -> None:
        """An emptied or wholly replaced box ends the fetched text's claim to its pages' Source.

        Select all and paste is one edit that never shows an empty box, so it
        counts as emptying it: one edit that removed every character the box
        held. A format-only change reports the same span but leaves the text
        as it was.
        """
        previous = self._box_text
        text = self.text_edit.toPlainText()
        self._box_text = text
        if not self._fetched:
            return
        replaced = position == 0 and removed >= len(previous) and text != previous
        if replaced or not text.strip():
            self._fetched = []
            self._fetched_text = ""

    # ------------------------------------------------------------------
    # Run lifecycle
    # ------------------------------------------------------------------

    def _on_mine_clicked(self) -> None:
        """Mine the pasted text as one ephemeral queue item.

        The ref snapshots the text at click time, so mid-run edits are
        harmless. A ``True`` launch swaps Mine for Cancel and resets the bar.
        """
        if self.worker_thread is not None:
            return
        # A fresh attempt supersedes the last complaint (after the reentrancy guard).
        self.clear_screen_issue()
        text = self.text_edit.toPlainText()
        if not text.strip():
            self._report_refusal(self.tr("Paste some text first."))
            return

        usable, image_root = self._picked_image()
        if not usable:  # picked but unreadable — the user already heard why
            return
        if image_root is not None and not self.config.anki_fields.get("picture"):
            # episode_processor.py gates image preparation on this same
            # mapping (picture_mapped) — an unmapped field there silently
            # drops the picked image rather than raising. Catch it here,
            # before the run starts, the same way as the unreadable-picture
            # branch above.
            self._report_refusal(
                self.tr(
                    "This card picture has no Picture field to land in. Map one"
                    " in Settings → Cards & Anki, or remove the picture."
                )
            )
            return

        if self._launch_run(self._text_items(text, image_root)):
            self._begin_progress()

    def _text_items(self, text: str, image_root: Path | None) -> list[ReadingQueueItem]:
        """The run's items: one per fetched article, or one for the box's text (F-14).

        While the box holds exactly what Fetch put there, each article is its
        own item titled "page title — site", the card Source (R17). Fetched
        text from one page that was edited keeps that page's Source: the edit
        is the review R17 asks for. Edited text from several pages can no
        longer be split back into pages, so it is mined as one text with the
        constant identity, and Activity says so. Pasted text keeps "Text" — an
        untranslated data constant, like aozora's series="Books" (see
        text_source.py).
        """
        if self._fetched and text == self._fetched_text:
            pairs = [(article.source_label, article.text) for article in self._fetched]
        elif len(self._fetched) == 1:
            pairs = [(self._fetched[0].source_label, text)]
        else:
            if self._fetched:
                self.log_widget.append_info(
                    self.tr("The fetched text was edited, so it is mined as one text without its page titles.")
                )
            pairs = [("Text", text)]
        refs = [ReadingSourceRef(kind="text", title=title, text=body, image_root=image_root) for title, body in pairs]
        return [ReadingQueueItem(source=ref, title=ref.title, kind=ref.kind) for ref in refs]

    def _picked_image(self) -> tuple[bool, Path | None]:
        """Resolve the optional card picture as ``(usable, path)``.

        No picture and a broken pick must not be confused: ``(True, None)``
        = nothing picked, mine imageless; ``(True, path)`` = use it;
        ``(False, None)`` = the user picked something this pipeline cannot
        read, so the run is refused now instead of after mining the whole text.
        """
        path = self._picture_path
        if path is None:
            return True, None
        if not validate_card_image(path):
            self._report_refusal(
                self.tr("That picture cannot be read. Pick another, or remove it to mine without one.")
            )
            return False, None
        return True, path

    def _begin_progress(self) -> None:
        """Reset the run bar and swap to the running button state."""
        self.overall_progress_widget.reset()
        self.overall_progress_widget.set_status(self.tr("Starting…"))
        self._recompute_buttons()

    def _cancel_published_task(self) -> None:
        """Route a registry cancel request into this screen's own Cancel."""
        self._on_cancel_clicked()

    def _on_cancel_clicked(self) -> None:
        """Cancel the active run."""
        self._cancel_requested = True
        # Release any open curation dialog first so the blocked worker resumes
        # instead of hanging on the curation gate (Issue #65).
        self._cancel_active_curation_dialog()
        worker = self.worker_thread
        if worker is None:
            return
        worker.cancel()
        self.cancel_button.setEnabled(False)
        self.cancel_button.setText(self.tr("Cancelling…"))
        self._freeze_run_bar(self.overall_progress_widget)

    # ------------------------------------------------------------------
    # Per-item signal slots (READ-ONLY on item state — the worker owns it)
    # ------------------------------------------------------------------

    def _on_item_started(self, idx: int) -> None:
        """Seed the status label for the (single) started item."""
        if self._item_at(idx) is None:
            return
        status = self.tr("Mining pasted text…")
        self.overall_progress_widget.set_status(status)
        self._publish_reading_status(status)

    def _on_item_progress(self, idx: int, label: str) -> None:
        """Say what the run is doing. The bar counts finished items only."""
        if label:
            self.overall_progress_widget.set_status(label)
            self._publish_reading_status(label)

    def _on_item_finished(self, idx: int, result: object, error: object, attempts: int) -> None:
        """Log the outcome and forward a success result to the presenter.

        READ-ONLY: the worker has already recorded ``status``/``cards_created``/
        ``error_message`` on the item before emitting this signal.
        """
        item = self._item_at(idx)
        if item is None:
            return
        # A worker exception arrives as a non-None error string; a non-raising
        # return (success, failure, or a cancel mid-mine) arrives as error=None
        # with the verdict inside the result. Classify both so a cancelled run
        # isn't logged as a green "Mined 0 cards." success.
        outcome = self._record_item_outcome(result, error, item.title)
        if outcome is MiningOutcome.SUCCESS:
            cards = int(getattr(result, "cards_created", 0) or 0)
            self.log_widget.append_success(tr_format(self.tr("Mined %1 cards."), cards))
            if self._presenter is not None:
                # Presenter forwarding is best-effort — the worker has already
                # recorded the result; a broken presenter slot shouldn't take
                # down the run.
                with contextlib.suppress(Exception):
                    self._presenter.show_processing_result(result)  # type: ignore[arg-type]
        elif outcome is MiningOutcome.CANCELLED:
            self.log_widget.append_info(self.tr("Cancelled."))
        else:
            message = str(error) if error is not None else result_error_text(result)
            self.log_widget.append_error(tr_format(stop_once(self.tr("Failed: %1."), message), message))

        # The bar's only honest denominator: items that reached a terminal state
        # out of items in the run.
        done = sum(1 for i in self._run_items if i.status in (ReadyItemStatus.COMPLETED, ReadyItemStatus.ERROR))
        self.overall_progress_widget.set_composed(done, len(self._run_items))
        self._publish_reading_done(done)

    def _on_queue_finished(self) -> None:
        """Single-item runs are already logged by ``_on_item_finished``."""

    def _after_run_cleanup(self) -> None:
        """Per-tab UI recovery after a run ends (called from the base cleanup slot).

        Restores the Cancel button, resets the progress bar, and recomputes
        button state. Runs on every run-exit path (success, cancel, exception).
        The pasted text is deliberately retained for re-mining with tweaks.
        """
        self.cancel_button.setText(self.tr("Cancel"))
        self.cancel_button.setEnabled(True)
        self._apply_terminal_bar_state(self.overall_progress_widget)
        self._recompute_buttons()

    # ------------------------------------------------------------------
    # Button recomputation
    # ------------------------------------------------------------------

    def set_content_style(self, style: ContentTextStyle) -> None:
        """Point the paste buffer at *style*: the face AND the leading.

        Both were captured at construction, so an in-session language switch
        left the buffer in the outgoing language's typography until the next
        launch. ``MainWindow.sync_mining_language_surfaces`` calls this on both
        switch triggers.

        The looser leading is Japanese typography, and it is a QTextBlockFormat
        rather than a stylesheet rule because Qt has no line-height -- so it
        cannot be language-scoped in the QSS and is gated here instead. Chinese
        takes Qt's own line spacing.
        """
        apply_content_font(self.text_edit, style, role=JAPANESE_BODY)
        japanese = style.font_role == "japanese"
        if japanese is not self._japanese_leading:
            # A Qt connection is not idempotent: connecting twice fires the
            # keeper twice per keystroke, and disconnecting an absent one raises.
            self._japanese_leading = japanese
            if japanese:
                self.text_edit.textChanged.connect(self._keep_japanese_leading)
            else:
                self.text_edit.textChanged.disconnect(self._keep_japanese_leading)
        document = self.text_edit.document()
        if japanese:
            apply_japanese_block_format(document)
        else:
            _clear_block_leading(document)

    def _keep_japanese_leading(self) -> None:
        """Restore the Japanese leading after a wholesale text replacement.

        Typing and pasting inherit the block format from the block being split,
        so nothing is needed there. ``setPlainText`` replaces every block and
        drops it. The guard makes the common case a single comparison, and stops
        the re-merge from re-entering through its own ``textChanged``.
        """
        document = self.text_edit.document()
        if document is None:
            return
        if document.firstBlock().blockFormat().lineHeight() == TYPOGRAPHY.japanese_leading_percent:
            return
        apply_japanese_block_format(document)

    def _recompute_buttons(self) -> None:
        """Refresh button state from the worker handle and the text edit.

        Pure derived state: a live run hides Mine and shows Cancel; idle shows
        Mine, always enabled, since a refusal (no text, an unreadable picture)
        explains itself in the banner (A04). The edit stays usable mid-run (the
        ref snapshotted the text at Mine time).
        """
        run_active = self.worker_thread is not None
        self.mine_button.setVisible(not run_active)
        self.mine_button.setEnabled(not run_active)  # A04: a refusal explains itself
        self.cancel_button.setVisible(run_active)
