"""Shared base for the file-processing tool tabs (Generate / Retime / Condense).

Hoists the verbatim-identical worker-signal slots, the output-location row and
slots, the Single File / Folder mode row, the engine-probe template, the folder
scan, the writability refusal, the worker launch, the progress-section chrome,
and the close contract shared by
:class:`~anki_miner.gui.widgets.subtitle_creation_tab.SubtitleCreationTab`,
:class:`~anki_miner.gui.widgets.subtitle_retime_tab.SubtitleRetimeTab`,
:class:`~anki_miner.gui.widgets.condense_tab.CondenseTab` and the later tools
(Download, Manga OCR, Audiobook Sync). A builder that shows text takes it as
arguments built with the caller's ``self.tr``, for the reason given below.

Per-tool input/options sections, what the engine probe checks, and the
``_on_<verb>`` launcher stay subclass responsibilities.

Subclass contract — a subclass MUST provide, before any hoisted slot runs:
  * instance attrs ``worker_thread``, ``_custom_output_dir``, ``_cancelled``,
    ``cancel_button``, ``progress_widget``, ``log_widget`` (the last two via
    :meth:`_create_progress_section`);
  * ``output_location_label`` / ``choose_output_button`` / ``clear_output_button``
    via :meth:`_build_output_row` (a tool with no output folder, Manga OCR,
    never builds or reads them);
  * ``self._primary_button`` — the tool's action button (set when building the
    Actions section);
  * ``self._strings`` — a :class:`_ToolTabStrings` built in the SUBCLASS via
    ``self.tr(...)``. The literals are kept in the subclass on purpose: each
    tab's ``self.tr`` binds the string to that tab's own tr-context, so the
    translation catalogs keep one entry per tab (no context churn / payload
    loss) even though the consuming logic lives here;
  * overrides of :meth:`_item_total` and :meth:`_on_file_started`; of
    :meth:`_probe_engine` (plus ``_PROBE_NAME``) unless the tool keeps its own
    ``_refresh_engine_state``; and of :meth:`_apply_mode` when it builds the
    mode row.
"""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, cast

from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget

from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils import file_dialogs, session_state
from anki_miner.gui.utils.dialog_paths import display_path, resolve_start_dir
from anki_miner.gui.utils.keyboard_shortcuts import primary_action_shortcut
from anki_miner.gui.utils.run_off_thread import run_off_thread, still_running
from anki_miner.gui.widgets.base import (
    PageWidth,
    ScreenIssue,
    ScreenIssueHost,
    TaskPublisherMixin,
    WorkflowActionBar,
    cap_row_field,
    configure_card_layout,
    field_label,
    install_workflow_shell,
)
from anki_miner.gui.widgets.enhanced import ModernButton, SectionHeader
from anki_miner.gui.widgets.log_widget import LogWidget
from anki_miner.gui.widgets.progress_widget import ProgressWidget
from anki_miner.gui.workers.base_worker import SingleCallWorker
from anki_miner.models import TerminalOutcome
from anki_miner.utils.file_utils import is_junk_path
from anki_miner.utils.i18n import tr_format

if TYPE_CHECKING:
    from anki_miner.gui.controllers.task_registry import TaskRegistry
    from anki_miner.gui.workers.base_worker import CancellableWorker
    from anki_miner.gui.workers.file_queue_worker import FileQueueWorker


@dataclass(frozen=True)
class _ToolTabStrings:
    """Per-tab translated labels consumed by the hoisted slots.

    Built in each subclass via ``self.tr(...)`` so every literal stays in that
    tab's tr-context (see the module docstring). ``output_default`` is the
    "no custom folder" placeholder, which differs per tab.

    The three completion lines are callables taking the counts: Qt picks a
    plural form (``%n``) inside ``tr()`` itself, so the count must be known
    when the string is translated. Each is a lambda around a literal
    ``self.tr("…%n…", "", n)`` in the subclass, which keeps it in that tab's
    tr-context and visible to pylupdate.
    """

    progress: str
    done: str
    done_prefix: str
    skipped: str
    skipped_prefix: str
    cancel: str
    cancelling: str
    cancelled: str
    failed: str
    #: Terminal status when SOME items got through and others failed (PARTIAL).
    #: Distinct from ``failed`` on purpose: a partial run keeps the bar's counts
    #: rather than resetting them behind one generic "Failed" (A8-27).
    partial: str
    #: Banner summary for a file the run could not process. The failing file's
    #: message goes in Details, never here (D24).
    run_problem: str
    #: Completion line from the processed count.
    complete_line: Callable[[int], str]
    #: Completion line when some (but not all) files were skipped, from the
    #: processed and the skipped count.
    complete_skipped_line: Callable[[int, int], str]
    #: Completion line when EVERY file was skipped, from the skipped count.
    #: Per-tab wording so the remedy can be tool-specific (e.g. Retime names
    #: the Overwrite checkbox).
    all_skipped_line: Callable[[int], str]
    select_output_folder: str
    output_default: str
    #: What this tool's run is called on a surface that is not this screen
    #: (the status bar, the pinned action bar). Empty publishes nothing.
    task_title: str = ""
    #: Banner summary when a ONE-item run failed ("This file could not be
    #: condensed."): "Some files…" about a single file reads as a miscount (E13).
    #: Empty falls back to ``run_problem``.
    run_problem_single: str = ""
    #: The Output value once a folder is chosen: ``%1`` = the folder. Empty
    #: shows the bare path; Retime keeps its naming rule beside it.
    output_custom_template: str = ""
    #: The full path when ``output_default`` is a folder (Download), shown as
    #: the value's tooltip; empty when the default is a sentence.
    output_default_path: str = ""
    #: Completion line when a ONE-item run skipped its item, from the logged
    #: file name and the reason. ``None`` keeps ``all_skipped_line``.
    skipped_single_line: Callable[[str, str], str] | None = None


class _ToolTabBase(TaskPublisherMixin, ScreenIssueHost, QWidget):
    """Behaviour shared by the file-processing tool tabs. See module docstring."""

    # --- Attributes the subclass provides (declared for the type checker) ---
    _strings: _ToolTabStrings
    _primary_button: ModernButton
    worker_thread: CancellableWorker | None
    _custom_output_dir: Path | None
    _cancelled: bool
    output_location_label: QLabel
    choose_output_button: ModernButton
    clear_output_button: ModernButton
    file_mode_button: ModernButton
    folder_mode_button: ModernButton
    cancel_button: ModernButton
    progress_widget: ProgressWidget
    log_widget: LogWidget
    engine_notice_label: QLabel
    _suppress_optional_startup: bool
    _availability_worker: SingleCallWorker | None = None
    _availability_generation: int = 0
    #: Files skipped in the current run (reset when the run starts). Counted
    #: here rather than read back from the worker so the completion line never
    #: races the worker thread's teardown.
    _run_skipped: int = 0
    #: File name and reason of the last skip, for a one-item run's completion line.
    _last_skip: tuple[str, str] = ("", "")
    #: Files finished or skipped in the current run (reset when the run
    #: starts): the bar's count. Not the item index, because a tool that runs
    #: several files at once finishes them in any order.
    _run_done: int = 0
    #: The last measured position (0-99) of a one-file run's file, held through
    #: emits that carry no measurement. Reset when the run starts.
    _run_measured_pct: int | None = None

    #: Stable session key for this tool's remembered OUTPUT folder (D7), e.g.
    #: ``"tools.condense.output"``. Left empty by a subclass that does not want
    #: its output folder remembered; the chooser then behaves as it always did.
    OUTPUT_HISTORY_KEY: str = ""

    def bind_task_registry(self, registry: TaskRegistry) -> None:
        """Bind both global task views and this screen's elapsed display."""
        super().bind_task_registry(registry)
        self.progress_widget.bind_task(registry, self.TASK_ID)

    def _run_availability_scan(
        self,
        work: Callable[[], object],
        on_done: Callable[[object], None],
        on_error: Callable[[str], None],
    ) -> None:
        """Run the latest availability scan off-thread and discard stale results."""
        generation = getattr(self, "_availability_generation", 0) + 1
        self._availability_generation = generation
        previous = getattr(self, "_availability_worker", None)
        if still_running(previous):
            assert previous is not None
            previous.cancel()

        def _on_done(result: object) -> None:
            if generation == self._availability_generation:
                with contextlib.suppress(RuntimeError):
                    on_done(result)

        def _on_error(message: str) -> None:
            if generation == self._availability_generation:
                with contextlib.suppress(RuntimeError):
                    on_error(message)

        self._availability_worker = run_off_thread(self, work, _on_done, _on_error)

    # ------------------------------------------------------------------
    # Engine availability
    # ------------------------------------------------------------------

    #: Names the availability probe in its warning line ("ASR", "ffmpeg", …).
    _PROBE_NAME: str = ""
    #: The last verdict the default :meth:`_apply_probe_result` adopted.
    _engine_is_available: bool = False
    #: True while a run's folder listing is in flight: the primary stays
    #: disabled until that scan has started its worker or been refused, so a
    #: config refresh cannot re-arm it for a second, overlapping run.
    _folder_scan_pending: bool = False
    #: True when a config arrived while this tool was hidden: check at the next show.
    _engine_check_due: bool = False

    def _queue_engine_check(self) -> None:
        """Check the engine for a new config: now if the tool is on show or busy, else when next shown.

        A hidden tool with a run (or its folder scan) in flight still checks at
        once: a problem that run reports picks its repair from the verdict.
        """
        if self.isVisible() or self._folder_scan_pending or still_running(self.worker_thread):
            self._engine_check_due = False
            self._refresh_engine_state()
        else:
            self._engine_check_due = True

    def showEvent(self, a0) -> None:  # noqa: N802 - Qt override
        """Run the check a config change left due while the tool was hidden."""
        super().showEvent(a0)
        if self._engine_check_due:
            self._engine_check_due = False
            self._refresh_engine_state()

    def _refresh_engine_state(self) -> None:
        """Disable the primary action, then probe availability off the GUI thread.

        Under ``suppress_optional_startup`` nothing is probed and the primary
        stays disabled.
        """
        self._primary_button.setEnabled(False)
        if self._suppress_optional_startup:
            return
        # The subclass's module logger, so the line keeps its original source
        # name; its %(lineno)d now points into this file, not the subclass.
        log = logging.getLogger(type(self).__module__)

        def _on_error(message: str) -> None:
            log.warning("%s availability probe failed: %s", self._PROBE_NAME, message)
            self._apply_probe_result(False)

        self._run_availability_scan(self._probe_engine(), self._apply_probe_result, _on_error)

    def _probe_engine(self) -> Callable[[], object]:
        """Return the availability check to run off the GUI thread."""
        raise NotImplementedError

    def _apply_probe_result(self, result: object) -> None:
        """Adopt a verdict: the notice shows when missing, the primary runs only when present.

        A config refresh mid-run re-probes; the run owns its primary until it ends.
        """
        self._engine_is_available = bool(result)
        self.engine_notice_label.setVisible(not self._engine_is_available)
        self._primary_button.setEnabled(
            self._engine_is_available and not self._folder_scan_pending and not still_running(self.worker_thread)
        )

    # ------------------------------------------------------------------
    # Progress-section chrome
    # ------------------------------------------------------------------

    def _create_progress_section(self) -> QFrame:
        group = QFrame()
        group.setObjectName("card")
        layout = QVBoxLayout()
        configure_card_layout(layout)

        layout.addWidget(SectionHeader(self._strings.progress))

        self.progress_widget = ProgressWidget()
        layout.addWidget(self.progress_widget)

        # ``install_workflow_shell`` moves it into the Activity drawer (D6).
        self.log_widget = LogWidget(source=self.TASK_ID or type(self).__name__)
        # The Activity console already carries a typed problem channel; a second
        # "something failed" signal would be two answers to one question (D24).
        self.log_widget.problem_logged.connect(self._on_log_problem)

        # D1: the pinned bar is the one live readout. The card and its
        # ProgressWidget stay built (every call site still writes to it) but are
        # never shown; the bar keeps the result line instead.
        group.hide()
        group.setLayout(layout)
        return group

    # ------------------------------------------------------------------
    # Pinned action bar (D6)
    # ------------------------------------------------------------------

    #: This tool's pinned action bar, or ``None`` before it is installed.
    action_bar: WorkflowActionBar | None = None

    def _install_action_bar(
        self,
        layout: QVBoxLayout,
        scroll: QScrollArea,
        content: QWidget,
        kind: PageWidth,
    ) -> WorkflowActionBar:
        """Frame this tool's page around a pinned bar carrying its own buttons.

        The tools all name the same two controls — ``_primary_button`` and
        ``cancel_button`` — so the bar is wired here rather than three times.
        The button objects are the subclass's own, keeping each verb's label in
        its own translation context.

        Args:
            layout: The tab's top-level layout.
            scroll: The page's scroll area, not yet given its widget.
            content: The column of cards, fully populated.
            kind: The page's declared ``PAGE_WIDTH``.
        """
        bar = install_workflow_shell(layout, scroll, content, kind, log=self.log_widget)
        bar.set_actions(self._primary_button, (self.cancel_button,))
        self.action_bar = bar
        # D1: a tool has no receipt, so its bar keeps the last result line.
        bar.set_keeps_last_result(True)
        # Ctrl+Enter runs the tool, scoped to this page (D48-B).
        primary_action_shortcut(self, bar.trigger_primary)
        return bar

    def _on_log_problem(self, level: str, message: str) -> None:
        """Raise a logged ERROR to the screen banner, in the tool's own words (E13).

        WARNING stays in the log on purpose: a long run produces many, and a
        banner that rewrites itself once per warning is noise rather than a
        report. An ERROR is a file that did not get processed.
        """
        if level != "ERROR":
            return
        issue, action = self._run_problem_issue(message)
        self.show_screen_issue(issue, action=action)

    def _run_problem_issue(self, message: str) -> tuple[ScreenIssue, Callable[[], None] | None]:
        """The banner for a failed item: a known fault's sentence, else one-file or some-files.

        The raw text is always the Details (D24): it is what a bug report needs
        and what a reader does not.
        """
        fatal = getattr(self.worker_thread, "fatal_exception", None)
        summary = self._typed_problem_summary(fatal) if isinstance(fatal, BaseException) else None
        if summary is None and self._item_total() == 1:
            summary = self._item_status_summary(getattr(self.worker_thread, "item_status", None))
        if summary is None:
            single = self._item_total() == 1 and bool(self._strings.run_problem_single)
            summary = self._strings.run_problem_single if single else self._strings.run_problem
        repair = self._problem_repair()
        if repair is None:
            return ScreenIssue(summary=summary, details=message), None
        action_id, action_text, action = repair
        return ScreenIssue(summary=summary, details=message, action_id=action_id, action_text=action_text), action

    def _typed_problem_summary(self, exc: BaseException) -> str | None:
        """A translated sentence for a typed fault this tool knows, else ``None``."""
        return None

    def _item_status_summary(self, status: object) -> str | None:
        """A translated sentence for why a one-item run's item failed, else ``None``."""
        return None

    def _problem_repair(self) -> tuple[str, str, Callable[[], None]] | None:
        """``(action_id, label, action)`` for a repair this tool can offer, else ``None``.

        Only where a repair really exists (E13): a button that lands somewhere
        unrelated is worse than none.
        """
        return None

    def _reveal_setting(self, stable_id: str) -> None:
        """Open Settings on ``stable_id`` (D11), duck-typed through the main window."""
        reveal = getattr(self.window(), "reveal_setting", None)
        if callable(reveal):
            reveal(stable_id)

    # ------------------------------------------------------------------
    # Output location slots
    # ------------------------------------------------------------------

    def _on_choose_output(self) -> None:
        """Pick a custom output folder, reopening where this tool last wrote.

        Output has its own history key: where a tool's results go is rarely
        where its inputs live, so sharing one anchor would send the user back to
        the source library every time.
        """
        current = self._custom_output_dir

        def _on_picked(folder: str) -> None:
            if folder:
                session_state.remember_accepted_path(self.OUTPUT_HISTORY_KEY, folder, file_mode=False)
                self._custom_output_dir = Path(folder)
                template = self._strings.output_custom_template
                shown = display_path(folder)
                self._show_output_value(tr_format(template, shown) if template else shown, folder)
                self.clear_output_button.show()

        file_dialogs.pick_directory(
            self,
            self._strings.select_output_folder,
            resolve_start_dir(
                str(current) if current is not None else None,
                file_mode=False,
                remembered_dir=session_state.remembered_directory(self.OUTPUT_HISTORY_KEY),
            ),
            on_done=_on_picked,
        )

    def _on_clear_output(self) -> None:
        self._custom_output_dir = None
        self._show_output_value(self._strings.output_default, self._strings.output_default_path)
        self.clear_output_button.hide()

    def _show_output_value(self, text: str, full_path: str) -> None:
        """Show where the output goes, a folder home-abbreviated, with its full path on hover."""
        self.output_location_label.setText(text)
        self.output_location_label.setToolTip(full_path)

    @staticmethod
    def _add_value_row(layout: QVBoxLayout) -> QHBoxLayout:
        """Add a row for a value and its buttons, ending where the file rows end; return it to fill.

        Run to the card's edge, the button lands a window away from what it changes.
        """
        row = QWidget()
        inner = QHBoxLayout(row)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(SPACING.xs)
        cap_row_field(row, 0)
        holder = QHBoxLayout()
        holder.addWidget(row, 1)
        holder.addStretch()
        layout.addLayout(holder)
        return inner

    def _build_output_row(
        self,
        layout: QVBoxLayout,
        *,
        output_label: str,
        choose_label: str,
        reset_label: str,
    ) -> None:
        """Add the Output row: current folder, Choose Folder…, and a hidden Reset.

        The card's "Output" heading is the row's caption, so ``output_label``
        only names the value for a screen reader. The three captions come from
        the caller's ``self.tr(...)``, so each keeps the calling tab's tr-context
        (see the module docstring). The row starts on
        ``self._strings.output_default`` and is driven by the two slots above.
        """
        out_row = self._add_value_row(layout)
        self.output_location_label = QLabel()
        self.output_location_label.setAccessibleName(output_label)
        self.output_location_label.setObjectName("output-location-value")
        self._show_output_value(self._strings.output_default, self._strings.output_default_path)
        out_row.addWidget(self.output_location_label, 1)

        self.choose_output_button = ModernButton(choose_label, variant="secondary")
        self.choose_output_button.clicked.connect(self._on_choose_output)
        out_row.addWidget(self.choose_output_button)

        self.clear_output_button = ModernButton(reset_label, variant="secondary")
        self.clear_output_button.clicked.connect(self._on_clear_output)
        self.clear_output_button.hide()
        out_row.addWidget(self.clear_output_button)

    # ------------------------------------------------------------------
    # Single-file / folder mode
    # ------------------------------------------------------------------

    def _build_mode_row(
        self,
        layout: QVBoxLayout,
        *,
        mode_label: str,
        single_label: str,
        folder_label: str,
        single_tip: str,
        folder_tip: str,
        label_width: int,
    ) -> None:
        """Add the Mode row: two checkable buttons, Single File checked.

        Every caption and tooltip comes from the caller's ``self.tr(...)`` so it
        keeps the calling tab's tr-context. The buttons drive :meth:`_set_mode`.
        ``label_width`` is the card's label column, so the buttons start where
        the path fields under them do.
        """
        mode_row = QHBoxLayout()
        mode_row.setSpacing(SPACING.xs)
        mode_row.addWidget(field_label(mode_label, label_width))

        self.file_mode_button = ModernButton(single_label, variant="secondary")
        self.file_mode_button.setCheckable(True)
        self.file_mode_button.setChecked(True)
        self.file_mode_button.setToolTip(single_tip)
        self.file_mode_button.clicked.connect(self._on_file_mode)
        mode_row.addWidget(self.file_mode_button)

        self.folder_mode_button = ModernButton(folder_label, variant="secondary")
        self.folder_mode_button.setCheckable(True)
        self.folder_mode_button.setChecked(False)
        self.folder_mode_button.setToolTip(folder_tip)
        self.folder_mode_button.clicked.connect(self._on_folder_mode)
        mode_row.addWidget(self.folder_mode_button)

        mode_row.addStretch()
        layout.addLayout(mode_row)

    def _on_file_mode(self) -> None:
        self._set_mode(True)

    def _on_folder_mode(self) -> None:
        self._set_mode(False)

    def _set_mode(self, single: bool) -> None:
        """Check the chosen mode's button, uncheck the other, then re-lay the inputs."""
        chosen, other = (
            (self.file_mode_button, self.folder_mode_button)
            if single
            else (self.folder_mode_button, self.file_mode_button)
        )
        chosen.setChecked(True)
        other.setChecked(False)
        self._apply_mode(single)

    # ------------------------------------------------------------------
    # Run lifecycle
    # ------------------------------------------------------------------

    def _clear_last_attempt(self) -> None:
        """Drop the last attempt's banner and result line: the new attempt answers for itself, refused or not."""
        self.clear_screen_issue()
        if self.action_bar is not None:
            self.action_bar.set_last_result("")

    def _begin_tool_run(self, total: int) -> None:
        """Open a run: clear the cancel flag and publish it to the registry.

        Publishing is what gives this screen a live wait-clock and the pinned
        bar's stage/progress; without it Cancel froze the bar and then went
        silent (D22, D17).

        Args:
            total: Real number of files or pairs this run will process.
        """
        self._cancelled = False
        self._run_skipped = 0
        self._run_done = 0
        self._run_measured_pct = None
        self._publish_task_start(self._strings.task_title, total=total)

    def _start_queue_worker(self, worker: FileQueueWorker) -> None:
        """Wire a built queue worker to the shared slots, hand it the run, start it.

        A tool with an extra per-file signal (``file_note``) connects it before
        calling this.
        """
        self.worker_thread = worker
        worker.file_started.connect(self._on_file_started)
        worker.file_progress.connect(self._on_file_progress)
        worker.file_finished.connect(self._on_file_finished)
        worker.file_skipped.connect(self._on_file_skipped)
        worker.queue_finished.connect(self._on_queue_finished)
        worker.error.connect(self._on_run_error)
        # Lifecycle: free the QThread on real thread exit (not on queue_finished,
        # which fires just before the thread ends). Clears the handle so the
        # reentrancy guard and iter_close_workers see no stale worker.
        worker.finished.connect(self._on_worker_finished)
        self._primary_button.setEnabled(False)
        self.cancel_button.show()
        worker.start()

    # ------------------------------------------------------------------
    # Run inputs
    # ------------------------------------------------------------------

    def _scan_folder_async(
        self,
        folder: Path,
        accept: Callable[[Path], bool],
        on_files: Callable[[list[Path]], None],
        *,
        empty_summary: str,
        failed_summary: str,
        sort_key: Callable[[Path], Any] | None = None,
        guards_primary: bool = True,
    ) -> None:
        """List *folder* off the GUI thread; hand the accepted files to *on_files*.

        The listing can stall on a network share, so it runs through
        :func:`run_off_thread` and *on_files* is called back on the GUI thread.
        Junk entries (``._`` sidecars and the like) are dropped. No file, or a
        listing that fails, raises a screen issue and calls ``on_files([])`` so
        the caller can re-enable its button. A failure's message is the Details:
        the path is what the user just picked; what they cannot see is why
        listing it failed. Both sentences come from the caller's ``self.tr``.

        Args:
            folder: A folder the caller has already checked with ``is_dir()``.
            accept: Whether a listed file is an input for this tool.
            on_files: Receives the accepted files, sorted (``[]`` on refusal).
            empty_summary: The screen issue when nothing was accepted.
            failed_summary: The screen issue when the listing raised.
            sort_key: Order other than plain path order (Audiobook Sync reads a
                book in natural file-name order).
            guards_primary: Whether this listing is a run's, holding the primary
                disabled through ``_folder_scan_pending`` until it lands. False
                for a listing that starts no run (Video OCR's region pick): it
                must neither hold nor release the run's guard.
        """

        def _scan() -> object:
            files = (f for f in folder.iterdir() if f.is_file() and accept(f) and not is_junk_path(f.name))
            return sorted(files) if sort_key is None else sorted(files, key=sort_key)

        def _apply(result: object) -> None:
            if guards_primary:
                self._folder_scan_pending = False
            files = cast("list[Path]", result)
            if not files:
                self.show_screen_issue(ScreenIssue(summary=empty_summary))
                on_files([])
                return
            on_files(files)

        def _on_error(msg: str) -> None:
            if guards_primary:
                self._folder_scan_pending = False
            self.show_screen_issue(ScreenIssue(summary=failed_summary, details=msg))
            on_files([])

        if guards_primary:
            self._folder_scan_pending = True
        run_off_thread(self, _scan, _apply, _on_error)

    @staticmethod
    def _capped_names(files: list[Path]) -> tuple[str, int]:
        """The first ten file names as one list, and how many more there are."""
        return ", ".join(f.name for f in files[:10]), max(0, len(files) - 10)

    def _output_dir_writable(self, check_dir: Path, summary: str, *, missing_summary: str) -> bool:
        """Refuse a run whose output folder cannot be written; return whether it can.

        The refusal is its own banner, not a logged ERROR: nothing was processed,
        so the generic ``run_problem`` banner :meth:`_on_log_problem` raises would
        describe a run that never started.

        Args:
            check_dir: The folder the run would write into.
            summary: The refusal sentence, from the caller's ``self.tr``.
            missing_summary: The same for a folder that is gone (deleted, or its
                drive unplugged), which ``os.access`` also calls unwritable.
        """
        if os.access(check_dir, os.W_OK):
            return True
        if not check_dir.exists():
            summary = missing_summary
        self.show_screen_issue(ScreenIssue(summary=summary, details=str(check_dir)))
        return False

    # ------------------------------------------------------------------
    # Worker signal slots
    # ------------------------------------------------------------------

    def _on_file_progress(self, idx: int, pct: int, message: str) -> None:
        # Across several files the bar counts finished files: folding each
        # file's percentage in made a long file look like a stalled run (D18).
        # A one-file run is the exception D18 allows ("a bar for that stage
        # where a real denominator exists"): the file's measured position is
        # the run's, so a two-hour video no longer reads 0% until it ends.
        # Capped at 99 so 100% waits for file_finished; an UNMEASURED emit
        # (negative) holds the last measured value. The screen's own bar shows
        # the same position the registry is given.
        total = self._item_total()
        percent = None
        if total == 1:
            if pct >= 0:
                self._run_measured_pct = min(pct, 99)
            percent = self._run_measured_pct
        if percent is None:
            self.progress_widget.set_composed(self._run_done, total, message)
        else:
            self.progress_widget.set_percent(percent, message)
        self._publish_task_count(current=self._run_done, total=total, detail=message, percent=percent)

    def _on_file_finished(self, idx: int, out_path: object, error_str: object) -> None:
        # Whole-file advance in the same percent unit system as set_composed
        # (a count-unit set_progress here would flip the ETA denominator).
        self._run_done += 1
        total = self._item_total()
        if total:
            self.progress_widget.set_percent(int(self._run_done / total * 100))
        self._publish_task_count(current=self._run_done, total=total or None, detail="")
        if error_str:
            self.log_widget.append_error(str(error_str))
        else:
            path_label = str(out_path) if out_path else ""
            self.log_widget.append_success(
                self._strings.done_prefix + Path(path_label).name if path_label else self._strings.done
            )

    def _on_file_skipped(self, idx: int, out_path: object, reason: str = "") -> None:
        # Advance the progress bar just like a finished file.
        self._run_done += 1
        total = self._item_total()
        if total:
            self.progress_widget.set_percent(int(self._run_done / total * 100))
        self._run_skipped += 1
        self._last_skip = (Path(str(out_path)).name if out_path else "", reason)
        # The reason rides the task detail (Activity / global surfaces), not
        # the old empty string — a skip must say why it skipped.
        self._publish_task_count(current=self._run_done, total=total or None, detail=reason)
        path_label = str(out_path) if out_path else ""
        line = self._strings.skipped_prefix + Path(path_label).name if path_label else self._strings.skipped
        if reason:
            line = f"{line} — {reason}"
        self.log_widget.append_info(line)

    def _on_queue_finished(self, outcome: object = TerminalOutcome.SUCCESS) -> None:
        cancelled = self._cancelled or outcome is TerminalOutcome.CANCELLED
        total = self._item_total()
        skipped = self._run_skipped
        # A run where every item was skipped is not a success on the global
        # surfaces (Activity drawer/pinned bar/notification) even though the
        # on-screen status names the remedy instead of an error. Cancel still
        # wins: a cancel that happened to skip everything stays CANCELLED.
        all_skipped = bool(total) and skipped >= total and outcome is TerminalOutcome.SUCCESS
        self._publish_task_finish(
            self._task_outcome(
                cancelled=cancelled,
                failed=outcome in (TerminalOutcome.PARTIAL, TerminalOutcome.FAILED) or all_skipped,
            )
        )
        self._primary_button.setEnabled(True)
        self.cancel_button.hide()
        # Reset for the next run's cancel button.
        self.cancel_button.setText(self._strings.cancel)
        self.cancel_button.setEnabled(True)
        if self._cancelled or outcome is TerminalOutcome.CANCELLED:
            # The pinned bar's line is the plain "Cancelled", with no count
            # (D1-A); the hidden in-page card is left as it stood.
            line = self._strings.cancelled
            self.progress_widget.set_status(line)
        elif outcome is TerminalOutcome.PARTIAL:
            # Some items got through (A8-27); the pinned bar's line names no
            # count either (D1-A).
            line = self._strings.partial
            self.progress_widget.set_status(line)
        elif outcome is TerminalOutcome.FAILED:
            line = self._strings.failed
            self.progress_widget.reset()
            self.progress_widget.set_status(line)
        else:
            # An honest completion line: a skipped file was not "processed".
            # All-skipped runs (the same-folder Retime case) name the remedy
            # instead of claiming success.
            single_line = self._strings.skipped_single_line
            if all_skipped and total == 1 and single_line is not None:
                line = single_line(*self._last_skip)
            elif all_skipped:
                line = self._strings.all_skipped_line(skipped)
            elif skipped:
                line = self._strings.complete_skipped_line(total - skipped, skipped)
            else:
                line = self._strings.complete_line(total)
            self.progress_widget.show_completion(line)
        # D1: the result line the user reads, above the fold, until the next run.
        if self.action_bar is not None:
            self.action_bar.set_last_result(line)

    def _on_run_error(self, message: str) -> None:
        self.log_widget.append_error(message)

    def _on_worker_finished(self) -> None:
        """Release the QThread once it has actually exited."""
        worker = self.worker_thread
        if worker is not None:
            worker.deleteLater()
            self.worker_thread = None

    # ------------------------------------------------------------------
    # Cancel
    # ------------------------------------------------------------------

    def _cancel_published_task(self) -> None:
        """Route a registry cancel request into this screen's own Cancel."""
        self._on_cancel()

    def _on_cancel(self) -> None:
        """Cancel the run: one verb, no prompt, no invented progress after it."""
        self._cancelled = True
        # Told to the registry first, so every surface watching this run freezes
        # its numbers and starts the wait clock at the same instant (D22).
        self._publish_task_cancelling()
        if self.worker_thread is not None:
            self.worker_thread.cancel()
        self.cancel_button.setText(self._strings.cancelling)
        self.cancel_button.setEnabled(False)
        self.progress_widget.freeze()
        self.progress_widget.set_status(self._strings.cancelling)

    # ------------------------------------------------------------------
    # Close contract
    # ------------------------------------------------------------------

    def iter_close_workers(self) -> Iterator[CancellableWorker]:
        """Yield the active worker so BackgroundTaskController can join it on close."""
        if still_running(self._availability_worker):
            assert self._availability_worker is not None
            yield self._availability_worker
        if self.worker_thread is not None:
            yield self.worker_thread

    # ------------------------------------------------------------------
    # Subclass hooks
    # ------------------------------------------------------------------

    def _item_total(self) -> int:
        """Return the total item count for this run (files or pairs)."""
        raise NotImplementedError

    def _on_file_started(self, idx: int) -> None:
        """Say which item the run has reached (0-based ``idx``)."""
        raise NotImplementedError

    def _apply_mode(self, single: bool) -> None:
        """Show the single-file inputs (``single``) or the folder inputs."""
        raise NotImplementedError
