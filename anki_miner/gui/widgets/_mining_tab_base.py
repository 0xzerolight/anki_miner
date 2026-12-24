"""Shared base for mining tabs: progress-callback wiring + drag-drop scaffolding.

``SingleEpisodeTab`` and ``BatchProcessingTab`` historically duplicated the same Qt
signal wiring and the ``dragMoveEvent``/``setAcceptDrops`` boilerplate. The bodies of
the four progress slots and the dragEnter/drop filtering diverged between them
(different widget names, different file-type filters), so this base captures only the
genuinely shared scaffolding and leaves slot bodies to the subclasses via duck typing.

Internal-but-tested: the leading underscore marks this as a private module, but it has
no public facade — ~11 test files import ``_mining_tab_base`` directly to exercise the
shared curation/progress/shutdown lifecycle. The underscore therefore stays and the
module path is a deliberately stable test surface; do not rename it.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import replace
from functools import partial
from time import monotonic, time
from typing import TYPE_CHECKING, cast

from PyQt6.QtCore import QCoreApplication, pyqtSignal
from PyQt6.QtGui import QDragMoveEvent
from PyQt6.QtWidgets import (
    QAbstractButton,
    QBoxLayout,
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QWidget,
)

from anki_miner.exceptions import AnkiMinerException
from anki_miner.gui.constants import SUBTITLE_OFFSET_MAX, SUBTITLE_OFFSET_MIN
from anki_miner.gui.controllers.run_receipt import RunReceiptAccumulator
from anki_miner.gui.presenters import GUIProgressCallback
from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils import queue_state_store, result_copy
from anki_miner.gui.utils.keyboard_shortcuts import primary_action_shortcut
from anki_miner.gui.utils.qt_helpers import reveal_settings
from anki_miner.gui.utils.run_failure import known_run_failure
from anki_miner.gui.utils.run_off_thread import join_or_retain, run_off_thread, still_running
from anki_miner.gui.utils.run_options import RunOptionsMixin
from anki_miner.gui.widgets.base import (
    PageWidth,
    ScreenIssue,
    ScreenIssueHost,
    TaskPublisherMixin,
    WorkflowActionBar,
    install_workflow_shell,
    make_label_fit_text,
)
from anki_miner.gui.widgets.dialogs.word_curation_dialog import CurationMediaContext, WordCurationDialog
from anki_miner.gui.widgets.inline_receipt import InlineReceipt
from anki_miner.gui.workers._queue_progress import QueueMiningProgressAdapter
from anki_miner.gui.workers.expression_audio_prefetch import (
    ExpressionAudioProbeChannel,
    run_expression_audio_prefetch,
)
from anki_miner.languages.registry import audio_title_language, config_language, get_profile
from anki_miner.models.processing import NOT_MINED_FAILURES, ProcessingResult
from anki_miner.services.subtitle_parser import SubtitleParserService
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.logging_ext import log_summary

if TYPE_CHECKING:
    from pathlib import Path

    from PyQt6.QtCore import QThread

    from anki_miner.config import AnkiMinerConfig
    from anki_miner.gui.controllers.task_registry import TaskRegistry
    from anki_miner.gui.workers.base_worker import SingleCallWorker
    from anki_miner.models import TokenizedWord
    from anki_miner.models.processing import NotMinedReport, WhitelistCoverage
    from anki_miner.orchestration.episode_processor import EpisodeProcessor

logger = logging.getLogger(__name__)

# Bounded join for a lingering worker before a rerun. A stuck worker must not
# freeze the GUI forever, so the join is capped; on timeout we deliberately
# leak the old run's handles rather than close them under a live thread (see
# _teardown_previous_run).
_WORKER_JOIN_TIMEOUT_MS = 5000

# Per-leaked-run bounded join at app close. A leaked run's worker is rare and
# already orphaned; we give it one short, capped join before closing its
# processor, never an unbounded wait that could hang shutdown.
_LEAKED_RUN_CLOSE_JOIN_MS = 2000

# How long the mining thread waits for the curator's audio prefetch after the
# gate opens. Bounded BELOW _WORKER_JOIN_TIMEOUT_MS, and that ordering is the
# whole point: _teardown_previous_run bounded-joins the mining worker at that
# timeout and leaks the entire run — worker plus processor — when it expires,
# so a longer wait here would turn "rerun while a fetch is stalled" into a
# leaked run. Every fetcher honours the cancel check at every checkpoint, so a
# cancelled prefetch normally stops in milliseconds; reaching this ceiling
# means a member is stuck in a socket read, and phase 3 then re-enters the same
# fetcher alongside it (the log line says exactly that).
_CURATION_PREFETCH_JOIN_MS = 3000


class MiningTabBase(RunOptionsMixin, TaskPublisherMixin, ScreenIssueHost, QWidget):
    """Common scaffolding for the three mining tabs (``SingleEpisodeTab``, ``BatchProcessingTab``, ``YouTubeTab``).

    Subclasses own their layout, their progress widgets, and the bodies of the
    progress slots and drag-drop event handlers. The base provides:

    - :meth:`_wire_progress_callback` to connect the five signals to the five slots.
    - :meth:`_setup_drag_drop` to enable drag-and-drop on the widget.
    - A default :meth:`dragMoveEvent` implementation (identical across all callers).
    - Default ``_on_progress_*`` slots that drive a single ``self.progress_widget``:
      the bar advances one notch per completed pipeline stage, and everything
      finer-grained goes to the status line as a true count.

    Tabs with one progress widget (``SingleEpisodeTab``) use the defaults as-is.
    ``BatchProcessingTab`` owns two widgets (overall + current) and overrides the
    three progress slots. Subclasses still provide ``dragEnterEvent`` and
    ``dropEvent`` via duck typing.
    """

    # Worker→GUI curation bridge (shared by SingleEpisodeTab, BatchProcessingTab,
    # and YouTubeTab).
    _curation_requested = pyqtSignal(list)

    # Inline run options edited on this screen (the curation checkbox).
    # Connected once, by discovery, in compose_main_window -- never per tab.
    run_options_changed = pyqtSignal(object)  # Emits AnkiMinerConfig

    # Active frozen config. Every mining-tab subclass assigns this in its
    # __init__ (public attribute unified across the whole family, ARC-018);
    # declared here so base methods (e.g. _commit_known_words) can read it without a
    # per-call type: ignore. Bare annotation only — no runtime class attribute.
    config: AnkiMinerConfig

    # The curation opt-in, built by every mining screen (the _QueueMiningTabBase
    # ones restate this declaration). Bare annotation only — no runtime class
    # attribute.
    review_words_checkbox: QCheckBox

    # The per-run offset rows, built by :meth:`_build_offset_rows` on the three
    # screens that take a subtitle offset (Single, Batch, Deck Builder); the
    # queue screens never have them. Bare annotations only -- see ``config``
    # above.
    offset_spinbox: QDoubleSpinBox
    secondary_offset_spinbox: QDoubleSpinBox
    secondary_offset_row: QWidget

    # ------------------------------------------------------------------
    # Progress callback wiring
    # ------------------------------------------------------------------

    def bind_task_registry(self, registry: TaskRegistry) -> None:
        """Bind both global task views and this screen's elapsed display."""
        super().bind_task_registry(registry)
        progress = getattr(self, "progress_widget", None)
        if progress is None:
            progress = getattr(self, "overall_progress_widget", None)
        if progress is not None:
            progress.bind_task(registry, self.TASK_ID)

    def _wire_progress_callback(self, callback: GUIProgressCallback) -> None:
        """Connect the five progress signals to the matching ``_on_progress_*`` slots.

        The base defines all five slots; subclasses may override them. Signatures
        must match the signals declared on :class:`GUIProgressCallback`:

        - ``stage_signal(int, int, str)`` -> ``_on_progress_stage``
        - ``start_signal(int, str)``      -> ``_on_progress_start``
        - ``progress_signal(int, str)``   -> ``_on_progress_update``
        - ``complete_signal()``           -> ``_on_progress_complete``
        - ``error_signal(str, str)``      -> ``_on_progress_error``
        """
        callback.stage_signal.connect(self._on_progress_stage)
        callback.start_signal.connect(self._on_progress_start)
        callback.progress_signal.connect(self._on_progress_update)
        callback.complete_signal.connect(self._on_progress_complete)
        callback.error_signal.connect(self._on_progress_error)

    # ------------------------------------------------------------------
    # Progress slot defaults
    # ------------------------------------------------------------------

    @property
    def _stage_line(self) -> QueueMiningProgressAdapter:
        """Formatter that turns pipeline events into one truthful status line.

        The same object the queue workers use for their row label, reused here
        so a single-run screen and a queued run word the current phase
        identically. It formats only; it holds no progress the bar reads.
        """
        line = getattr(self, "_stage_line_store", None)
        if line is None:
            line = QueueMiningProgressAdapter(0, lambda _idx, label: self._set_progress_status(label))
            self._stage_line_store = line
        return line

    def _set_progress_status(self, label: str) -> None:
        """Where the stage line is written. Overridden by multi-bar tabs."""
        self.progress_widget.set_status(label)  # type: ignore[attr-defined]

    def _on_progress_stage(self, index: int, total: int, name: str) -> None:
        """Default stage slot: advance the bar by *completed stages only*.

        ``(index - 1) / total`` is the only whole-run ratio the pipeline can
        prove. Work inside the stage moves the status line, never the bar —
        blending a guessed within-stage fraction into it is what made the bar
        race and then sit.
        """
        widget = self.progress_widget  # type: ignore[attr-defined]
        if total > 0:
            widget.set_percent(int((index - 1) / total * 100))
        self._stage_line.on_stage(index, total, name)
        self._publish_task_stage(index, total, name)

    def _on_progress_start(self, total: int, description: str) -> None:
        """Default start slot: name the sub-operation; leave the bar alone.

        Each pipeline stage opens its own ``on_start``, so touching the bar here
        would reset it several times per run.
        """
        self._stage_line.on_start(total, description)

    def _on_progress_update(self, current: int, item_description: str) -> None:
        """Default update slot: report the true count inside the current stage."""
        self._stage_line.on_progress(current, item_description)

    def _on_progress_complete(self) -> None:
        """Default complete slot: silent.

        Each of the five stages closes with its own ``on_complete``, so writing
        "Complete" here would flash it four times before the run was anywhere
        near done. The result handlers own the one terminal summary, via
        ``show_completion``.
        """

    def _on_progress_error(self, item: str, error: str) -> None:
        """Default per-item error handler: append a failure line to ``self.log_widget``.

        Subclasses with a ``log_widget`` share this exact body. Subclasses that
        lack a ``log_widget`` should not wire the progress callback through this
        base, or should override this method.
        """
        message = (
            tr_format(QCoreApplication.translate("MiningTabBase", "Failed: %1 — %2"), item, error) if item else error
        )
        self.log_widget.append_error(message)  # type: ignore[attr-defined]

    # ------------------------------------------------------------------
    # Inline run receipts (D20, D23)
    # ------------------------------------------------------------------

    #: Receipt state, declared on the class so every mining tab inherits the
    #: no-receipt default. A screen that never calls :meth:`_install_receipt`
    #: keeps them and every hook below is a no-op.
    _receipt_widget: InlineReceipt | None = None
    _receipt_accumulator: RunReceiptAccumulator | None = None
    _receipt_noun: str = ""

    def _install_receipt(self, layout: QBoxLayout, anchor: QWidget, *, item_noun: str = "") -> InlineReceipt:
        """Put a receipt directly under ``anchor`` in ``layout`` and return it.

        ``anchor`` is the screen's progress widget: the receipt is the state that
        progress card ends in, so it belongs in the same place rather than in a
        dialog arriving over whatever the user was doing. Inserted by layout
        position rather than by rebuilding the card, so W2 can later move the
        pair into its pinned action host without touching this model.

        The layout is passed in rather than looked up through
        ``anchor.parentWidget()``: every mining tab builds its whole page before
        calling ``setLayout``, so at this point the anchor has no parent widget
        to ask.

        Args:
            layout: The box layout the anchor was added to.
            anchor: The widget the receipt appears beneath.
            item_noun: This screen's plural noun for one run item ("episodes",
                "videos", "books"). Used only above one item.
        """
        receipt = InlineReceipt()
        index = layout.indexOf(anchor)
        layout.insertWidget(index + 1 if index >= 0 else layout.count(), receipt)
        receipt.details_requested.connect(self._open_run_details)
        receipt.show_in_anki_requested.connect(self._show_run_in_anki)
        self._receipt_widget = receipt
        self._receipt_noun = item_noun
        return receipt

    def _run_log_id(self) -> str:
        """Name this screen in the run-lifecycle log lines.

        The published task id is the same string the task registry, the status
        bar and the queue snapshot already use, so a report and a log line name
        one screen the same way. A screen with no ``TASK_ID`` falls back to
        its class name rather than logging an anonymous run.
        """
        return self.TASK_ID or type(self).__name__

    def _log_run_refused(self, reason: str, **fields: object) -> None:
        """Record a launch that returned without starting a worker.

        WARNING, not INFO: from the user's side this is the "I pressed Mine and
        nothing happened" case, and the reason is the whole diagnosis.
        """
        log_summary(
            logger,
            "Run refused",
            level=logging.WARNING,
            screen=self._run_log_id(),
            reason=reason,
            **fields,
        )

    def _log_run_control(self, action: str) -> None:
        """Record a button that changes a live run (stop, pause, resume, cancel).

        Logged before the "is there a worker" guard, because a control pressed
        against a run that is already gone is exactly the case a report is
        trying to explain.
        """
        worker = getattr(self, "worker_thread", None)
        log_summary(
            logger,
            "Run control",
            screen=self._run_log_id(),
            action=action,
            worker=type(worker).__name__ if worker is not None else None,
        )

    def _show_run_failure(self, details: str, summary: str = "") -> None:
        """Explain a failed run in this screen's banner (A04).

        The summary is a plain translated sentence; the raw error goes under
        Details, as the ``ScreenIssue`` contract requires. A setup failure the
        user can fix gets its own sentence (:func:`known_run_failure`), and a
        button to the Settings page that holds the fix.

        Args:
            details: The raw error text the run produced.
            summary: The screen's own summary for other failures; empty means
                the shared "Mining failed.".
        """
        known = known_run_failure(details)
        if known is not None and known.settings_page:
            page = known.settings_page
            self.show_screen_issue(
                ScreenIssue(
                    summary=known.summary,
                    details=details,
                    action_id=f"settings.{page}",
                    action_text=QCoreApplication.translate("MiningTabBase", "Open Settings"),
                ),
                action=lambda: reveal_settings(self, page),
            )
            return
        if known is not None:
            summary = known.summary
        elif not summary:
            summary = QCoreApplication.translate("MiningTabBase", "Mining failed.")
        self.show_screen_issue(ScreenIssue(summary=summary, details=details))

    def _begin_receipt(
        self,
        items_total: int,
        *,
        item_noun: str | None = None,
        run_fields: Mapping[str, object] | None = None,
    ) -> None:
        """Start accumulating a run, clearing the previous run's receipt.

        Args:
            items_total: Items handed to the worker, frozen at launch.
            item_noun: Overrides the installed noun for this run (Batch mines
                episodes on one path and whole series on the other).
            run_fields: Screen-specific options the run was launched with, put
                verbatim on the ``Run start`` line. What a run *used* is not
                recoverable from its result, so it is recorded at launch.
        """
        # Emitted before the receipt guard: a screen with no installed receipt
        # widget still has a run, and a run start that only some screens log
        # is not a lifecycle record.
        start_fields: dict[str, object] = {"screen": self._run_log_id(), "items": items_total}
        start_fields.update(run_fields or {})
        # `level` is stated rather than defaulted so the screen-supplied fields
        # expand only into `**fields` -- `log_summary` reserves that one name.
        log_summary(logger, "Run start", level=logging.INFO, **start_fields)
        if self._receipt_widget is None:
            return
        if item_noun is not None:
            self._receipt_noun = item_noun
        monotonic_start, wall_start = self._receipt_now()
        self._receipt_accumulator = RunReceiptAccumulator(
            items_total,
            monotonic_start=monotonic_start,
            wall_start=wall_start,
        )
        self._receipt_widget.clear()

    def _record_receipt_result(self, result: object | None, error: object = None, *, name: str = "") -> None:
        """Record one item from the ``(result, error)`` pair its worker emitted.

        ``name`` is the queue item's title, shown with its errors in View details.
        """
        if self._receipt_accumulator is not None:
            self._receipt_accumulator.record_result(result, error, name=name)

    def _record_receipt_counts(self, *, notes_added: int, failed: bool, interrupted: bool = False) -> None:
        """Record one item that reported counts but no result object.

        The window counts the session's cards, and marks Analytics out of date,
        from the presenter's processing result, so the count is sent as one.
        """
        if self._receipt_accumulator is not None:
            self._receipt_accumulator.record_counts(notes_added=notes_added, failed=failed, interrupted=interrupted)
        show = getattr(getattr(self, "presenter", None), "show_processing_result", None)
        if callable(show):
            show(ProcessingResult(total_words_found=0, new_words_found=0, cards_created=notes_added))

    def _record_receipt_whitelist(self, coverage: object) -> None:
        """Fold a run-level whitelist coverage a counts-only worker reported."""
        if self._receipt_accumulator is not None:
            self._receipt_accumulator.record_whitelist(coverage)

    def _record_receipt_not_mined(self, report: object) -> None:
        """Fold a run-level not-mined report a counts-only worker reported."""
        if self._receipt_accumulator is not None:
            self._receipt_accumulator.record_not_mined(report)

    def _record_receipt_zero_cards_reason(self, reason: object) -> None:
        """Note why a counts-only worker's run made no card."""
        if self._receipt_accumulator is not None:
            self._receipt_accumulator.record_zero_cards_reason(reason)

    def _mark_receipt_failed(self) -> None:
        """Note a run-level fatal (a preflight refusal, a worker exception)."""
        if self._receipt_accumulator is not None:
            self._receipt_accumulator.mark_failed()

    def _save_queue_state(self, *_args: object) -> None:
        """Save this screen's queue mid-session, so a crash does not lose it (D16-C).

        Connected after the slots that settle row status, so a finished row is
        saved as finished. Nothing on a screen without a durable queue. Nothing
        once the app is closing either: ``closeEvent`` has already saved the
        running row as interrupted, and the cancel that follows would replace it
        with a ready one.
        """
        if not getattr(self, "QUEUE_STATE_KEY", None):
            return
        closing = getattr(self.window(), "is_shutting_down", None)
        if callable(closing) and closing():
            return
        try:
            snapshot = self.queue_snapshot()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 — bucket A: the saved queue keeps its last state.
            logger.exception("Could not read the queue on %s", type(self).__name__)
            return
        queue_state_store.save(snapshot)

    def _on_run_thread_finished(self) -> None:
        """Seal the receipt when the run's own worker thread actually ends.

        Connected to ``QThread.finished`` by the tabs whose terminal signals do
        not converge anywhere else. ``finished`` is emitted after ``run()``
        returns, so every result and error the run emitted has already been
        delivered by the time this arrives.

        A worker leaked by a timed-out teardown finishes *under* a later run, so
        a sender that is not the current worker is ignored rather than allowed
        to seal the run the user is watching.
        """
        sender = self.sender()
        worker = getattr(self, "worker_thread", None)
        if sender is not None and worker is not None and sender is not worker:
            return
        cancelled = bool(getattr(self, "_cancel_requested", False))
        fatal = bool(getattr(self, "_run_failed", False))
        self._finish_receipt(cancelled=cancelled, fatal=fatal)
        # The published run closes on the same thread-end signal, so the status
        # bar and the pinned bar stop describing a run that has ended. Item
        # failures degrade the task, but stay non-fatal in the receipt so a
        # mixed run remains PARTIAL rather than FAILED.
        task_failed = fatal or bool(getattr(self, "_run_had_item_failures", False))
        self._publish_task_finish(self._task_outcome(cancelled=cancelled, failed=task_failed))

    def _finish_receipt(self, *, cancelled: bool = False, fatal: bool = False) -> None:
        """Seal the run and show its receipt. Idempotent; safe on every path.

        Args:
            cancelled: The user asked to stop. Outranks every other outcome.
            fatal: A run-level failure (preflight refusal, worker exception).
        """
        accumulator = self._receipt_accumulator
        widget = self._receipt_widget
        if accumulator is None or widget is None:
            return
        if cancelled:
            accumulator.mark_cancel_requested()
        if fatal:
            accumulator.mark_failed()
        monotonic_now, wall_now = self._receipt_now()
        receipt = accumulator.finish(monotonic_now=monotonic_now, wall_now=wall_now)
        # The one terminal point all eight mining screens pass through, so the
        # log restates exactly the numbers the user was shown: a support report
        # quoting a receipt can be reconciled with the run in the log.
        log_summary(
            logger,
            "Run end",
            screen=self._run_log_id(),
            outcome=receipt.outcome.value,
            items_total=receipt.items_total,
            completed=receipt.items_completed,
            failed=receipt.items_failed,
            notes=receipt.notes_added,
            note_ids=len(receipt.note_ids),
            active_s=round(receipt.duration.active_s, 1),
            wall_s=round(max(0.0, wall_now - accumulator.wall_start), 1),
        )
        # Cleared first: a second terminal signal for the same run must not
        # produce a second receipt with a longer clock.
        self._receipt_accumulator = None
        widget.show_receipt(receipt, item_noun=self._receipt_noun)
        if receipt.whitelist is not None:
            self._log_whitelist_report(receipt.whitelist)
        if receipt.not_mined is not None:
            self._log_not_mined_report(receipt.not_mined)
        # AI-03: here and only here, so a twelve-episode queue syncs once.
        self._sync_anki_after_run(receipt.notes_added)

    def _sync_anki_after_run(self, notes_added: int) -> None:
        """Ask Anki to sync once after a run that added cards (AI-03, owner ruling R6).

        Off the GUI thread: AnkiConnect answers only when Anki has taken the
        request, and a closed Anki is a connect timeout. A failure is one
        warning line in this screen's Activity Log (and the file log, through
        ``sync_after_run``); the run's receipt is never touched.
        """
        if notes_added <= 0 or not self.config.sync_anki_after_run:
            return
        from anki_miner.services.anki_service import sync_after_run

        def _on_done(synced: object) -> None:
            if synced is True:
                return
            log_widget = getattr(self, "log_widget", None)
            if log_widget is None:
                return
            # bucket C: the screen can be gone by the time Anki answers.
            with contextlib.suppress(RuntimeError):
                log_widget.append_warning(
                    QCoreApplication.translate(
                        "MiningTabBase",
                        "Anki didn't sync after this run. Your cards are added; sync from Anki, "
                        "or see the log for why.",
                    )
                )

        # The work waits for Anki's sync to finish; the cancel check lets app close end that wait.
        run_off_thread(self, partial(sync_after_run, self.config, notes_added), _on_done, pass_cancel_check=True)

    def _log_whitelist_report(self, coverage: WhitelistCoverage) -> None:
        """Put the run-level whitelist line in this screen's Activity Log, once.

        Run-level rather than per item: on a twelve-episode batch a word absent
        from episode one is usually mined by episode five, so a per-item line
        would report misses the run went on to fill.

        Written to ``log_widget`` directly rather than through the presenter:
        only Single and Batch wire the presenter's info/warning signals to
        their log - the queue screens route them to the window's transient
        status bar - and this line is the record the user comes back for. A
        warning when words were left behind, so it is findable among the run's
        info lines.
        """
        log_widget = getattr(self, "log_widget", None)
        if log_widget is None:
            return
        append = log_widget.append_warning if coverage.missing else log_widget.append_info
        append(result_copy.whitelist_report(coverage))

    def _log_not_mined_report(self, report: NotMinedReport) -> None:
        """Put the run-level "Not mined" block in this screen's Activity Log, once.

        Every word named, one line per reason: the log's search box is the lookup
        ("why wasn't this word mined?"). Folded over the run and written to
        log_widget directly, for the same reasons as the whitelist line. Failures
        (no dictionary entry, media, Anki) are warnings; the user's own settings
        are info.
        """
        log_widget = getattr(self, "log_widget", None)
        words = report.words
        if log_widget is None or not words:
            return
        log_widget.append_info(result_copy.not_mined_header(len(words)))
        for reason, line in result_copy.not_mined_lines(report):
            append = log_widget.append_warning if reason in NOT_MINED_FAILURES else log_widget.append_info
            append(line)

    def _open_run_details(self) -> None:
        """Open the finished run's details, because the user clicked for them.

        Routed through the screen's presenter — the same channel every other
        result already travels — so the receipt itself owns no dialog, no
        ``AnkiService`` and no undo policy.
        """
        widget = self._receipt_widget
        receipt = widget.receipt if widget is not None else None
        aggregate = receipt.aggregate_result() if receipt is not None else None
        if aggregate is None:
            return
        # Two spellings across the family: the queue bases keep the presenter
        # private, Single/Batch expose it. Resolved late so a presenter attached
        # after construction still receives the request.
        presenter = getattr(self, "_presenter", None) or getattr(self, "presenter", None)
        show = getattr(presenter, "show_run_details", None)
        if callable(show):
            try:
                show(aggregate)
            except Exception as exc:  # noqa: BLE001 — bucket A: requested details stay unavailable.
                logger.warning(
                    "Run details unavailable: error=%s detail=%s",
                    type(exc).__name__,
                    exc,
                    exc_info=None if isinstance(exc, AnkiMinerException) else exc,
                )

    def _show_run_in_anki(self, note_ids: list) -> None:
        """Open Anki's card browser on this run's cards (D4). Off the GUI thread.

        ``guiBrowse`` is one AnkiConnect call, but a closed Anki is a connect
        timeout, and the window must not freeze for it. A failure is a banner
        on this screen, never a modal (D24).
        """
        ids = [int(note_id) for note_id in note_ids]
        if not ids:
            return
        from anki_miner.services.anki_service import AnkiService

        try:
            service = AnkiService(self.config)
        except ValueError as exc:
            self._report_show_in_anki_failure(str(exc))
            return

        def _on_error(message: str) -> None:
            # bucket C: the screen can be gone by the time Anki answers.
            with contextlib.suppress(RuntimeError):
                self._report_show_in_anki_failure(message)

        run_off_thread(self, partial(service.gui_browse_notes, ids), lambda _result: None, _on_error)

    def _report_show_in_anki_failure(self, details: str) -> None:
        """One banner for every way Show in Anki can fail; the raw text under Details."""
        self.show_screen_issue(
            ScreenIssue(
                summary=QCoreApplication.translate("MiningTabBase", "Anki Miner couldn't open these cards in Anki."),
                details=details,
            )
        )

    @staticmethod
    def _receipt_now() -> tuple[float, float]:
        """Return ``(monotonic, wall)`` now. Patched by tests to fix the clock."""
        return monotonic(), time()

    # ------------------------------------------------------------------
    # Pinned action bar (D6)
    # ------------------------------------------------------------------

    #: This screen's pinned action bar, or ``None`` on a screen that never
    #: installs one. Deliberately opt-in rather than built in ``__init__``, so a
    #: future subclass outside the D6 work can skip it. Every hook below is a
    #: no-op without a bar.
    action_bar: WorkflowActionBar | None = None
    #: The bar's "Show review" button (A03), built on the first review.
    _show_review_button: QAbstractButton | None = None
    #: ``(stage_index, stage_total, stage_name)`` the run showed before a review.
    _stage_before_review: tuple[int | None, int | None, str] | None = None

    def _install_action_bar(
        self,
        layout: QBoxLayout,
        scroll: QScrollArea,
        content: QWidget,
        kind: PageWidth,
        *,
        primary: QAbstractButton | None,
        secondary: tuple[QAbstractButton, ...] = (),
        log: QWidget | None = None,
    ) -> WorkflowActionBar:
        """Frame this screen's page around a pinned bar and record it.

        ``primary`` and ``secondary`` are the screen's *existing* button
        objects. They are reparented into the bar, never rebuilt, so their
        connections, tooltips and shortcuts are untouched — a second Mine button
        with its own idea of when it is enabled is exactly the bug this avoids.

        Args:
            layout: The tab's top-level layout.
            scroll: The page's scroll area, not yet given its widget.
            content: The column of cards, fully populated.
            kind: The page's declared ``PAGE_WIDTH``.
            primary: The screen's task action.
            secondary: Quieter actions shown before it (Cancel).
            log: The screen's ``LogWidget``, moved into the Activity drawer.
        """
        bar = install_workflow_shell(layout, scroll, content, kind, log=log)
        bar.set_actions(primary, secondary)
        self.action_bar = bar
        # Ctrl+Enter runs whatever the bar is currently showing as primary
        # (D48-B). Bound here rather than on each screen because the bar already
        # knows which button that is, and scoped to this page so the screen
        # behind it cannot answer.
        primary_action_shortcut(self, bar.trigger_primary)
        return bar

    # ------------------------------------------------------------------
    # Subtitle offset rows (Single, Batch, Deck Builder)
    # ------------------------------------------------------------------

    def _build_offset_rows(
        self,
        layout: QBoxLayout,
        *,
        label_w: int,
        offset_label: str,
        translation_label: str,
        seconds_suffix: str,
        offset_tip: str,
        translation_tip: str,
        trailing: tuple[QWidget, ...] = (),
    ) -> None:
        """Add the Subtitle Offset row and the hideable Translation Offset row to ``layout``.

        Every string is the caller's own ``self.tr`` text, so each screen keeps
        its translation context. The subtitle offset is per-session, seeded
        from ``config.subtitle_offset`` (see :meth:`_adopt_offset_config`); the
        translation offset starts at zero. The caller applies its own secondary
        gate afterwards.

        Args:
            trailing: Widgets placed after the offset spinbox on the same row
                (Single's Test Timing and Audio track…, A05).
        """
        offset_layout = QHBoxLayout()
        offset_layout.setSpacing(SPACING.xs)

        label = QLabel(offset_label)
        label.setObjectName("field-label")
        label.setMinimumWidth(label_w)
        make_label_fit_text(label)

        self.offset_spinbox = QDoubleSpinBox()
        self.offset_spinbox.setRange(SUBTITLE_OFFSET_MIN, SUBTITLE_OFFSET_MAX)
        self.offset_spinbox.setSingleStep(0.1)
        self.offset_spinbox.setValue(self.config.subtitle_offset)
        self.offset_spinbox.setSuffix(seconds_suffix)
        self.offset_spinbox.setToolTip(offset_tip)

        offset_layout.addWidget(label)
        offset_layout.addWidget(self.offset_spinbox)
        for widget in trailing:
            offset_layout.addWidget(widget)
        offset_layout.addStretch()
        layout.addLayout(offset_layout)

        # Wrapped in a QWidget so the gate can hide the whole row: a bare
        # QHBoxLayout has nothing to setVisible().
        self.secondary_offset_row = QWidget()
        secondary_offset_layout = QHBoxLayout(self.secondary_offset_row)
        secondary_offset_layout.setContentsMargins(0, 0, 0, 0)
        secondary_offset_layout.setSpacing(SPACING.xs)

        secondary_label = QLabel(translation_label)
        secondary_label.setObjectName("field-label")
        secondary_label.setMinimumWidth(label_w)
        make_label_fit_text(secondary_label)

        self.secondary_offset_spinbox = QDoubleSpinBox()
        self.secondary_offset_spinbox.setRange(SUBTITLE_OFFSET_MIN, SUBTITLE_OFFSET_MAX)
        self.secondary_offset_spinbox.setSingleStep(0.1)
        self.secondary_offset_spinbox.setValue(0.0)
        self.secondary_offset_spinbox.setSuffix(seconds_suffix)
        self.secondary_offset_spinbox.setToolTip(translation_tip)
        secondary_label.setBuddy(self.secondary_offset_spinbox)

        secondary_offset_layout.addWidget(secondary_label)
        secondary_offset_layout.addWidget(self.secondary_offset_spinbox)
        secondary_offset_layout.addStretch()
        layout.addWidget(self.secondary_offset_row)

    def _adopt_offset_config(self, config: AnkiMinerConfig) -> None:
        """Adopt ``config``, following its subtitle offset only when that value changed.

        The offset spinbox is a per-session value the user dials in for the next
        run and is never persisted back to config. So it follows
        ``config.subtitle_offset`` only when the *persisted* value actually
        changed: an unrelated settings save or theme toggle (each of which
        re-fires ``update_config``) must not wipe the in-progress offset.
        """
        if config.subtitle_offset != self.config.subtitle_offset:
            self.offset_spinbox.setValue(config.subtitle_offset)
        self.config = config

    # ------------------------------------------------------------------
    # Drag-and-drop scaffolding
    # ------------------------------------------------------------------

    def _setup_drag_drop(self) -> None:
        """Enable drag-and-drop on this widget.

        Subclasses must implement ``dragEnterEvent`` and ``dropEvent`` for the
        specific file/folder filtering they need.
        """
        self.setAcceptDrops(True)

    def dragMoveEvent(self, event: QDragMoveEvent | None) -> None:
        """Accept any drag move whose dragEnter the subclass already accepted."""
        if event is not None:
            event.acceptProposedAction()

    # ------------------------------------------------------------------
    # Worker teardown before a rerun (Windows back-to-back-mining freeze)
    # ------------------------------------------------------------------

    def _teardown_previous_run(self, label: str) -> None:
        """Join and (only if joined) close the prior run's worker + processor.

        Shared by ``SingleEpisodeTab`` and ``BatchProcessingTab`` (both subclass
        this base and start ``ProcessorOwningWorker``s). Disconnect the stale
        ``finished`` → ``_restore_buttons`` handler so a late termination can't
        restore buttons mid-new-run (a no-op when not connected, e.g. the batch
        queue path), cancel the worker, then
        bounded-join it (reassigning ``self.worker_thread`` would otherwise drop
        the only reference to a live QThread and crash with "QThread: Destroyed
        while thread is still running").

        A fresh processor is created per run and owns sqlite handles + a
        ``requests.Session`` that were never released; on Windows those leak and
        collide with the next run's GUI-thread service construction, freezing the
        app on back-to-back mines. Closing the survivor here releases them — but
        ONLY when the join actually succeeded. If the bounded join times out the
        worker is still running and may be mid-``process_episode`` using the processor's
        sqlite connection / audio Session; closing it from the GUI thread then is
        a concurrent-sqlite-close that can segfault or hard-freeze on Windows (the
        same class of bug this guards against, relocated to the timeout path).
        Leaking one run's handles is strictly safer; the dropped
        ``self.worker_thread`` reference lets the orphaned worker self-finish.
        """
        # Sweep any processors leaked by a prior timed-out teardown whose worker
        # has since finished (see _reap_leaked_runs). Doing this at the top means
        # each new run cleans up its predecessors' leaks, bounding accumulation
        # over a long session of repeatedly-stuck workers.
        self._reap_leaked_runs()
        if self.worker_thread is None:  # type: ignore[attr-defined]
            return
        # Defensively release any open curation dialog and poison the gate
        # BEFORE cancelling / joining the worker (OVH-081).  A worker parked
        # in ``_curation_event.wait()`` would never exit from cancel() alone —
        # the event keeps it blocked.  Poisoning here makes teardown safe
        # regardless of caller state (not just when _is_processing guards it).
        # This poison is TRANSIENT: it releases *this* run's predecessor; the
        # re-arm below clears it so the about-to-start run is not silently
        # short-circuited (permanent poison is reserved for shutdown(), F1).
        # Guard with hasattr: only SingleEpisodeTab and BatchProcessingTab call
        # _teardown_previous_run, both of which initialize the curation bridge,
        # but test fakes and future subclasses may not.
        if hasattr(self, "_curation_event"):
            self._cancel_active_curation_dialog()
            self._poison_curation_gate()
        # bucket C: disconnecting an absent/deleted Qt signal is teardown-safe.
        with contextlib.suppress(TypeError, RuntimeError):
            self.worker_thread.finished.disconnect(self._restore_buttons)  # type: ignore[attr-defined]
        # join_or_retain cancels, then bounded-joins, and returns the worker only
        # while it is STILL live — so a worker that exits between the wait timing
        # out and the check is correctly treated as joined (its processor closes
        # here instead of being leaked). It also absorbs the sip RuntimeError
        # raised by joining an already-deleted wrapper: the thread is gone, which
        # is the joined case, and letting that escape would abort the rerun.
        joined = join_or_retain(self.worker_thread, _WORKER_JOIN_TIMEOUT_MS) is None  # type: ignore[attr-defined]
        if not joined:
            logger.warning(
                "Lingering %s worker did not stop within %d ms; replacing it anyway",
                label,
                _WORKER_JOIN_TIMEOUT_MS,
            )
        old_processor = self.worker_thread.curation_processor  # type: ignore[attr-defined]
        if joined and old_processor is not None:
            # bucket C: processor close is best-effort teardown after its worker stopped.
            with contextlib.suppress(Exception):
                old_processor.close()
        elif not joined:
            # Timed out: retain the still-running worker regardless of whether
            # its processor exists yet (G3). A worker still inside
            # create_episode_processor has processor is None; if we don't record
            # it here the caller reassigns self.worker_thread and drops the last
            # ref to a live QThread → "QThread: Destroyed while running" abort.
            # When the processor DOES exist, closing now can segfault on Windows
            # (worker may be mid-process_episode using its sqlite/Session), so we
            # defer either way. _reap_leaked_runs closes any processor later,
            # once the orphaned worker has actually finished.
            self._leaked_runs.append((self.worker_thread, old_processor))  # type: ignore[attr-defined]
        # Re-arm the gate for the upcoming run. The predecessor is now joined
        # (or timed-out + cancelled, so it bails before re-reaching curation)
        # and self.worker_thread is reassigned by the caller right after this
        # returns, so resetting here cannot resurrect the old worker's dialog.
        if hasattr(self, "_curation_event"):
            self._reset_curation_gate()

    @property
    def _leaked_runs(self) -> list[tuple[QThread, EpisodeProcessor | None]]:
        """Lazily-created list of (worker, processor) pairs leaked at join timeout.

        Each entry is an old run whose bounded join in
        :meth:`_teardown_previous_run` timed out, so its processor's sqlite
        handles + ``requests.Session`` could not be safely closed under the still-
        live worker. :meth:`_reap_leaked_runs` closes them once the orphaned
        worker has finished. A property (not an ``__init__`` attribute) so the
        base works for subclasses and test fakes that bypass ``__init__``.
        """
        runs = getattr(self, "_leaked_runs_store", None)
        if runs is None:
            runs = []
            self._leaked_runs_store = runs
        return runs

    @_leaked_runs.setter
    def _leaked_runs(self, value: list) -> None:
        self._leaked_runs_store = value

    def _reap_leaked_runs(self) -> None:
        """Close processors leaked by timed-out teardowns whose worker has finished.

        Iterates :attr:`_leaked_runs`; for each ``(worker, processor)`` whose
        worker is no longer running, closes the processor (suppressing any error)
        and drops the entry. Workers still running are left for a later sweep —
        closing a processor under a live worker is the exact concurrent-sqlite-
        close hazard the leak deferral avoids. Called at the top of every
        :meth:`_teardown_previous_run` and from :meth:`shutdown`.
        """
        survivors: list[tuple[QThread, EpisodeProcessor | None]] = []
        for worker, processor in self._leaked_runs:
            try:
                running = worker.isRunning() and not worker.wait(0)
            except RuntimeError:
                # Underlying C++ object already deleted — the worker is gone, so
                # the processor is safe to close.
                running = False
            if running:
                survivors.append((worker, processor))
                continue
            # processor may be None when the worker timed out before its
            # EpisodeProcessor was constructed (G3) — nothing to close then.
            if processor is not None:
                # bucket C: leaked-run cleanup must not block later runs.
                with contextlib.suppress(Exception):
                    processor.close()
        self._leaked_runs = survivors

    # ------------------------------------------------------------------
    # Dictionary-handle release (Issue #30)
    # ------------------------------------------------------------------

    def release_dictionary_resources(self) -> bool:
        """Close the sqlite handles the most recent run's worker still holds.

        Single, Batch and Deck Builder create a processor per run, and the
        finished worker keeps it -- exposed through the typed
        ``curation_processor`` property -- until the next run replaces
        ``self.worker_thread``. On Windows those handles keep ``index.sqlite``
        locked, so Settings → Remove / Re-import fails once the user has mined
        (Issue #30 follow-up).

        Returns ``False`` while a worker is running -- one parked at Deck
        Builder's Build gate included, since its processor is still in use --
        because closing providers under an in-flight processor would crash the
        run. The facade resets the chain so the next run re-opens it cleanly.
        ``_QueueMiningTabBase`` overrides this: its screens cache one processor
        on the tab rather than on the worker.
        """
        worker = self.worker_thread  # type: ignore[attr-defined]
        if still_running(worker):
            return False
        if worker is not None:
            proc = worker.curation_processor
            if proc is not None:
                proc.release_dictionary_resources()
        return True

    # ------------------------------------------------------------------
    # Known/ignore list (Issue #42)
    # ------------------------------------------------------------------

    def _commit_known_words(self, forms: set[str]) -> int:
        """Persist the curator's STAGED known forms (D34-B).

        Passed as ``commit_known_callback`` to ``WordCurationDialog`` and called
        only from its Confirm path — never when the user clicks Add to Known
        Words, which merely marks rows "Known · pending". Cancel, Esc, the
        window X, this tab's Cancel button, teardown and shutdown all discard
        the stage, so abandoning a review leaves nothing behind. This reverses
        the immediate write documented against Issue #42.

        Runs ON A WORKER THREAD (the dialog dispatches it through
        ``run_off_thread``), so it must not touch Qt widgets.
        """
        from anki_miner.gui.utils.service_factory import resolve_known_words_db_path
        from anki_miner.services.known_word_db import add_user_known_words

        return add_user_known_words(
            resolve_known_words_db_path(self.config), forms, language=config_language(self.config)
        )

    # ------------------------------------------------------------------
    # Word curation bridge (Issue #60)
    # ------------------------------------------------------------------

    def _bind_review_words_checkbox(self) -> None:
        """Seed the curation checkbox from config and persist a user edit.

        Call once, immediately after the subclass builds the checkbox. The
        preference is deliberately shared by every mining screen: whether
        you want to approve words before cards are made is one decision, so
        ticking it here ticks it everywhere at the next seed.

        Lives on ``MiningTabBase`` rather than ``_QueueMiningTabBase`` because
        ``BatchProcessingTab`` -- the screen this was reported against -- is a
        direct ``MiningTabBase`` subclass and would otherwise miss out.
        """
        with self.seeding():
            self.review_words_checkbox.setChecked(self.config.review_words_before_mining)
        self.review_words_checkbox.toggled.connect(self._on_review_words_toggled)

    def _on_review_words_toggled(self, checked: bool) -> None:
        """Persist a user tick of the curation checkbox."""
        self.persist_run_options(review_words_before_mining=checked)

    def _seed_review_words_checkbox(self) -> None:
        """Re-seed the checkbox from ``self.config``; call from update_config.

        ``getattr``-guarded for a ``MiningTabBase`` built without one.
        """
        checkbox = getattr(self, "review_words_checkbox", None)
        if checkbox is None:
            return
        with self.seeding():
            checkbox.setChecked(self.config.review_words_before_mining)

    def _init_curation_bridge(self) -> None:
        """Set up the worker→GUI curation bridge. Call once from subclass ``__init__``."""
        self._curation_event = threading.Event()
        # None ⇒ the user cancelled/rejected (orchestrator returns a cancelled
        # result); [] ⇒ confirmed with nothing selected (completed, 0 cards).
        self._curation_result: list | None = None
        self._active_curation_dialog: WordCurationDialog | None = None
        # Word Curator audio prefetch (FUTURE_IDEAS item 4): started with the
        # window, cancelled on the GUI thread before the gate opens, and joined
        # on the mining thread the instant it unparks — see
        # _join_curation_prefetch for why the two halves live on two threads.
        # The run token rides along because a leaked run's bridge can unpark
        # after a NEW run has started its own prefetch, and must not join that
        # one. App close is not this attribute's problem: run_off_thread's live
        # registry owns that join.
        self._curation_prefetch: tuple[int, SingleCallWorker] | None = None
        # Set when the user cancels. Covers the window between the worker
        # emitting _curation_requested and the queued GUI slot running: if
        # cancel lands in that gap the dialog doesn't exist yet, so rejecting
        # it is a no-op and the slot would otherwise still pop a dialog.
        self._curation_cancelled = False
        # Set permanently by _poison_curation_gate() at shutdown. The transient
        # poison inside _teardown_previous_run is undone by _reset_curation_gate()
        # before the next run, so a rerun is never silently short-circuited (F1).
        self._curation_gate_poisoned = False
        # Per-run identity so a stale off-thread context build (dispatched by
        # _on_curation_requested) that finishes AFTER a teardown + new run can be
        # recognised and dropped instead of popping a dialog for the dead run and
        # setting the live run's event with stale words. _curation_token is a
        # monotonic counter; _curation_live_token names the currently-active run
        # (0 = none/invalidated, set by _poison_curation_gate). Each emission
        # appends its token to _curation_emit_tokens (worker side) so the GUI slot
        # can pop the token belonging to THAT emission — immune to a newer run
        # bumping the counter between emit and slot delivery.
        self._curation_token = 0
        self._curation_live_token = 0
        self._curation_emit_tokens: deque[int] = deque()
        # Presentation identity for the non-modal curator window (D33). The
        # curator is shown, not exec()'d, so the frame that opens it returns
        # long before the user decides; resolution happens later, in a signal
        # handler. _curation_dialog_seq stamps every presentation and
        # _curation_pending_dialog names the one still awaiting a decision
        # (0 = none). _resolve_curation acts only on a matching stamp, which
        # makes it exactly-once (finished then destroyed both fire for a normal
        # accept) and stops a torn-down run's late callback from resolving the
        # item that is live now.
        self._curation_dialog_seq = 0
        self._curation_pending_dialog = 0
        # How many words the live presentation offered. Recorded at show time so
        # `Curator decision` can report selected-out-of-offered; the resolver is
        # a signal handler and never sees the word list itself.
        self._curation_offered = 0
        self._curation_requested.connect(self._on_curation_requested)

    def _curation_bridge(self, words: list) -> list | None:
        """Called ON THE WORKER THREAD: emit to the GUI thread, block until the dialog completes.

        Passed as ``curation_callback`` to ``process_episode``. Returns the
        user's selected words; an empty list means "confirmed with nothing
        selected" (completed, zero cards), and ``None`` means the user
        cancelled/rejected the dialog (orchestrator returns a cancelled result).
        """
        self._curation_event.clear()
        self._curation_result = None
        # _curation_cancelled is NOT reset here: a Stop pressed after the
        # orchestrator's last cancel checkpoint but before this call is only
        # remembered by that flag. Run launch clears it (_clear_curation_cancel).
        # Checked AFTER clear(): _poison_curation_gate sets the flag before
        # the event, so either the flag is visible here, or the poison's
        # set() happens after our clear() and wait() returns immediately.
        # Checking before clear() would let clear() erase a poison forever.
        if self._curation_gate_poisoned:
            return None
        # Stamp this run's identity and record the emission's token so the GUI
        # slot pops exactly the token for this emit (FIFO, one producer at a time
        # — teardown joins the predecessor before the next run's bridge runs).
        self._curation_token += 1
        token = self._curation_token
        self._curation_live_token = token
        self._curation_emit_tokens.append(token)
        self._curation_requested.emit(words)
        self._curation_event.wait()  # Block worker until the GUI sets the event.
        # The gate is open, so phase 3 is next: this run's audio prefetch has to
        # be off the shared fetcher before it starts. `token` is this bridge's
        # own run identity, captured above.
        self._join_curation_prefetch(token)
        return self._curation_result

    def _poison_curation_gate(self) -> None:
        """Permanently release the worker-side curation gate (shutdown only).

        ``shutdown()`` must not join the worker while it is parked in
        ``_curation_event.wait()``: the queued ``_on_curation_requested`` slot
        can only run on the GUI thread, and that is the thread doing the join
        — a permanent deadlock. Setting the event releases an already-parked
        worker (result ``None`` ⇒ cancelled); the poisoned flag makes a worker
        that has not yet reached the gate fall through instead of clearing the
        event and parking with nobody left to release it. Order matters: flag
        before event (see the matching check order in ``_curation_bridge``).
        """
        self._curation_gate_poisoned = True
        self._curation_result = None
        # Invalidate the live run so any in-flight off-thread context build whose
        # callback fires after this teardown/shutdown is recognised as stale
        # (its token can no longer match) and dropped without touching the event.
        self._curation_live_token = 0
        self._cancel_curation_prefetch()
        self._curation_event.set()

    def _reset_curation_gate(self) -> None:
        """Re-arm the curation gate after a previous run's worker was torn down.

        ``_teardown_previous_run`` poisons the gate to release a predecessor that
        may be parked in ``_curation_event.wait()``. That poison must NOT carry
        into the next run, or every Process mine after the first in a session would
        skip curation and produce zero cards with no dialog (F1). Permanent
        poisoning stays reserved for :meth:`shutdown`.

        Only the poison flag is cleared here. ``_curation_cancelled`` is cleared by
        :meth:`_clear_curation_cancel` when the next run launches; a
        ``_curation_requested`` emission still queued by the torn-down worker is
        then dropped by the token check in :meth:`_show_curation_dialog`.
        """
        self._curation_gate_poisoned = False

    def _clear_curation_cancel(self) -> None:
        """Forget the last run's cancel. Call on the GUI thread as a run launches.

        Each run-start path calls this right before its worker starts (after
        ``_teardown_previous_run``), so a cancel is scoped to its own run: never
        erased by the worker reaching the bridge, never carried into the next run.
        """
        self._curation_cancelled = False

    def _build_curation_context(
        self,
    ) -> tuple[CurationMediaContext | None, Callable[[str], list[tuple[str, str]]] | None]:
        """Override to supply ``(media_context, lookup_fn)`` for the dialog.

        Default returns ``(None, None)`` → a plain table-only popup. Subclasses
        override with their own media/lookup sourcing, built from the shared
        :meth:`_make_curation_media_context` / :meth:`_lookup_fn_from_processor`
        helpers (only the per-tab *inputs* differ).
        """
        return None, None

    @staticmethod
    def _lookup_fn_from_processor(
        proc: EpisodeProcessor | None,
    ) -> Callable[[str], list[tuple[str, str]]] | None:
        """Offline-dictionary lookup for the dialog, or ``None`` without a processor.

        Sources the lookup through the processor's ``offline_lookup_fn``
        facade; ``proc`` is typically a worker's ``curation_processor``.
        """
        return None if proc is None else proc.offline_lookup_fn

    def _curation_parse_fn(self) -> Callable[[str], list[TokenizedWord]] | None:
        """The sentence editor's parser: the live worker's processor, or ``None``.

        Sourced at show time on the GUI thread rather than through
        ``_build_curation_context`` so the ``(media_context, lookup_fn)`` pair
        every tab override returns stays as it is. Attribute access only — the
        worker is parked in ``_curation_event.wait()`` and its processor is
        idle, which is the same cross-thread contract ``lookup_fn`` relies on.
        ``None`` (a tab without a worker, a worker that owns no processor)
        leaves the curator without its editor and otherwise unchanged.
        """
        try:
            worker = getattr(self, "worker_thread", None)
            proc = None if worker is None else worker.curation_processor
        except (AttributeError, NotImplementedError, RuntimeError):
            return None
        return None if proc is None else proc.parse_sentence_fn

    def _curation_audio_fetch_fn(
        self,
    ) -> Callable[[TokenizedWord, Callable[[], bool] | None], bool] | None:
        """The run's expression-audio fetch for the curator, or ``None``.

        Sourced at show time on the GUI thread off the live worker's processor,
        exactly like :meth:`_curation_parse_fn`: attribute access only, and the
        worker is parked in ``_curation_event.wait()`` with its processor idle.
        ``None`` — no worker, no processor, or a run that maps no
        expression-audio field — hides the curator's Audio column and starts no
        prefetch.
        """
        try:
            worker = getattr(self, "worker_thread", None)
            proc = None if worker is None else worker.curation_processor
        except (AttributeError, NotImplementedError, RuntimeError):
            return None
        return None if proc is None else proc.expression_audio_curation_fn

    @staticmethod
    def _make_curation_media_context(
        config: AnkiMinerConfig,
        video: Path | None,
        subtitle: Path | None,
        offset: float,
        audio_track_override: int | None = None,
        *,
        secondary_subtitle: Path | None = None,
        secondary_offset: float = 0.0,
    ) -> CurationMediaContext | None:
        """Build the dialog's embedded-player context from a video/subtitle pair.

        Returns ``None`` when either path is missing or subtitle parsing
        fails — the dialog then opens table-only, which is always preferable
        to blocking curation on a media problem. Entries are parsed with a
        zero offset (the player applies ``offset`` itself). The second track
        is parsed the same way (zero offset) and degrades to no translations
        on its own, so the video preview never depends on it.
        """
        if video is None or subtitle is None:
            return None
        try:
            from anki_miner.gui.utils.service_factory import create_profile_parser
            from anki_miner.services.subtitle_cleaner import op_ed_skip_ranges
            from anki_miner.utils.ffmpeg_resolver import resolve_ffprobe

            parser = create_profile_parser(replace(config, subtitle_offset=0.0), SubtitleParserService)
            if config.skip_opening_ending is True:
                # The run's parser got these OP/ED chapter ranges (F-08); without them the
                # context, the ± line buttons and the auto-merge preview would show lyric
                # cues the card's line expansion never sees. Ranges are stored on the
                # file's timeline, so this zero-offset parse drops the same cues.
                parser.set_skip_ranges(subtitle, op_ed_skip_ranges(video, resolve_ffprobe(config)), offset=offset)
            entries = parser.parse_raw_entries(subtitle)
            secondary_entries: list[tuple[float, float, str]] = []
            if secondary_subtitle is not None:
                try:
                    secondary_entries = parser.parse_raw_entries(secondary_subtitle, encodings=(), translation=True)
                except Exception as exc:  # noqa: BLE001 — bucket A: the preview loses only the second track.
                    logger.warning(
                        "Secondary subtitle unavailable for curation: file=%s error=%s detail=%s",
                        secondary_subtitle,
                        type(exc).__name__,
                        exc,
                        exc_info=None if isinstance(exc, AnkiMinerException) else exc,
                    )
            return CurationMediaContext(
                video_file=video,
                subtitle_entries=entries,
                offset=offset,
                audio_track_override=audio_track_override,
                audio_track_codes=get_profile(config_language(config)).audio_track_codes,
                audio_track_titles=audio_title_language(config_language(config)),
                audio_padding=config.audio_padding,
                screenshot_animated=config.screenshot_animated,
                screenshot_offset=config.screenshot_offset,
                auto_merge_rules=(
                    get_profile(config_language(config)).sentence_rules if config.merge_incomplete_cues else None
                ),
                secondary_entries=secondary_entries,
                secondary_offset=secondary_offset,
            )
        except Exception as exc:  # noqa: BLE001 — bucket A: curation loses its media player.
            logger.warning(
                "Curation media unavailable: video=%s subtitle=%s error=%s detail=%s",
                video,
                subtitle,
                type(exc).__name__,
                exc,
                exc_info=None if isinstance(exc, AnkiMinerException) else exc,
            )
            return None

    def _on_curation_requested(self, words: list) -> None:
        """GUI-thread slot: build context OFF-THREAD, then present the curator.

        ``_build_curation_context`` parses the episode subtitle (up to ~1s for a
        large file) and is pure (reads worker attrs + parses → returns plain
        data), so the whole call runs on a worker thread; the window is then
        shown from the GUI-thread :meth:`_show_curation_dialog` callback.

        CRITICAL invariant: ``_curation_event`` MUST be set on EVERY path so the
        parked ``_curation_bridge`` worker can never hang. The branches:

        * cancel/poison before dispatch → set here, return;
        * cancel/poison after the parse → set in :meth:`_show_curation_dialog`;
        * build error → :meth:`_show_curation_dialog` is still called (table-only),
          so the user still curates and the window still resolves;
        * the user accepting, rejecting, closing or Esc-ing the window, and a
          window destroyed without deciding → :meth:`_resolve_curation`;
        * construction / ``show()`` raising → the ``except`` in
          :meth:`_show_curation_dialog`;
        * tab Cancel, run teardown and app shutdown →
          :meth:`_cancel_active_curation_dialog` (which reaches the resolver via
          ``reject()``) plus :meth:`_poison_curation_gate`.
        """
        # Pop the token for THIS emission (FIFO) so the build callbacks can detect
        # if a teardown/new run supersedes them while the context build is in
        # flight. Empty deque (e.g. a direct test call with no prior bridge emit)
        # falls back to the live token, preserving legacy behaviour.
        token = self._curation_emit_tokens.popleft() if self._curation_emit_tokens else self._curation_live_token

        if self._curation_cancelled or self._curation_gate_poisoned:
            # Cancel/shutdown landed before this slot ran; release the worker
            # as cancelled (None) instead of popping a dialog the user must
            # dismiss (or popping one over a dying app).
            self._log_curator_skipped(
                "gate_poisoned" if self._curation_gate_poisoned else "cancelled",
                stage="dispatch",
                words=len(words),
            )
            self._curation_result = None
            self._curation_event.set()
            return

        def _on_built(result: object) -> None:
            media_context, lookup_fn = cast(
                "tuple[CurationMediaContext | None, Callable[[str], list[tuple[str, str]]] | None]",
                result,
            )
            self._show_curation_dialog(words, media_context, lookup_fn, token)

        def _on_build_error(msg: str) -> None:
            # _make_curation_media_context already swallows parse errors and
            # returns None; this only fires if _build_curation_context itself
            # raises. Proceed table-only so the user can still curate — and so
            # _curation_event is still set (via _show_curation_dialog's finally).
            logger.warning("Failed to build curation context: %s; proceeding table-only", msg)
            self._show_curation_dialog(words, None, None, token)

        run_off_thread(self, self._build_curation_context, _on_built, _on_build_error)

    def _show_curation_dialog(
        self,
        words: list,
        media_context: CurationMediaContext | None,
        lookup_fn: Callable[[str], list[tuple[str, str]]] | None,
        token: int | None = None,
    ) -> None:
        """GUI-thread: present the curator as a non-modal window (D33).

        Re-checks cancel/poison first because a cancel/shutdown may have landed
        during the off-thread context build; in that case the worker is released
        as cancelled (None) without popping a window.

        The window is **shown, never exec()'d**: the mining item waits for this
        decision, but the rest of Anki Miner stays usable while the user reads,
        searches and previews. That means this method returns while the user is
        still deciding, so it must NOT release the gate — releasing belongs to
        :meth:`_resolve_curation`, connected to ``finished``. (Under ``exec()``
        a ``finally`` did the release, which is correct only because ``exec()``
        returns *after* the decision; keeping it here would cancel every item
        the instant its curator opened.)

        The one release this frame still owns is failure: if construction or
        ``show()`` raises, nothing will ever emit ``finished``, so the parked
        ``_curation_bridge`` would hang forever. The ``except`` resolves that
        case and re-raises.

        ``token`` identifies the run whose off-thread build produced this call.
        When it no longer matches the live run (a teardown/new run intervened
        while the build was in flight), the build is stale: the originating
        worker was already released by the teardown poison, so this returns
        without popping a window or touching the live run's event. ``None``
        (a direct call with no originating build) skips the check.
        """
        if token is not None and token != self._curation_live_token:
            self._log_curator_skipped("stale_token", stage="present", words=len(words), token=token)
            return
        if self._curation_cancelled or self._curation_gate_poisoned:
            # Cancel/shutdown arrived during the off-thread parse window.
            self._log_curator_skipped(
                "gate_poisoned" if self._curation_gate_poisoned else "cancelled",
                stage="present",
                words=len(words),
            )
            self._curation_result = None
            self._curation_event.set()
            return
        dialog: WordCurationDialog | None = None
        try:
            audio_fetch_fn = self._curation_audio_fetch_fn()
            dialog = WordCurationDialog(
                words,
                self,
                commit_known_callback=self._commit_known_words,
                media_context=media_context,
                lookup_fn=lookup_fn,
                content_style=get_profile(config_language(self.config)).content_style,
                parse_sentence_fn=self._curation_parse_fn(),
                expression_audio_fetch_fn=audio_fetch_fn,
                key_bindings=self.config.key_bindings,
            )
            self._curation_dialog_seq += 1
            presentation = self._curation_dialog_seq
            self._curation_pending_dialog = presentation
            self._active_curation_dialog = dialog
            # BEFORE anything that can release the gate. `_resolve_curation`
            # cancels the prefetch and then sets `_curation_event`, and the
            # mining thread's join reads the stored entry — so an entry stored
            # after the first possible `finished` would leave phase 3 fetching
            # beside a prefetch nobody cancelled or joined.
            self._start_curation_prefetch(dialog, words, audio_fetch_fn, token)
            # WordCurationDialog connects `finished` -> `_stop_player` in its own
            # __init__. Qt runs direct connections in connection order, so this
            # later connection always sees a dialog whose mpv core, page decode
            # and dictionary workers have already been released.
            dialog.finished.connect(partial(self._resolve_curation, dialog, presentation))
            # Guarded FALLBACK, not a second completion path: a curator destroyed
            # without ever emitting `finished` (its parent tab went away) would
            # otherwise strand the parked worker. Resolution is stamp-guarded, so
            # the `destroyed` that follows every normal deleteLater() is a no-op.
            dialog.destroyed.connect(partial(self._on_curation_dialog_destroyed, presentation))
            dialog.show()
            dialog.raise_()
            dialog.activateWindow()
            self._begin_review_wait()
            self._curation_offered = len(words)
            # The single receipt that the curator actually reached the user, and
            # with what: a report of "it opened blank" is unreadable without
            # knowing whether the media context and the offline lookup survived
            # the off-thread build (both degrade silently to table-only).
            log_summary(
                logger,
                "Curator shown",
                screen=self._run_log_id(),
                words=len(words),
                media=media_context is not None,
                lookup=lookup_fn is not None,
                presentation=presentation,
            )
        except Exception:  # noqa: BLE001 — bucket C: cleanup then unchanged failure reaches its owner.
            # Undo a half-entered review so the bar never keeps a Show review
            # button for a window that failed to appear (bucket C: cleanup).
            with contextlib.suppress(RuntimeError):
                self._end_review_wait()
            self._curation_pending_dialog = 0
            self._active_curation_dialog = None
            self._curation_result = None
            self._curation_event.set()
            if dialog is not None:
                # bucket C: deleteLater is best-effort on an already-failing path.
                with contextlib.suppress(RuntimeError):
                    dialog.deleteLater()
            raise

    def _start_curation_prefetch(
        self,
        dialog: WordCurationDialog,
        words: list,
        fetch_fn: Callable[[TokenizedWord, Callable[[], bool] | None], bool] | None,
        token: int | None,
    ) -> None:
        """Resolve the curator's unknown Audio cells in the background.

        Only the words the pre-dialog disk probe could not answer are queued,
        in table order. Dispatched through ``run_off_thread`` with the TAB as
        parent, never the dialog: that helper already owns GC-safe ownership,
        the live registry app close drains, the dispatch-closed contract and
        failure classification, and the window is ``deleteLater()``'d the
        moment it resolves while the join has to happen after that.

        ``word_resolved`` goes straight to the dialog. The connection is
        cross-thread and therefore queued, Qt drops a queued delivery to a
        destroyed receiver, and the slot itself no-ops once the dialog has
        started tearing down — so no stale-guard of our own is needed.

        The channel is parented to the TAB, not to the dialog. The worker can
        still be mid-emit when the window goes, and emitting on a destroyed
        QObject raises out of the worker thread; a channel that outlives the
        dialog cannot. Losing the receiver is already handled for us — Qt drops
        the connection when the dialog is destroyed, and an emit with no
        receiver is a no-op.
        """
        # Cleared on both early returns: nothing else clears the slot, so a
        # previous run's entry would otherwise hold a dead worker for the
        # session and be the one this run's join finds.
        if fetch_fn is None:
            self._curation_prefetch = None
            return
        pending = [
            (index, word)
            for index, word in enumerate(words)
            if getattr(word, "expression_audio_available", None) is None
        ]
        if not pending:
            self._curation_prefetch = None
            return
        channel = ExpressionAudioProbeChannel(self)
        channel.word_resolved.connect(dialog.set_expression_audio_state)
        worker = run_off_thread(
            self,
            partial(run_expression_audio_prefetch, fetch_fn, pending, channel),
            lambda _result: None,
            pass_cancel_check=True,
            # One channel per curated item, and the tab outlives every one of
            # them — without this a queue of fifty volumes leaves fifty dead
            # relays parented here for the session.
            on_finished=channel.deleteLater,
        )
        self._curation_prefetch = (token if token is not None else self._curation_live_token, worker)

    def _cancel_curation_prefetch(self) -> None:
        """Ask the curator's audio prefetch to stop. Non-blocking, GUI thread.

        Called before every gate release so the fetcher is already winding down
        by the time the mining thread unparks and joins. The GUI thread must
        never be the one that waits: a stalled socket read costs up to the
        chain's per-word budget, and a closing window cannot freeze for that.

        Untokened, unlike the join: this is only ever called from the live
        presentation's own exit paths, and cancelling a prefetch nobody is
        waiting on any more is free.
        """
        if self._curation_prefetch is None:
            return
        # bucket C: a deleted worker wrapper must not cost the gate release.
        with contextlib.suppress(RuntimeError):
            self._curation_prefetch[1].cancel()

    def _join_curation_prefetch(self, token: int) -> None:
        """Cancel and JOIN this run's audio prefetch — ON THE MINING THREAD.

        Called by :meth:`_curation_bridge` the instant the gate releases, which
        is before ``process_episode`` can reach phase 3. That is what makes
        "the curator's prefetch and phase 3's own fetch do not run at the same
        time" a fact rather than a hope: the GUI thread only asks the worker to
        stop, and this is where the run actually waits for it. Blocking here
        costs nothing — the mining thread is about to do the same kind of work
        anyway.

        ``token`` is the caller's own run identity, and a mismatch is a no-op.
        A run whose worker ``_teardown_previous_run`` gave up joining is leaked
        rather than killed, so its bridge can unpark long after a NEW run has
        opened its own curator and started its own prefetch; without the token
        the straggler would cancel and clear the live run's worker, and the
        live run's phase 3 would then fetch beside a prefetch nobody joined.
        The straggler's own prefetch was already cancelled by the teardown's
        ``_poison_curation_gate`` and is reaped by the off-thread live registry.

        Bounded by ``_CURATION_PREFETCH_JOIN_MS``, which is deliberately under
        the teardown's own join timeout (see the constant). A timeout means a
        member is stuck in a socket read; phase 3 then re-enters that fetcher
        alongside it, which is what the log line says.
        """
        entry = self._curation_prefetch
        if entry is None or entry[0] != token:
            return
        self._curation_prefetch = None
        # join_or_retain cancels, bounded-joins, and absorbs the sip
        # RuntimeError of joining an already-deleted wrapper; it returns the
        # worker only while it is STILL live, which is the timeout case.
        if join_or_retain(entry[1], _CURATION_PREFETCH_JOIN_MS) is not None:
            logger.warning(
                "Curator audio prefetch did not stop within %d ms; phase 3 will fetch alongside it",
                _CURATION_PREFETCH_JOIN_MS,
            )

    def _resolve_curation(
        self,
        dialog: WordCurationDialog | None,
        presentation: int,
        code: int,
    ) -> None:
        """Record one curator decision and release the parked worker, exactly once.

        Connected to the curator's ``finished``; also reached through
        :meth:`_on_curation_dialog_destroyed` with ``dialog=None``.

        ``presentation`` binds this call to the window it was connected for. A
        stamp that no longer matches ``_curation_pending_dialog`` means the
        decision was already recorded (``finished`` then ``destroyed``) or the
        window belongs to a run that has since been torn down — either way the
        live run's event must not be touched, because a stale resolution would
        feed one item's answer to a different item.

        Ordering inside the guard is load-bearing:

        * the worker is cancelled BEFORE the gate opens, so ``_cancel_event`` is
          already set when the worker unparks and the queue loop's between-items
          check breaks the run instead of re-popping the curator for every
          remaining item;
        * ``_curation_result`` is written BEFORE ``_curation_event.set()``,
          because ``_curation_bridge`` reads it the moment ``wait()`` returns.
        """
        if presentation != self._curation_pending_dialog:
            self._log_curator_skipped("already_resolved", stage="resolve", presentation=presentation)
            return
        self._curation_pending_dialog = 0
        self._active_curation_dialog = None
        self._cancel_curation_prefetch()
        # A03: the run is no longer waiting on the user. The destroyed fallback
        # can land after this tab's widgets are gone (bucket C: cleanup).
        with contextlib.suppress(RuntimeError):
            self._end_review_wait()

        selection: list | None = None
        if dialog is not None and code == QDialog.DialogCode.Accepted:
            # Accepted: the selection (possibly empty) is the result. An empty
            # list is the "skip just this item" verb — the queue continues.
            try:
                selection = dialog.get_selected_words()
            except Exception as exc:  # noqa: BLE001 — bucket A: the selection is discarded and run cancelled.
                logger.warning(
                    "Curation selection unavailable: error=%s detail=%s",
                    type(exc).__name__,
                    exc,
                    exc_info=None if isinstance(exc, AnkiMinerException) else exc,
                )
        if selection is None:
            # Rejected (dialog Cancel / window-X / Esc, a programmatic reject
            # from the tab Cancel button / teardown / shutdown, or a destroyed
            # window) means "stop the run", not "skip one item". None ⇒
            # cancelled result downstream; without cancelling the worker, a
            # queue worker turns that cancelled result into a recorded item and
            # advances, so the curator re-pops for every remaining queued item
            # (manga/novel volumes, batch pairs, YouTube/audiobook items).
            # cancel() is an idempotent Event.set(), so the reject paths that
            # already cancel are unaffected.
            self._cancel_requested = True
            # RuntimeError, not just AttributeError: the `destroyed` fallback can
            # run after this tab's own C++ object is gone (the window outlived
            # its parent), and sip raises from __getattr__ for a missing name on
            # a deleted wrapper — which getattr's default does NOT swallow.
            try:
                worker = getattr(self, "worker_thread", None)
            except RuntimeError:
                worker = None
            if worker is not None:
                # Suppressed so a dead worker handle can never cost us the gate
                # release below — a hung worker is worse than a missed cancel.
                # bucket C: deleted-worker cancellation race must not strand the gate.
                with contextlib.suppress(RuntimeError):
                    worker.cancel()
        self._curation_result = selection
        self._curation_event.set()
        offered = self._curation_offered
        self._curation_offered = 0
        # getattr: the selection is whatever the curator returned, and test
        # doubles hand back plain strings.
        edited = (
            sum(1 for w in selection if getattr(w, "sentence_edit", None) is not None)
            if selection is not None
            else None
        )
        # The one line that separates the two verbs a user cannot tell apart
        # from the outside: rejecting cancels the WHOLE run, while confirming
        # with nothing selected skips only this item and the queue continues.
        # "Review words was on and the run stopped after item 1" is exactly this
        # distinction, and nothing else in the log records which one happened.
        log_summary(
            logger,
            "Curator decision",
            screen=self._run_log_id(),
            action="accept" if selection is not None else "reject",
            selected=len(selection) if selection is not None else None,
            edited=edited,
            offered=offered,
            cancels_run=selection is None,
            presentation=presentation,
        )
        if dialog is not None:
            # Schedule the window for deletion so its Qt widget tree (table,
            # QTextBrowser, embedded SubtitlePlayerWidget + mpv core) is freed
            # deterministically rather than accumulating per mining session
            # until GC — OVH-016 / Issue #55 multimedia teardown.
            # bucket C: deleteLater is best-effort after the curation decision.
            with contextlib.suppress(RuntimeError):
                dialog.deleteLater()

    def _log_curator_skipped(self, reason: str, **fields: object) -> None:
        """Record a curator presentation or resolution that never reached a decision.

        DEBUG, not WARNING: every one of these is a designed no-op (a cancel that
        won a race, a superseded off-thread build, the ``destroyed`` that follows
        every normal accept). They matter only when reconstructing why a run had
        no curator, so they belong in the log without colouring it.
        """
        log_summary(
            logger,
            "Curator skipped",
            level=logging.DEBUG,
            screen=self._run_log_id(),
            reason=reason,
            **fields,
        )

    def _on_curation_dialog_destroyed(self, presentation: int, _obj: object = None) -> None:
        """Guarded fallback for a curator destroyed without a decision.

        Deliberately passes ``dialog=None``: the C++ object is already gone, so
        touching it would raise. Only reaches a real release when the window
        vanished before ``finished`` ever fired (its parent tab was destroyed
        mid-review); after a normal accept/reject the stamp no longer matches
        and this is a no-op.
        """
        self._resolve_curation(None, presentation, QDialog.DialogCode.Rejected)

    # ------------------------------------------------------------------
    # Review wait (A03)
    # ------------------------------------------------------------------

    def _review_button(self) -> QAbstractButton:
        """The pinned bar's "Show review" button, built once per screen."""
        button = self._show_review_button
        if button is None:
            from anki_miner.gui.widgets.enhanced import ModernButton

            button = ModernButton(QCoreApplication.translate("MiningTabBase", "Show review"), variant="secondary")
            button.setToolTip(
                QCoreApplication.translate("MiningTabBase", "Bring the Word Curator window to the front.")
            )
            button.clicked.connect(self._raise_curation_dialog)
            button.hide()
            self._show_review_button = button
        return button

    def _raise_curation_dialog(self) -> None:
        """Bring the open curator back in front of the main window."""
        dialog = self._active_curation_dialog
        if dialog is None:
            return
        # bucket C: a deleted window has nothing to raise.
        with contextlib.suppress(RuntimeError):
            if dialog.isMinimized():
                dialog.showNormal()
            dialog.raise_()
            dialog.activateWindow()

    def _begin_review_wait(self) -> None:
        """Tell every progress surface the run is waiting for the user (A03).

        The stage name is what the pinned bar prints (it ignores ``detail``
        while a stage is set). When the run had no stage (the queue screens),
        index and total are written as 0, which the bar and the job strip
        render as the bare name. The registry is also told, so the review is
        never logged as a stalled task.
        """
        bar = self.action_bar
        if bar is not None:
            button = self._review_button()
            others = tuple(b for b in bar.current_secondary() if b is not button)
            bar.set_actions(bar.current_primary(), (button, *others))
            button.show()
        handle, registry = self._task_handle, self._task_registry
        if handle is None or registry is None:
            return
        snapshot = registry.snapshot(handle.task_id)
        if snapshot is None:
            return
        self._stage_before_review = (snapshot.stage_index, snapshot.stage_total, snapshot.stage_name)
        handle.set_awaiting_user(True)
        handle.stage(
            index=snapshot.stage_index or 0,
            total=snapshot.stage_total or 0,
            name=QCoreApplication.translate("MiningTabBase", "Waiting for your word review"),
        )

    def _end_review_wait(self) -> None:
        """Undo :meth:`_begin_review_wait`: the button goes, the stage comes back."""
        bar = self.action_bar
        button = self._show_review_button
        if bar is not None and button is not None:
            others = tuple(b for b in bar.current_secondary() if b is not button)
            bar.set_actions(bar.current_primary(), others)
            button.hide()
        previous = self._stage_before_review
        self._stage_before_review = None
        handle = self._task_handle
        if handle is None:
            return
        handle.set_awaiting_user(False)
        if previous is not None:
            index, total, name = previous
            handle.stage(index=index or 0, total=total or 0, name=name)

    def shutdown(self) -> None:
        """Cancel any open curation dialog and poison the gate (OVH-003).

        Generic base implementation called by ``BackgroundTaskController.shutdown``
        for every tab that exposes a curation bridge (Single, Batch, YouTube,
        Audiobook).  Ensures a worker parked in ``_curation_event.wait()``
        is released so the bounded close-join can complete without deadlocking.

        No-op when ``_init_curation_bridge`` has not been called (e.g. tabs
        that don't use the curation flow, or test fakes that bypass ``__init__``).

        ``YouTubeTab`` and ``AudiobookTab`` override this to also cancel their
        queue workers; both already call ``_cancel_active_curation_dialog()`` and
        ``_poison_curation_gate()`` in their overrides, so they do NOT need to call
        ``super().shutdown()`` — their poison paths are already correct and more
        precise (cancel → poison, in that order).  Subclasses that add no extra
        teardown may rely on this base implementation directly.
        """
        if hasattr(self, "_curation_event"):
            self._cancel_active_curation_dialog()
            self._poison_curation_gate()
        # App-close sweep of leaked runs from timed-out teardowns. First reap any
        # whose worker has already finished, then give each STILL-running leaked
        # worker a single bounded join (never an unbounded wait that could hang
        # shutdown) and close its processor so its sqlite/Session handles are
        # released rather than orphaned for process lifetime.
        self._reap_leaked_runs()
        for worker, processor in list(self._leaked_runs):
            cancel = getattr(worker, "cancel", None)
            if callable(cancel):
                # bucket C: shutdown cancellation may see an already-deleted worker.
                with contextlib.suppress(RuntimeError):
                    cancel()
            joined = False
            # bucket C: shutdown join may see an already-deleted worker.
            with contextlib.suppress(RuntimeError):
                joined = bool(worker.wait(_LEAKED_RUN_CLOSE_JOIN_MS))
            if joined:
                if processor is not None:
                    # bucket C: processor close is best-effort during shutdown.
                    with contextlib.suppress(Exception):
                        processor.close()
                # bucket C: a concurrent reap may already have removed this entry.
                with contextlib.suppress(ValueError):
                    self._leaked_runs.remove((worker, processor))

    def _cancel_active_curation_dialog(self) -> None:
        """Reject any open curation window so the worker doesn't hang on cancel.

        Call from each tab's ``_on_cancel_clicked``. ``reject()`` emits
        ``finished`` synchronously, which runs :meth:`_resolve_curation`: the
        worker is cancelled, the event is set, and ``_curation_bridge`` resumes
        with ``None`` → orchestrator returns a cancelled result. Also sets
        ``_curation_cancelled`` so a cancel that arrives before the window is
        built is remembered by :meth:`_on_curation_requested`.

        ``RuntimeError`` is suppressed for the window whose C++ object has
        already gone: its ``destroyed`` fallback has released the gate anyway,
        and a raise here would abort the caller's cancel/teardown sequence.

        ``force_reject`` rather than ``reject``: the curator refuses a normal
        reject while a staged Known Words write is in flight, and a teardown
        that respected that refusal would leave the worker parked forever.
        """
        self._curation_cancelled = True
        dialog = self._active_curation_dialog
        if dialog is not None:
            # bucket C: deleted-dialog rejection is a documented Qt teardown race.
            with contextlib.suppress(RuntimeError):
                dialog.force_reject()
