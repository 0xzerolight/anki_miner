"""Enhanced status bar widget with sections and rich display."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QCursor, QFont, QResizeEvent
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QMenu, QStatusBar, QToolButton, QWidget

from anki_miner.gui.resources.styles import FONT_SIZES, SPACING
from anki_miner.gui.utils.progress_telemetry import format_clock
from anki_miner.gui.utils.task_lines import format_task_summary
from anki_miner.gui.widgets.base import ElidingLabel, StatusBadge
from anki_miner.utils.i18n import tr_format

if TYPE_CHECKING:
    from anki_miner.gui.controllers.task_registry import TaskRegistry, TaskSnapshot

#: How long a transient operation message stays before reverting to the idle
#: text. Errors are exempt: an unresolved problem is exactly what must not
#: quietly disappear.
OPERATION_EXPIRY_MS = 8000

#: The most of the status bar the task strip may take before its line elides.
#: The rest belongs to the operation message, the session count and the health
#: badges. A QToolButton never shrinks below its text, so an uncapped long title
#: pushed the badges off the right edge at the 1024px window minimum (Z.5).
TASK_STRIP_MAX_SHARE = 0.5

#: Main tabs whose runs mine words and report them in the operation message.
_MINING_TABS = frozenset({"video", "audiobook", "reading"})


def _health_presentation(state: bool | None, *, unknown: str, ok: str, failed: str) -> tuple[str, str]:
    """Map a tri-state dependency health value to (badge status, tooltip).

    ``None`` means "not probed yet" and must render as *checking*, never as an
    error. Painting unknown as failure made a healthy app announce two broken
    dependencies on every launch, before a single probe had run.
    """
    if state is None:
        return "checking", unknown
    return ("success", ok) if state else ("error", failed)


class StatusBarWidget(QStatusBar):
    """Enhanced status bar with three sections.

    Uses the unified StatusBadge component for system status indicators.

    Features:
    - Left section: the running-task strip, then the current operation message
    - Center section: Session statistics
    - Right section: System status indicators (AnkiConnect, ffmpeg)
    - Clickable system status for detailed validation

    The task strip is the answer to "one anonymous, last-writer-wins line": it
    names how many jobs are running, names *one* of them, and lists the rest in
    a menu that navigates to the screen owning each run. It renders
    ``TaskSnapshot``s pulled from the registry and stores none of their numbers,
    so it cannot drift from the screen that owns the run.

    It observes only. Worker lifetime, cancellation and retry stay with the tab
    that started the run — the strip has no route to any of them.

    Signals:
        system_status_clicked: Emitted when system status is clicked
        task_activated: Emitted with the task_id the user chose from the menu
        mini_monitor_requested: Emitted when the task menu's monitor entry is
            chosen. The strip does not own the monitor; the window does.
    """

    system_status_clicked = pyqtSignal()
    task_activated = pyqtSignal(str)
    mini_monitor_requested = pyqtSignal()

    def __init__(self, parent=None):
        """Initialize the status bar widget.

        Args:
            parent: Optional parent widget
        """
        super().__init__(parent)
        self._cards_created_session = 0
        # Tri-state: None until a probe has actually reported.
        self._ankiconnect_status: bool | None = None
        self._ffmpeg_status: bool | None = None
        self._operation_timer = QTimer(self)
        self._operation_timer.setSingleShot(True)
        self._operation_timer.setInterval(OPERATION_EXPIRY_MS)
        self._operation_timer.timeout.connect(self.clear_operation)
        self._task_registry: TaskRegistry | None = None
        # Identity of the run currently named in the strip -- (task_id,
        # run_token) and nothing else. Not progress state: the numbers are
        # re-read from the registry on every repaint.
        self._displayed_run: tuple[str, int] | None = None
        # Newest mining run seen, so its first snapshot clears the note before it.
        self._last_mining_token = 0
        self._operation_is_ongoing = False
        # The strip's whole line, kept so a resize can re-elide it.
        self._task_line_text = ""
        self._setup_ui()

    def _setup_ui(self) -> None:
        """Set up the user interface."""
        self.setObjectName("status-bar")
        self.setContentsMargins(SPACING.sm, 6, SPACING.sm, 6)

        # Left section: the running-task strip, ahead of the message so the live
        # register reads before the transient note about a moment that has
        # passed. ``operation_label`` is the bar's one message surface: a
        # QStatusBar.showMessage() paints under these widgets, and they do not
        # stay hidden for it (the strip re-shows on every registry change, and
        # QStatusBar re-shows the rest whenever it rebuilds its layout).
        self.task_menu = QMenu(self)
        self.task_menu.aboutToShow.connect(self._rebuild_task_menu)

        self.task_button = QToolButton()
        self.task_button.setObjectName("status-tasks")
        self.task_button.setAutoRaise(True)
        self.task_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.task_button.setMenu(self.task_menu)
        self.task_button.setAccessibleName(self.tr("Running tasks"))
        self._task_hint = self.tr("Show what is running and go to it")
        self.task_button.setToolTip(self._task_hint)
        self.task_button.hide()
        self.addWidget(self.task_button)

        # Left section: Current operation. It elides rather than demanding its
        # full width: at the 1024px window minimum a running task plus a long
        # message pushed the health badges off the right edge (Z.5).
        self.operation_label = ElidingLabel(self.tr("Ready"))
        self.operation_label.setObjectName("status-operation")
        operation_font = QFont()
        operation_font.setWeight(QFont.Weight.Medium)
        self.operation_label.setFont(operation_font)
        self.addWidget(self.operation_label, 1)  # Stretch factor 1

        # Separator 1
        separator1 = QFrame()
        separator1.setFrameShape(QFrame.Shape.VLine)
        separator1.setFrameShadow(QFrame.Shadow.Sunken)
        separator1.setObjectName("status-separator")
        self.addWidget(separator1)

        # Center section: Statistics
        self.stats_label = QLabel(self.tr("%n card(s) this session", "", self._cards_created_session))
        self.stats_label.setObjectName("status-stats")
        stats_font = QFont()
        stats_font.setPixelSize(FONT_SIZES.caption)
        self.stats_label.setFont(stats_font)
        self.addWidget(self.stats_label)

        # Separator 2
        separator2 = QFrame()
        separator2.setFrameShape(QFrame.Shape.VLine)
        separator2.setFrameShadow(QFrame.Shadow.Sunken)
        separator2.setObjectName("status-separator")
        self.addPermanentWidget(separator2)

        # Right section: System status (clickable container)
        self.system_status_widget = QWidget()
        self.system_status_widget.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.system_status_widget.setToolTip(self.tr("Open System Health"))
        self.system_status_widget.mousePressEvent = lambda event: self._on_system_status_clicked(event)  # type: ignore[method-assign]

        system_layout = QHBoxLayout()
        system_layout.setContentsMargins(0, 0, 0, 0)
        system_layout.setSpacing(SPACING.sm)

        # Use StatusBadge for consistent status indicators
        self.anki_status_badge = StatusBadge("AnkiConnect", status="checking", clickable=False)
        self.anki_status_badge.setObjectName("status-indicator")  # Keep existing QSS selector
        system_layout.addWidget(self.anki_status_badge)

        self.ffmpeg_status_badge = StatusBadge("ffmpeg", status="checking", clickable=False)
        self.ffmpeg_status_badge.setObjectName("status-indicator")  # Keep existing QSS selector
        system_layout.addWidget(self.ffmpeg_status_badge)

        self.system_status_widget.setLayout(system_layout)
        self.addPermanentWidget(self.system_status_widget)

        # Initial status update
        self._update_system_status()

    # ------------------------------------------------------------------
    # Running-task strip
    # ------------------------------------------------------------------

    def bind_task_registry(self, registry: TaskRegistry) -> None:
        """Render ``registry``'s running tasks. Called once, at composition."""
        self._task_registry = registry
        registry.snapshot_changed.connect(self._on_task_snapshot_changed)
        self._refresh_tasks()

    @property
    def displayed_run(self) -> tuple[str, int] | None:
        """``(task_id, run_token)`` of the run the strip names, or None.

        Exposed because "which run is this text about?" is the question the old
        anonymous line could not answer, and because a view must be able to say
        it is no longer showing a run that has been superseded.
        """
        return self._displayed_run

    def _on_task_snapshot_changed(self, task_id: str) -> None:
        """Any task changing re-resolves the whole strip.

        Deliberately not "update the task that changed": the count, the named
        run and the clock are one rendering of the registry's current state, and
        patching a line in place is how a view starts to disagree with it.
        """
        self._clear_note_of_earlier_run(task_id)
        self._refresh_tasks()

    def _clear_note_of_earlier_run(self, task_id: str) -> None:
        """A mining run that just started drops the last note, which would read as its own.

        A line about work still going on (``transient=False``) stays.
        """
        snapshot = self._task_registry.snapshot(task_id) if self._task_registry is not None else None
        if snapshot is None or snapshot.owner.main_tab not in _MINING_TABS:
            return
        if snapshot.run_token <= self._last_mining_token:
            return
        self._last_mining_token = snapshot.run_token
        if not self._operation_is_ongoing:
            self.clear_operation()

    def _refresh_tasks(self) -> None:
        """Repaint the strip from the registry."""
        running = self._task_registry.running() if self._task_registry is not None else ()
        displayed = self._resolve_displayed(running)
        if displayed is None:
            self._displayed_run = None
            self._task_line_text = ""
            self.task_button.hide()
            self.task_button.setText("")
            self.task_button.setToolTip(self._task_hint)
            return

        self._displayed_run = (displayed.task_id, displayed.run_token)
        self._task_line_text = " · ".join(
            (
                self.tr("%n running", "", len(running)),
                self._task_line(displayed),
                tr_format(self.tr("Elapsed %1"), format_clock(displayed.elapsed_s)),
            )
        )
        self._fit_task_text()
        self.task_button.show()

    def _fit_task_text(self) -> None:
        """Show the task line elided to the strip's share of the bar; the whole line on hover."""
        full = self._task_line_text
        limit = int(self.width() * TASK_STRIP_MAX_SHARE)
        shown = self.task_button.fontMetrics().elidedText(full, Qt.TextElideMode.ElideRight, limit)
        self.task_button.setText(shown)
        self.task_button.setToolTip(full if shown != full else self._task_hint)

    def resizeEvent(self, event: QResizeEvent | None) -> None:  # noqa: N802 - Qt override
        """Re-fit the task line to the bar's new width."""
        super().resizeEvent(event)
        if self._task_line_text:
            self._fit_task_text()

    def _resolve_displayed(self, running: tuple[TaskSnapshot, ...]) -> TaskSnapshot | None:
        """Pick the run to name: keep the current one while it is still that run.

        Holding the pin is what stops the strip reverting to last-writer-wins —
        a second job starting must not rename the line out from under the user.
        A snapshot whose ``run_token`` no longer matches the run being displayed
        is a *different* run of the same id, so the pin does not carry over to
        it; the strip re-picks from scratch instead.
        """
        if not running:
            return None
        if self._displayed_run is not None:
            task_id, run_token = self._displayed_run
            for snapshot in running:
                if snapshot.task_id == task_id and snapshot.run_token == run_token:
                    return snapshot
        return running[0]

    def _task_line(self, snapshot: TaskSnapshot) -> str:
        """The most specific true thing known about one run.

        Delegated to the formatter every task surface shares, so the strip, the
        queue line and the mini monitor cannot describe one run differently.
        """
        return format_task_summary(snapshot)

    def _rebuild_task_menu(self) -> None:
        """List every running task, freshly, each time the menu opens.

        The monitor entry sits under the runs rather than above them: the menu's
        job is to name what is happening, and opening a window to watch one of
        them is the follow-up question.
        """
        self.task_menu.clear()
        if self._task_registry is None:
            return
        for snapshot in self._task_registry.running():
            elapsed = tr_format(self.tr("Elapsed %1"), format_clock(snapshot.elapsed_s))
            action = QAction(f"{self._task_line(snapshot)} · {elapsed}", self.task_menu)
            action.setData((snapshot.task_id, snapshot.run_token))
            action.triggered.connect(self._on_task_action_triggered)
            self.task_menu.addAction(action)
        self.task_menu.addSeparator()
        monitor_action = QAction(self.tr("Open job monitor"), self.task_menu)
        monitor_action.triggered.connect(self.mini_monitor_requested)
        self.task_menu.addAction(monitor_action)

    def _on_task_action_triggered(self) -> None:
        """Ask to be taken to the chosen run, unless it has been superseded.

        An open menu can outlive the run it lists. Acting on the id alone would
        navigate on behalf of a run that no longer exists, so the token the entry
        was built with has to still be the registry's.
        """
        action = self.sender()
        if not isinstance(action, QAction) or self._task_registry is None:
            return
        task_id, run_token = action.data()
        snapshot = self._task_registry.snapshot(task_id)
        if snapshot is None or snapshot.run_token != run_token:
            return
        self.task_activated.emit(task_id)

    def set_operation(self, message: str, level: str = "info", *, transient: bool = True) -> None:
        """Set the current operation message.

        Args:
            message: Operation message
            level: Message level ('info', 'success', 'warning', 'error')
            transient: ``False`` for a line that describes work still running,
                which must stay until its own terminal line replaces it (A8-26).
                A multi-minute step that posts one line and no further updates
                otherwise left the bar reading "Ready" while it ran.
        """
        self._operation_timer.stop()
        self._operation_is_ongoing = not transient
        self._render_operation(message, level)

        # Errors stay put; so does active work. Everything else is a transient
        # note about a moment that has passed, and must not outlive it.
        if transient and level != "error":
            self._operation_timer.start()

    def clear_operation(self) -> None:
        """Revert to the idle message. Safe to call repeatedly."""
        self._operation_timer.stop()
        self._operation_is_ongoing = False
        # Literal, not a constant: Qt extracts translatable strings
        # statically, so tr(SOME_CONST) yields no catalog entry.
        self._render_operation(self.tr("Ready"), "info")

    def _render_operation(self, message: str, level: str) -> None:
        """Paint the operation text and restyle it for its level."""
        self.operation_label.setText(message)
        self.operation_label.setProperty("level", level)
        if style := self.operation_label.style():
            style.unpolish(self.operation_label)
            style.polish(self.operation_label)

    def increment_cards_created(self, count: int = 1) -> None:
        """Increment the session card counter.

        Args:
            count: Number of cards to add (default: 1)
        """
        self._cards_created_session = max(0, self._cards_created_session + count)
        self._update_stats()

    def set_system_status(self, ankiconnect: bool, ffmpeg: bool) -> None:
        """Update system status indicators.

        Args:
            ankiconnect: Whether AnkiConnect is available
            ffmpeg: Whether ffmpeg is available
        """
        self._ankiconnect_status = ankiconnect
        self._ffmpeg_status = ffmpeg
        self._update_system_status()

    def set_system_status_checking(self) -> None:
        """Return both indicators to the not-yet-known state.

        Used when a re-probe starts: a check in flight is not a failure.
        """
        self._ankiconnect_status = None
        self._ffmpeg_status = None
        self._update_system_status()

    def _update_stats(self) -> None:
        """Update the statistics display."""
        self.stats_label.setText(self.tr("%n card(s) this session", "", self._cards_created_session))

    def _update_system_status(self) -> None:
        """Render both dependency badges from their tri-state values."""
        self.anki_status_badge.set_status(
            *_health_presentation(
                self._ankiconnect_status,
                unknown=self.tr("Checking AnkiConnect…"),
                ok=self.tr("AnkiConnect is connected"),
                failed=self.tr("AnkiConnect is not connected"),
            )
        )
        self.ffmpeg_status_badge.set_status(
            *_health_presentation(
                self._ffmpeg_status,
                unknown=self.tr("Checking ffmpeg…"),
                ok=self.tr("ffmpeg is available"),
                failed=self.tr("ffmpeg is not available"),
            )
        )

    def _on_system_status_clicked(self, event) -> None:
        """Handle system status click.

        Args:
            event: Mouse event
        """
        self.system_status_clicked.emit()
