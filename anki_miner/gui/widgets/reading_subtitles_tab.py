"""Subtitles sub-tab of the Reading tab: multi-file subtitle-only mining.

Mines subtitle files (``.srt``/``.ass``/``.ssa``/``.vtt``) as text — no video,
so no screenshots and no extracted sentence audio (synthetic sentence TTS, if
enabled under Settings → Card Media → Text-to-speech, still applies like any
reading-sourced card) — through the shared reading pipeline. Add files via the
multi-select picker (or drop several); **Mine** runs them sequentially as one job (one
:class:`ReadingQueueItem` per file, retained on its list row) through the shared
:class:`~anki_miner.gui.widgets._reading_mining_base._ReadingMiningTabBase`
lifecycle, composing per-file progress into one whole-run bar like the manga
sub-tab ("File N/M" in the status label). Word inspection happens via the
"Review words before mining" curation popup (no Preview — removed app-wide).

The worker OWNS the item lifecycle (it sets ``status``/``cards_created``/
``error_message`` on each item, on the worker thread, before emitting its
signals), so this tab's signal slots are READ-ONLY on item state: they update
the progress bar and log outcomes, never write status/cards/error.

Drag-drop routes through the tab, not the list widget: every dropped subtitle
file is appended to the list (deduped); a manga/novel drop earns a cross-tab
hint instead. Subtitle curation is table-only (the base ``(None, None)``
context — only manga overrides ``_build_curation_context``).

Class name is deliberately ``ReadingSubtitlesTab`` — distinct from the Utilities
main tab's legacy ``SubtitlesTab`` class (whose display name is "Utilities").
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import QT_TRANSLATE_NOOP, Qt
from PyQt6.QtGui import QDragEnterEvent, QDropEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from anki_miner.gui.capabilities import CapabilityTarget
from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils import file_dialogs, queue_state_store, session_state
from anki_miner.gui.utils.dialog_paths import resolve_start_dir
from anki_miner.gui.utils.qt_helpers import (
    COPY_ROLE,
    configure_data_view,
    data_row_height,
    install_copy_rows,
    urls_from_event,
)
from anki_miner.gui.utils.queue_state_store import QueueItemSnapshot, QueueSnapshot
from anki_miner.gui.widgets._reading_mining_base import _ReadingMiningTabBase
from anki_miner.gui.widgets.base import PageWidth, configure_card_layout, page_filler
from anki_miner.gui.widgets.enhanced import ModernButton
from anki_miner.gui.widgets.log_widget import LogWidget
from anki_miner.gui.widgets.progress_widget import ProgressWidget
from anki_miner.models import MiningOutcome, result_error_text
from anki_miner.models.mining_queue import ReadyItemStatus
from anki_miner.models.reading import ReadingSourceRef
from anki_miner.models.reading_queue import ReadingQueueItem
from anki_miner.utils.i18n import stop_once, tr_format

if TYPE_CHECKING:
    from anki_miner.config import AnkiMinerConfig
    from anki_miner.interfaces.presenter import PresenterProtocol
    from anki_miner.orchestration import EpisodeProcessor

# Extensions this tab mines (mirrors detector._SUBTITLE_EXTS; no MicroDVD .sub
# — frame-based, needs a media fps). Manga/novel drops earn a cross-tab hint.
_SUBTITLE_EXTS = (".srt", ".ass", ".ssa", ".vtt", ".smi", ".lrc")
_SUBTITLE_FILTER_GLOB = "*.srt *.ass *.ssa *.vtt *.smi *.lrc"
_MANGA_EXTS = (".mokuro", ".cbz", ".zip")
_NOVEL_EXTS = (".epub", ".txt", ".pdf")

# Stable session key for the folder this tab's Add dialog reopens in (D7).
_HISTORY_KEY = "reading.subtitles.inputs"

# How much of the file queue is always visible, counted in rows so the box
# holds the same number of files at every text scale.
_VISIBLE_FILE_ROWS = 4

# Item-data role storing each list row's ``ReadingQueueItem`` from Mine or
# restore, so a mid-run Remove/Clear can route the removed row to the
# worker's identity-keyed skip channel (the worker iterates its own frozen
# snapshot, not the live list).
_ITEM_ROLE = Qt.ItemDataRole.UserRole

# The worker is through with these rows, but it never releases a claim, so
# ``try_skip_item`` refuses them like the running one: remove without asking.
_FINISHED_STATUSES = (ReadyItemStatus.COMPLETED, ReadyItemStatus.ERROR)

# Item-data role holding each row's full path (A18). The row itself shows only
# the file name; the path lives here, in the tooltip, and in COPY_ROLE so a
# copied row still hands back the whole path. Above SORT_ROLE/COPY_ROLE
# (UserRole + 1/+2) so the data-surface roles never collide with it.
_PATH_ROLE = Qt.ItemDataRole.UserRole + 3


class ReadingSubtitlesTab(_ReadingMiningTabBase):
    """Multi-file subtitle mining sub-tab (sequential row-backed items).

    Owns, via the base, at most one running
    :class:`~anki_miner.gui.workers.reading_queue_worker.ReadingQueueWorker`
    mining the listed subtitle files. Button state is purely derived from the
    worker handle by :meth:`_recompute_buttons`: idle shows Mine, a run swaps
    it for Cancel.

    Subtitle curation has no media context but shows the definition pane: the
    base's ``_build_curation_context`` returns ``(None, lookup_fn)`` from the
    worker's ``curation_processor`` — this tab does NOT override it.
    """

    #: A label beside its control; a wider window buys gutters, not longer inputs.
    PAGE_WIDTH = PageWidth.PAGE

    #: Published so this screen's Cancel gets a live wait clock and the
    #: pinned bar gets a stage and a progress bar (D17, D22).
    TASK_ID = "queue.reading.subtitles"
    TASK_OWNER = CapabilityTarget("reading", "subtitles")
    #: Name this run carries away from this screen.
    TASK_TITLE = QT_TRANSLATE_NOOP("ReadingTab", "Subtitle mining")

    #: Stable filename for this list's recovery snapshot (D16-C).
    QUEUE_STATE_KEY = "queue.reading.subtitles"

    def __init__(
        self,
        config: AnkiMinerConfig,
        processor: EpisodeProcessor | None = None,
        presenter: PresenterProtocol | None = None,
        parent: QWidget | None = None,
        stats_service: object | None = None,
    ) -> None:
        """Initialize the subtitles sub-tab.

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

        # The queue item the worker is mining right now, tracked by identity so
        # a mid-run Remove/Clear leaves the in-flight row in place (skipping an
        # already-started item is a no-op and yanking the watched row confuses).
        # READ-ONLY on item state: this only holds a reference — the worker owns
        # status/cards_created/error_message.
        self._running_item: ReadingQueueItem | None = None

        self._setup_ui()
        self._setup_drag_drop()
        # Route ALL drops through this tab's handler: QListWidget has its own
        # drop handling that would swallow URL drops before the tab sees them.
        self.file_list.setAcceptDrops(False)
        self._recompute_buttons()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _setup_ui(self) -> None:
        """Build the tab layout: one Subtitles card, checkbox, one bar, log."""
        scroll_area = QScrollArea()

        container = QWidget()
        layout = QVBoxLayout()
        layout.setSpacing(SPACING.sm)
        layout.setContentsMargins(SPACING.md, SPACING.md, SPACING.md, SPACING.md)

        layout.addWidget(self._create_subtitles_card())

        # Issue #65: opt-in per-item word curation popup (default off).
        self.review_words_checkbox = QCheckBox(self.tr("Review words before mining"))
        self._bind_review_words_checkbox()
        self.review_words_checkbox.setToolTip(
            self.tr("Show the word-selection popup for each file before creating cards.")
        )
        layout.addWidget(self.review_words_checkbox)

        # D1: the pinned bar is the one progress surface; this widget is the
        # run's hidden state holder and the receipt's anchor.
        self.overall_progress_widget = ProgressWidget()
        self.overall_progress_widget.hide()
        layout.addWidget(self.overall_progress_widget)
        # The durable end state of this same card (D20).
        self._install_receipt(layout, self.overall_progress_widget, item_noun=self.tr("subtitle files"))
        # Stands in for the file list while an empty list keeps it hidden, so
        # the page's leftover height pools below the cards (same as the queues).
        self.page_filler = page_filler()
        layout.addWidget(self.page_filler)

        # LogWidget: own header + Copy/Clear actions; install_workflow_shell moves it into the Activity drawer (D6).
        self.log_widget = LogWidget(source=self.TASK_ID or type(self).__name__)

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

    def _create_subtitles_card(self) -> QFrame:
        """Subtitles card: file list + Add/Remove/Clear + Mine/Cancel."""
        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout()
        configure_card_layout(card_layout)

        note = QLabel(self.tr("Mines subtitle files as text — no screenshots or audio extracted from video."))
        note.setObjectName("helper-text")
        note.setWordWrap(True)
        card_layout.addWidget(note)

        # A18: an empty list is one line, not an empty box and two dead buttons.
        self.empty_label = QLabel(self.tr("Add subtitle files, or drop them here."))
        self.empty_label.setObjectName("helper-text")
        card_layout.addWidget(self.empty_label)

        self.file_list = QListWidget()
        self.file_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.file_list.setToolTip(self.tr("Subtitle files to mine, one card run per file, in list order."))
        # The list IS the queue: its order is the mining order, so sorting is
        # never enabled here. Copy hands back the full paths.
        configure_data_view(self.file_list)
        install_copy_rows(self.file_list)
        self.file_list.setMinimumHeight(_VISIBLE_FILE_ROWS * data_row_height(self.file_list))
        card_layout.addWidget(self.file_list)

        list_button_row = QHBoxLayout()
        list_button_row.setSpacing(SPACING.sm)

        self.add_files_button = ModernButton(self.tr("Add Files…"), variant="secondary")
        self.add_files_button.setToolTip(
            self.tr("Add subtitle files (.srt, .ass, .ssa, .vtt, .smi, .lrc) to the list.")
        )
        self.add_files_button.clicked.connect(self._on_add_files_clicked)
        list_button_row.addWidget(self.add_files_button)

        self.remove_selected_button = ModernButton(self.tr("Remove Selected"), variant="secondary")
        self.remove_selected_button.clicked.connect(self._on_remove_selected_clicked)
        list_button_row.addWidget(self.remove_selected_button)

        self.clear_button = ModernButton(self.tr("Clear"), variant="secondary")
        self.clear_button.clicked.connect(self._on_clear_clicked)
        list_button_row.addWidget(self.clear_button)

        list_button_row.addStretch()
        card_layout.addLayout(list_button_row)

        # Mine and Cancel live in the pinned bar (D6); the list actions above
        # stay with the list they act on.
        self.mine_button = ModernButton(self.tr("Mine"), variant="primary")
        self.mine_button.setToolTip(self.tr("Mine the listed subtitle files into Anki cards."))
        self.mine_button.clicked.connect(self._on_mine_clicked)

        self.cancel_button = ModernButton(self.tr("Cancel"), variant="secondary")
        self.cancel_button.setToolTip(self.tr("Cancel the active run."))
        self.cancel_button.clicked.connect(self._on_cancel_clicked)
        self.cancel_button.hide()

        card.setLayout(card_layout)
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        return card

    # ------------------------------------------------------------------
    # File-list management
    # ------------------------------------------------------------------

    def listed_paths(self) -> list[Path]:
        """The listed subtitle files, in list order (full paths, from ``_PATH_ROLE``)."""
        paths: list[Path] = []
        for row in range(self.file_list.count()):
            item = self.file_list.item(row)
            raw = item.data(_PATH_ROLE) if item is not None else None
            if isinstance(raw, str) and raw:
                paths.append(Path(raw))
        return paths

    def _append_path_row(self, path: Path) -> QListWidgetItem:
        """Add one row showing the file name; the full path rides on the item (A18)."""
        list_item = QListWidgetItem(path.name)
        list_item.setToolTip(str(path))
        list_item.setData(_PATH_ROLE, str(path))
        list_item.setData(COPY_ROLE, str(path))
        self.file_list.addItem(list_item)
        return list_item

    # ------------------------------------------------------------------
    # Durable queue contents (D16-C)
    # ------------------------------------------------------------------

    def queue_snapshot(self) -> QueueSnapshot:
        """Describe the file list — which IS this screen's queue — as sources.

        Dropping forty subtitle files in is exactly the twenty minutes of
        assembly D16-C refuses to throw away on quit. Each row is stored as a
        file-backed :class:`ReadingSourceRef` plus its durable outcome fields.
        """
        items = []
        for index, path in enumerate(self.listed_paths()):
            list_item = self.file_list.item(index)
            queue_item = list_item.data(_ITEM_ROLE) if list_item is not None else None
            if isinstance(queue_item, ReadingQueueItem):
                ref = queue_item.source
                status = queue_state_store.status_from_run_state(queue_item.status.value)
                error = queue_item.error_message or ""
                result_count = queue_item.cards_created
            else:
                ref = ReadingSourceRef(kind="subtitle", path=path, title=path.stem)
                status = queue_state_store.STATUS_READY
                error = ""
                result_count = 0
            source = queue_state_store.reading_source(ref)
            if source is None:
                continue
            items.append(
                QueueItemSnapshot(
                    item_id=f"{index}:{path.name}",
                    source=source,
                    title=path.name,
                    status=status,
                    error=error,
                    result_count=result_count,
                )
            )
        return QueueSnapshot(key=self.QUEUE_STATE_KEY, items=tuple(items))

    def restore_queue_snapshot(self, snapshot: QueueSnapshot) -> int:
        """Refill the list from ``snapshot``, in order; return the row count.

        Files that have since moved are reported in the log rather than listed:
        a row naming a path that no longer exists would only fail on Mine.
        Nothing runs — the list comes back and waits.
        """
        if self.worker_thread is not None or self.listed_paths():
            return 0
        restored = 0
        restored_paths: set[str] = set()
        for row in snapshot.items:
            ref = queue_state_store.reading_ref_from_source(row.source)
            if ref is None or ref.path is None:
                continue
            if not ref.path.is_file():
                self.log_widget.append_warning(tr_format(self.tr("File not found: %1"), str(ref.path)))
                continue
            path_text = str(ref.path)
            if path_text in restored_paths:
                continue
            restored_paths.add(path_text)
            item = ReadingQueueItem(source=ref, title=ref.title, kind=ref.kind)
            item.cards_created = row.result_count
            if row.is_interrupted:
                item.status = ReadyItemStatus.ERROR
                item.error_message = self.tr("Interrupted when Anki Miner closed")
            elif row.status == queue_state_store.STATUS_COMPLETED:
                item.status = ReadyItemStatus.COMPLETED
            elif row.status == queue_state_store.STATUS_ERROR:
                item.status = ReadyItemStatus.ERROR
                item.error_message = row.error
            list_item = self._append_path_row(ref.path)
            list_item.setData(_ITEM_ROLE, item)
            restored += 1
        self._recompute_buttons()
        return restored

    def _add_paths(self, paths: list[Path]) -> None:
        """Append subtitle files to the list, skipping duplicates."""
        existing = {str(p) for p in self.listed_paths()}
        for path in paths:
            text = str(path)
            if text in existing:
                continue
            existing.add(text)
            self._append_path_row(path)
        self._recompute_buttons()

    def _on_add_files_clicked(self) -> None:
        """Multi-select subtitle files into the list.

        Reopens in the folder these files last came from (D7). The first
        accepted file anchors the whole selection: a multi-select is one visit
        to one folder, so the rest say nothing new.
        """

        def _on_picked(files: list[str]) -> None:
            if files:
                session_state.remember_accepted_path(_HISTORY_KEY, files[0], file_mode=True)
                self._add_paths([Path(f) for f in files])

        file_dialogs.pick_open_files(
            self,
            self.tr("Add Subtitle Files"),
            resolve_start_dir(
                None,
                file_mode=True,
                remembered_dir=session_state.remembered_directory(_HISTORY_KEY),
            ),
            f"{self.tr('Subtitles')} ({_SUBTITLE_FILTER_GLOB})",
            on_done=_on_picked,
        )

    def _on_remove_selected_clicked(self) -> None:
        """Remove the selected rows from the list.

        Mid-run this also routes each removed row to the worker's skip channel
        so the queue worker drops it before mining (it iterates its own frozen
        snapshot, not the live list) — mirroring the YouTube/audiobook tabs. The
        in-flight row is left in place: its item has already started, so skipping
        is a no-op and yanking the row the user is watching mine only confuses.
        """
        worker = self.worker_thread
        for item in self.file_list.selectedItems():
            queue_item = item.data(_ITEM_ROLE)
            if worker is not None and queue_item is not None:
                if queue_item.status == self._status_processing:
                    continue  # leave the row currently being mined in place
                if queue_item.status not in _FINISHED_STATUSES and not worker.try_skip_item(queue_item):
                    continue
            self.file_list.takeItem(self.file_list.row(item))
        self._recompute_buttons()

    def _on_clear_clicked(self) -> None:
        """Empty the file list.

        Idle, the whole list is dropped. Mid-run the in-flight row is preserved
        and every other listed row is routed to the worker's skip channel
        (mirroring the YouTube/audiobook tabs).
        """
        worker = self.worker_thread
        if worker is None:
            self.file_list.clear()
            self._recompute_buttons()
            return
        # Reverse order so takeItem doesn't shift not-yet-visited row indices.
        for row in reversed(range(self.file_list.count())):
            list_item = self.file_list.item(row)
            if list_item is None:
                continue
            queue_item = list_item.data(_ITEM_ROLE)
            if queue_item is not None and queue_item.status == self._status_processing:
                continue  # keep the row being mined
            if (
                queue_item is not None
                and queue_item.status not in _FINISHED_STATUSES
                and not worker.try_skip_item(queue_item)
            ):
                continue
            self.file_list.takeItem(row)
        self._recompute_buttons()

    # ------------------------------------------------------------------
    # Drag-and-drop (tab-level: subtitles fill the list; manga/novels hint)
    # ------------------------------------------------------------------

    def dragEnterEvent(self, event: QDragEnterEvent | None) -> None:
        """Accept a drag holding a subtitle file or another reading kind.

        Manga/novel kinds are accepted too so the drop can be delivered and
        answered with the cross-tab hint (they never fill the list here).
        """
        if event is None:
            return
        for url in urls_from_event(event):
            local = Path(url.toLocalFile())
            suffix = local.suffix.lower()
            if suffix in _SUBTITLE_EXTS or local.is_dir() or suffix in _MANGA_EXTS or suffix in _NOVEL_EXTS:
                event.acceptProposedAction()
                return

    def dropEvent(self, event: QDropEvent | None) -> None:
        """Append ALL dropped subtitle files to the list; hint other kinds."""
        if event is None:
            return
        subtitle_paths: list[Path] = []
        manga_seen = False
        novel_seen = False
        for url in urls_from_event(event):
            local = Path(url.toLocalFile())
            suffix = local.suffix.lower()
            if suffix in _SUBTITLE_EXTS:
                subtitle_paths.append(local)
            elif local.is_dir() or suffix in _MANGA_EXTS:
                manga_seen = True
            elif suffix in _NOVEL_EXTS:
                novel_seen = True
        if subtitle_paths:
            self._add_paths(subtitle_paths)
        if manga_seen:
            self._report_refusal(self.tr("Manga is mined in the Manga tab."))
        if novel_seen:
            self._report_refusal(self.tr("Novels are mined in the Novels tab."))
        event.acceptProposedAction()

    # ------------------------------------------------------------------
    # Run lifecycle
    # ------------------------------------------------------------------

    def _on_mine_clicked(self) -> None:
        """Mine every listed file sequentially.

        Each new file is classified by ``detector.detect`` (one subtitle ref
        per valid file) into a :class:`ReadingQueueItem` stored on its list row;
        restored rows reuse their stored item, an errored one reset to READY.
        A ``True`` launch swaps Mine for
        Cancel and resets the progress bar.
        """
        if self.worker_thread is not None:
            return
        # A fresh attempt supersedes the last complaint (after the reentrancy guard).
        self.clear_screen_issue()
        paths = self.listed_paths()
        if not paths:
            self._report_refusal(self.tr("Add at least one subtitle file first."))
            return
        # A completed row is not mined again, so its file may be gone.
        missing = [p for row, p in enumerate(paths) if not p.is_file() and not self._row_completed(row)]
        if missing:
            self._report_refusal(self.tr("A listed file no longer exists."), details=str(missing[0]))
            return

        items: list[ReadingQueueItem] = []
        for row, path in enumerate(paths):
            list_item = self.file_list.item(row)
            restored_item = list_item.data(_ITEM_ROLE) if list_item is not None else None
            if isinstance(restored_item, ReadingQueueItem):
                # D16-C: an interrupted or failed row is ready to run again on an
                # explicit Mine (this tab has no Retry); the already-in-Anki gate
                # keeps a re-run from duplicating cards. Completed rows stay done.
                if restored_item.status in (ReadyItemStatus.READY, ReadyItemStatus.ERROR):
                    items.append(restored_item)
                continue
            refs = self._detect_or_report(path)
            if refs is None:
                return
            row_items = [ReadingQueueItem(source=ref, title=ref.title, kind=ref.kind) for ref in refs]
            items.extend(row_items)
            # Stamp the list row with its queue item so a mid-run Remove/Clear
            # can route it to worker.try_skip_item. Subtitle files always classify
            # to exactly one ref (detector._subtitle_ref), so row↔item is 1:1.
            if list_item is not None and row_items:
                list_item.setData(_ITEM_ROLE, row_items[0])

        if not items:
            self._report_refusal(self.tr("Every listed file has been mined. Add more files, or Clear the list."))
            return
        # Reset only once nothing can refuse, so an aborted click keeps the error.
        for item in items:
            if item.status is ReadyItemStatus.ERROR:
                item.status = ReadyItemStatus.READY
                item.error_message = None
        if self._launch_run(items):
            self._begin_progress()

    def _row_completed(self, row: int) -> bool:
        """Whether *row* already holds a mined file."""
        list_item = self.file_list.item(row)
        queue_item = list_item.data(_ITEM_ROLE) if list_item is not None else None
        return queue_item is not None and queue_item.status is ReadyItemStatus.COMPLETED

    def _begin_progress(self) -> None:
        """Reset the whole-run bar and swap to the running button state."""
        self._current_item_title = ""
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
        """Seed the status label with the started file's title.

        READ-ONLY: the worker has already set ``status`` to PROCESSING before
        emitting this signal, so this only reflects current state.
        """
        item = self._item_at(idx)
        if item is None:
            return
        # Mark the in-flight item so a mid-run Remove/Clear leaves its row alone.
        self._running_item = item
        total = len(self._run_items)
        if total > 1:
            self._current_item_title = tr_format(self.tr("File %1/%2: %3"), idx + 1, total, item.title)
        else:
            self._current_item_title = item.title
        # Status only — the composed whole-run bar never resets between files.
        self.overall_progress_widget.set_status(self._current_item_title)
        self._publish_reading_status(self._current_item_title)

    def _on_item_progress(self, idx: int, label: str) -> None:
        """Say what the file is doing. The bar counts finished files only."""
        title = getattr(self, "_current_item_title", "")
        status: str | None
        if label and title:
            status = f"{title} — {label}"
        elif label:
            status = label
        else:
            status = title or None
        if status:
            self.overall_progress_widget.set_status(status)
            self._publish_reading_status(status)

    def _on_item_finished(self, idx: int, result: object, error: object, attempts: int) -> None:
        """Log the outcome and forward a success result to the presenter.

        READ-ONLY: the worker has already recorded ``status``/``cards_created``/
        ``error_message`` on the item before emitting this signal, so this slot
        only reads them and never writes them.
        """
        item = self._item_at(idx)
        if item is None:
            return
        # Capture the title before the identity compare below: `item is
        # self._running_item` re-widens `item` to include None (mypy 2.x),
        # which would defeat the None-guard above at the .title accesses.
        title = item.title
        # Nothing is in flight between this item finishing and the next starting,
        # so its row (and any not-yet-started rows) become freely removable.
        if item is self._running_item:
            self._running_item = None

        # A worker exception arrives as a non-None error; a non-raising return
        # (success, failure, or a cancel mid-mine) arrives as error=None with the
        # verdict inside the result. Classify both so a cancelled file isn't
        # logged as a green "Mined 0 cards." success.
        outcome = self._record_item_outcome(result, error, title)
        if outcome is MiningOutcome.SUCCESS:
            cards = int(getattr(result, "cards_created", 0) or 0)
            self.log_widget.append_success(tr_format(self.tr("Mined %1: %2 cards."), title, cards))
            if self._presenter is not None:
                # Presenter forwarding is best-effort — the worker has already
                # recorded the result; a broken presenter slot shouldn't take
                # down the run.
                with contextlib.suppress(Exception):
                    self._presenter.show_processing_result(result)  # type: ignore[arg-type]
        elif outcome is MiningOutcome.CANCELLED:
            self.log_widget.append_info(tr_format(self.tr("Cancelled %1."), title))
        else:
            message = str(error) if error is not None else result_error_text(result)
            self.log_widget.append_error(tr_format(stop_once(self.tr("Failed %1: %2."), message), title, message))

        # The bar's only honest denominator: files that reached a terminal state
        # out of files in the run. It used to advance from within-file progress
        # as well, which is where the fabricated fraction came in.
        done = sum(1 for i in self._run_items if i.status in (ReadyItemStatus.COMPLETED, ReadyItemStatus.ERROR))
        self.overall_progress_widget.set_composed(done, len(self._run_items))
        self._publish_reading_done(done)

    def _on_queue_finished(self) -> None:
        """Log the whole-run outcome for a multi-file run.

        Single-file outcomes are already logged by ``_on_item_finished``. The
        lead is chosen by ``_log_queue_summary``, which swaps it on a cancelled
        run.
        """
        if len(self._run_items) <= 1:
            return
        succeeded = sum(1 for item in self._run_items if item.status == ReadyItemStatus.COMPLETED)
        failed = sum(1 for item in self._run_items if item.status == ReadyItemStatus.ERROR)
        self._log_queue_summary(self.tr("Done: %1 succeeded, %2 failed."), succeeded, failed)

    def _after_run_cleanup(self) -> None:
        """Per-tab UI recovery after a run ends (called from the base cleanup slot).

        Restores the Cancel button, resets the progress bar, and recomputes
        button state. Runs on every run-exit path (success, cancel, exception).
        """
        self._running_item = None
        self.cancel_button.setText(self.tr("Cancel"))
        self.cancel_button.setEnabled(True)
        self._apply_terminal_bar_state(self.overall_progress_widget)
        self._recompute_buttons()

    # ------------------------------------------------------------------
    # Button recomputation
    # ------------------------------------------------------------------

    def _recompute_buttons(self) -> None:
        """Refresh button and list state from the worker handle and the file list.

        Pure derived state: a live run hides Mine and shows Cancel; idle shows
        Mine, always enabled, since a refusal (empty list, vanished file,
        nothing left to mine) explains itself in the banner (A04). Add locks
        during a run (a new row would have no queue item), but Remove/Clear stay
        enabled whenever the list is non-empty — mid-run they drop rows through
        the worker's skip channel. An empty list shows one helper line instead
        of the list and its two verbs (A18).
        """
        run_active = self.worker_thread is not None
        has_items = self.file_list.count() > 0
        self.mine_button.setVisible(not run_active)
        # A04: always offered while idle; a refusal explains itself in the banner.
        self.mine_button.setEnabled(not run_active)
        self.cancel_button.setVisible(run_active)
        self.add_files_button.setEnabled(not run_active)
        self.remove_selected_button.setEnabled(has_items)
        self.clear_button.setEnabled(has_items)
        # A18: the list and its two verbs appear with the first file.
        self.empty_label.setVisible(not has_items)
        self.file_list.setVisible(has_items)
        self.remove_selected_button.setVisible(has_items)
        self.clear_button.setVisible(has_items)
        self.page_filler.setVisible(not has_items)
