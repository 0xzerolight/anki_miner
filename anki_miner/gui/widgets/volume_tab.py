"""Volume tool tab (Utilities → Volume).

Evens out the sentence audio of cards ALREADY in Anki, to the level the
mining-time "Even out audio volume" setting aims new clips at. Two steps on
``_AnkiPlanTabBase``, with Card Backfill and Deck Filter: Scan (read-only,
off-thread) measures every clip and lists the ones whose level is off; Apply
re-encodes those and stores each under its own file name. No note is edited.

There is no undo and no confirm dialog (owner ruling): the counts on screen and
the separate Apply click are the safeguard.
"""

from __future__ import annotations

import logging

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QComboBox, QFrame, QHBoxLayout, QLabel, QScrollArea, QTableWidget, QVBoxLayout, QWidget

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.capabilities import CapabilityTarget
from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils.keyboard_shortcuts import primary_action_shortcut
from anki_miner.gui.utils.qt_helpers import (
    CellRole,
    configure_data_view,
    install_copy_rows,
    install_no_scroll_on_inputs,
    make_table_item,
)
from anki_miner.gui.widgets._anki_plan_tab_base import _AnkiPlanTabBase, _PlanTabStrings
from anki_miner.gui.widgets.base import (
    PageWidth,
    ScreenIssue,
    cap_row_field,
    configure_card_layout,
    install_workflow_shell,
    page_filler,
)
from anki_miner.gui.widgets.enhanced import ModernButton, SectionHeader
from anki_miner.gui.workers.base_worker import SingleCallWorker
from anki_miner.gui.workers.fetch_workers import FetchDecksWorker
from anki_miner.gui.workers.volume_worker import VolumeApplyWorker, VolumeScanWorker
from anki_miner.services.anki_service import AnkiService
from anki_miner.services.audio_leveler import SkipReason, VolumePlan, VolumeResult
from anki_miner.utils.i18n import tr_format

logger = logging.getLogger(__name__)

_PREVIEW_ROW_CAP = 500


class VolumeTab(_AnkiPlanTabBase):
    """Scan → preview table → Apply, over the configured note type's sentence audio."""

    PAGE_WIDTH = PageWidth.PAGE

    #: Scan and Apply are two runs of one screen, so they share one id.
    TASK_ID = "tools.volume"
    TASK_OWNER = CapabilityTarget("subtitles", "volume")

    def __init__(self, config: AnkiMinerConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.config = config
        # Built here, not in the base, so every literal keeps this tab's
        # tr-context (see _anki_plan_tab_base).
        self._strings = _PlanTabStrings(
            applying=self.tr("Applying…"),
            cancelling=self.tr("Cancelling…"),
            cancelled=self.tr("Cancelled."),
            settings_changed=self.tr("Settings changed since this scan; re-scan before applying."),
            couldnt_fetch_decks=self.tr("Couldn't fetch deck names from Anki — is Anki running?"),
            worker_failed=self.tr("Volume could not finish."),
        )
        self.worker_thread: VolumeScanWorker | VolumeApplyWorker | None = None
        self._plan: VolumePlan | None = None
        self._scan_warnings: tuple[str, ...] = ()  # a volume scan has none
        self._deck_fetch_failed = False
        self._deck_worker: SingleCallWorker | None = None
        self._run_failed = False
        self._build_ui()
        self.setAcceptDrops(True)  # to answer a drop, not to take it (D50)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setSpacing(SPACING.sm)
        layout.setContentsMargins(SPACING.md, SPACING.md, SPACING.md, SPACING.md)

        self.deck_card = QFrame()
        self.deck_card.setObjectName("card")
        deck_layout = QVBoxLayout(self.deck_card)
        configure_card_layout(deck_layout)
        deck_layout.addWidget(SectionHeader(self.tr("Deck")))
        hint = QLabel(
            self.tr(
                "Even out the volume of the sentence audio on cards already in Anki. "
                "Each clip is replaced under the same file name, and there is no undo."
            )
        )
        hint.setObjectName("helper-text")
        hint.setWordWrap(True)
        deck_layout.addWidget(hint)
        self.deck_combo = QComboBox()
        self.deck_combo.setAccessibleName(self.tr("Deck"))
        self.deck_combo.addItem(self.tr("All decks"))
        self.deck_combo.currentIndexChanged.connect(self._drop_plan_for_changed_options)
        combo_row = QHBoxLayout()
        combo_row.addWidget(self.deck_combo, stretch=1)
        cap_row_field(self.deck_combo, 0)
        combo_row.addStretch()
        deck_layout.addLayout(combo_row)
        layout.addWidget(self.deck_card)

        self.scan_button = ModernButton(self.tr("Scan Anki (read-only)"), variant="primary")
        self.scan_button.clicked.connect(self._start_scan)
        self.cancel_button = ModernButton(self.tr("Cancel"), variant="secondary")
        self.cancel_button.hide()  # shown only while a scan or apply runs (E07)
        self.cancel_button.clicked.connect(self._cancel)

        # Shown once a scan has returned, and its table only when there are rows (E07).
        self.preview_card = QFrame()
        self.preview_card.setObjectName("card")
        preview_layout = QVBoxLayout(self.preview_card)
        configure_card_layout(preview_layout)
        preview_layout.addWidget(SectionHeader(self.tr("Preview")))
        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        preview_layout.addWidget(self.summary_label)

        self.preview_table = QTableWidget(0, 3)
        self.preview_table.setHorizontalHeaderLabels(
            [self.tr("Clip"), self.tr("Loudness (LUFS)"), self.tr("Change (dB)")]
        )
        self.preview_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.preview_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.preview_table.setSortingEnabled(True)
        configure_data_view(self.preview_table, number_columns=(1, 2))
        install_copy_rows(self.preview_table)
        header = self.preview_table.horizontalHeader()
        if header is not None:
            header.setStretchLastSection(False)
            header.setSectionResizeMode(0, header.ResizeMode.Stretch)
            for column in (1, 2):
                header.setSectionResizeMode(column, header.ResizeMode.ResizeToContents)
            # Opens in plan order; sorts only once the user asks.
            header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self._apply_preview_height_floor()
        self.preview_table.hide()
        preview_layout.addWidget(self.preview_table, stretch=1)
        self.preview_card.hide()
        layout.addWidget(self.preview_card)
        self.page_filler = page_filler()
        layout.addWidget(self.page_filler)

        self.apply_button = ModernButton(self.tr("Replace Clips in Anki"), variant="secondary")
        self.apply_button.setEnabled(False)
        self.apply_button.clicked.connect(self._start_apply)

        install_no_scroll_on_inputs(container)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.action_bar = install_workflow_shell(outer, QScrollArea(), container, self.PAGE_WIDTH, log=None)
        # D1: the run line folds into the pinned bar; the strip is its model, never shown.
        strip = self._create_run_status()
        strip.setParent(self)
        strip.hide()
        self.action_bar.set_keeps_last_result(True)
        self.install_issue_banner(outer)
        self._sync_action_prominence()
        primary_action_shortcut(self, self.action_bar.trigger_primary)

    # ------------------------------------------------------------------
    # Config and decks
    # ------------------------------------------------------------------

    def _drop_refusal(self) -> str:
        return self.tr("Volume works on the selected Anki deck.")

    def update_config(self, config: AnkiMinerConfig) -> None:
        """Adopt a new config and drop any held plan: its field and note type may have changed."""
        self.config = config
        self._drop_plan()
        self._sync_action_prominence()

    def _deck_combo(self) -> QComboBox:
        return self.deck_combo

    def _load_decks(self) -> None:
        try:
            service = AnkiService(self.config)
        except ValueError as exc:
            logger.warning("Volume deck fetch skipped: missing=field_mapping fallback=all_decks error=%s", exc)
            return
        worker = FetchDecksWorker(service, parent=self)
        worker.result_ready.connect(self._on_decks_fetched)
        worker.error.connect(self._on_deck_fetch_error)
        worker.finished.connect(worker.deleteLater)
        self._deck_worker = worker
        worker.start()

    def _on_deck_fetch_error(self, message: str) -> None:
        logger.warning("Volume deck fetch degraded: fallback=all_decks error=%s", message)
        self._on_decks_fetched([])

    # ------------------------------------------------------------------
    # Scan
    # ------------------------------------------------------------------

    def _start_scan(self) -> None:
        self.clear_screen_issue()
        if not self.config.anki_fields.get("audio"):
            self.show_screen_issue(
                ScreenIssue(summary=self.tr("Map the Audio Field in Settings → Cards & Anki first."))
            )
            return
        deck = self.deck_combo.currentText() if self.deck_combo.currentIndex() > 0 else None
        worker = VolumeScanWorker(self.config, deck, parent=self)
        worker.progress.connect(self._on_progress)
        worker.result_ready.connect(self._on_scan_finished)
        worker.error.connect(self._on_worker_error)
        worker.finished.connect(self._on_worker_finished)
        self.worker_thread = worker
        self._set_running(True)
        self._publish_task_start(self.tr("Volume scan"))
        self._set_run_line(self.tr("Scanning…"))
        worker.start()

    def _on_scan_finished(self, plan: VolumePlan) -> None:
        self._plan = plan if plan.changes else None
        self._populate_preview(plan)
        self.preview_card.show()
        has_rows = self.preview_table.rowCount() > 0
        self.preview_table.setVisible(has_rows)
        self.page_filler.setVisible(not has_rows)
        self.apply_button.setEnabled(self._plan is not None)
        self._sync_action_prominence()
        self._set_run_line("")

    def _populate_preview(self, plan: VolumePlan) -> None:
        rows = plan.changes[:_PREVIEW_ROW_CAP]
        # Off while rows are written, or Qt re-orders under the loop.
        was_sorting = self.preview_table.isSortingEnabled()
        self.preview_table.setSortingEnabled(False)
        try:
            self.preview_table.setRowCount(len(rows))
            for row, change in enumerate(rows):
                loudness = change.loudness.integrated
                self.preview_table.setItem(row, 0, make_table_item(change.filename))
                self.preview_table.setItem(
                    row, 1, make_table_item(f"{loudness:.1f}", CellRole.NUMBER, sort_value=loudness)
                )
                self.preview_table.setItem(
                    row, 2, make_table_item(f"{change.gain:+.1f}", CellRole.NUMBER, sort_value=change.gain)
                )
        finally:
            self.preview_table.setSortingEnabled(was_sorting)
        # Re-enabling sorting resets the shared fixed row height.
        configure_data_view(self.preview_table)
        self.summary_label.setText(self._summary_text(plan, len(rows)))

    def _summary_text(self, plan: VolumePlan, shown_rows: int) -> str:
        parts: list[str] = []
        if plan.scanned == 0:
            # Name the scope that came back empty, as Card Backfill does.
            if plan.deck:
                return tr_format(
                    self.tr('No notes matched — note type "%1" in deck "%2". Check Settings → Cards & Anki.'),
                    self.config.anki_note_type,
                    plan.deck,
                )
            return tr_format(
                self.tr('No notes matched — note type "%1". Check Settings → Cards & Anki.'),
                self.config.anki_note_type,
            )
        if plan.clips == 0:
            return self.tr("These notes have no sentence audio.")
        if plan.changes:
            parts.append(
                tr_format(
                    self.tr("%n clip(s) will change, out of %1 checked.", "", len(plan.changes)),
                    plan.clips,
                )
            )
            if len(plan.changes) > shown_rows:
                parts.append(self.tr("Showing first %n row(s).", "", shown_rows))
        else:
            parts.append(self.tr("No clip needs a change."))
        if count := plan.skip_count(SkipReason.UNMEASURABLE):
            parts.append(self.tr("%n clip(s) skipped — too short or silent.", "", count))
        if count := plan.skip_count(SkipReason.UNSUPPORTED):
            parts.append(self.tr("%n clip(s) skipped — not MP3 or Opus.", "", count))
        if count := plan.skip_count(SkipReason.MISSING):
            parts.append(self.tr("%n clip(s) skipped — not in Anki's media.", "", count))
        if count := plan.skip_count(SkipReason.UNREADABLE):
            parts.append(self.tr("%n clip(s) skipped — could not be read.", "", count))
        return " ".join(parts)

    # ------------------------------------------------------------------
    # Apply
    # ------------------------------------------------------------------

    def _start_apply(self) -> None:
        plan = self._plan
        if plan is None or self._drop_stale_plan(plan.config_version):
            return
        self.clear_screen_issue()
        worker = VolumeApplyWorker(self.config, plan, parent=self)
        worker.progress.connect(self._on_progress)
        worker.result_ready.connect(self._on_apply_finished)
        worker.cancelled.connect(self._on_apply_cancelled)
        worker.error.connect(self._on_worker_error)
        worker.finished.connect(self._on_worker_finished)
        self.worker_thread = worker
        self._set_running(True)
        self._publish_task_start(self.tr("Volume"), total=len(plan.changes))
        self._set_run_line(self._strings.applying)
        worker.start()

    def _on_apply_finished(self, result: VolumeResult) -> None:
        self._drop_plan()
        parts = []
        if result.failed:
            parts.append(self.tr("Finished with errors."))
            self.show_screen_issue(
                ScreenIssue(
                    summary=self.tr("%n clip(s) could not be replaced; scan again to retry.", "", len(result.failed)),
                    details="\n".join(result.failed),
                )
            )
            self._run_failed = True
        parts.append(self.tr("Evened out %n clip(s).", "", result.replaced))
        if result.stale:
            parts.append(self.tr("%n skipped — changed or deleted since the scan.", "", result.stale))
        self._set_run_line(" ".join(parts))

    # ------------------------------------------------------------------
    # Worker plumbing
    # ------------------------------------------------------------------

    def _set_running(self, running: bool) -> None:
        self.scan_button.setEnabled(not running)
        self.apply_button.setEnabled(not running and self._plan is not None)
        self.cancel_button.setVisible(running)
        self.cancel_button.setEnabled(running)
        self.deck_combo.setEnabled(not running)
        self.progress_bar.setVisible(running)
        if running:
            self.progress_bar.setRange(0, 0)
        self._sync_action_prominence()

    def _on_worker_error(self, message: str) -> None:
        logger.warning("Volume worker failed: error=%s", message)
        self._run_failed = True
        self._set_running(False)
        self._set_run_line("")
        self._show_worker_failure(message)
