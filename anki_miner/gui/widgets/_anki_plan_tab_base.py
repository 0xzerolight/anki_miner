"""Shared base for the Anki-plan tool tabs (Card Backfill / Deck Filter / Volume).

Each runs Scan (read-only, builds a plan shown in a preview table) then Apply
(writes exactly that plan) against a deck already in Anki. Not
``_ToolTabBase``: that base is file-processing chrome.

A subclass sets the attributes annotated on the class before any hoisted slot
runs, overrides the hooks that raise ``NotImplementedError``, and builds
``self._strings`` itself via ``self.tr(...)`` so every literal keeps that tab's
tr-context (the ``_ToolTabStrings`` precedent).

Nothing here logs: ``_load_decks`` and the two error slots stay in the tab
modules, where tests patch ``AnkiService`` / ``FetchDecksWorker`` and the log
records must keep naming the tab's own module.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PyQt6.QtCore import QCoreApplication, QEvent, Qt
from PyQt6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDropEvent
from PyQt6.QtWidgets import (
    QAbstractButton,
    QComboBox,
    QLabel,
    QProgressBar,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils.qt_helpers import (
    call_on_popup_open,
    configure_data_view,
    data_row_height,
    urls_from_event,
)
from anki_miner.gui.utils.run_off_thread import still_running
from anki_miner.gui.widgets._mining_tab_base import ANKI_UNREACHABLE_MARKER
from anki_miner.gui.widgets.base import ScreenIssue, ScreenIssueHost, TaskPublisherMixin, WorkflowActionBar
from anki_miner.gui.widgets.enhanced import ModernButton

if TYPE_CHECKING:
    from anki_miner.config import AnkiMinerConfig
    from anki_miner.gui.workers.base_worker import CancellableWorker, SingleCallWorker

#: How much of the plan the preview must always show. Counted in rows rather
#: than pixels: a flat pixel floor holds fewer and fewer rows as the text scale
#: grows, which is Issue #102's class of bug rather than its fix.
PREVIEW_MIN_VISIBLE_ROWS = 8


@dataclass(frozen=True)
class _PlanTabStrings:
    """Per-tab translated lines consumed by the hoisted slots.

    Built in each subclass via ``self.tr(...)`` so every literal stays in that
    tab's tr-context (see the module docstring).
    """

    #: The Apply run's live status line ("Applying…" / "Copying…"). A cancel
    #: that lands while it is still showing replaces it outright.
    applying: str
    cancelling: str
    cancelled: str
    #: Why Apply dropped the held plan instead of writing it.
    settings_changed: str
    #: The banner while the deck list could not be fetched.
    couldnt_fetch_decks: str
    #: Banner summary when the scan or apply worker failed; its message is the
    #: Details (D24, D1).
    worker_failed: str


class _AnkiPlanTabBase(TaskPublisherMixin, ScreenIssueHost, QWidget):
    """Behaviour shared by the Anki-plan tool tabs. See module docstring."""

    # --- Attributes the subclass provides (declared for the type checker) ---
    config: AnkiMinerConfig
    _strings: _PlanTabStrings
    worker_thread: CancellableWorker | None
    _plan: object | None
    _scan_warnings: tuple[str, ...]
    _deck_fetch_failed: bool
    _deck_worker: SingleCallWorker | None
    _run_failed: bool
    scan_button: ModernButton
    apply_button: ModernButton
    cancel_button: ModernButton
    summary_label: QLabel
    preview_table: QTableWidget
    preview_card: QWidget
    #: Takes the page's surplus height while the preview table is hidden.
    page_filler: QWidget
    action_bar: WorkflowActionBar
    progress_bar: QProgressBar
    status_label: QLabel

    # ------------------------------------------------------------------
    # Hooks
    # ------------------------------------------------------------------

    def _deck_combo(self) -> QComboBox:
        """The combo the deck list fills; a refused drop points the user at it."""
        raise NotImplementedError

    def _drop_refusal(self) -> str:
        """The one reason this screen gives for refusing a dropped payload."""
        raise NotImplementedError

    def _load_decks(self) -> None:
        """Start the deck-list fetch (kept in the tab module; see module docstring)."""
        raise NotImplementedError

    def _set_running(self, running: bool) -> None:
        """Gate the screen's controls for a run starting or ending."""
        raise NotImplementedError

    def _quiet_extras(self) -> tuple[QAbstractButton, ...]:
        """Bar actions that sit after the quiet verb whatever the stage."""
        return ()

    def _extra_close_workers(self) -> tuple[CancellableWorker | None, ...]:
        """Handles beyond the run and the deck fetch that close must join."""
        return ()

    # ------------------------------------------------------------------
    # Preview, run status and the pinned bar
    # ------------------------------------------------------------------

    def _apply_preview_height_floor(self) -> None:
        """Floor the preview at whole rows of the font it is actually rendering.

        Issue #102 gave the table a flat 240px floor so the chrome above could
        not crush it. That floor holds eight rows at the default text size and
        four at 150%, so the same crushing returns the moment the user scales
        text. Measuring the floor in rows keeps the guarantee the issue asked
        for at every scale.
        """
        header = self.preview_table.horizontalHeader()
        header_h = header.sizeHint().height() if header is not None else 0
        frame = 2 * self.preview_table.frameWidth()
        self.preview_table.setMinimumHeight(
            header_h + frame + PREVIEW_MIN_VISIBLE_ROWS * data_row_height(self.preview_table)
        )

    def changeEvent(self, a0) -> None:  # noqa: N802 - Qt override
        """Re-derive the preview's row metrics when the UI zoom changes.

        Zoom applies live, so a row height and a floor computed once at
        construction are stale from the next Settings save onward.
        """
        super().changeEvent(a0)
        if a0 is not None and a0.type() == QEvent.Type.FontChange and hasattr(self, "preview_table"):
            configure_data_view(self.preview_table)
            self._apply_preview_height_floor()

    def _create_run_status(self) -> QWidget:
        """The run line's model: ``status_label`` and ``progress_bar`` in a strip.

        The caller builds it but never shows it (D1); the pinned bar shows the line.
        """
        strip = QWidget()
        strip_layout = QVBoxLayout(strip)
        strip_layout.setContentsMargins(SPACING.sm, 0, SPACING.sm, 0)
        strip_layout.setSpacing(SPACING.xxs)

        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        strip_layout.addWidget(self.progress_bar)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        strip_layout.addWidget(self.status_label)

        return strip

    def _set_run_line(self, text: str) -> None:
        """Say what the run is doing or how it ended, in the pinned bar (D1).

        ``status_label`` stays the line's model (its strip is built but never
        shown), so every rule that reads the last line reads it there; the bar
        shows the same text once the run is over.
        """
        self.status_label.setText(text)
        action_bar = getattr(self, "action_bar", None)
        if action_bar is not None:
            action_bar.set_last_result(text)

    def _sync_action_prominence(self) -> None:
        """Put the action the user can actually take next on the right.

        Before a valid preview there is only one honest move — Scan — and Apply
        has nothing to apply. Once a preview exists Apply becomes the point of
        the screen, and Scan stays visible so a rescan never needs the page
        rebuilt.
        """
        has_plan = self._plan is not None
        primary = self.apply_button if has_plan else self.scan_button
        quiet = self.scan_button if has_plan else self.apply_button
        primary.set_variant("primary")
        quiet.set_variant("secondary")
        self.action_bar.set_actions(primary, (self.cancel_button, quiet, *self._quiet_extras()))

    def _drop_plan(self) -> None:
        """Forget the held plan and clear everything the screen showed from it.

        The pinned bar is left to the caller: a config change and a stale Apply
        re-sync it at once, while the Apply receipts leave it to the
        ``finished`` slot, which re-gates the whole screen.
        """
        self._plan = None
        self._scan_warnings = ()
        self.preview_table.setRowCount(0)
        self.apply_button.setEnabled(False)
        self.summary_label.setText("")
        # Nothing to preview: the table, and the card holding it, go (E07);
        # the filler takes back the height the table held.
        self.preview_table.hide()
        self.preview_card.hide()
        self.page_filler.show()

    def _drop_plan_for_changed_options(self, *_args: object) -> None:
        """Drop the plan when a control that defines its scope or mode changes.

        Apply writes the plan exactly as scanned, so a plan kept past a change
        to the deck, the mode or a picked field would write options the screen
        no longer shows. The preview goes with it and Scan is the next move.
        Those controls are disabled while a run is active.
        """
        self._drop_plan()
        self._sync_action_prominence()

    def _drop_stale_plan(self, plan_version: int) -> bool:
        """Drop a plan scanned under older settings and say why; report whether it did.

        A plan's computed values are all config-derived, so applying one after
        a settings change would write values the user never previewed.
        """
        if plan_version == self.config.config_version:
            return False
        self._drop_plan()
        self._sync_action_prominence()
        self._set_run_line(self._strings.settings_changed)
        return True

    # ------------------------------------------------------------------
    # Drag and drop (D50): these screens take no payload, and say so
    # ------------------------------------------------------------------

    #: The run line a drop refusal covered, put back when the drag leaves.
    _line_before_drag: str = ""

    def _may_answer_a_drop(self) -> bool:
        """Whether the status line is free to carry a drop refusal.

        During a run that line is the only account of what the run is doing, so
        a stray drag must not overwrite ``Scanning…`` with a note about decks.
        The drag is simply not accepted then, and the cursor already says no.
        """
        return self.worker_thread is None

    def _show_drop_refusal(self) -> None:
        """Put the refusal on the run line, keeping what it said (a run's receipt)."""
        refusal = self._drop_refusal()
        if self.status_label.text() != refusal:
            self._line_before_drag = self.status_label.text()
        self._set_run_line(refusal)

    def dragEnterEvent(self, event: QDragEnterEvent | None) -> None:  # noqa: N802 - Qt override
        """Accept the drag so the refusal can be delivered, and state it now.

        The screen reads a deck the user picks above; there is no file it could
        take. Accepting only buys the chance to answer -- an ignored drag is the
        silent non-acceptance D50 exists to remove.
        """
        if event is None or not self._may_answer_a_drop():
            return
        if not urls_from_event(event):
            return
        event.acceptProposedAction()
        self._show_drop_refusal()

    def dragLeaveEvent(self, event: QDragLeaveEvent | None) -> None:  # noqa: N802 - Qt override
        """Put the run line back when the drag moves off the screen."""
        if self.status_label.text() == self._drop_refusal():
            self._set_run_line(self._line_before_drag)
        if event is not None:
            event.accept()

    def dropEvent(self, event: QDropEvent | None) -> None:  # noqa: N802 - Qt override
        """Refuse the payload and point at the control that does the choosing."""
        if event is None:
            return
        if self._may_answer_a_drop():
            self._show_drop_refusal()
            self._deck_combo().setFocus(Qt.FocusReason.OtherFocusReason)
        event.ignore()

    # ------------------------------------------------------------------
    # Deck dropdown (fetched on every show and every opening, refilled in place)
    # ------------------------------------------------------------------

    #: Whether the deck dropdown already re-fetches when it opens.
    _deck_popup_watched: bool = False

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        if not self._deck_popup_watched:
            # Here rather than at construction so the subclasses, which build
            # the combo, need no hook: by the first show it exists.
            self._deck_popup_watched = True
            call_on_popup_open(self._deck_combo(), self.ensure_decks)
        self.ensure_decks()

    def ensure_decks(self) -> None:
        """Fetch the deck list unless a fetch or a run is in flight.

        Not latched on the first answer: a deck made in Anki while Anki Miner
        is open (Deck Filter's own Copy target included) must show up the next
        time this screen is looked at or its dropdown is opened, and a changed
        AnkiConnect URL must not keep the old Anki's decks. One ``deckNames``
        call is cheap. An answer equal to the list leaves the combo untouched,
        so a fetch landing while the dropdown is open does not disturb it. Not
        during a run: a refill that loses the picked deck re-picks "none", and
        a scan landing after that would hold a plan for a deck the screen no
        longer shows.

        Also the slot for ``MainWindow.anki_reachable``: a validation sweep that
        has just found Anki is the only thing that can retry while this tab is
        the visible one and its ``showEvent`` will not fire again.
        """
        if self.worker_thread is not None or still_running(self._deck_worker):
            return
        self._load_decks()

    def _on_decks_fetched(self, decks: list) -> None:
        combo = self._deck_combo()
        names = [str(d) for d in decks]
        listed = [combo.itemText(i) for i in range(1, combo.count())]
        if not names:
            # Anki closed after a list arrived: keep the list the user is
            # looking at; the run itself reports an unreachable Anki.
            if not listed:
                self._deck_fetch_failed = True
                # A banner, not the run line: the run line is for runs (D1).
                self.show_screen_issue(ScreenIssue(summary=self._strings.couldnt_fetch_decks))
            return
        if self._deck_fetch_failed:
            self._deck_fetch_failed = False
            # Only the fetch's own banner: anything shown since stays.
            banner = self.issue_banner()
            current = banner.current_issue() if banner is not None else None
            if current is not None and current.summary == self._strings.couldnt_fetch_decks:
                self.clear_screen_issue()
        if names == listed:
            return
        picked = combo.currentText() if combo.currentIndex() > 0 else None
        # Refill in place without firing the selection slot, so a deck that is
        # still there keeps its plan and its inspected field picks.
        combo.blockSignals(True)
        try:
            while combo.count() > 1:
                combo.removeItem(combo.count() - 1)
            combo.addItems(names)
            index = combo.findText(picked, Qt.MatchFlag.MatchExactly) if picked else -1
            combo.setCurrentIndex(max(index, 0))
        finally:
            combo.blockSignals(False)
        if picked and index < 0:
            # The picked deck is gone (renamed or deleted in Anki).
            combo.currentIndexChanged.emit(0)

    # ------------------------------------------------------------------
    # Close contract
    # ------------------------------------------------------------------

    def iter_close_workers(self) -> Iterator[CancellableWorker]:
        # The lazy fetches run blocking AnkiConnect calls (get_deck_names has a
        # 15s timeout); abandoning them to Qt teardown aborts with "QThread:
        # Destroyed while thread is still running", so they are surfaced for the
        # close-join policy alongside the run worker.
        #
        # ``still_running``, never a raw ``isRunning()``: a finished handle is
        # not cleared, and ``run_off_thread`` deleteLater()s the worker it
        # returns, so a handle can be a live Python wrapper around a destroyed
        # C++ QThread. ``isRunning()`` on it raises RuntimeError -- out of
        # closeEvent, into the excepthook dialog, and past the config save at
        # the end of MainWindow.closeEvent.
        for worker in (self.worker_thread, self._deck_worker, *self._extra_close_workers()):
            if still_running(worker):
                assert worker is not None
                yield worker

    # ------------------------------------------------------------------
    # Worker plumbing
    # ------------------------------------------------------------------

    def _cancel_published_task(self) -> None:
        """Route a registry cancel request into this screen's own Cancel."""
        self._cancel()

    def _cancel(self) -> None:
        """Cancel the run: one verb, no prompt, and the button says it is waiting."""
        if self.worker_thread is not None and self.worker_thread.isRunning():
            self._publish_task_cancelling()
            self.worker_thread.cancel()
            self.cancel_button.setEnabled(False)
            self._set_run_line(self._strings.cancelling)

    def _show_worker_failure(self, message: str, summary: str | None = None) -> None:
        """Say a failed scan or apply in the banner; a closed Anki gets the mining screens' sentence.

        ``summary`` is the caller's own sentence (an apply that stopped part-way
        names what it already wrote) and wins over both.
        """
        if summary is not None:
            pass
        elif ANKI_UNREACHABLE_MARKER in message:
            summary = QCoreApplication.translate("MiningTabBase", "Cannot connect to AnkiConnect. Is Anki running?")
        else:
            summary = self._strings.worker_failed
        self.show_screen_issue(ScreenIssue(summary=summary, details=message))

    def _on_progress(self, done: int, total: int) -> None:
        if total:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(done)
        self._publish_task_count(current=done, total=total or None, detail="")

    def _on_apply_cancelled(self) -> None:
        self._drop_plan()
        receipt = self.status_label.text()
        if receipt in {self._strings.applying, self._strings.cancelling}:
            self._set_run_line(self._strings.cancelled)
        elif not receipt.startswith(self._strings.cancelled):
            self._set_run_line(f"{self._strings.cancelled} {receipt}")

    def _on_worker_finished(self) -> None:
        self._set_running(False)
        cancelled = self.worker_thread is not None and self.worker_thread.is_cancelled
        # The scan worker declares no ``cancelled`` signal and returns silently,
        # so this is the only place that can close out a cancelled scan. Guarded
        # on the exact live text: the Apply path has already written its partial
        # receipt here by the time ``finished`` arrives.
        if cancelled and self.status_label.text() == self._strings.cancelling:
            self._set_run_line(self._strings.cancelled)
        self._publish_task_finish(self._task_outcome(cancelled=cancelled, failed=self._run_failed))
        self._run_failed = False
        self.worker_thread = None
