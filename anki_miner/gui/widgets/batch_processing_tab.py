"""Enhanced batch processing tab with modern UI design."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtGui import QKeySequence
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.capabilities import CapabilityTarget
from anki_miner.gui.presenters import GUIPresenter, GUIProgressCallback
from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils import queue_state_store, result_copy
from anki_miner.gui.utils.keyboard_shortcuts import scoped_shortcut
from anki_miner.gui.utils.queue_state_store import QueueItemSnapshot, QueueSnapshot
from anki_miner.gui.widgets._folder_series_screen import FolderSeriesScreenBase
from anki_miner.gui.widgets.base import (
    PageWidth,
    ScreenIssue,
    configure_card_layout,
    field_label_width,
    page_filler,
)
from anki_miner.gui.widgets.enhanced import FileSelector, ModernButton, SectionHeader
from anki_miner.gui.widgets.log_widget import LogWidget
from anki_miner.gui.widgets.panels import QueuePanel
from anki_miner.gui.widgets.progress_widget import ProgressWidget
from anki_miner.models.batch_queue import QueueItem, QueueItemStatus
from anki_miner.utils.file_pairing import is_same_folder
from anki_miner.utils.i18n import tr_format

if TYPE_CHECKING:
    from anki_miner.gui.workers.batch_queue_worker import BatchQueueWorkerThread


logger = logging.getLogger(__name__)


class BatchProcessingTab(FolderSeriesScreenBase):
    """Enhanced batch processing tab with modern UI design.

    Features:
    - Add Series card with FileSelector widgets, adding a row to the queue
    - Multi-Series Queue via QueuePanel, the one run this screen has
    - Dual progress bars (overall + current episode)
    - Enhanced log widget
    """

    #: Tables and queue rows genuinely use the extra width.
    PAGE_WIDTH = PageWidth.PAGE

    #: Published so this screen's Cancel gets a live wait clock and the pinned
    #: bar gets a stage and a progress bar (D17, D22).
    TASK_ID = "run.batch"
    TASK_OWNER = CapabilityTarget("video", "batch")

    #: Stable filename for this queue's recovery snapshot (D16-C).
    QUEUE_STATE_KEY = "queue.batch"

    def __init__(
        self,
        config: AnkiMinerConfig,
        presenter: GUIPresenter,
        progress_callback: GUIProgressCallback,
        stats_service=None,
        parent=None,
    ):
        """Initialize the batch processing tab.

        Args:
            config: Application configuration
            presenter: GUI presenter for output
            progress_callback: Progress callback for updates
            stats_service: Optional statistics recording service
            parent: Optional parent widget
        """
        super().__init__(parent)
        self.config = config
        self.presenter = presenter
        self.progress_callback = progress_callback
        self.stats_service = stats_service
        self.worker_thread: BatchQueueWorkerThread | None = None
        self._is_processing = False
        self._cancel_requested = False
        self._run_failed = False
        self._run_had_item_failures = False
        self._items_done = 0
        self._items_total = 0
        self._run_terminal_ids: set[str] = set()
        self._current_item_label = ""
        # The exact series the next queue run will mine, snapshotted from the
        # panel when Mine Queue is pressed.
        self._run_selection: list = []

        # Initialize batch queue
        from anki_miner.models.batch_queue import BatchQueue

        self.batch_queue = BatchQueue()

        # Connect progress callback signals via shared base.
        self._wire_progress_callback(self.progress_callback)

        # Worker→GUI word-curation bridge (Issue #60).
        self._init_curation_bridge()

        self._setup_ui()

        # Enable drag-and-drop on the tab (subclass implements dragEnter/drop filtering).
        self._setup_drag_drop()

    def _setup_ui(self) -> None:
        """Set up the user interface."""
        # Create scroll area for tab content
        scroll_area = QScrollArea()

        # Create container widget for scroll area
        container = QWidget()
        layout = QVBoxLayout()
        layout.setSpacing(SPACING.sm)
        layout.setContentsMargins(SPACING.md, SPACING.md, SPACING.md, SPACING.md)

        # Add Series card: the folder pickers that used to run their own quick
        # pass now just add a row to the queue below.
        add_series_section = self._create_add_series_section()
        layout.addWidget(add_series_section)

        # Multi-Series Queue Panel (extracted component). It binds its rows to
        # THIS queue, so removal, reorder and edits mutate one model rather than
        # the panel keeping a second, divergent copy (D28).
        self.queue_panel = QueuePanel(queue=self.batch_queue)
        self.queue_panel.secondary_subtitle_enabled = self.config.secondary_subtitle_enabled
        self.queue_panel.process_requested.connect(self._process_queue)
        self.queue_panel.retry_requested.connect(self._retry_rows)
        self.queue_panel.queue_controls.pause_requested.connect(self._on_pause_requested)
        self.queue_panel.queue_controls.resume_requested.connect(self._on_resume_requested)
        self.queue_panel.empty_changed.connect(self._on_queue_empty_changed)
        # No stretch factor: the panel's own list makes it expand while there is
        # something to show. A stretch would keep the panel expanding even after
        # an empty queue hides that list, and the page could never hand the
        # height back.
        layout.addWidget(self.queue_panel)

        # Issue #60: opt-in word curation popup (default off). Season-level on
        # this tab: one popup per series.
        self.review_words_checkbox = QCheckBox(self.tr("Review words before mining"))
        self._bind_review_words_checkbox()
        self.review_words_checkbox.setToolTip(self.tr("Pick which words get cards, once per series."))
        layout.addWidget(self.review_words_checkbox)

        # D1: progress is shown once, in the pinned bar. The widget stays,
        # hidden, as the run's state holder and the receipt's anchor.
        self.overall_progress_widget = ProgressWidget()
        self.overall_progress_widget.hide()
        layout.addWidget(self.overall_progress_widget)
        # The run's durable end state, under the inputs (D20). The noun
        # ("series") is set per run at _begin_receipt.
        self._install_receipt(layout, self.overall_progress_widget)

        # Log widget; install_workflow_shell moves it into the Activity drawer (D6).
        self.log_widget = LogWidget(source=self.TASK_ID or type(self).__name__)

        # Stands in for the queue list while an empty queue keeps it hidden, so
        # the page's leftover height still pools below the cards instead of
        # inflating their headings.
        self.page_filler = page_filler()
        layout.addWidget(self.page_filler)

        # Connect presenter signals to log widget
        self.presenter.info_signal.connect(self.log_widget.append_info)
        self.presenter.success_signal.connect(self.log_widget.append_success)
        self.presenter.warning_signal.connect(self.log_widget.append_warning)
        self.presenter.error_signal.connect(self.log_widget.append_error)

        container.setLayout(layout)

        # Scroll, Activity drawer, pinned bar (D6). Mine Queue is the run
        # this screen is for, so it is the pinned action; Add to Queue stays
        # in its own card with the folders it reads.
        main_layout = QVBoxLayout()
        main_layout.setContentsMargins(0, 0, 0, 0)
        self._install_action_bar(
            main_layout,
            scroll_area,
            container,
            self.PAGE_WIDTH,
            primary=self.queue_panel.process_queue_button,
            secondary=(self.cancel_button,),
            log=self.log_widget,
        )
        self.setLayout(main_layout)
        self.install_issue_banner(main_layout)

        # Set up keyboard shortcuts
        self._setup_shortcuts()

    def _setup_shortcuts(self) -> None:
        """Set up tab-specific keyboard shortcuts.

        Ctrl+Enter is installed by ``_install_action_bar``, which routes it
        through the queue's own Mine Queue button; the copy that used to live
        here called ``_process_queue`` directly, so it ignored whether the button
        was enabled and could start a second run over a first.
        """
        # Ctrl+O: browse for the folder. Scoped, because Single owns Ctrl+O too
        # and both pages live in one window -- unscoped, the hidden one could win.
        scoped_shortcut(
            self,
            QKeySequence("Ctrl+O"),
            lambda: (self.video_folder_selector.browse() if hasattr(self, "video_folder_selector") else None),
        )

        # Ctrl+Shift+A: jump to the Add Series card's video folder picker. The
        # panel no longer owns a naming dialog to bind this to; FileSelector
        # itself is NoFocus with no focus proxy, so the shortcut has to reach
        # past it to the line edit it wraps.
        scoped_shortcut(self, QKeySequence("Ctrl+Shift+A"), self.video_folder_selector.input.setFocus)

    def _create_add_series_section(self) -> QFrame:
        """Create the "Add Series" card: the pickers that add a row to the queue.

        Returns:
            Frame with the Add Series controls
        """
        section = QFrame()
        section.setObjectName("card")
        layout = QVBoxLayout()
        configure_card_layout(layout)

        # Section header
        header = SectionHeader(title=self.tr("Add Series"))
        layout.addWidget(header)

        # Shared label-column width so both folder rows and the offset row line up.
        # Measure the TRANSLATED strings (see single_episode_tab): sizing on the
        # English literals clips every non-English locale.
        label_w = field_label_width(
            self.tr("Video Folder:"),
            self.tr("Subtitle Folder:"),
            self.tr("Subtitle Offset:"),
            self.tr("Translation Folder:"),
            self.tr("Translation Offset:"),
        )

        # Video folder selector
        self.video_folder_selector = FileSelector(
            label=self.tr("Video Folder:"),
            file_mode=False,
            file_filter="",
            label_width=label_w,
            history_key="video.batch.inputs",
        )
        layout.addWidget(self.video_folder_selector)

        # Subtitle folder selector
        self.subtitle_folder_selector = FileSelector(
            label=self.tr("Subtitle Folder:"),
            file_mode=False,
            file_filter="",
            label_width=label_w,
            history_key="video.batch.inputs",
        )
        layout.addWidget(self.subtitle_folder_selector)

        # Secondary-language subtitles (F7), gated on the Settings toggle. Its
        # own folder, not a language suffix inside the subtitle folder:
        # episode-number pairing consumes each subtitle once (Issue #39), so two
        # tracks for one episode cannot both be matched out of one folder.
        self.secondary_folder_selector = FileSelector(
            label=self.tr("Translation Folder:"),
            file_mode=False,
            file_filter="",
            label_width=label_w,
            history_key="video.batch.inputs",
        )
        layout.addWidget(self.secondary_folder_selector)

        # Constant subtitle offset applied to every episode pair in the folder
        # (mirrors the Single Episode tab; per-session, seeded from config).
        self._build_offset_rows(
            layout,
            label_w=label_w,
            offset_label=self.tr("Subtitle Offset:"),
            translation_label=self.tr("Translation Offset:"),
            seconds_suffix=self.tr(" seconds"),
            offset_tip=self.tr("Adjust subtitle timing for all episodes (positive = later, negative = earlier)"),
            translation_tip=self.tr("Shift the translation subtitles only (positive = later, negative = earlier)"),
        )

        self._apply_secondary_gate()

        # Action buttons
        button_layout = QHBoxLayout()
        button_layout.setSpacing(SPACING.sm)

        self.add_series_button = ModernButton(self.tr("Add to Queue"), variant="secondary")
        self.add_series_button.clicked.connect(self._add_series_from_pickers)
        self.add_series_button.setToolTip(self.tr("Add this folder pair to the queue below as a new series"))
        button_layout.addWidget(self.add_series_button)

        self.cancel_button = ModernButton(self.tr("Cancel"), variant="secondary")
        self.cancel_button.setToolTip(self.tr("Cancel processing"))
        self.cancel_button.clicked.connect(self._on_cancel_clicked)
        self.cancel_button.hide()
        button_layout.addWidget(self.cancel_button)

        button_layout.addStretch()
        layout.addLayout(button_layout)

        section.setLayout(layout)

        # No explicit minimum height: an explicit minimum OVERRIDES the (larger)
        # layout-derived one (qSmartMinSize), letting the scroll area compress the
        # card below its content and clip the selectors' status captions.
        section.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        return section

    def _add_series_from_pickers(self) -> QueueItem | None:
        """Add the Add Series card's folders as a new queue row.

        Mirrors the old quick path's clear-then-validate order (D24): the
        previous attempt's complaint is cleared before anything here can
        re-raise it, and only then are the folders checked. A successful add
        clears the pickers so the card is ready for the next series; a failed
        one leaves them exactly as the user left them.

        Returns:
            The added ``QueueItem``, or ``None`` when nothing was added.
        """
        self.clear_screen_issue()

        folders = self._get_validated_folders()
        if not folders:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Choose existing video and subtitle folders.")))
            return None

        video_folder, subtitle_folder = folders
        ok, secondary_folder = self._validated_secondary_folder(subtitle_folder)
        if not ok:
            return None

        item = self.queue_panel.add_series(
            display_name=self._unique_series_name(video_folder.name),
            video_folder=video_folder,
            subtitle_folder=subtitle_folder,
            subtitle_offset=self.offset_spinbox.value(),
            secondary_folder=secondary_folder,
            secondary_offset=self._secondary_offset(),
        )
        if item is not None:
            self._clear_add_series_pickers(secondary_folder)
        return item

    def _clear_add_series_pickers(self, secondary_folder: Path | None) -> None:
        """Reset the Add Series card so it is ready for the next series.

        ``secondary_folder`` is the folder that was actually validated for
        this fold (``None`` when the secondary picker was unused), so its
        picker is only cleared when it was actually part of what was folded.
        """
        self.video_folder_selector.clear()
        self.subtitle_folder_selector.clear()
        if secondary_folder is not None:
            self.secondary_folder_selector.clear()

    def _unique_series_name(self, base: str) -> str:
        """``base``, or ``base`` suffixed " (2)", " (3)", ... to avoid a repeat.

        Two rows sharing a display name are otherwise indistinguishable in the
        queue list; the row's own id, not its name, is what a run and its
        receipts actually address it by.
        """
        existing = {widget.display_name for widget in self.queue_panel.queue_item_widgets}
        if base not in existing:
            return base
        n = 2
        while f"{base} ({n})" in existing:
            n += 1
        return f"{base} ({n})"

    def _runnable_duplicates(self, video_folder: Path, subtitle_folder: Path) -> list[QueueItem]:
        """The pending or errored rows that already mine this exact folder pair.

        Checked before folding the Add Series card into the queue, so pressing
        Process with the same folders still sitting in the card mines that row
        again instead of adding a second, identical one beside it. A completed
        row is not a match: re-mining one on purpose already goes through
        selecting it and running it, not through this card.
        """
        return [
            item
            for item in self.batch_queue.get_all_items()
            if item.status in (QueueItemStatus.PENDING, QueueItemStatus.ERROR)
            and is_same_folder(item.video_folder, video_folder)
            and is_same_folder(item.subtitle_folder, subtitle_folder)
        ]

    def _card_matches_row(self, item: QueueItem, secondary_folder: Path | None) -> bool:
        """Whether the Add Series card's offsets and translation settings equal ``item``'s.

        The translation side counts only while the setting is on: with it off
        the run ignores a row's translation folder, so a hidden difference is
        nothing the user could see or act on. Without a translation folder on
        either side, the translation offset has nothing to shift.
        """
        if item.subtitle_offset != self.offset_spinbox.value():
            return False
        if not self.config.secondary_subtitle_enabled:
            return True
        if item.secondary_folder is None and secondary_folder is None:
            return True
        if item.secondary_folder is None or secondary_folder is None:
            return False
        return is_same_folder(item.secondary_folder, secondary_folder) and (
            item.secondary_offset == self._secondary_offset()
        )

    def _show_queued_settings_conflict(self, item: QueueItem) -> None:
        """Refuse a fold whose card differs from the queued row it names (BA-014).

        The row is never rewritten: the offset spinbox is sticky across adds,
        so copying it in could just as well overwrite a correct row offset.
        """
        summary = tr_format(
            self.tr(
                "%1 is already queued with other settings (subtitle offset %2). To use the card's "
                "settings, remove that row and add the series again, or set the card back to the "
                "queued settings."
            ),
            item.display_name,
            f"{item.subtitle_offset:+.2f} s",
        )
        details = ""
        if self.config.secondary_subtitle_enabled:
            folder = str(item.secondary_folder) if item.secondary_folder is not None else self.tr("none")
            details = "\n".join(
                (
                    tr_format(self.tr("Translation folder: %1"), folder),
                    tr_format(self.tr("Translation offset: %1"), f"{item.secondary_offset:+.2f} s"),
                )
            )
        self.show_screen_issue(ScreenIssue(summary=summary, details=details))

    def _fold_pickers_into_queue(self) -> tuple[bool, QueueItem | None]:
        """Add the Add Series card's folders to the queue before a run.

        Filling either picker is always intent: pressing Process must never
        quietly mine whatever is already queued while ignoring what is sitting
        in the card. Both pickers empty is the plain "run what is already
        queued" case, and this is then a no-op.

        Returns:
            ``(proceed, folded)``: ``proceed`` is ``False`` when the run must
            stop here (a screen issue was already raised, or the fold itself
            failed). ``folded`` is the row the card was added as or matched,
            which the run must include even when other rows are selected.
        """
        if self.video_folder_selector.path_or_none() is None and self.subtitle_folder_selector.path_or_none() is None:
            return True, None

        folders = self._get_validated_folders()
        if folders is None:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Choose existing video and subtitle folders.")))
            return False, None

        video_folder, subtitle_folder = folders
        ok, secondary_folder = self._validated_secondary_folder(subtitle_folder)
        if not ok:
            return False, None

        duplicates = self._runnable_duplicates(video_folder, subtitle_folder)
        if not duplicates:
            added = self._add_series_from_pickers()
            return added is not None, added
        match = next((item for item in duplicates if self._card_matches_row(item, secondary_folder)), None)
        if match is not None:
            self._clear_add_series_pickers(secondary_folder)
            return True, match
        self._show_queued_settings_conflict(duplicates[0])
        return False, None

    def _warn_incomplete_items(self) -> None:
        """Report every series this run skipped, in ONE banner.

        ``show_issue`` replaces whatever the banner held, so one call per row
        left the user with the last name only and no sign the others were
        skipped too. Several skips state the count and put the names in
        ``details``; a lone skip keeps saying which folder is wrong.
        """
        incomplete = self.queue_panel.get_incomplete_items()
        if not incomplete:
            return
        if len(incomplete) == 1:
            widget, issue_type = incomplete[0]
            summary = (
                tr_format(self.tr("%1 was skipped: its folders no longer exist."), widget.display_name)
                if issue_type == "invalid"
                else tr_format(self.tr("%1 was skipped: it is missing a folder."), widget.display_name)
            )
            self.show_screen_issue(ScreenIssue(summary=summary))
            return
        self.show_screen_issue(
            ScreenIssue(
                summary=tr_format(self.tr("%1 series were skipped: folders missing."), len(incomplete)),
                details="\n".join(widget.display_name for widget, _ in incomplete),
            )
        )

    def _start_queue_worker(self) -> None:
        """Create and start the queue worker thread."""
        from anki_miner.gui.workers.batch_queue_worker import BatchQueueWorkerThread

        # Tear down any prior run before building the queue worker (Windows
        # back-to-back-mining freeze: leaked sqlite/Session handles).
        self._teardown_previous_run("batch")
        self._clear_curation_cancel()

        # The panel's snapshot from Mine Queue; the pending rows are a fallback for a caller that set none.
        items = self._run_selection or [
            item for item in self.batch_queue.get_all_items() if item.status == QueueItemStatus.PENDING
        ]
        self._run_selection = []

        # Whole series per item on this path, so the receipt counts series.
        self._begin_receipt(
            len(items),
            item_noun=self.tr("series"),
            run_fields={
                "review_words": self.review_words_checkbox.isChecked(),
                "series": len(items),
                "first": [item.display_name for item in items[:5]],
            },
        )
        self._publish_task_start(self.tr("Batch mining"), total=len(items))

        curation_cb = self._curation_bridge if self.review_words_checkbox.isChecked() else None
        # Construct, connect and start under one rollback: the queue is locked
        # by now (D29-A), and a failure anywhere in here would otherwise leave it
        # frozen against a run that never began, with no thread whose `finished`
        # could ever unfreeze it.
        try:
            worker = BatchQueueWorkerThread(
                self.batch_queue,
                self.config,
                self.presenter,
                self.progress_callback,
                stats_service=self.stats_service,
                curation_callback=curation_cb,
                items=items,
            )
            self.worker_thread = worker

            worker.queue_started.connect(self._on_queue_started)
            worker.item_started.connect(self._on_item_started)
            worker.item_pairs_progress.connect(self._on_item_pairs_progress)
            worker.item_completed.connect(self._on_item_completed)
            worker.item_failed.connect(self._on_item_failed)
            worker.item_interrupted.connect(self._on_item_interrupted)
            worker.queue_finished.connect(self._on_queue_finished)
            worker.run_paused.connect(self._on_run_paused)
            worker.run_resumed.connect(self._on_run_resumed)
            # Run-level fatals (stale-dict gate, processor-build failure) emit
            # error THEN queue_finished — without the flag the terminal handler
            # would read "Complete — 0 cards created" on a failed run.
            worker.error.connect(self._on_queue_worker_error)
            # Safety net (G1): restore the action buttons once the thread ends.
            # Without it a caught run-level failure (stale-dict gate, AnkiService
            # construction) leaves the buttons stranded in the running state.
            worker.finished.connect(self._restore_buttons)
            worker.finished.connect(self._on_run_thread_finished)
            for boundary in (worker.item_started, worker.item_completed, worker.item_failed, worker.finished):
                boundary.connect(self._save_queue_state)

            self._save_queue_state()
            worker.start()
        except Exception as exc:  # noqa: BLE001 - the run never began; surface and recover
            logger.exception("BatchProcessingTab failed to start the queue worker")
            self.worker_thread = None
            self._run_failed = True
            self._on_queue_worker_error(str(exc))
            self._restore_buttons()
            self._on_run_thread_finished()

    def _empty_run_summary(self) -> str:
        """Why a Mine Queue click found nothing to mine."""
        if self.queue_panel.has_only_completed_rows():
            return self.tr("Every series is already complete. Select rows, then Run selected.")
        return self.tr("No valid series in the queue to process.")

    def _process_queue(self) -> None:
        """Process all items in queue."""
        if self._is_processing:
            return

        # A fresh attempt supersedes the complaint about the last one: the user
        # who filled the queue this banner objected to must not still be reading
        # "No valid series" over a run that is now working. After the reentrancy
        # guard, so a click landing on a live run cannot wipe that run's problem,
        # and before the checks below, which re-raise whatever is still wrong.
        self.clear_screen_issue()

        # Filled pickers are folded into the queue before it is read, so a
        # picker issue is the one thing on screen -- never overwritten by the
        # empty-queue refusal below.
        proceed, folded = self._fold_pickers_into_queue()
        if not proceed:
            return

        # The rows themselves are the model now: each one bound to a persistent
        # QueueItem when its folders validated. The queue is NOT rebuilt here --
        # doing so would mint new identities and lose the episode receipts that
        # stop a retry re-mining pairs already in Anki (D28, D30).
        self._mine_items(self.queue_panel.runnable_items(include=folded))

    def _retry_rows(self, rows: list) -> None:
        """Mine the failed rows Retry selected just reset, and nothing else."""
        if self._is_processing:
            return
        self.clear_screen_issue()
        self._mine_items(self.queue_panel.runnable_items(rows=rows))

    def _mine_items(self, items: list[QueueItem]) -> None:
        """Lock the queue and start a run over *items*, or say there is nothing to mine."""
        self._run_selection = items

        if not self._run_selection:
            self.show_screen_issue(ScreenIssue(summary=self._empty_run_summary()))
            return

        self._warn_incomplete_items()

        # Prepare UI for processing
        self._is_processing = True
        self.log_widget.clear_log()
        self._begin_run()
        self._show_cancel_state()
        self.presenter.show_info(
            tr_format(self.tr("Starting queue processing (%1 series)..."), len(self._run_selection))
        )

        # Start worker (creates processors per-item with subtitle offset)
        self._start_queue_worker()

    def _set_buttons_enabled(self, enabled: bool) -> None:
        """Enable or disable all processing buttons.

        Args:
            enabled: Whether buttons should be enabled
        """
        self.add_series_button.setEnabled(enabled)
        self.queue_panel.set_buttons_enabled(enabled)

    def _show_cancel_state(self) -> None:
        """Hide action buttons and show cancel button."""
        self.add_series_button.hide()
        self.cancel_button.setText(self.tr("Cancel"))
        self.cancel_button.setEnabled(True)
        self.cancel_button.show()
        self.queue_panel.process_queue_button.hide()  # A09: Cancel takes the primary's place
        self.queue_panel.set_buttons_enabled(False)
        # D29-A: the list is frozen for the duration, so the progress numbers,
        # the lock state and the receipt all describe the same set of series.
        self.queue_panel.set_locked(True)

    def _restore_buttons(self) -> None:
        """Restore normal button state after processing ends."""
        self._is_processing = False
        self.cancel_button.hide()
        self.queue_panel.process_queue_button.show()
        self.add_series_button.show()
        self._set_buttons_enabled(True)
        self.queue_panel.set_locked(False)
        # Cancel recovery: QThread.finished always fires, so this is the one
        # place guaranteed to replace "Cancelling…" whatever exit path the run
        # took. Idempotent with _on_queue_finished, which checks the same flag
        # on its own cancel path. The bar is left where it froze: how many
        # series were actually done is the point.
        if self._cancel_requested:
            self.overall_progress_widget.set_status(self.tr("Cancelled"))

    def _cancel_published_task(self) -> None:
        """Route a registry cancel request into this screen's own Cancel."""
        self._on_cancel_clicked()

    def _on_cancel_clicked(self) -> None:
        """Cancel the run: one verb, no prompt, and no invented progress after it."""
        self._log_run_control("cancel")
        self._cancel_requested = True
        self._publish_task_cancelling()
        # Release any open curation dialog first so the worker doesn't hang (Issue #60).
        self._cancel_active_curation_dialog()
        if self.worker_thread is not None:
            self.worker_thread.cancel()
        self.cancel_button.setText(self.tr("Cancelling…"))
        self.cancel_button.setEnabled(False)
        self.overall_progress_widget.freeze()
        self.overall_progress_widget.set_status(self.tr("Cancelling…"))

    # ------------------------------------------------------------------
    # Boundary controls (D29-A)
    # ------------------------------------------------------------------

    def _boundary_worker(self) -> BatchQueueWorkerThread | None:
        """The active queue worker, or None when nothing is running.

        Pause lands only between whole series, never mid-run inside one.
        """
        worker = self.worker_thread
        from anki_miner.gui.workers.batch_queue_worker import BatchQueueWorkerThread as _QueueWorker

        return worker if isinstance(worker, _QueueWorker) else None

    def _on_queue_empty_changed(self, is_empty: bool) -> None:
        """Show the filler exactly while the panel has hidden its list.

        The panel's list is what makes the panel take this page's leftover
        height. With the list gone that height has to land somewhere, and the
        headings are the wrong somewhere.
        """
        self.page_filler.setVisible(is_empty)

    def _on_pause_requested(self) -> None:
        """Ask the run to stop at the next series boundary."""
        worker = self._boundary_worker()
        if worker is None:
            return
        worker.request_pause_after_current()
        self.queue_panel.queue_controls.pause_button.setEnabled(False)

    def _on_resume_requested(self) -> None:
        """Let a paused run carry on."""
        worker = self._boundary_worker()
        if worker is not None:
            worker.resume()

    def _on_run_paused(self) -> None:
        """Report where the run stopped, and offer to continue from there."""
        self.queue_panel.queue_controls.set_paused(True, done=self._items_done, total=self._items_total)

    def _on_run_resumed(self) -> None:
        """Return the badge and the button to their running state."""
        self.queue_panel.queue_controls.set_paused(False)

    def _begin_run(self) -> None:
        """Reset the bar, flags, and per-run counters at run start."""
        self.overall_progress_widget.reset()
        self._cancel_requested = False
        self._run_failed = False
        self._run_had_item_failures = False
        self._items_done = 0
        self._items_total = 0
        self._run_terminal_ids = set()
        self._current_item_label = ""

    def _on_queue_worker_error(self, message: str) -> None:
        """Run-level fatal from the queue worker: flag it and surface it."""
        self._run_failed = True
        self.presenter.show_error(message)
        self._show_run_failure(message)

    def _on_queue_started(self, total_items: int) -> None:
        """Called when queue processing starts.

        Args:
            total_items: Total number of series to process
        """
        self._items_total = total_items
        self._items_done = 0
        self.overall_progress_widget.set_percent(0, self.tr("Starting queue processing..."))

    def _on_item_started(self, item_id: str, display_name: str) -> None:
        """Called when processing starts for an item.

        Render-only: the worker already set the item's status at pick time
        (it owns all QueueItem writes during a run — see
        BatchQueueWorkerThread.run). Writing status here raced the worker loop.

        Args:
            item_id: Item ID
            display_name: Display name of series
        """
        self.presenter.show_info(tr_format(self.tr("Processing series: %1"), display_name))
        self._current_item_label = tr_format(
            self.tr("Mining series %1 of %2: %3"), self._items_done + 1, self._items_total, display_name
        )
        self.overall_progress_widget.set_status(self._current_item_label)
        self.queue_panel.set_item_status(item_id, "processing")
        # A10: the series being mined is number _items_done + 1; pausing after
        # the last one would stop nothing.
        self.queue_panel.queue_controls.set_pause_available(self._items_done + 1 < self._items_total)

    def _on_item_completed(self, item_id: str, cards_created: int) -> None:
        """Called when an item completes successfully.

        Render-only: status/cards were already written by the worker before it
        emitted this signal (see BatchQueueWorkerThread.run), so completed_count
        below is accurate even while this slot lags the worker.

        Args:
            item_id: Item ID
            cards_created: Number of cards created during this run
        """
        self._record_receipt_counts(notes_added=cards_created, failed=False)
        self._advance_queue_bar(item_id)
        self.presenter.show_success(result_copy.created_cards(cards_created, self.config.anki_deck_name))

        # Update queue panel — address the completed row by id (T-30).
        cumulative_cards = cards_created
        for item in self.batch_queue.get_all_items():
            if item.id == item_id:
                cumulative_cards = max(cumulative_cards, item.cards_created)
                break
        self.queue_panel.set_processing_item_complete(item_id, cumulative_cards)

    def _on_item_failed(self, item_id: str, error_message: str, cards_created: int = 0) -> None:
        """Called when an item fails.

        Render-only: the worker already set ERROR status and error_message
        before emitting (see BatchQueueWorkerThread.run).

        Args:
            item_id: Item ID
            error_message: Error message
            cards_created: Notes confirmed earlier in this series during this run
        """
        self._run_had_item_failures = True
        self._record_receipt_counts(notes_added=cards_created, failed=True)
        self.presenter.show_error(error_message)
        self._advance_queue_bar(item_id)

        # Render the failed row with the error badge — the worker set the model
        # QueueItem's status but never drove the widget, so the row otherwise
        # stuck at "Processing" during the run and fell back to "Pending" after.
        self.queue_panel.set_item_status(item_id, "error")

    def _on_item_interrupted(self, item_id: str, cards_created: int) -> None:
        """A series cancelled between episodes: its finished episodes' notes still count.

        Render-only, like the other item slots: the worker already returned the
        item to PENDING. The receipt gains the notes but no completed or failed
        series (BA-015).
        """
        self._record_receipt_counts(notes_added=cards_created, failed=False, interrupted=True)

    def _on_item_pairs_progress(self, item_id: str, done: int, total: int) -> None:
        """Fill the bar within a series from the worker's real episode counts.

        The composed value is ``(series_done + done/total) / series_total`` —
        every quantity a count the worker actually has (``total`` is this run's
        pending-pair list for the series), so this honours the no-fabricated-
        fill rule that keeps stage weights off the bar. Monotone against the
        boundary ticks: the final ``(n, n)`` emit equals the percent
        ``_advance_queue_bar`` recomputes, and the next series' ``(0, m)``
        emit reproduces it again.

        Args:
            item_id: The series being mined (unused; the bar is run-scoped)
            done: Pairs whose attempt concluded so far in this series
            total: Pending pairs in this series for this run; ``<= 0`` no-ops
        """
        if self._items_total <= 0 or total <= 0:
            return
        fraction = min(done / total, 1.0)
        percent = int((self._items_done + fraction) / self._items_total * 100)
        self.overall_progress_widget.set_percent(percent)

    def _advance_queue_bar(self, item_id: str) -> None:
        """Advance the series-granular bar after a terminal item outcome.

        The queue path is TWO-LEVEL (one item = a series of N episodes whose
        count is unknown up front), so the bar moves per whole series here;
        between these boundary ticks ``_on_item_pairs_progress`` fills with the
        series' real episode counts, and the stage detail stays in words.

        Counted over a RUN-LOCAL set of item ids rather than the queue's
        all-time ``completed_count + failed_count``: retrying 2 failures after 8
        earlier successes made that sum read 9 then 10 against a run total of 2
        — a bar claiming "10/2" and pinned at 100% from the first item.
        """
        self._run_terminal_ids.add(item_id)
        self._items_done = len(self._run_terminal_ids)
        self.overall_progress_widget.set_composed(self._items_done, self._items_total)
        self._publish_task_count(current=self._items_done, total=self._items_total or None, detail="")

    def _on_queue_finished(
        self, total_cards: int, whitelist: object = None, not_mined: object = None, zero_cards_reason: object = None
    ) -> None:
        """Called when entire queue finishes.

        The run's summary is no longer a modal box raised from here. It is the
        inline receipt, sealed when the worker thread ends — the box fired on
        the cancel path too, congratulating the user on a run they had just
        stopped (D20).

        Args:
            total_cards: Total cards created during this run
            whitelist: The worker's ``WhitelistCoverage`` folded over every
                pair it processed, or None when no whitelist was in effect.
                This queue's worker reports counts rather than results, so the
                run's coverage arrives here instead of per item.
            not_mined: The worker's ``NotMinedReport`` folded the same way,
                or None when no pair reported one.
            zero_cards_reason: Why no pair made a card, when they all agree.
        """
        self._record_receipt_whitelist(whitelist)
        self._record_receipt_not_mined(not_mined)
        self._record_receipt_zero_cards_reason(zero_cards_reason)
        self._restore_buttons()

        self._show_terminal_progress(self.overall_progress_widget, total_cards)

        # One cause behind every failure is worth the banner; several are in the Activity Log.
        reasons = getattr(self.worker_thread, "failure_reasons", None)
        if isinstance(reasons, set) and len(reasons) == 1 and not self._run_failed:
            self._show_run_failure(next(iter(reasons)), self.tr("Some episodes could not be mined."))

        # Update queue stats
        self.queue_panel.update_stats()

        # A mid-pairs cancel returns its item to PENDING without emitting a
        # terminal signal, so its row can still read "processing" (set at
        # item-start). Re-sync every row from the worker-owned model status now
        # that the run is over — render-only and idempotent.
        _status_text = {
            QueueItemStatus.PENDING: "pending",
            QueueItemStatus.PROCESSING: "processing",
            QueueItemStatus.COMPLETED: "complete",
            QueueItemStatus.ERROR: "error",
        }
        for item in self.batch_queue.get_all_items():
            self.queue_panel.set_item_status(item.id, _status_text[item.status])

    # ------------------------------------------------------------------
    # Durable queue contents (D16-C)
    # ------------------------------------------------------------------

    def clear_queue(self) -> None:
        """Public alias for Clear, for the language switch (D16-C)."""
        self.queue_panel.clear_all()

    def queue_snapshot(self) -> QueueSnapshot:
        """Describe the series queue as folder pairs and outcomes.

        ``committed_pair_keys`` is deliberately absent. It is live run
        provenance owned by W5-T5, and a restored row is an unknown that never
        retries automatically — persisting a second, weaker copy of the write
        journal would only create somewhere for the two to disagree.
        """
        return QueueSnapshot(
            key=self.QUEUE_STATE_KEY,
            items=tuple(
                QueueItemSnapshot(
                    item_id=item.id,
                    source=queue_state_store.folder_pair_source(
                        item.video_folder,
                        item.subtitle_folder,
                        offset=item.subtitle_offset,
                        secondary=item.secondary_folder,
                        secondary_offset=item.secondary_offset,
                    ),
                    title=item.display_name,
                    status=queue_state_store.status_from_run_state(item.status.value),
                    retry_count=item.retry_count,
                    error=item.error_message or "",
                    result_count=item.cards_created,
                )
                for item in self.batch_queue.get_all_items()
            ),
        )

    def restore_queue_snapshot(self, snapshot: QueueSnapshot) -> int:
        """Rebuild the series queue from ``snapshot``; return the row count.

        A row that was mid-run comes back as an error saying so, which is what
        keeps it out of the next Mine Queue: only the user pressing Retry
        turns it back into a pending row.
        """
        if self._is_processing or self.batch_queue.get_all_items():
            return 0
        restored = 0
        for row in snapshot.items:
            source = row.source
            video = Path(str(source["video"]))
            subtitle = Path(str(source["subtitle"]))
            # Optional and unvalidated on purpose: a translation folder that has
            # since moved restores as a runnable row that mines without it,
            # never as an error (see folder_pair_source).
            secondary_raw = source.get("secondary")
            secondary = Path(str(secondary_raw)) if isinstance(secondary_raw, str) and secondary_raw else None
            status = QueueItemStatus.PENDING.value
            error = ""
            missing = row.missing_paths()
            if missing:
                status = QueueItemStatus.ERROR.value
                error = tr_format(self.tr("Folder not found: %1"), str(missing[0]))
            elif row.is_interrupted:
                status = QueueItemStatus.ERROR.value
                error = self.tr("Interrupted when Anki Miner closed")
            elif row.status == queue_state_store.STATUS_COMPLETED:
                status = QueueItemStatus.COMPLETED.value
            elif row.status == queue_state_store.STATUS_ERROR:
                status = QueueItemStatus.ERROR.value
                error = row.error
            self.queue_panel.restore_item(
                item_id=row.item_id,
                display_name=row.title,
                video_folder=video,
                subtitle_folder=subtitle,
                subtitle_offset=float(source.get("offset", 0.0) or 0.0),
                status=status,
                cards_created=row.result_count,
                retry_count=row.retry_count,
                error_message=error,
                secondary_folder=secondary,
                secondary_offset=float(source.get("secondary_offset", 0.0) or 0.0),
            )
            restored += 1
        self.queue_panel.update_stats()
        return restored

    def _compose_status(self, item_description: str) -> str | None:
        """Glue the persistent item prefix onto the stage detail.

        An empty ``item_description`` shows the prefix alone — never a dangling
        "name — ".
        """
        if item_description and self._current_item_label:
            return f"{self._current_item_label} — {item_description}"
        if item_description:
            return item_description
        return self._current_item_label or None

    def _set_progress_status(self, label: str) -> None:
        """Write the stage line onto the Overall bar, behind the item prefix."""
        status = self._compose_status(label)
        if status:
            self.overall_progress_widget.set_status(status)

    def update_config(self, config: AnkiMinerConfig) -> None:
        """Update configuration.

        Args:
            config: New configuration
        """
        self._adopt_offset_config(config)
        self._apply_secondary_gate()
        self.queue_panel.secondary_subtitle_enabled = config.secondary_subtitle_enabled
        # Not a _QueueMiningTabBase, so the shared re-seed in its update_config
        # never reaches here — the curation checkbox has to be re-seeded itself.
        self._seed_review_words_checkbox()
