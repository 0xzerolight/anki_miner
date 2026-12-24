"""Card Backfill tool tab (Utilities → Card Backfill).

Bulk-fills pitch/frequency/definition/glossary/reading fields — plus whatever
extra card fields the active mining language declares — on EXISTING miner
notes after the user installs new resources. Two-step flow: Scan
(read-only, off-thread) builds a :class:`BackfillPlan` shown in a preview
table; the update writes exactly the previewed values and tags touched notes
``anki-miner::backfill``. Fill-only-empty by default; overwrite is an explicit
checkbox.

Built on ``_AnkiPlanTabBase`` with Deck Filter (not ``_ToolTabBase`` — that
base is file-processing chrome). Follows the condense-tab worker conventions:
the active worker lives on ``self.worker_thread``, ``iter_close_workers()``
yields it for the app-close join, and ``update_config`` re-gates the field
checkboxes AND drops any held plan (its computed values are config-stale).
"""

from __future__ import annotations

import logging

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QScrollArea,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.capabilities import CapabilityTarget
from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils.content_text import ContentCellDelegate, content_cell_font
from anki_miner.gui.utils.keyboard_shortcuts import primary_action_shortcut
from anki_miner.gui.utils.language_gate import apply_language_gate
from anki_miner.gui.utils.qt_helpers import (
    CellRole,
    configure_data_view,
    install_copy_rows,
    install_no_scroll_on_inputs,
    make_table_item,
)
from anki_miner.gui.utils.run_options import RunOptionsMixin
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
from anki_miner.gui.widgets.panels.anki_settings_panel import (
    hook_field_row_text,
    profile_card_field_specs,
)
from anki_miner.gui.workers.backfill_worker import BackfillApplyWorker, BackfillScanWorker
from anki_miner.gui.workers.base_worker import SingleCallWorker
from anki_miner.gui.workers.fetch_workers import FetchDecksWorker
from anki_miner.languages.registry import config_language, get_profile
from anki_miner.services.anki_service import AnkiService
from anki_miner.services.card_backfiller import (
    BACKFILL_TAG,
    FIELD_GROUPS,
    STYLING_CARRIER_KEYS,
    STYLING_GROUP,
    BackfillOptions,
    BackfillPlan,
    BackfillResult,
    hook_field_groups,
)
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.logging_ext import log_summary

logger = logging.getLogger(__name__)

_PREVIEW_ROW_CAP = 500
_CELL_ELIDE = 120

#: Core backfill group → the capability whose absence makes it meaningless. The
#: ja profile declares both "pitch" and "furigana". The other four core groups
#: (frequency, definition, glossary, word_audio) are language-neutral and
#: always offered. Each profile-declared card field adds its own entry from its
#: spec's capability -- see ``_group_capabilities``.
_CORE_GROUP_CAPABILITIES: dict[str, str] = {"pitch": "pitch", "reading": "furigana"}


class CardBackfillTab(RunOptionsMixin, _AnkiPlanTabBase):
    """Scan → preview table → Apply, over the configured note type."""

    #: Which field groups to fill is a remembered preference; the two gates in
    #: _refresh_checkbox_gates only mask it. Connected once, by discovery, in
    #: compose_main_window.
    run_options_changed = pyqtSignal(object)  # Emits AnkiMinerConfig

    #: Tables and queue rows genuinely use the extra width.
    PAGE_WIDTH = PageWidth.PAGE

    #: Published so this screen's Cancel gets a live wait clock and the pinned
    #: bar gets progress and a clock (D17, D22). Scan and Apply are two runs of
    #: the same screen, so they share one id and supersede each other.
    TASK_ID = "tools.backfill"
    TASK_OWNER = CapabilityTarget("subtitles", "backfill")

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
            worker_failed=self.tr("Card Backfill could not finish."),
        )
        # The Expression column is mined content, so its face follows the mining
        # language; re-derived in update_config when the language changes.
        self._content_style = get_profile(config_language(config)).content_style
        # Every registered profile's own card fields get a group of their own,
        # beside the six core ones. Built once and gated afterwards, like the
        # Settings field rows these mirror: the capability gate owns which of
        # them the current language sees, so a language switch needs no rebuild.
        # Styling sits right under Glossary: it is listed, gated (on its carrier
        # fields) and persisted like a group, but it fills no field — a tick
        # sets BackfillOptions.styling instead (see _selected_field_keys).
        self._hook_specs = profile_card_field_specs()
        core_groups: dict[str, tuple[str, ...]] = {}
        for group, keys in FIELD_GROUPS.items():
            core_groups[group] = keys
            if group == "glossary":
                core_groups[STYLING_GROUP] = STYLING_CARRIER_KEYS
        self._field_groups = {**core_groups, **hook_field_groups(self._hook_specs)}
        self._group_capabilities = {
            **_CORE_GROUP_CAPABILITIES,
            **{spec.key: spec.capability for spec in self._hook_specs},
        }
        self.worker_thread: BackfillScanWorker | BackfillApplyWorker | None = None
        self._plan: BackfillPlan | None = None
        self._scan_warnings: tuple[str, ...] = ()
        #: True while the banner may carry the deck-fetch failure, so a later
        #: success clears that banner and nothing else shown since.
        self._deck_fetch_failed = False
        self._deck_worker: SingleCallWorker | None = None
        # Set by the error slot, read when the thread ends: an error arrives
        # before ``finished``, which is where the run is closed out.
        self._run_failed = False
        self._build_ui()
        self._refresh_checkbox_gates()
        # Drops are answered, not swallowed (D50): this screen accepts the drag
        # only so it can say what it actually works on.
        self.setAcceptDrops(True)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        # Issue #102: the fixed chrome above the table (headers, hint, checkboxes,
        # buttons) can consume the whole logical height on scaled displays. The
        # table keeps a hard floor and the tab scrolls instead of crushing it.
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setSpacing(SPACING.sm)
        layout.setContentsMargins(SPACING.md, SPACING.md, SPACING.md, SPACING.md)
        self._language_gate_pairs: list[tuple[QWidget, str]] = []

        # E07: cards like every other tool, and no page heading repeating the
        # tab label.
        self.deck_card = QFrame()
        self.deck_card.setObjectName("card")
        deck_layout = QVBoxLayout(self.deck_card)
        configure_card_layout(deck_layout)
        deck_layout.addWidget(SectionHeader(self.tr("Deck")))
        # Text set by _refresh_checkbox_gates: pitch is named only where the
        # mining language has it.
        self.deck_hint = QLabel()
        self.deck_hint.setObjectName("helper-text")
        self.deck_hint.setWordWrap(True)
        deck_layout.addWidget(self.deck_hint)
        # B4.5: the card's "Deck" header is the combo's caption; a "Deck:" row
        # label under it said Deck twice. Screen readers get the name here.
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

        self.fields_card = QFrame()
        self.fields_card.setObjectName("card")
        fields_layout = QVBoxLayout(self.fields_card)
        configure_card_layout(fields_layout)
        fields_layout.addWidget(SectionHeader(self.tr("Fields to fill")))
        self.field_checkboxes: dict[str, QCheckBox] = {}
        labels = {
            "pitch": self.tr("Pitch accent (graph + text)"),
            "frequency": self.tr("Frequency (display + sort)"),
            "definition": self.tr("Definitions"),
            "glossary": self.tr("Glossary"),
            STYLING_GROUP: self.tr("Styling"),
            "reading": self.tr("Reading + furigana"),
            "word_audio": self.tr("Word audio"),
        }
        # The profile-declared fields borrow their Settings → Cards & Anki row
        # label: the same field named the same way wherever the user meets it,
        # and no second string to translate.
        labels.update({spec.key: hook_field_row_text(spec.key)[0] for spec in self._hook_specs})
        # A group's own tooltip has to be remembered, not just set: the gate
        # below replaces the tooltip with "Map this field…" whenever the group
        # is disabled, so without a copy to restore from, one pass through an
        # unmapped state destroys the explanation permanently.
        self._group_tooltips = {
            STYLING_GROUP: self.tr(
                "Updates the styling embedded in the Definitions and Glossary fields. Their text stays as it is."
            ),
            "reading": self.tr(
                "Fills furigana from an existing reading and vice versa; does not generate new readings."
            ),
            "word_audio": self.tr(
                "Fetches pronunciation audio through your configured word-audio sources. "
                "Scanning a large deck can take a while the first time."
            ),
        }
        for group in self._field_groups:
            checkbox = QCheckBox(labels[group])
            checkbox.setToolTip(self._group_tooltips.get(group, ""))
            self.field_checkboxes[group] = checkbox
            fields_layout.addWidget(checkbox)
        self._seed_field_groups()
        for checkbox in self.field_checkboxes.values():
            checkbox.toggled.connect(self._on_field_groups_changed)
        self._language_gate_pairs.extend(
            (self.field_checkboxes[group], capability) for group, capability in self._group_capabilities.items()
        )

        # Deliberately NOT persisted, unlike the field groups above. Off-by-default
        # each launch is the safety property: overwriting values on notes you
        # mined months ago is not something a remembered tick should arrange
        # silently. Pinned by
        # tests/unit/test_run_option_persistence.py::test_overwrite_is_never_persisted.
        self.overwrite_checkbox = QCheckBox(self.tr("Overwrite existing values"))
        self.overwrite_checkbox.toggled.connect(self._drop_plan_for_changed_options)
        fields_layout.addSpacing(SPACING.md)  # it changes how the fields above are filled; it is not one
        fields_layout.addWidget(self.overwrite_checkbox)
        layout.addWidget(self.fields_card)

        # Scan, Apply and Cancel all live in the pinned bar (D6). Scan is the
        # primary until a preview exists; after that Apply takes over and Scan
        # stays reachable as the quiet way to rescan.
        self.scan_button = ModernButton(self.tr("Scan Anki (read-only)"), variant="primary")
        self.scan_button.clicked.connect(self._start_scan)
        self.cancel_button = ModernButton(self.tr("Cancel"), variant="secondary")
        self.cancel_button.hide()  # shown only while a scan or apply runs (E07)
        self.cancel_button.clicked.connect(self._cancel)

        # E07: the preview is a card of its own, shown once a scan has returned,
        # and its table only when the scan found rows.
        self.preview_card = QFrame()
        self.preview_card.setObjectName("card")
        preview_layout = QVBoxLayout(self.preview_card)
        configure_card_layout(preview_layout)
        preview_layout.addWidget(SectionHeader(self.tr("Preview")))

        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        preview_layout.addWidget(self.summary_label)

        self.preview_table = QTableWidget(0, 4)
        self.preview_table.setHorizontalHeaderLabels(
            [self.tr("Expression"), self.tr("Field"), self.tr("Current"), self.tr("New")]
        )
        self.preview_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.preview_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        # Every column is prose, so ordering is alphabetical either way -- but
        # a 500-row preview is unreadable without being able to gather one
        # field's changes together.
        self.preview_table.setSortingEnabled(True)
        configure_data_view(self.preview_table)
        # The Expression cells are mined content: an rtl language lays them out
        # right to left. The style is read at paint time, so update_config's
        # language switch needs nothing more.
        self.preview_table.setItemDelegateForColumn(
            0, ContentCellDelegate(self.preview_table, lambda: self._content_style)
        )
        install_copy_rows(self.preview_table)
        header = self.preview_table.horizontalHeader()
        if header is not None:
            header.setStretchLastSection(True)
            # Sorting is available, but the preview opens in plan order -- the
            # order the writes will happen in. An indicator-less header sorts
            # nothing until the user asks; without this, merely enabling sorting
            # reorders the plan behind their back.
            header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self._apply_preview_height_floor()
        self.preview_table.hide()
        preview_layout.addWidget(self.preview_table, stretch=1)
        self.preview_card.hide()
        # No static stretch: the card grows through its table while the table
        # shows, and the filler takes the surplus while it does not, so a tall
        # window never pads the card headings.
        layout.addWidget(self.preview_card)
        self.page_filler = page_filler()
        layout.addWidget(self.page_filler)

        self.apply_button = ModernButton(self.tr("Update Notes in Anki"), variant="secondary")
        self.apply_button.setEnabled(False)
        self.apply_button.clicked.connect(self._start_apply)

        install_no_scroll_on_inputs(container)

        scroll_area = QScrollArea()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        # Backfill has no activity log, so Activity is hidden rather than opened
        # onto an empty panel.
        self.action_bar = install_workflow_shell(outer, scroll_area, container, self.PAGE_WIDTH, log=None)
        # D1: the run line folds into the pinned bar. The strip stays built as
        # the line's model (status_label, progress_bar) but is never shown.
        strip = self._create_run_status()
        strip.setParent(self)
        strip.hide()
        self.action_bar.set_keeps_last_result(True)
        self.install_issue_banner(outer)
        self._sync_action_prominence()
        # Ctrl+Enter runs whichever verb the stage is showing (D48-B): Scan
        # before a plan exists, Apply after. `_sync_action_prominence` is what
        # moves the primary, and the bar is read at press time, so the shortcut
        # follows without knowing the stage itself.
        primary_action_shortcut(self, self.action_bar.trigger_primary)

    # ------------------------------------------------------------------
    # Drag and drop (D50): this screen takes no payload, and says so
    # ------------------------------------------------------------------

    def _drop_refusal(self) -> str:
        """The one reason this screen gives for refusing a dropped payload."""
        return self.tr("Card Backfill works on the selected Anki deck.")

    # ------------------------------------------------------------------
    # Gating / config
    # ------------------------------------------------------------------

    def _refresh_checkbox_gates(self) -> None:
        """Enable each group per its anki_fields mapping.

        Non-reading groups enable when AT LEAST ONE of their keys is mapped
        (per-field compute skips unmapped keys). The reading group is pure
        cross-fill, so it needs BOTH fields mapped to ever do anything —
        an enabled-but-inert checkbox would be dishonest UI.

        Then hide the groups the active mining language has no capability for:
        pitch and reading are Japanese-only, the other four core ones are
        neutral, and a profile-declared field is offered only to the languages
        whose capabilities carry it.

        The whole body runs inside the seed guard. Both forced unchecks below
        are a *view* concern: ``config.backfill_field_groups`` holds what the
        user asked for, so unmapping a field or switching to a language without
        pitch hides that row without erasing the preference, and mapping it
        again or switching back restores it at the next seed.
        """
        with self.seeding():
            for group in self._field_groups:
                enabled = self._group_fields_mapped(group)
                checkbox = self.field_checkboxes[group]
                checkbox.setEnabled(enabled)
                if not enabled:
                    checkbox.setChecked(False)
                    checkbox.setToolTip(self.tr("Map this field in Settings → Cards & Anki"))
                else:
                    # Restore the group's own tooltip; without this branch the
                    # "Map this field…" text set above outlives the condition that
                    # produced it and the group's explanation is gone for good.
                    checkbox.setToolTip(self._group_tooltips.get(group, ""))
            # Capability gate, second and last word: a group the language cannot
            # fill is hidden outright, and un-ticked on the way out — the scan
            # collects keys from isChecked(), which a hidden box still answers.
            # The gate is two-way and owns these boxes' whole visibility, so a
            # switch away from Japanese and back re-offers them.
            capabilities = get_profile(config_language(self.config)).capabilities
            if "pitch" in capabilities:
                self.deck_hint.setText(
                    self.tr(
                        "Fill missing fields on notes you mined earlier, using the currently "
                        "installed dictionaries, frequency sources and pitch data."
                    )
                )
            else:
                self.deck_hint.setText(
                    self.tr(
                        "Fill missing fields on notes you mined earlier, using the currently "
                        "installed dictionaries and frequency sources."
                    )
                )
            apply_language_gate(self._language_gate_pairs, capabilities)
            for group, capability in self._group_capabilities.items():
                if capability not in capabilities:
                    self.field_checkboxes[group].setChecked(False)

    def _group_fields_mapped(self, group: str) -> bool:
        """Whether this group's Anki fields are mapped well enough to run.

        Non-reading groups need at least one key mapped (per-field compute skips
        unmapped keys); reading is pure cross-fill and needs both.
        """
        mapped = [bool(self.config.anki_fields.get(key)) for key in self._field_groups[group]]
        return all(mapped) if group == "reading" else any(mapped)

    def _group_is_masked(self, group: str) -> bool:
        """Whether a gate is currently hiding this group from the user.

        A masked group's checkbox was un-ticked by :meth:`_refresh_checkbox_gates`,
        not by the user, so its stored preference must never be rewritten from
        that widget -- otherwise toggling any *other* group would erase it.
        """
        if not self._group_fields_mapped(group):
            return True
        capability = self._group_capabilities.get(group)
        if capability is None:
            return False
        return capability not in get_profile(config_language(self.config)).capabilities

    def _seed_field_groups(self) -> None:
        """Tick the groups the user last asked for; the gates mask after."""
        with self.seeding():
            for group, checkbox in self.field_checkboxes.items():
                checkbox.setChecked(group in self.config.backfill_field_groups)

    def _on_field_groups_changed(self, _checked: bool) -> None:
        """Persist the ticked groups in group order, not click order.

        A masked group keeps its stored value rather than contributing its
        (gate-forced) widget state. Stable ordering means re-ticking the same
        set never counts as a change, so it never triggers a redundant save.
        """
        stored = set(self.config.backfill_field_groups)
        chosen = tuple(
            group
            for group in self._field_groups
            if (group in stored if self._group_is_masked(group) else self.field_checkboxes[group].isChecked())
        )
        self.persist_run_options(backfill_field_groups=chosen)

    def update_config(self, config: AnkiMinerConfig) -> None:
        """Adopt a new config: re-gate checkboxes and drop any held plan.

        The plan's computed values (field names, style CSS, lookups) are all
        config-derived, so a config change makes them stale — never apply them.
        """
        self.config = config
        self._content_style = get_profile(config_language(config)).content_style
        self._drop_plan()
        self._sync_action_prominence()
        # Restore full intent first, then let the gates mask it — the other
        # order would re-tick a group the new config cannot fill.
        self._seed_field_groups()
        self._refresh_checkbox_gates()

    # ------------------------------------------------------------------
    # Deck dropdown (fetched on every show)
    # ------------------------------------------------------------------

    def _deck_combo(self) -> QComboBox:
        return self.deck_combo

    def _load_decks(self) -> None:
        try:
            service = AnkiService(self.config)
        except ValueError as exc:
            logger.warning(
                "Card Backfill deck fetch skipped: missing=field_mapping fallback=all_decks error=%s",
                exc,
            )
            return  # mapping incomplete; deck filter stays "All decks"
        worker = FetchDecksWorker(service, parent=self)
        worker.result_ready.connect(self._on_decks_fetched)
        worker.error.connect(self._on_deck_fetch_error)
        # Every opening of the dropdown fetches again; a finished fetch must not
        # stay parented to the tab for its lifetime. The handle is only ever
        # read through still_running(), which treats a deleted wrapper as idle.
        worker.finished.connect(worker.deleteLater)
        self._deck_worker = worker
        worker.start()

    def _on_deck_fetch_error(self, message: str) -> None:
        logger.warning(
            "Card Backfill deck fetch degraded: fallback=all_decks error=%s",
            message,
        )
        self._on_decks_fetched([])

    # ------------------------------------------------------------------
    # Scan
    # ------------------------------------------------------------------

    def _selected_field_keys(self) -> frozenset[str]:
        keys: set[str] = set()
        for group, checkbox in self.field_checkboxes.items():
            # Styling's keys are its carriers, not fields it fills: ticking it
            # must not add a Definitions/Glossary lookup (see _start_scan).
            if group == STYLING_GROUP or not checkbox.isChecked():
                continue
            keys.update(key for key in self._field_groups[group] if self.config.anki_fields.get(key))
        return frozenset(keys)

    def _start_scan(self) -> None:
        # A fresh attempt supersedes the complaint about the last one (D24).
        self.clear_screen_issue()
        field_keys = self._selected_field_keys()
        styling = self.field_checkboxes[STYLING_GROUP].isChecked()
        if not field_keys and not styling:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Select at least one field group to fill.")))
            return
        deck = self.deck_combo.currentText() if self.deck_combo.currentIndex() > 0 else None
        options = BackfillOptions(
            field_keys=field_keys,
            deck=deck,
            overwrite=self.overwrite_checkbox.isChecked(),
            styling=styling,
        )
        worker = BackfillScanWorker(self.config, options, parent=self)
        worker.progress.connect(self._on_progress)
        worker.result_ready.connect(self._on_scan_finished)
        worker.error.connect(self._on_worker_error)
        worker.finished.connect(self._on_worker_finished)
        self.worker_thread = worker
        self._set_running(True)
        self._publish_task_start(self.tr("Card backfill scan"))
        self._set_run_line(self.tr("Scanning…"))
        logger.info(
            "Card Backfill scan started: field_groups=%d overwrite=%s deck=%s note_type=%s",
            sum(checkbox.isChecked() for checkbox in self.field_checkboxes.values()),
            options.overwrite,
            options.deck or "-",
            self.config.anki_note_type,
        )
        worker.start()

    def _on_scan_finished(self, plan: BackfillPlan, warnings: tuple[str, ...] = ()) -> None:
        self._scan_warnings = tuple(warnings)
        self._plan = plan if plan.notes else None
        self._populate_preview(plan)
        self.preview_card.show()
        has_rows = self.preview_table.rowCount() > 0
        self.preview_table.setVisible(has_rows)
        self.page_filler.setVisible(not has_rows)
        self.apply_button.setEnabled(self._can_apply_plan())
        self._sync_action_prominence()
        self._set_run_line("")

    def _can_apply_plan(self) -> bool:
        if self._plan is None:
            return False
        if not self._scan_warnings:
            return True
        summary = self.summary_label.text()
        return not self.summary_label.isHidden() and all(warning in summary for warning in self._scan_warnings)

    def _populate_preview(self, plan: BackfillPlan) -> None:
        rows = [(note.expression, change) for note in plan.notes for change in note.changes][:_PREVIEW_ROW_CAP]
        # Sorting has to be off while rows are written, or Qt re-orders under
        # the loop and the cells land on the wrong lines.
        was_sorting = self.preview_table.isSortingEnabled()
        self.preview_table.setSortingEnabled(False)
        try:
            self.preview_table.setRowCount(len(rows))
            for row, (expression, change) in enumerate(rows):
                # Only new_value is raw field markup (HTML/SVG) — strip it for the
                # cell and show a marker when it has no text nodes (a pitch-accent
                # SVG). The other three columns are already display-safe: expression
                # and field_name are plain text, and old_display was _display()-
                # stripped when the plan was built, so re-stripping it here would
                # double-truncate.
                #
                # An empty new_value is a change too — the scan erases a legacy
                # 9999999 the lookup could not replace. Without its own marker the
                # row would show a blank New cell, which reads as a rendering bug
                # rather than as the write it is.
                #
                # A Styling row's text is unchanged by design (only its embedded
                # block moves), so the New cell says what happens instead of
                # repeating the Current text.
                if change.expected is not None:
                    new_display = self.tr("(styling updated)")
                else:
                    new_display = self._strip_cell(change.new_value)
                if not new_display:
                    new_display = self.tr("(formatted content)") if change.new_value else self.tr("(cleared)")
                for col, text in enumerate((expression, change.field_name, change.old_display, new_display)):
                    shown = text[:_CELL_ELIDE] + "…" if len(text) > _CELL_ELIDE else text
                    # The cell prints a truncated value; the copy and the sort
                    # key are the whole one. Copying a preview row to check what
                    # is about to be written must not hand back an ellipsis.
                    item = make_table_item(
                        shown,
                        CellRole.TEXT,
                        sort_value=text,
                        copy_text=text,
                        tooltip=text,
                    )
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if col == 0:
                        # The Expression is the mined word; the other three columns
                        # are field names and field contents. Face only, so the row
                        # height stays where the density rule put it.
                        item.setFont(content_cell_font(self._content_style))
                    self.preview_table.setItem(row, col, item)
        finally:
            self.preview_table.setSortingEnabled(was_sorting)
        # Re-enabling sorting resets the vertical header's resize mode, which
        # drops the shared fixed row height with it.
        configure_data_view(self.preview_table)
        self.summary_label.setText(self._summary_text(plan, len(rows)))

    @staticmethod
    def _strip_cell(text: str) -> str:
        from anki_miner.services.card_backfiller import _display

        return _display(text)

    def _summary_text(self, plan: BackfillPlan, shown_rows: int) -> str:
        parts: list[str] = list(self._scan_warnings)
        if plan.scanned == 0:
            # A query that matched nothing is NOT "all fields already have
            # values" — that sentence sent users hunting for a filled-in
            # collection when the note type or deck simply didn't match. Name
            # the scope that came back empty instead.
            if plan.options.deck:
                parts.append(
                    self.tr(
                        'No notes matched — note type "{note_type}" in deck "{deck}". Check Settings → Cards & Anki.'
                    ).format(note_type=self.config.anki_note_type, deck=plan.options.deck)
                )
            else:
                parts.append(
                    self.tr('No notes matched — note type "{note_type}". Check Settings → Cards & Anki.').format(
                        note_type=self.config.anki_note_type
                    )
                )
        elif plan.notes:
            parts.append(
                tr_format(
                    self.tr("%n field(s) across %1 will be filled.", "", plan.total_field_changes),
                    self.tr("%n note(s)", "", len(plan.notes)),
                )
            )
            if plan.total_field_changes > shown_rows:
                parts.append(self.tr("Showing first %n row(s).", "", shown_rows))
        elif not plan.options.field_keys:
            # Styling alone looks nothing up: the up-to-date and old-layout
            # counts below carry the summary, unless there is neither (no field
            # carried miner markup at all) and it would otherwise be blank.
            if not plan.identical_skips and not plan.legacy_markup_skips:
                parts.append(self.tr("No new values were found for the selected fields."))
        elif not plan.options.overwrite:
            parts.append(self.tr("No new values were found for the selected fields."))
        elif plan.identical_skips > 0:
            parts.append(self.tr("Nothing to overwrite — every computed value already matches the note."))
        elif plan.guessed_reading_skips > 0:
            # Not "nothing found": the values existed, they were withheld.
            parts.append(self.tr("Nothing to overwrite — the existing pitch was kept."))
        else:
            # Overwrite scan with zero identical skips: the lookups produced no
            # proposals (word not covered / field absent), so claiming the
            # values are "identical" or "already present" would be false.
            parts.append(self.tr("No new values were found for the selected fields."))
        if plan.identical_skips > 0:
            parts.append(self.tr("%n field value(s) already up to date.", "", plan.identical_skips))
        if plan.legacy_markup_skips > 0:
            parts.append(
                self.tr(
                    "%n field(s) keep the old definition layout, which Styling cannot update. "
                    "Scan with Definitions or Glossary and Overwrite existing values to rebuild them.",
                    "",
                    plan.legacy_markup_skips,
                )
            )
        if plan.guessed_reading_skips > 0:
            parts.append(
                self.tr(
                    "%n pitch field(s) kept — the reading was guessed, so the accent could be "
                    "the wrong homograph's. Map an Expression Reading or Furigana field to overwrite them.",
                    "",
                    plan.guessed_reading_skips,
                )
            )
        if plan.absent_fields:
            # Distinct from unavailable_fields (no source set up): the field
            # name itself is not on the note type, so the mapping is stale and
            # no amount of installing dictionaries will help.
            parts.append(
                self.tr("These fields are not on the note type: {fields}. Fix them in Settings → Cards & Anki.").format(
                    fields=", ".join(plan.absent_fields)
                )
            )
        if plan.unavailable_fields:
            parts.append(
                self.tr("Skipped, no source set up in Settings: {fields}.").format(
                    fields=", ".join(plan.unavailable_fields)
                )
            )
        if plan.skipped_no_identity:
            parts.append(self.tr("%n note(s) skipped — empty Expression field.", "", plan.skipped_no_identity))
        return " ".join(parts)

    # ------------------------------------------------------------------
    # Apply
    # ------------------------------------------------------------------

    def _start_apply(self) -> None:
        plan = self._plan
        if plan is None:
            return
        if self._drop_stale_plan(plan.config_version):
            return
        answer = QMessageBox.question(
            self,
            self.tr("Update notes in Anki?"),
            tr_format(
                self.tr(
                    "Close Anki's card browser and note editors first.\n\n"
                    "This will modify %n note(s) (%1) and tag them %2. Continue?",
                    "",
                    len(plan.notes),
                ),
                self.tr("%n field(s)", "", plan.total_field_changes),
                BACKFILL_TAG,
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        log_summary(
            logger,
            "Confirm",
            action="backfill_apply",
            answer="yes" if answer == QMessageBox.StandardButton.Yes else "no",
            scope=f"{len(plan.notes)} notes, {plan.total_field_changes} fields",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        # Apply is a run entry: a failed Apply's banner must not outlive the retry.
        self.clear_screen_issue()
        worker = BackfillApplyWorker(self.config, plan, parent=self)
        worker.progress.connect(self._on_progress)
        worker.result_ready.connect(self._on_apply_finished)
        worker.cancelled.connect(self._on_apply_cancelled)
        worker.error.connect(self._on_worker_error)
        worker.finished.connect(self._on_worker_finished)
        self.worker_thread = worker
        self._set_running(True)
        self._publish_task_start(self.tr("Card backfill"), total=len(plan.notes))
        self._set_run_line(self._strings.applying)
        logger.info(
            "Card Backfill apply started: field_groups=%d overwrite=%s deck=%s note_type=%s",
            sum(
                any(field_key in plan.options.field_keys for field_key in group_keys)
                for group_keys in self._field_groups.values()
            ),
            plan.options.overwrite,
            plan.options.deck or "-",
            self.config.anki_note_type,
        )
        worker.start()

    def _on_apply_finished(self, result: BackfillResult) -> None:
        self._drop_plan()
        parts = [
            tr_format(
                self.tr("Filled %n field(s) on %1.", "", result.fields_filled),
                self.tr("%n note(s)", "", result.notes_updated),
            )
        ]
        if result.tagged:
            parts.append(self.tr("Tagged {tag}.").format(tag=BACKFILL_TAG))
        if result.skipped_stale:
            parts.append(self.tr("%n skipped — changed or deleted since the scan.", "", result.skipped_stale))
        if result.tagged < result.notes_updated:
            parts.append(self.tr("Tagging failed for some notes."))
        if result.failed:
            parts.append(
                self.tr("%n note update(s) were not confirmed by Anki; scan again to retry.", "", result.failed)
            )
            self._run_failed = True
        if result.media_failed:
            parts.append(
                self.tr("%n media file(s) could not be added to Anki; scan again to retry.", "", result.media_failed)
            )
            self._run_failed = True
        self._set_run_line(" ".join(parts))

    # ------------------------------------------------------------------
    # Worker plumbing
    # ------------------------------------------------------------------

    def _set_running(self, running: bool) -> None:
        self.scan_button.setEnabled(not running)
        self.apply_button.setEnabled(not running and self._can_apply_plan())
        self.cancel_button.setVisible(running)
        self.cancel_button.setEnabled(running)
        for checkbox in self.field_checkboxes.values():
            checkbox.setEnabled(not running)
        self.overwrite_checkbox.setEnabled(not running)
        self.deck_combo.setEnabled(not running)
        self.progress_bar.setVisible(running)
        if running:
            self.progress_bar.setRange(0, 0)
        if not running:
            self._refresh_checkbox_gates()
        self._sync_action_prominence()

    def _on_worker_error(self, message: str) -> None:
        logger.warning("Card Backfill worker failed: error=%s", message)
        summary: str | None = None
        if isinstance(self.worker_thread, BackfillApplyWorker) and (updated := self.worker_thread.notes_updated):
            summary = self.tr("Card Backfill could not finish. %n note(s) were already updated.", "", updated)
        self._run_failed = True
        self._set_running(False)
        self._set_run_line("")
        self._show_worker_failure(message, summary)
