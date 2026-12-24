"""Main window for Anki Miner GUI."""

import logging
import os
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

from PyQt6.QtCore import QEvent, QRect, QSignalBlocker, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QAction,
    QGuiApplication,
    QResizeEvent,
    QShortcut,
    QShowEvent,
    QWindowStateChangeEvent,
)
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QMainWindow,
    QMessageBox,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from anki_miner import __version__
from anki_miner.config import AnkiMinerConfig
from anki_miner.diagnostics.bundle import BundleResult, default_bundle_name, write_diagnostics_bundle
from anki_miner.diagnostics.environment import (
    EnvironmentSnapshot,
    collect_environment,
    format_environment_lines,
    format_health_lines,
)
from anki_miner.gui.capabilities import MAIN_TAB_ORDER, hidden_utilities_on_tab
from anki_miner.gui.constants import (
    WINDOW_DEFAULT_HEIGHT,
    WINDOW_DEFAULT_WIDTH,
    WINDOW_MIN_HEIGHT,
    WINDOW_MIN_WIDTH,
)
from anki_miner.gui.controllers import BackgroundTaskController
from anki_miner.gui.controllers.anki_auto_open import AnkiAutoOpener
from anki_miner.gui.controllers.profile_controller import ProfileController
from anki_miner.gui.controllers.task_registry import TaskRegistry
from anki_miner.gui.launch import get_effective_log_path
from anki_miner.gui.presenters import GUIPresenter
from anki_miner.gui.resources import get_resource_dir
from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.resources.styles.theme import Theme
from anki_miner.gui.utils import file_dialogs, queue_state_store, session_state
from anki_miner.gui.utils.config_commit import ConfigCommitError, ConfigCommitResult
from anki_miner.gui.utils.config_manager import GUIConfigManager
from anki_miner.gui.utils.dialog_paths import resolve_start_dir
from anki_miner.gui.utils.key_bindings import about_rows, resolve_bindings, tab_action_id
from anki_miner.gui.utils.qt_helpers import fit_window_minimum, widget_alive
from anki_miner.gui.utils.run_off_thread import run_off_thread, still_running
from anki_miner.gui.utils.run_options import RunOptionsMixin
from anki_miner.gui.widgets.base import ScreenIssue, ScreenIssueHost, install_animated_tab_bar
from anki_miner.gui.widgets.base.icon_link_button import IconLinkButton
from anki_miner.gui.widgets.dialogs.results_dialog import ResultsDialog
from anki_miner.gui.widgets.dialogs.system_health_window import (
    HEALTH_KEYS,
    HEALTH_OK,
    HEALTH_UNKNOWN,
    HEALTH_WARN,
    HealthReport,
    SystemHealthWindow,
)
from anki_miner.gui.widgets.header_widget import HeaderWidget
from anki_miner.gui.widgets.lazy_tab import LazyTabPlaceholder
from anki_miner.gui.widgets.mini_job_monitor import MiniJobMonitor
from anki_miner.gui.widgets.status_bar_widget import StatusBarWidget
from anki_miner.languages.registry import config_language, get_profile
from anki_miner.models import ProcessingResult, ValidationResult
from anki_miner.services import ShortcutResult, ShortcutService, ValidationService
from anki_miner.services.anki_service import AnkiService
from anki_miner.services.resource_catalog import ResourceSpec, specs_for_variant
from anki_miner.services.validation_service import YTDLP_BUSY_MESSAGE
from anki_miner.utils.bundled_binary import frozen_state
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.logging_ext import log_summary

if TYPE_CHECKING:
    from anki_miner.gui.capabilities import CapabilityTarget
    from anki_miner.gui.controllers.mining_marker import MiningMarker
    from anki_miner.gui.widgets.dialogs.resource_download_dialog import ResourceDownloadSession
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizardOutcome

logger = logging.getLogger(__name__)


def open_log_folder(log_path: Path) -> None:
    """Open the parent directory of *log_path* in the system file manager."""
    from PyQt6.QtCore import QUrl
    from PyQt6.QtGui import QDesktopServices

    log_folder = Path(log_path).parent
    log_folder.mkdir(parents=True, exist_ok=True)
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_folder)))


class MainWindow(ScreenIssueHost, QMainWindow):
    """Main application window for Anki Miner.

    This window provides a tabbed interface for:
    - Video (container: Single episode / Batch folder / YouTube sub-tabs)
    - Audiobooks (audio + subtitle pair queue)
    - Reading (container: Manga / Novels sub-tabs)
    - Analytics (mining statistics dashboard)
    - Utilities (container: Generate / Retime / Condense / Card Backfill)
    - Settings (configuration)

    Signals:
        config_refreshed: emitted with the post-save committed config after
            every ``update_config`` call. Tabs that cache services (and
            SettingsTab, so its panels don't go stale) reconnect this to their
            update_config to pick up the new state without waiting for the user
            to edit Settings.
        anki_reachable: emitted after a validation sweep that reached
            AnkiConnect. Screens whose deck / note-type dropdowns are still
            empty re-fetch on it, which is what makes System Health's
            "Re-check now" clear a "Could not load decks" line on a screen the
            user is already looking at (its showEvent will not fire again).
            Consumers are all guarded, so a screen with lists already loaded
            costs nothing.
    """

    config_refreshed = pyqtSignal(object)  # AnkiMinerConfig
    anki_reachable = pyqtSignal()

    def __init__(self, config: AnkiMinerConfig | None = None):
        """Initialize the main window."""
        super().__init__()

        # In-memory re-entrancy guard for the deferred first-run setup offer.
        # The 0ms timer below could otherwise fire inside a nested modal event
        # loop (e.g. a freq-zip import) and re-enter on a half-built window.
        # NOT the persisted first_run_setup_done flag — purely runtime.
        self._first_run_setup_handled = False
        self._shortcut_work_in_flight = False
        self._boot_committed = False
        # Optional startup work runs once per launch, behind first-run setup.
        # Set at close so a wizard exiting during shutdown starts nothing.
        self._post_setup_boot_started = False
        self._stale_resource_prompt_handled = False
        # Prewarm is started by the stale-resource scan, from more than one
        # terminal arm, so it needs its own one-shot guard.
        self._prewarm_started = False
        # Set the first time closeEvent persists geometry + route. A deferred
        # close runs closeEvent again after the window has been hidden, and the
        # hidden window's geometry is not what the user left behind.
        self._session_state_saved = False
        self._screen_change_tracked = False
        # Set once closeEvent has committed to quitting — see is_shutting_down.
        self._close_committed = False

        # Load configuration
        self.config = config if config is not None else GUIConfigManager.load_config()

        # Create presenter for validation signals
        self.presenter = GUIPresenter(self)

        # Background-task lifecycle controller (T-70): owns the validation /
        # update-check / JMdict-migration / prewarm worker handles and the
        # shutdown join policy. Results are forwarded back here — all UI
        # consumption (status bar, dialogs, banner, badge) stays in this class.
        self.background_tasks = BackgroundTaskController(self)
        self.background_tasks.validation_result.connect(self._on_validation_finished)
        self.background_tasks.validation_error.connect(self._on_validation_error)
        self.background_tasks.update_check_result.connect(self._on_update_check_result)
        self.background_tasks.ytdlp_update_result.connect(self._on_ytdlp_update_result)
        # Main tabs built when first needed (R4-05): see add_lazy_tab.
        self._materializing = False
        self._lazy_tabs_wired = False
        # What the window pushes into Settings before it is built, in arrival
        # order, for replay_settings_status. The whole sequence, not the last of
        # each kind: a push can write only part of a panel (a failed yt-dlp
        # update leaves the button as the last verdict set it), so only the
        # sequence reproduces the panel an eager Settings would show.
        self._settings_replay: list[tuple[str, object]] = []
        self.background_tasks.ytdlp_update_result.connect(self._keep_ytdlp_update_for_settings)
        self.background_tasks.jmdict_migration_finished.connect(self._on_jmdict_migration_finished)
        self.background_tasks.jmdict_migration_unfinished.connect(self._on_jmdict_migration_unfinished)

        # Settings-profile sequencing (boot reconcile / switch / create). Owned
        # here beside the other window-level controller, and constructed BEFORE
        # _setup_ui so the header can connect to it; it touches nothing until
        # commit_boot calls bootstrap().
        self.profile_controller = ProfileController(self)

        # The single record of what the app is currently doing. Owned here, not
        # by any tab, because a run has to stay visible after the user navigates
        # away from the screen that started it. It stores state only: worker
        # lifetime stays with BackgroundTaskController and the owning tab.
        # Constructed BEFORE _setup_ui so the status strip can bind to it.
        self.task_registry = TaskRegistry(self)
        self.task_registry.reveal_requested.connect(self._on_task_activated)
        # Set by compose_main_window once the screens exist; held while one of them mines (API.md).
        self.mining_marker: MiningMarker | None = None

        # The live recommended-resource run, if any. Retained here rather than
        # Qt-parented: it outlives its own window, which the user can hide.
        self._resource_download_session: ResourceDownloadSession | None = None
        self._resource_update_checking = False
        self._resource_update_check_manual = False

        # Config-bound services (validation + the AnkiService shared across undo
        # callbacks). Rebuilt on every config change via update_config — see
        # _build_config_bound_services — so an AnkiConnect URL/port edit reaches
        # the next Undo delete instead of the stale startup endpoint.
        self._build_config_bound_services()
        self._validation_silent = True
        # Open Anki at startup (on by default). The lambda reads the current service:
        # _build_config_bound_services replaces it on every save.
        self._anki_auto_opener = AnkiAutoOpener(
            self,
            check=lambda: self.validation_service.check_ankiconnect(),
            on_ready=self._on_anki_auto_opened,
        )
        # Set by the Help menu only: the boot check stays silent, the one the
        # user asked for reports its answer.
        self._update_check_manual = False

        # Readiness facts live here, not on the System Health screen, so a
        # result arriving while that screen is closed is not lost and a reopened
        # window is immediately correct (D26). The window itself is built the
        # first time it is asked for.
        self._health_report = HealthReport.unknown()
        self._last_logged_health_states: dict[str, str] | None = None
        self._system_health_window: SystemHealthWindow | None = None
        self._diagnostics_export_running = False

        # The floating job monitor (D53). Built the first time it is asked for,
        # and read-only: it observes self.task_registry and holds nothing else.
        self._mini_job_monitor: MiniJobMonitor | None = None

        # Connect presenter signals
        self._connect_presenter_signals()

        # Set up UI
        self._setup_ui()

        # Singleton update banner — None until the first check yields a result.
        # Reused across update checks via UpdateBanner.update_info() to avoid
        # racing in-flight Qt callbacks against a destroyed C++ object.
        from anki_miner.gui.widgets.update_banner import UpdateBanner

        self._update_banner: UpdateBanner | None = None
        # Built with the banner, which it drives; None until the first update result.
        from anki_miner.gui.controllers.app_update_controller import AppUpdateController

        self._app_update: AppUpdateController | None = None

    def commit_boot(self, *, suppress_optional: bool = False) -> None:
        """Commit startup state, then start boot work unless suppressed."""
        if self._boot_committed:
            return

        # FIRST, and deliberately OUTSIDE the suppress_optional gate.
        # First: the last_known_version save below is a save, and a save that
        # runs before the reconcile has seeded GUIConfigManager.ACTIVE_PROFILE_ID
        # writes gui_config.json with no profile marker.
        # Outside the gate: bootstrap is pure local file I/O — no network, no
        # dialogs — and the suppressed path is the installer smoke, which
        # asserts on the gui_config.json that same save produces. The wrapper is
        # here only for its log-and-swallow.
        self._run_optional_boot_step("settings profiles", self.profile_controller.bootstrap)

        if not suppress_optional:
            self._run_optional_boot_step(
                "legacy frequency-source repair",
                self._maybe_repair_legacy_frequency_source_name,
            )
            # One-time legacy pitch_accent.csv → pitch/legacy-pitch migration.
            # Synchronous (CSV→sqlite is fast and one-time) and must run before
            # any pitch-consuming service is built.
            self._run_optional_boot_step(
                "legacy pitch migration",
                self._maybe_migrate_legacy_pitch,
            )
            self._run_optional_boot_step("environment snapshot", self._start_environment_snapshot)

        previous = self.config.last_known_version
        if previous != __version__:
            self.update_config(replace(self.config, last_known_version=__version__))

        if not suppress_optional and previous and previous != __version__:
            QMessageBox.information(
                self,
                self.tr("Anki Miner updated"),
                tr_format(
                    self.tr(
                        "Updated to v%1.<br><br>"
                        "See what's new: "
                        '<a href="https://github.com/0xzerolight/anki_miner/releases/latest">'
                        "release notes</a>"
                    ),
                    __version__,
                ),
            )

        self._boot_committed = True
        if suppress_optional:
            return

        if not self.config.first_run_shortcut_done:
            QTimer.singleShot(0, self._maybe_create_shortcut_on_first_run)

        # First-run setup goes FIRST, and everything optional waits behind it.
        # Boot used to start the JMdict migration and then have the wizard
        # cancel it two lines later, so the very first launch spent its startup
        # doing work it immediately threw away — and the wizard's own Resources
        # download writes into the same dictionary slot the migration targets.
        if not self.config.first_run_setup_done:
            QTimer.singleShot(0, self._maybe_offer_first_run_setup)
        else:
            self._start_post_setup_boot_once()

    def _start_post_setup_boot_once(self) -> None:
        """Start every optional startup job, at most once per launch.

        The single choke point every first-run exit path funnels through —
        Finish, Skip, Escape, the window close, an exception, and the mutation
        guard refusing. Guarded rather than ordered, because those paths cannot
        all be made to happen exactly once each: the offer can be refused and
        re-offered, and a refusal must not consume the one-time work either.

        Deliberately not a state machine. It starts the same jobs ``commit_boot``
        always started, in the same order; the only new thing is that it can be
        called from more than one place and still run once.
        """
        if self._post_setup_boot_started:
            return
        self._post_setup_boot_started = True

        self._validation_silent = True
        self._run_optional_boot_step("startup validation", self._run_validation)
        if self.config.check_for_updates:
            self._run_optional_boot_step("update check", self._check_for_updates)
        self._run_optional_boot_step("JMdict migration", self._maybe_migrate_jmdict)
        self._run_optional_boot_step("yt-dlp update", self._maybe_start_ytdlp_update)
        # Prewarm is started by the stale-resource scan's continuation, not
        # here: it holds the very indexes a repair has to rebuild, and
        # release_dictionary_resources refuses outright while it runs — so
        # starting it alongside the scan made accepting the prompt fail on
        # every family, which is the whole "I had to reimport tab by tab".
        QTimer.singleShot(0, self._maybe_prompt_stale_resources)

    def _start_prewarm(self) -> None:
        """Warm the shared MeCab tagger and the dictionary chain off-thread.

        The first Mine otherwise builds both on the GUI thread — ``fugashi``
        plus every installed dictionary's sqlite index — and freezes for
        seconds. Best-effort: clicking Mine before it finishes simply takes the
        cold path. ``BackgroundTaskController`` holds the reference so the
        QThread is not collected mid-run and shutdown can join it.

        Started from the stale-resource scan's continuation, so it never blocks
        the first paint, never runs *during* the first-run wizard (a zero timer
        fires inside a modal dialog's nested event loop, and this reads the
        dictionary slot that wizard replaces), and never holds the indexes a
        pending schema repair has to rebuild. That continuation has several
        terminal arms, hence the one-shot guard.
        """
        if self._prewarm_started:
            return
        self._prewarm_started = True
        from anki_miner.gui.workers import prewarm_worker as prewarm_module

        worker = prewarm_module.PrewarmWorker(self.get_config())
        self.background_tasks.set_prewarm(worker)
        # The weekly dictionary update waits for prewarm: release_dictionary_resources
        # refuses while it runs, and prewarm itself starts only after any stale-index
        # repair has been offered.
        worker.finished.connect(
            lambda: self._run_optional_boot_step("dictionary update", self._maybe_auto_update_resources)
        )
        worker.start()

    @staticmethod
    def _run_optional_boot_step(name: str, step: Callable[[], None]) -> None:
        try:
            step()
        except Exception:
            logger.exception("Optional boot step failed: %s", name)

    def _setup_ui(self) -> None:
        """Set up the user interface."""
        self.setWindowTitle("Anki Miner")
        self.setMinimumSize(WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT)
        self.resize(WINDOW_DEFAULT_WIDTH, WINDOW_DEFAULT_HEIGHT)
        # Before anything is restored: the floor decides what a restore can
        # land on, so a screen-sized cap has to be in place first.
        self._apply_screen_fit()

        # Create central widget with layout
        central_widget = QWidget()
        self.central_layout = QVBoxLayout()
        self.central_layout.setContentsMargins(0, 0, 0, 0)
        self.central_layout.setSpacing(0)

        # Whole-window issues (system checks, dictionary mutation refusals) sit
        # above every tab -- the same slot the update banner uses, because they
        # are statements about the app rather than the page (D24).
        # The property insets it like the update banner below it (common.qss).
        self.install_issue_banner(self.central_layout, 0).setProperty("wholeWindow", True)

        # Create tab widget
        self.tabs = QTabWidget()
        install_animated_tab_bar(self.tabs, primary=True)
        self.central_layout.addWidget(self.tabs)

        # D16: no title row. The window title already names the app, so the
        # settings-profile and theme selectors sit at the right end of the main
        # tab row and every screen gets that row's height back. Star and Discord
        # stay in the menu bar's corner.
        self.header = HeaderWidget()
        self.header.theme_changed.connect(self._on_theme_changed)
        self.header.open_theme_settings.connect(self._open_theme_settings)
        # The combo only ever proposes a switch: the controller decides, shows
        # any refusal itself and snaps the combo back on every terminal path.
        self.header.profile_changed.connect(self.profile_controller.switch_to)
        self.header.open_profile_manager.connect(self._open_profile_manager)
        self.tabs.setCornerWidget(self.header, Qt.Corner.TopRightCorner)

        central_widget.setLayout(self.central_layout)
        self.setCentralWidget(central_widget)

        # Enhanced status bar
        self.status_bar = StatusBarWidget()
        self.status_bar.system_status_clicked.connect(self._on_system_status_clicked)
        self.status_bar.task_activated.connect(self._on_task_activated)
        self.status_bar.mini_monitor_requested.connect(self.open_mini_job_monitor)
        self.status_bar.bind_task_registry(self.task_registry)
        self.setStatusBar(self.status_bar)

        # Set up menu bar
        self._setup_menu_bar()

        # Set up keyboard shortcuts
        self._setup_shortcuts()

        # What makes the header chip correct at first paint. The tab stack is
        # still empty here — ``compose_main_window`` fills it after the window
        # is built — so this pass only reaches the header; the Settings selector
        # points itself as it is constructed, and every switch re-syncs both.
        self.sync_mining_language_surfaces()

        # Set up accessibility features
        self._setup_accessibility()

    def _setup_accessibility(self) -> None:
        """Set up accessibility features for screen readers and keyboard navigation."""
        # Set window accessible name and description
        self.setAccessibleName(self.tr("Anki Miner Main Window"))
        self.setAccessibleDescription(self.tr("Mines vocabulary from video, audio and text into Anki cards"))

        # Set accessible names for main components
        self.tabs.setAccessibleName(self.tr("Main Tabs"))
        self.tabs.setAccessibleDescription(
            self.tr("Navigate between Video, Audiobooks, Reading, Analytics, Utilities, and Settings")
        )

        self.header.setAccessibleName(self.tr("Application Header"))
        self.header.setAccessibleDescription(self.tr("Settings profile and theme selectors"))

        self.status_bar.setAccessibleName(self.tr("Status Bar"))
        self.status_bar.setAccessibleDescription(self.tr("Shows current operation, statistics, and system status"))

        # Set tab order: header -> tabs -> status bar
        self.setTabOrder(self.header, self.tabs)
        self.setTabOrder(self.tabs, self.status_bar)

    def _setup_menu_bar(self) -> None:
        """Set up the application menu bar."""
        menu_bar = self.menuBar()
        assert menu_bar is not None

        # Tools menu
        tools_menu = menu_bar.addMenu(self.tr("&Tools"))
        assert tools_menu is not None
        # E06: System Health was reachable only by clicking the status-bar
        # badges, which nothing said were clickable.
        health_action = tools_menu.addAction(self.tr("System Health…"))
        assert health_action is not None
        health_action.triggered.connect(self.open_system_health)
        tools_menu.addSeparator()

        shortcut_action = tools_menu.addAction(self.tr("Create Desktop Shortcut..."))
        assert shortcut_action is not None
        shortcut_action.triggered.connect(self._create_desktop_shortcut)

        update_resources_action = tools_menu.addAction(self.tr("Update Dictionaries Now"))
        assert update_resources_action is not None
        update_resources_action.triggered.connect(self.update_resources_now)

        resources_action = tools_menu.addAction(self.tr("Download Recommended Resources..."))
        assert resources_action is not None
        resources_action.triggered.connect(self._download_recommended_resources)
        # D14: resource Export / Import join this item. SettingsTab owns the two
        # actions (its chain panels hold the bundle lock) and hands them over
        # through install_resource_bundle_actions once it exists.
        self._tools_menu = tools_menu
        self._download_resources_action = resources_action

        setup_wizard_action = tools_menu.addAction(self.tr("Setup Wizard..."))
        assert setup_wizard_action is not None
        setup_wizard_action.triggered.connect(self._run_setup_wizard_tool)

        # Help menu
        help_menu = menu_bar.addMenu(self.tr("&Help"))
        assert help_menu is not None

        # No shortcut: About is a credits card, not help. F1 belongs to the
        # Usage Guide (D48-B).
        about_action = help_menu.addAction(self.tr("About Anki Miner"))
        assert about_action is not None
        about_action.triggered.connect(self._show_about)

        help_menu.addSeparator()

        check_updates_action = help_menu.addAction(self.tr("Check for Updates"))
        assert check_updates_action is not None
        # Not _check_for_updates directly: QAction.triggered passes its own
        # `checked` bool, which would land in the manual flag as False.
        check_updates_action.triggered.connect(self._check_for_updates_manual)

        help_menu.addSeparator()

        open_log_action = help_menu.addAction(self.tr("Open Log Folder"))
        assert open_log_action is not None
        open_log_action.triggered.connect(self._open_log_folder)

        export_diagnostics_action = help_menu.addAction(self.tr("Export Diagnostics…"))
        assert export_diagnostics_action is not None
        self.export_diagnostics_action = export_diagnostics_action
        export_diagnostics_action.setToolTip(self.tr("Save a zip with logs and system details for a bug report"))
        export_diagnostics_action.triggered.connect(self._export_diagnostics)

        # QMenu hides action tooltips by default, so the one tooltip left in this
        # menu (what the diagnostics zip contains) reached nobody.
        help_menu.setToolTipsVisible(True)

        # Usage Guide -- a top-level menu-bar button, not a dropdown, placed
        # after Help. F1 (by default) is help everywhere, and "which screen does
        # this?" is the help question this application can actually answer
        # (D48-B). A menu-less top-level QAction is silently dropped from native
        # menu bars (macOS, Linux global menu), so those platforms get a
        # one-action menu instead.
        if menu_bar.isNativeMenuBar():
            guide_menu = menu_bar.addMenu(self.tr("Usage Guide"))
            assert guide_menu is not None
            guide_action = guide_menu.addAction(self.tr("Open Usage Guide..."))
            assert guide_action is not None
            guide_action.setMenuRole(QAction.MenuRole.NoRole)
        else:
            guide_action = menu_bar.addAction(self.tr("Usage Guide"))
            assert guide_action is not None
        guide_action.triggered.connect(self._run_capability_browser_tool)
        self.usage_guide_action = guide_action

        # Top-right corner of the menu bar holds a small button bar. A QMenuBar
        # allows only one corner widget per corner, so both buttons live inside
        # a container QWidget laid out horizontally.
        corner_widget = QWidget(menu_bar)
        # Named so common.qss can paint its background with the theme's window
        # color; without it the strip behind the buttons stays white in dark
        # mode on Windows (native menu-bar default).
        corner_widget.setObjectName("menu_corner_widget")
        corner_layout = QHBoxLayout(corner_widget)
        corner_layout.setContentsMargins(0, 0, 0, 0)
        corner_layout.setSpacing(0)

        # "Send feedback" button (moved out of the Help menu).
        report_button = QToolButton(corner_widget)
        report_button.setObjectName("report_issue_button")
        report_button.setText(self.tr("Send feedback"))
        report_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        report_button.setAutoRaise(True)
        report_button.setToolTip(self.tr("Report a bug or suggest a feature on GitHub"))
        report_button.clicked.connect(self._report_issue)
        corner_layout.addWidget(report_button)

        # "Star on GitHub" button.
        star_button = IconLinkButton(corner_widget)
        star_button.setObjectName("github_star_button")
        star_button.setText(self.tr("Star on GitHub"))
        star_button.setAutoRaise(True)
        star_button.set_mark(get_resource_dir() / "icons" / "github_star.svg")
        star_button.clicked.connect(self._open_github_repo)
        corner_layout.addWidget(star_button)

        # "Join Discord" button — brand mark beside the label.
        discord_button = IconLinkButton(corner_widget)
        discord_button.setObjectName("discord_button")
        discord_button.setText(self.tr("Join Discord"))
        discord_button.setAutoRaise(True)
        discord_button.set_mark(get_resource_dir() / "icons" / "discord.svg")
        discord_button.clicked.connect(self._open_discord)
        corner_layout.addWidget(discord_button)

        menu_bar.setCornerWidget(corner_widget, Qt.Corner.TopRightCorner)

    def _setup_shortcuts(self) -> None:
        """Create the window-wide shortcuts; ``_apply_key_bindings`` gives them their keys.

        One QShortcut per app action, kept on the window so a rebinding in
        Settings -> Keyboard re-keys it in place. The tab shortcuts are keyed by
        stable tab key and look their tab up when they fire, so they can exist
        before compose_main_window adds the tabs. Ctrl+T (new tab) and
        Ctrl+Shift+V (paste as plain text) were dropped under D48-B: both collide
        with a binding every desktop already owns, and both had a visible control
        doing the same job.
        """
        self._settings_shortcut = QShortcut(self)
        self._settings_shortcut.activated.connect(self._open_settings)
        self._tab_shortcuts: dict[str, QShortcut] = {}
        for tab_key in MAIN_TAB_ORDER:
            shortcut = QShortcut(self)
            shortcut.activated.connect(lambda key=tab_key: self._switch_to_main_tab(key))
            self._tab_shortcuts[tab_key] = shortcut
        self._apply_key_bindings()

    def _apply_key_bindings(self) -> None:
        """Key every window-wide shortcut from ``self.config.key_bindings``.

        Runs at construction and from every ``update_config``, so a change in
        Settings -> Keyboard is live at once. An unbound action gets an empty
        sequence, which Qt never matches.
        """
        keys = resolve_bindings(self.config.key_bindings)
        self._settings_shortcut.setKey(keys["app.open_settings"])
        self.usage_guide_action.setShortcut(keys["app.usage_guide"])
        for tab_key, shortcut in self._tab_shortcuts.items():
            shortcut.setKey(keys[tab_action_id(tab_key)])

    def _switch_to_main_tab(self, key: str) -> None:
        """Bring main tab ``key`` to the front; a tab that is not registered is a no-op."""
        index = self._main_tab_index(key)
        if index >= 0:
            self.tabs.setCurrentIndex(index)

    def _settings_tab_index(self) -> int:
        """Locate the Settings tab by capability (self-healing against tab reorder).

        An unbuilt Settings is its placeholder: every caller then reads the
        placeholder, whose duck-typed lookups find nothing.
        """
        for i in range(self.tabs.count()):
            widget = self.tabs.widget(i)
            if hasattr(widget, "open_ui_subtab"):
                return i
            if isinstance(widget, LazyTabPlaceholder) and widget.main_tab_key == "settings":
                return i
        return -1

    def add_lazy_tab(self, key: str, title: str, build: Callable[[], QWidget]) -> int:
        """Register main tab ``key`` now and build it the first time it is needed (R4-05).

        Selecting it in any way builds it (``currentChanged``); navigation that
        reads the tab right after selecting it calls :meth:`ensure_tab` first.
        """
        if not self._lazy_tabs_wired:
            # Before the addTab below, so a placeholder can never sit current
            # unbuilt; after install_animated_tab_bar's own connection, so the
            # underline is sent to the selected index before the swap snaps it.
            self._lazy_tabs_wired = True
            self.tabs.currentChanged.connect(self._materialize_if_placeholder)
        return self.tabs.addTab(LazyTabPlaceholder(key, build), title)

    def ensure_tab(self, key: str) -> QWidget | None:
        """Main tab ``key``, built now if it is still a placeholder; ``None`` when there is none.

        Building does not select or show it.
        """
        index = self._main_tab_index(key)
        if index < 0:
            return None
        self._materialize(index)
        return self.tabs.widget(index)

    def _materialize_if_placeholder(self, index: int) -> None:
        """``currentChanged``: a placeholder that became current is built at once."""
        if index >= 0:
            self._materialize(index)

    def _materialize(self, index: int) -> None:
        """Build the tab whose placeholder sits at ``index`` and swap it in at the same index.

        The swap order is load-bearing: insert the real tab after the
        placeholder, select it when the placeholder was current, then remove the
        placeholder. Removing the current placeholder first would make Qt show
        its right-hand neighbour for a moment, which for a built-but-unshown
        Settings is its first ``showEvent`` (the AnkiConnect deck fetch and a
        chain-panel scan). This order delivers only "hide placeholder, show
        real", and nothing at all when the placeholder is not current. The
        signal blocker keeps the transient indexes from every listener.
        """
        placeholder = self.tabs.widget(index)
        # A builder that navigated back here would otherwise build a second tab.
        if not isinstance(placeholder, LazyTabPlaceholder) or self._materializing:
            return
        self._materializing = True
        try:
            real = placeholder.build()
            # Before the tab is in the window, so only the stored page is ever shown.
            pending = placeholder.current_subtab_key()
            open_subtab = getattr(real, "open_subtab", None)
            if pending and callable(open_subtab):
                open_subtab(pending)
            was_current = self.tabs.currentIndex() == index
            with QSignalBlocker(self.tabs):
                self.tabs.insertTab(index + 1, real, self.tabs.tabIcon(index), self.tabs.tabText(index))
                self.tabs.setTabToolTip(index + 1, self.tabs.tabToolTip(index))
                self.tabs.setTabWhatsThis(index + 1, self.tabs.tabWhatsThis(index))
                if was_current:
                    self.tabs.setCurrentIndex(index + 1)
                self.tabs.removeTab(index)
            placeholder.deleteLater()
        finally:
            self._materializing = False

    @contextmanager
    def _dictionary_mutation_guard(self, kind: str) -> Iterator[bool]:
        """Commit pending Settings, then own dictionary mutation controls.

        Settings is built first when it is not yet (R4-05), without being shown.
        The token is held across whatever runs inside, and the setup wizard and
        the queue-flush question run a nested event loop: a weekly dictionary
        update or a Reimport All landing there is refused by this token, as it
        was when Settings was built at start.
        """
        if not self.prepare_dictionary_mutation():
            yield False
            return
        self.ensure_tab("settings")
        settings_idx = self._settings_tab_index()
        if settings_idx < 0:
            yield True
            return
        settings_tab = self.tabs.widget(settings_idx)
        preflight = getattr(settings_tab, "commit_pending_settings_for_mutation", None)
        panel = getattr(settings_tab, "dictionary_panel", None)
        if not callable(preflight) or panel is None:
            yield True
            return
        if not preflight():
            # The JMdict arm above reports itself; this one used to refuse in
            # silence, so Tools -> Setup Wizard and System Health's Fix looked
            # dead during a download or import (D24). Callers with a more
            # specific refusal (language switch, profile switch) replace it.
            self.show_screen_issue(
                ScreenIssue(summary=self.tr("Settings are busy with a download or import. Try again when it finishes."))
            )
            yield False
            return
        token = panel.hold_mutation(kind)
        try:
            yield True
        finally:
            panel.release(token)

    def _acquire_resource_download_mutation(self) -> tuple[AnkiMinerConfig, Callable[[], None]] | None:
        """Hold Settings' dictionary mutation token for one native worker run.

        Settings is built first when it is not yet (R4-05), without being shown:
        the token is what keeps the Dictionaries page's Import / Remove locked
        for the run, and the preflight is the only check that refuses a language
        or profile switch mid-download.
        """
        self.ensure_tab("settings")
        settings_idx = self._settings_tab_index()
        if settings_idx < 0:
            return self.config, lambda: None
        settings_tab = self.tabs.widget(settings_idx)
        preflight = getattr(settings_tab, "commit_pending_settings_for_mutation", None)
        panel = getattr(settings_tab, "dictionary_panel", None)
        if not callable(preflight) or panel is None:
            return self.config, lambda: None
        if not preflight():
            return None
        token = panel.hold_mutation("resource-download")
        return self.config, lambda: panel.release(token)

    def _report_shortcut_failure(self, details: str) -> None:
        """One place for the desktop-shortcut failure sentence (D24)."""
        self.show_screen_issue(
            ScreenIssue(summary=self.tr("The desktop shortcut could not be created."), details=details)
        )

    def prepare_dictionary_mutation(self) -> bool:
        """Stop startup JMdict migration or show the shared refusal dialog."""
        if self.background_tasks.prepare_dictionary_mutation():
            return True
        self.show_screen_issue(
            ScreenIssue(summary=self.tr("Wait for the startup dictionary setup to finish, then try again."))
        )
        return False

    # Stable capability key -> the widget class name registered as that main tab.
    # Matched by class name (not index/label) so it survives tab reorder and i18n.
    _MAIN_TAB_CLASSES = {
        "video": "VideoTab",
        "audiobook": "AudiobookTab",
        "reading": "ReadingTab",
        "analytics": "AnalyticsTab",
        "subtitles": "SubtitlesTab",
        "settings": "SettingsTab",
    }

    def _main_tab_index(self, key: str) -> int:
        """Locate a top-level tab by stable capability key, or its unbuilt placeholder; -1 if absent."""
        if key == "settings":
            return self._settings_tab_index()
        class_name = self._MAIN_TAB_CLASSES.get(key)
        if class_name is None:
            return -1
        for i in range(self.tabs.count()):
            widget = self.tabs.widget(i)
            if type(widget).__name__ == class_name:
                return i
            if isinstance(widget, LazyTabPlaceholder) and widget.main_tab_key == key:
                return i
        return -1

    def _current_main_tab_key(self) -> str | None:
        """The stable key of the main tab on show, by class name; ``None`` if unmapped."""
        current = self.tabs.currentWidget()
        if current is None:
            return None
        if isinstance(current, LazyTabPlaceholder):
            return current.main_tab_key
        class_name = type(current).__name__
        for key, registered in self._MAIN_TAB_CLASSES.items():
            if registered == class_name:
                return key
        return None

    def _current_subtab_keys(self) -> dict[str, str]:
        """Every container's current sub-tab, not only the visible one.

        Saving just the front container would erase where Reading was left the
        moment the user switched to Tools before quitting.
        """
        keys: dict[str, str] = {}
        for key in self._MAIN_TAB_CLASSES:
            index = self._main_tab_index(key)
            if index < 0:
                continue
            current = getattr(self.tabs.widget(index), "current_subtab_key", None)
            if not callable(current):
                continue
            subtab = current()
            if subtab:
                keys[key] = subtab
        return keys

    def restore_session_state(self) -> None:
        """Reopen at the geometry and route the last session ended on (D7).

        Called by ``app.compose_main_window`` once every tab is registered —
        the route is addressed by stable key, so the containers have to exist —
        and before ``show()``, so the window is never painted at one size and
        then moved.

        ``restoreGeometry`` is the authority on a stored blob: it restores the
        maximised/full-screen state along with the normal geometry and already
        relocates a window saved on a monitor that no longer exists back onto an
        available screen. Nothing calls ``setGeometry`` after it succeeds — that
        would un-maximise the window it just restored. The centred default is
        only for an absent or unusable blob.

        ``_apply_screen_fit`` runs afterwards because a blob written on a bigger
        monitor comes back bigger than this one; it leaves a maximised or
        full-screen window alone, so it cannot undo the restore above.

        Scroll positions are not restored, here or anywhere: nothing writes them,
        so every restored page opens at the top.
        """
        blob = session_state.load_geometry()
        if blob is None or not self.restoreGeometry(blob):
            self._apply_default_geometry()
        self._apply_screen_fit()

        main_tab, subtabs = session_state.load_route()
        # Sub-tabs first: switching the main tab afterwards lands on a container
        # that is already showing the right inner page.
        for container_key, subtab_key in subtabs.items():
            index = self._main_tab_index(container_key)
            if index < 0:
                continue
            open_subtab = getattr(self.tabs.widget(index), "open_subtab", None)
            if callable(open_subtab):
                open_subtab(subtab_key)
        if main_tab:
            index = self._main_tab_index(main_tab)
            if index >= 0:
                self.tabs.setCurrentIndex(index)

    def _apply_screen_fit(self) -> None:
        """Keep the window inside the screen it is on, minimum included.

        The 1024x768 minimum is a design contract written in logical pixels, and
        on Windows at the 150% scaling it recommends for a 1080p laptop the work
        area is only ~1280x672. A minimum taller than the screen is enforced by
        Windows on every sizing operation, so the restore from maximised lands
        back on a screen-filling rect and the borders stop dragging: the window
        reads as stuck maximised, and because ``saveGeometry`` persists the
        maximised state it comes back that way at every launch.

        Two halves, both needed. The cap (:func:`fit_window_minimum`) is what
        makes a smaller size *legal*; shrinking an already-oversized window is
        what makes leaving the maximised state visibly do something, because
        Windows hands back the pre-maximise rect, which is oversized too.

        A maximised or full-screen window is left exactly as it is — that state
        is the user's, and touching its geometry would cancel it.
        """
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        frame = self.frameGeometry()
        # Both the cap and the shrink are budgeted against the *client* area,
        # because that is what ``setMinimumSize`` and ``resize`` address while
        # it is the frame that has to fit the work area. Zero until the native
        # window exists, which is why this is re-run from ``showEvent``.
        budget = available.size() - (frame.size() - self.size())
        self.setMinimumSize(fit_window_minimum(QSize(WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT), budget))

        if self.windowState() & (Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen):
            return
        if available.contains(frame):
            return
        self.resize(fit_window_minimum(self.size(), budget))
        # move() positions a top-level window by its frame, which is what has to
        # land inside the work area.
        frame = self.frameGeometry()
        frame.moveLeft(max(available.left(), min(frame.left(), available.right() - frame.width() + 1)))
        frame.moveTop(max(available.top(), min(frame.top(), available.bottom() - frame.height() + 1)))
        self.move(frame.topLeft())

    def changeEvent(self, a0: QEvent | None) -> None:  # noqa: N802 - Qt override
        """Refit the window when it stops being maximised.

        The restore hands back the geometry the window had before it was
        maximised, which on an affected screen was already oversized. Without
        this the restore button appears to do nothing.

        Deferred by one event-loop turn because Qt delivers the state change
        *before* it applies the restored normal geometry — refitting inline
        would be overwritten a moment later (measured, offscreen and X11).
        """
        super().changeEvent(a0)
        if a0 is None or a0.type() != QEvent.Type.WindowStateChange:
            return
        was_maximised = isinstance(a0, QWindowStateChangeEvent) and bool(
            a0.oldState() & (Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen)
        )
        if was_maximised and not self.is_shutting_down():
            QTimer.singleShot(0, self._deferred_screen_fit)

    def _deferred_screen_fit(self) -> None:
        """``_apply_screen_fit`` for a timer that can outlive the window."""
        if widget_alive(self):
            self._apply_screen_fit()

    def resizeEvent(self, a0: QResizeEvent | None) -> None:  # noqa: N802 - Qt override
        """Refit the header's captions to the room the main tab row leaves (D16)."""
        super().resizeEvent(a0)
        self._fit_header()

    def _fit_header(self) -> None:
        """Give the corner header the width the tabs do not need.

        Guarded: Qt can deliver a resize before ``_setup_ui`` has built either.
        """
        tabs = getattr(self, "tabs", None)
        header = getattr(self, "header", None)
        if tabs is None or header is None:
            return
        bar = tabs.tabBar()
        if bar is None:
            return
        header.fit_captions(tabs.width() - bar.sizeHint().width() - SPACING.sm)

    def showEvent(self, a0: QShowEvent | None) -> None:  # noqa: N802 - Qt override
        """Track screen changes once the native window exists.

        ``windowHandle()`` is ``None`` until the window is created, so the
        connection cannot be made in ``_setup_ui``. Dragging the window from a
        4K monitor onto a 1366x768 laptop panel is the same bug arriving late.

        The refit is repeated here because the window frame only has a size once
        the platform window exists, and the frame is what has to fit.
        """
        super().showEvent(a0)
        handle = self.windowHandle()
        if handle is not None and not self._screen_change_tracked:
            self._screen_change_tracked = True
            handle.screenChanged.connect(lambda _screen: self._apply_screen_fit())
        self._apply_screen_fit()
        self._fit_header()

    def _apply_default_geometry(self) -> None:
        """1280x800 centred on the primary screen — the no-saved-state default.

        Clamped to the screen's available area so the default cannot start
        partly off a small display. ``setMinimumSize`` no longer defeats the
        clamp: ``_apply_screen_fit`` has already capped the minimum at the
        screen.
        """
        screen = QApplication.primaryScreen()
        if screen is None:
            self.resize(WINDOW_DEFAULT_WIDTH, WINDOW_DEFAULT_HEIGHT)
            return
        available = screen.availableGeometry()
        rect = QRect(
            0,
            0,
            min(WINDOW_DEFAULT_WIDTH, available.width()),
            min(WINDOW_DEFAULT_HEIGHT, available.height()),
        )
        rect.moveCenter(available.center())
        self.setGeometry(rect)

    def _save_session_state(self) -> None:
        """Persist geometry + route exactly once, at the top of closeEvent.

        Best-effort by construction: ``session_state`` swallows and logs its own
        failures, and this is wrapped anyway so nothing about a convenience can
        stop the window from closing.
        """
        if self._session_state_saved:
            return
        self._session_state_saved = True
        try:
            session_state.save_geometry(self.saveGeometry())
            session_state.save_route(self._current_main_tab_key(), self._current_subtab_keys())
        except Exception:
            logger.exception("Could not save the UI session state")
        self.save_queue_snapshots()

    def iter_queue_screens(self) -> list[QWidget]:
        """Every screen that can describe its queue durably (D16-C).

        Discovered by capability rather than by a hand-kept list: a queue can
        live inside a container tab (Video, Reading), and a list that had to be
        edited whenever a sub-tab moved would silently stop saving one.
        """
        return [widget for widget in self.findChildren(QWidget) if getattr(widget, "QUEUE_STATE_KEY", None)]

    def save_queue_snapshots(self) -> None:
        """Write every screen's queue so quitting does not discard it (D16-C).

        Called from the top of ``closeEvent``, before anything is joined or
        hidden — a queue read after teardown has begun is a queue that may
        already have been emptied. Best-effort per screen: one screen that
        cannot describe itself must not stop the others being saved, and none of
        it may stop the window closing.
        """
        for screen in self.iter_queue_screens():
            try:
                snapshot = screen.queue_snapshot()  # type: ignore[attr-defined]
            except Exception:
                logger.exception("Could not read the queue on %s", type(screen).__name__)
                continue
            queue_state_store.save(snapshot)

    def restore_queue_snapshots(self) -> int:
        """Refill every screen from its stored queue; return the rows restored.

        Nothing is started. A row that was mid-run comes back saying it was
        interrupted, and only an explicit later action of the user's turns it
        back into work.
        """
        restored = 0
        for screen in self.iter_queue_screens():
            key = getattr(screen, "QUEUE_STATE_KEY", "")
            snapshot = queue_state_store.load(key)
            if snapshot is None:
                continue
            try:
                restored += screen.restore_queue_snapshot(snapshot)  # type: ignore[attr-defined]
            except Exception:
                logger.exception("Could not restore the queue on %s", type(screen).__name__)
        return restored

    def reveal_capability(self, target: "CapabilityTarget") -> None:
        """Bring the tab that hosts ``target`` to the front (and its sub-tab).

        Called by the Usage Guide browser. No-ops silently if the tab can't be
        found (e.g. an optional tab was not registered) so a stale catalogue entry
        never crashes the UI.

        A Utilities tool the tab does not show (the user hid it in Settings →
        Utilities) has no page to land on, so its target opens that tool's
        checkbox instead. "Does not show" is the tab's own rule,
        ``hidden_utilities_on_tab``: when the hidden tools plus the language
        gate would hide everything, the tab shows every usable tool, and so
        must this. The Usage Guide, a task chosen in the status bar and any
        later deep link all arrive here.
        """
        # Built before anything else (R4-05), even for a hidden tool: a hand-off
        # reveals a tool and then fills it (Retime's file pair, Manga OCR's
        # folder), and the tool it fills has to exist, as it did when the tab
        # was built at start. The sub-tab below is opened on the real tab.
        self.ensure_tab(target.main_tab)
        hidden = hidden_utilities_on_tab(
            self.config.hidden_utilities, get_profile(config_language(self.config)).capabilities
        )
        if target.main_tab == "subtitles" and target.subtab is not None and target.subtab in hidden:
            # UtilitiesSettingsPanel registers each box as "<key>" under "utilities".
            self.reveal_setting(f"utilities.{target.subtab}")
            return
        idx = self._main_tab_index(target.main_tab)
        if idx < 0:
            return
        self.tabs.setCurrentIndex(idx)
        if target.subtab:
            container = self.tabs.widget(idx)
            open_subtab = getattr(container, "open_subtab", None)
            if callable(open_subtab):
                open_subtab(target.subtab)

    def _on_task_activated(self, task_id: str) -> None:
        """Take the user to the screen that owns ``task_id``.

        Routed through the task's own ``CapabilityTarget`` and the same stable
        key lookup the feature browser uses, so a task never has to know a tab
        index. An unknown id is a silent no-op: the run may have been dropped
        between the menu opening and the choice.

        A run owning a transient window of its own is taken back to *that*
        window: a hidden resource download has nothing to show on the
        Dictionaries page it would otherwise navigate to.
        """
        snapshot = self.task_registry.snapshot(task_id)
        if snapshot is None:
            return
        session = self._resource_download_session
        if session is not None and getattr(session, "task_id", None) == task_id:
            session.reveal()
            return
        self.reveal_capability(snapshot.owner)

    def _open_settings(self) -> None:
        """Open the Settings tab."""
        self.ensure_tab("settings")
        idx = self._settings_tab_index()
        if idx >= 0:
            self.tabs.setCurrentIndex(idx)

    def _open_theme_settings(self) -> None:
        """Switch to Settings → UI (triggered by 'All themes…' sentinel).

        The theme list now lives on the UI sub-tab (alongside language/zoom),
        so this lands there.
        """
        self.ensure_tab("settings")
        idx = self._settings_tab_index()
        if idx < 0:
            return
        self.tabs.setCurrentIndex(idx)
        # Call through to the Settings tab's convenience method to land on the right sub-tab.
        settings_widget = self.tabs.widget(idx)
        open_subtab = getattr(settings_widget, "open_ui_subtab", None)
        if callable(open_subtab):
            open_subtab()

    def _open_mining_language_settings(self) -> None:
        """Boot banner action: land on the selector itself, not just its page."""
        self.ensure_tab("settings")
        idx = self._settings_tab_index()
        if idx < 0:
            return
        self.tabs.setCurrentIndex(idx)
        jump = getattr(self.tabs.widget(idx), "jump_to_setting", None)
        if callable(jump):
            jump("mining_language.mining_language_combo")

    def request_mining_language(self, code: str) -> bool:
        """Selector entry point for a language switch (spec 6.1, trigger 1).

        The combo has already moved by the time this runs, so EVERY terminal
        path re-points it - a selector showing 中文 over a live ja config is the
        same wrong state a mis-pointed profile combo is.
        """
        from anki_miner.gui.controllers import language_switch

        try:
            return language_switch.request_language_change(self, code)
        finally:
            self.sync_mining_language_surfaces()

    def sync_mining_language_surfaces(self) -> None:
        """Point every language surface at the language that is actually live."""
        # config_language, never the raw field: the config accepts any stored
        # code, and one with no registered profile mines as ja everywhere else.
        # A surface reading the raw field would name a language nothing uses.
        code = config_language(self.config)

        idx = self._settings_tab_index()
        if idx >= 0:
            setter = getattr(self.tabs.widget(idx), "set_mining_language", None)
            if callable(setter):
                setter(code)

        # Mined-content typography is captured when a tab is built, so a switch
        # has to push the new face out or the tab keeps the outgoing language's
        # shapes until the next launch. Duck-typed, like set_mining_language
        # above: only the tabs that show mined content answer.
        style = get_profile(code).content_style
        for index in range(self.tabs.count()):
            restyle = getattr(self.tabs.widget(index), "set_content_style", None)
            if callable(restyle):
                restyle(style)

    def restart_prewarm(self) -> None:
        """Warm the incoming language's tokenizer and chain caches (spec 6.4).

        Not ``_start_prewarm``: that one is one-shot by design (boot), guarded
        by ``self._prewarm_started``. A switch legitimately re-runs it, but
        never on top of a live worker.

        Nothing to restart before boot has warmed anything — the first-run
        wizard switches language *while* boot's own prewarm is still pending,
        and that one already reads the config this switch just wrote.
        """
        if not self._prewarm_started or still_running(self.background_tasks.prewarm_worker):
            return
        from anki_miner.gui.workers import prewarm_worker as prewarm_module

        worker = prewarm_module.PrewarmWorker(self.get_config())
        self.background_tasks.set_prewarm(worker)
        worker.start()

    def _open_profile_manager(self) -> None:
        """Open the settings-profile manager (header "Manage profiles…").

        ``exec``, never ``show``: the dialog sets no modality of its own, and a
        modeless one would be repainted mid-CRUD by the settings reload a switch
        fans out — the hazard the modal shape exists to avoid.

        The refresh hook is the controller's own ``sync_header``: the dialog's
        rename/delete paths go straight to ``ProfileStore`` and never pass
        through a switch, so they need the same re-point every terminal path of
        a switch already runs.

        It also hands the dialog the Settings tab's whole-profile actions (D14).
        """
        from anki_miner.gui.widgets.dialogs.profile_manager_dialog import ProfileManagerDialog, SettingsFileActions

        # D14: the live settings' Export / Import / Reset run from the manager.
        # Found by capability like _settings_tab_index; absent in bare-window tests.
        self.ensure_tab("settings")
        idx = self._settings_tab_index()
        settings = self.tabs.widget(idx) if idx >= 0 else None
        names = ("export_settings", "import_settings", "reset_settings")
        actions = (
            cast(SettingsFileActions, settings)
            if settings is not None and all(callable(getattr(settings, name, None)) for name in names)
            else None
        )
        ProfileManagerDialog(
            self.profile_controller, self.profile_controller.sync_header, self, settings_actions=actions
        ).exec()

    def install_resource_bundle_actions(self, export_action: QAction, import_action: QAction) -> None:
        """Put resource Export / Import right after Download Recommended Resources (D14)."""
        menu = self._tools_menu
        actions = menu.actions()
        index = actions.index(self._download_resources_action)
        before = actions[index + 1] if index + 1 < len(actions) else None
        if before is None:
            menu.addActions([export_action, import_action])
        else:
            menu.insertActions(before, [export_action, import_action])
        # Their tooltips say what a bundle holds; QMenu hides tooltips by default.
        menu.setToolTipsVisible(True)

    def _report_issue(self) -> None:
        """Open the GitHub issues page in the default browser."""
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl("https://github.com/0xzerolight/anki_miner/issues"))

    def _open_github_repo(self) -> None:
        """Open the GitHub repository in the default browser."""
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl("https://github.com/0xzerolight/anki_miner"))

    def _open_discord(self) -> None:
        """Open the Discord community invite in the default browser."""
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl("https://discord.com/invite/aDtQyZzUVP"))

    def _open_log_folder(self) -> None:
        """Open the log folder in the system file manager (Help → Open Log Folder)."""
        open_log_folder(get_effective_log_path(self.config.log_path))

    def _export_diagnostics(self) -> None:
        """Ask where to write a diagnostics bundle without blocking the GUI."""
        if self._diagnostics_export_running:
            return
        default_path = Path(resolve_start_dir(None, file_mode=True)) / default_bundle_name()
        file_dialogs.pick_save_file(
            self,
            self.tr("Export Diagnostics"),
            str(default_path),
            self.tr("Zip Archives (*.zip);;All Files (*)"),
            on_done=self._on_diagnostics_target_picked,
        )

    def _collect_ui_facts(self) -> dict[str, str]:
        """Read the display and appearance facts the bundle cannot read itself.

        Screens, scaling and the active theme are Qt state, and the bundle
        writer runs off the GUI thread on a module that never imports Qt. So
        they are read here, on the GUI thread, and handed over as plain strings.

        The reports these answer arrive as "the window is unusable" with a
        screenshot: a fractional device pixel ratio, a second monitor at a
        different DPI, or a QT_SCALE_FACTOR left in the environment.
        """
        facts: dict[str, str] = {}
        screens = QGuiApplication.screens()
        facts["screen_count"] = str(len(screens))
        for index, screen in enumerate(screens):
            geometry = screen.geometry()
            facts[f"screen.{index}"] = (
                f"name={screen.name()} "
                f"geometry={geometry.width()}x{geometry.height()}+{geometry.x()}+{geometry.y()} "
                f"dpr={screen.devicePixelRatio()} dpi={screen.logicalDotsPerInch()}"
            )
        facts["qt_scale_factor"] = os.environ.get("QT_SCALE_FACTOR", "-")
        facts["theme"] = Theme.get_current_mode()
        facts["ui_language"] = self.config.ui_language
        facts["ui_zoom"] = str(self.config.ui_zoom)
        return facts

    def _on_diagnostics_target_picked(self, path_str: str) -> None:
        """Snapshot GUI-owned state, then collect and write on a worker.

        Guards the flag here rather than before the picker: a cancelled picker
        never calls back, so an early set would strand both entry points
        disabled. Two menu invocations can therefore open two pickers, and this
        is what keeps the second one from starting a concurrent export.
        """
        if not path_str or self._diagnostics_export_running:
            return

        target = Path(path_str)
        config = self.config
        health_report = self._health_report
        platform_name = QGuiApplication.platformName()
        ui_facts = self._collect_ui_facts()

        def work() -> BundleResult:
            snapshot = collect_environment(config, platform_name=platform_name)
            rows = []
            for key in HEALTH_KEYS:
                check = health_report.get(key)
                rows.append((check.key, check.state, check.detail, check.checked_at))
            return write_diagnostics_bundle(
                target,
                config=config,
                snapshot=snapshot,
                health_lines=format_health_lines(rows),
                ui_facts=ui_facts,
            )

        self._diagnostics_export_running = True
        self.export_diagnostics_action.setEnabled(False)
        if self._system_health_window is not None:
            self._system_health_window.set_export_enabled(False)
        run_off_thread(
            self,
            work,
            self._on_diagnostics_done,
            self._on_diagnostics_error,
            on_finished=self._on_diagnostics_finished,
        )

    def _on_diagnostics_done(self, result: object) -> None:
        """Report a completed bundle without exposing its absolute path."""
        bundle = cast(BundleResult, result)
        banner = self.issue_banner()
        if banner is not None:
            issue = banner.current_issue()
            if issue is not None and issue.action_id == "diagnostics.export-retry":
                self.clear_screen_issue()
        self.status_bar.set_operation(
            tr_format(self.tr("Diagnostics written to %1"), bundle.path.name),
            "info",
        )

    def _on_diagnostics_error(self, message: str) -> None:
        """Keep a recoverable export failure on the main screen."""
        self.show_screen_issue(
            ScreenIssue(
                summary=self.tr("Diagnostics could not be exported."),
                details=message,
                action_id="diagnostics.export-retry",
                action_text=self.tr("Retry"),
            ),
            action=self._export_diagnostics,
        )

    def _on_diagnostics_finished(self) -> None:
        """Restore every diagnostics entry point after either outcome."""
        self._diagnostics_export_running = False
        self.export_diagnostics_action.setEnabled(True)
        if self._system_health_window is not None:
            self._system_health_window.set_export_enabled(True)

    def _create_desktop_shortcut(self) -> None:
        """Create a desktop shortcut via ShortcutService and report the result."""
        self._run_shortcut_work(show_result=True, skip_if_exists=False, include_start_menu=False)

    def _maybe_create_shortcut_on_first_run(self) -> None:
        """Auto-create a desktop shortcut on first launch; persist the flag."""
        if sys.platform == "win32" and frozen_state()[0]:
            if not self.config.first_run_shortcut_done:
                try:
                    self.update_config(replace(self.config, first_run_shortcut_done=True))
                except Exception:
                    logger.exception("Could not persist desktop shortcut attempt state")
            return
        self._run_shortcut_work(show_result=False, skip_if_exists=True, include_start_menu=True)

    def _run_shortcut_work(
        self,
        *,
        show_result: bool,
        skip_if_exists: bool,
        include_start_menu: bool,
    ) -> None:
        if self._shortcut_work_in_flight:
            return
        self._shortcut_work_in_flight = True

        def work() -> ShortcutResult | None:
            if sys.platform == "win32":
                return ShortcutService.create_shortcut(
                    skip_if_exists=skip_if_exists,
                    include_start_menu=include_start_menu,
                )
            if skip_if_exists and ShortcutService.shortcut_exists():
                return None
            return ShortcutService.create_shortcut()

        def finish_attempt() -> None:
            self._shortcut_work_in_flight = False
            if not self.config.first_run_shortcut_done:
                try:
                    self.update_config(replace(self.config, first_run_shortcut_done=True))
                except Exception:
                    logger.exception("Could not persist desktop shortcut attempt state")

        def on_done(value: object) -> None:
            finish_attempt()
            if isinstance(value, ShortcutResult) and value.messages:
                # The executable/icon/.desktop paths the modal no longer shows.
                logger.info("Desktop shortcut: %s", " | ".join(value.messages))
            if not show_result or value is None:
                return
            if not isinstance(value, ShortcutResult):
                self._report_shortcut_failure("")
                return
            if value.success:
                # One sentence, not four absolute paths (rule 5).
                QMessageBox.information(
                    self, self.tr("Desktop Shortcut"), value.summary or self.tr("Shortcut created.")
                )
            else:
                self._report_shortcut_failure(value.error or "")

        def on_error(message: str) -> None:
            finish_attempt()
            logger.warning("Desktop shortcut attempt failed: %s", message)
            if show_result:
                self._report_shortcut_failure(message)

        try:
            run_off_thread(self, work, on_done, on_error, on_finished=finish_attempt)
        except Exception as exc:
            on_error(str(exc))

    def _download_recommended_resources(self) -> None:
        """Tools-menu handler: the whole recommended set for the mining language."""
        self._start_recommended_download(self._recommended_specs())

    def _recommended_specs(self) -> list[ResourceSpec]:
        """The mining language's catalogue, minus the other regional variety."""
        return specs_for_variant(get_profile(config_language(self.config)).catalog, self.config.script_variant)

    def download_resource_family(self, kind: str) -> None:
        """C09: an empty Dictionaries / Frequency / Pitch Accent page downloads its own family only.

        Same activation and mutation handshakes as the Tools run; a kind the
        catalogue does not have starts nothing (the page shows no button then).
        """
        specs = [spec for spec in self._recommended_specs() if spec.kind == kind]
        if specs:
            self._start_recommended_download(specs, kind)

    def _start_recommended_download(self, specs: Sequence[ResourceSpec], kind: str | None = None) -> None:
        """Start the background recommended-resource run for ``specs``.

        ``kind`` is the family ("dict" / "freq" / "pitch") when ``specs`` is one
        family, else ``None``; only it reaches the contention banner's Retry.

        Mining stays usable while several hundred megabytes transfer. Settings'
        dictionary mutation token stays held through native worker finish so the
        root cannot move under the captured import paths. The same-slot startup
        migration is stopped first.

        The specs come from the mining language's own profile catalog, which is
        the language the run stamps every index it writes with.
        """
        from anki_miner.gui.widgets.dialogs.resource_download_dialog import start_resource_download

        if not self.prepare_dictionary_mutation():
            return
        self.background_tasks.cancel_jmdict_migration()
        session = start_resource_download(
            self,
            self.config,
            activate=self._activate_downloaded_resources,
            release_resources=self.release_dictionary_resources,
            acquire_mutation=self._acquire_resource_download_mutation,
            blocked=lambda message: self._show_resource_download_blocked(message, kind),
            task_registry=self.task_registry,
            adopt_worker=self.background_tasks.adopt_resource_download_worker,
            specs=specs,
        )
        if session is not None:
            # Retained here, not Qt-parented: the session outlives its window.
            self._resource_download_session = session
            self._clear_resource_download_issue()

    def update_resources_now(self) -> None:
        """Tools menu / Settings → Dictionaries: check now and install every newer revision.

        A resource run already live (the hidden weekly update, or a catalog
        download) is shown instead; a fresh check would only wait on the
        network to reach the same busy session.
        """
        from anki_miner.gui.widgets.dialogs.resource_download_dialog import TASK_ID

        snapshot = self.task_registry.snapshot(TASK_ID)
        if snapshot is not None and snapshot.is_running:
            self.task_registry.request_reveal(TASK_ID)
            return
        self._start_resource_update_check(manual=True)

    def _maybe_auto_update_resources(self) -> None:
        """The weekly automatic update, started when prewarm finishes.

        Skipped while the startup JMdict migration runs: the catalog download
        path cancels that migration, and an automatic run never may.
        """
        from anki_miner.gui.utils.runtime_state import resource_update_stamp
        from anki_miner.services.resource_updates import update_check_due

        if not self.config.auto_update_dictionaries or self.is_shutting_down():
            return
        if self.background_tasks.jmdict_migration_running():
            return
        if not update_check_due(resource_update_stamp()):
            return
        self._start_resource_update_check(manual=False)

    def _start_resource_update_check(self, *, manual: bool) -> None:
        """Ask every updatable resource's publisher, off the GUI thread.

        A manual ask during the automatic check joins it: the answer is then
        reported as if it had been asked for.
        """
        from anki_miner.services.resource_updates import check_for_updates, updatable_resources

        if manual:
            self.status_bar.set_operation(self.tr("Checking for dictionary updates…"), "info", transient=False)
        if self._resource_update_checking:
            self._resource_update_check_manual = self._resource_update_check_manual or manual
            return
        self._resource_update_checking = True
        self._resource_update_check_manual = manual
        checked = self.config

        def work(cancelled: Callable[[], bool]) -> object:
            return check_for_updates(updatable_resources(checked), cancelled=cancelled)

        def on_done(result: object) -> None:
            self._on_resource_update_check(result, checked=checked, manual=self._resource_update_check_manual)

        def on_error(message: str) -> None:
            logger.warning("Dictionary update check failed: %s", message)
            if self._resource_update_check_manual:
                self.status_bar.set_operation(
                    tr_format(self.tr("Could not check for dictionary updates: %1"), message), "error"
                )

        def on_finished() -> None:
            self._resource_update_checking = False

        try:
            run_off_thread(self, work, on_done, on_error, pass_cancel_check=True, on_finished=on_finished)
        except Exception:
            self._resource_update_checking = False
            raise

    def _on_resource_update_check(self, result: object, *, checked: AnkiMinerConfig, manual: bool) -> None:
        """Install what is newer and still applies; otherwise stamp the week and answer a manual ask."""
        from anki_miner.gui.utils.runtime_state import resource_update_stamp
        from anki_miner.services.resource_updates import UpdateCheck, mark_update_checked, updates_still_valid

        if not isinstance(result, UpdateCheck):
            return
        if result.updates:
            # The language, a root or a chain may have changed during the check.
            updates = updates_still_valid(result.updates, checked=checked, live=self.config)
            if updates:
                if manual:
                    self.status_bar.set_operation(self.tr("Downloading dictionary updates…"), "info")
                self._start_resource_update([update.to_spec() for update in updates], manual=manual)
            elif manual:
                self.status_bar.set_operation(
                    self.tr("Your dictionaries changed during the check. Try again."), "warning"
                )
            return
        if result.reached:
            mark_update_checked(resource_update_stamp())
        if not manual:
            return
        if result.checked == 0:
            self.status_bar.set_operation(self.tr("None of your dictionaries publish updates."), "info")
        elif not result.reached:
            self.status_bar.set_operation(
                (
                    self.tr("Could not check for dictionary updates. Check your internet connection.")
                    if result.offline
                    else self.tr("Could not check for dictionary updates. Try again later.")
                ),
                "error",
            )
        elif len(result.failures) == 1:
            failed = result.failures[0][0]
            self.status_bar.set_operation(
                tr_format(self.tr("Could not check %1. The others are up to date."), failed.title or failed.slot_id),
                "warning",
            )
        elif result.failures:
            self.status_bar.set_operation(
                tr_format(self.tr("Could not check %1 dictionaries. The others are up to date."), len(result.failures)),
                "warning",
            )
        else:
            self.status_bar.set_operation(self.tr("Dictionaries are up to date."), "success")

    def _start_resource_update(self, specs: Sequence[ResourceSpec], *, manual: bool) -> None:
        """Install update specs through the catalog session, keeping every chain as it is.

        Unlike _start_recommended_download it never cancels the JMdict
        migration and activates without reordering. An automatic run that
        cannot start shows nothing and tries again next launch; it also waits
        for any resource run already live rather than revealing it.
        """
        from anki_miner.gui.widgets.dialogs.resource_download_dialog import TASK_ID, start_resource_download

        if not specs:
            return
        if self.background_tasks.jmdict_migration_running():
            if manual:
                self.show_screen_issue(
                    ScreenIssue(summary=self.tr("Wait for the startup dictionary setup to finish, then try again."))
                )
            return
        if not manual:
            snapshot = self.task_registry.snapshot(TASK_ID)
            if snapshot is not None and snapshot.is_running:
                return

        def blocked(message: str) -> None:
            if manual:
                self.show_screen_issue(
                    ScreenIssue(summary=message, action_id="resource-update.retry", action_text=self.tr("Retry")),
                    action=self.update_resources_now,
                )
            else:
                logger.info("Automatic dictionary update did not start: %s", message)

        session = start_resource_download(
            self,
            self.config,
            activate=self._activate_resource_update,
            release_resources=self.release_dictionary_resources,
            acquire_mutation=self._acquire_resource_download_mutation,
            blocked=blocked,
            task_registry=self.task_registry,
            adopt_worker=self.background_tasks.adopt_resource_download_worker,
            specs=specs,
            show_window=manual,
            # Hidden when automatic, but a task-strip click or a Download /
            # Update click while it runs opens its window instead of nothing.
            window_on_reveal=True,
            title=self.tr("Dictionary updates"),
        )
        if session is None:
            return
        # Retained here, not Qt-parented: the session outlives its window.
        self._resource_download_session = session
        session.finished.connect(lambda outcome: self._on_resource_update_finished(outcome, manual=manual))
        self._clear_resource_download_issue("resource-update.retry")

    def _activate_resource_update(self, summary: object) -> "AnkiMinerConfig | None":
        """Make in-place updates live: the chains stay as they are, and the Settings rows repaint."""
        from anki_miner.gui.utils.resource_setup import apply_update_summary

        return self._activate_downloaded_resources(summary, apply=apply_update_summary)

    def _repaint_resource_chains(self) -> None:
        """Rescan the Settings resource lists after something outside them installed an index."""
        settings_idx = self._settings_tab_index()
        if settings_idx < 0:
            return
        adopt = getattr(self.tabs.widget(settings_idx), "adopt_rebuilt_indexes", None)
        if callable(adopt):
            adopt()

    def _on_resource_update_finished(self, outcome: object, *, manual: bool) -> None:
        """Stamp the week once the run ran its course; name what installed when nobody was watching.

        A cancelled or blocked run (indexed resources were busy) retries next
        launch. A run whose items failed on their own is stamped, so a release
        that keeps failing is retried weekly, not re-downloaded every launch.
        """
        from anki_miner.gui.utils.runtime_state import resource_update_stamp
        from anki_miner.gui.widgets.dialogs.resource_download_dialog import ResourceDownloadOutcome
        from anki_miner.services.resource_updates import mark_update_checked

        if not isinstance(outcome, ResourceDownloadOutcome):
            return
        summary = outcome.summary
        if summary.cancelled or summary.blocked or not summary.results:
            return
        mark_update_checked(resource_update_stamp())
        if not manual and summary.succeeded and outcome.activated:
            names = ", ".join(result.display_name for result in summary.succeeded)
            self.status_bar.set_operation(tr_format(self.tr("Dictionaries updated: %1"), names), "success")

    def _show_resource_download_blocked(self, message: str, kind: str | None = None) -> None:
        """Keep recoverable resource contention on the main issue surface.

        Retry re-runs the same family (C09): a family download started from an
        empty settings page retries that family, not the whole catalogue. Only
        the kind is carried, never the specs, so Retry re-reads the catalogue of
        the mining language that is live when the user clicks it.
        """

        def retry() -> None:
            if kind is None:
                self._download_recommended_resources()
            else:
                self.download_resource_family(kind)

        self.show_screen_issue(
            ScreenIssue(
                summary=message,
                action_id="resource-download.retry",
                action_text=self.tr("Retry"),
            ),
            action=retry,
        )

    def _clear_resource_download_issue(self, action_id: str = "resource-download.retry") -> None:
        """Clear only contention reported by a resource run with ``action_id``."""
        banner = self.issue_banner()
        if banner is not None:
            issue = banner.current_issue()
            if issue is not None and issue.action_id == action_id:
                self.clear_screen_issue()

    def _clear_validation_issue(self) -> None:
        """Clear only an issue a validation sweep raised: its failure or its error.

        A passing sweep proves AnkiConnect, ffmpeg, the deck, the note type, the
        fields and the mining language's engine. Banners it did not raise stay:
        the boot-time language-pack notice, a failed export.
        """
        banner = self.issue_banner()
        if banner is not None:
            issue = banner.current_issue()
            if issue is not None and issue.action_id in {"settings.open", "validation.retry"}:
                self.clear_screen_issue()

    def _activate_downloaded_resources(
        self, summary: object, *, apply: Callable[..., AnkiMinerConfig] | None = None
    ) -> "AnkiMinerConfig | None":
        """Switch downloaded resources on, or refuse without claiming success.

        Committing pending Settings is step 0 and aborts activation when it
        fails. It has to be: the download now runs in the background, so the
        user can have edited Settings while it did, and computing the new config
        from the base captured when the download started would silently revert
        that edit. The guard commits first, then this reads the *live*
        ``self.config``.

        ``apply`` defaults to ``apply_download_summary``; an update run passes
        ``apply_update_summary``.
        """
        from anki_miner.gui.utils.resource_setup import apply_download_summary

        apply_summary = apply if apply is not None else apply_download_summary
        from anki_miner.gui.workers.resource_download_worker import ResourceDownloadSummary

        if not isinstance(summary, ResourceDownloadSummary) or not summary.succeeded:
            return None
        with self._dictionary_mutation_guard("resource-download") as ready:
            if not ready:
                return None
            # update_config (not from_settings) propagates via config_refreshed
            # to all tabs incl. Settings, and persists.
            try:
                new_config = apply_summary(self.config, summary)
            except ValueError as error:
                self.show_screen_issue(
                    ScreenIssue(
                        summary=self.tr(
                            "Downloaded resources were left inactive because their storage folder changed."
                        ),
                        details=str(error),
                        action_id="settings.dictionaries",
                        action_text=self.tr("Open Settings"),
                    ),
                    action=self._open_settings,
                )
                return None
            self.update_config(new_config)
            self._repaint_resource_chains()
            self._clear_resource_download_issue()
            return new_config

    def _run_capability_browser_tool(self) -> None:
        """Menu-bar handler: open the Usage Guide browser.

        The dialog drives navigation through :meth:`reveal_capability`; it does
        not modify config, so there is nothing to apply on return.
        """
        from anki_miner.gui.widgets.dialogs.capability_browser import run_capability_browser

        run_capability_browser(self, self, get_profile(config_language(self.config)).capabilities)

    def _run_setup_wizard_tool(self, *, start_page: str | None = None) -> None:
        """Tools-menu handler: re-run the guided setup wizard (re-runnable).

        Unlike the first-run offer, this NEVER touches ``first_run_setup_done`` —
        it just applies the wizard's returned config via ``update_config`` so
        deck/note-type/fields/resources propagate and services rebuild.
        ``start_page`` opens the wizard on one page (System Health's AnkiConnect
        Fix passes "anki", B09).
        """
        from anki_miner.gui.widgets.dialogs.setup_wizard import run_setup_wizard

        with self._dictionary_mutation_guard("setup-wizard") as ready:
            if not ready:
                return
            # Wizard's Resources page can download into the JMdict migration slot.
            self.background_tasks.cancel_jmdict_migration()
            outcome = (
                run_setup_wizard(self, self.config)
                if start_page is None
                else run_setup_wizard(self, self.config, start_page=start_page)
            )
            self._commit_setup_wizard_outcome(outcome, first_run_offer=False)
        self._recheck_after_setup_wizard()

    def _recheck_after_setup_wizard(self) -> None:
        """Check the setup the wizard left, once any check begun before it has ended."""
        if self.is_shutting_down():
            return
        worker = self.background_tasks.validation_worker
        if still_running(worker):
            assert worker is not None
            worker.finished.connect(self._recheck_after_setup_wizard)
            return
        self._run_validation()

    def _open_setup_wizard_at(self, page: str) -> None:
        """System Health's AnkiConnect Fix: the setup wizard, on its Anki page (B09)."""
        self._run_setup_wizard_tool(start_page=page)

    def _commit_setup_wizard_outcome(
        self,
        outcome: "SetupWizardOutcome",
        *,
        first_run_offer: bool,
    ) -> None:
        """Merge live one-way flags, persist one wizard outcome, then act on it."""
        from anki_miner.gui.capabilities import CapabilityTarget

        live_config = self.config
        setup_done = (
            live_config.first_run_setup_done or outcome.consumes_first_run_offer
            if first_run_offer
            else live_config.first_run_setup_done
        )
        merged = replace(
            outcome.config,
            first_run_shortcut_done=(live_config.first_run_shortcut_done or outcome.config.first_run_shortcut_done),
            first_run_setup_done=setup_done,
        )
        self.update_config(merged)
        # Its Resources page may have installed dictionaries and sources.
        self._repaint_resource_chains()
        # A language the wizard changed is as durable as one the Settings
        # selector changed and owes the same: evict the outgoing tagger,
        # prewarm the incoming one, re-point the surfaces. Not the guarded
        # request_language_change - its busy checks and queue prompt are things
        # a wizard cannot answer mid-flow. Nothing to flush either: the offer
        # runs before anything can be queued. The first-visit deck checklist is
        # how the other languages' decks stay out of the new language's
        # known-words scan, and it belongs here, after the wizard has closed.
        if merged.language != live_config.language:
            from anki_miner.gui.controllers import language_switch

            language_switch.commit_language_change(self, live_config, flush=False, first_visit=True)
        # Strictly after the commit: the screen the user lands on rebuilds from
        # the config, and taking them there first would show them the setup they
        # just replaced - or the language they just left.
        if outcome.open_video_mining:
            self.reveal_capability(CapabilityTarget("video", "single"))

    def _maybe_offer_first_run_setup(self) -> None:
        """Offer guided setup and consume the offer only on finish or Skip.

        Broadened (Task 3): the wizard is offered whenever the run hasn't been
        completed (``not first_run_setup_done``) — no longer gated on freq/pitch
        file presence, since the wizard's Resources step covers those. The
        wizard's returned partial config is always persisted. Dismissal leaves
        the offer unconsumed; failures are logged and re-offered next launch.

        Optional startup work is deferred behind this and released on *every*
        exit — including a mutation refusal and an exception — so an interrupted
        first run leaves the app in a normal booted state rather than one with
        no validation, no update check and no migration until the next launch.
        """
        from anki_miner.gui.widgets.dialogs.setup_wizard import run_setup_wizard

        # Re-entrancy / idempotency guard: never run twice, and never re-enter if
        # the 0ms timer fires inside a nested modal loop. Set before any work so a
        # re-entrant fire during the wizard's exec() bails out immediately.
        if self._first_run_setup_handled:
            return
        self._first_run_setup_handled = True

        try:
            with self._dictionary_mutation_guard("first-run-setup-wizard") as ready:
                if not ready:
                    self._first_run_setup_handled = False
                    return
                # No cancel_jmdict_migration here any more: boot no longer starts
                # the migration before this offer, which is the point of the
                # deferral. The re-runnable Tools entry still cancels, because
                # there a migration really can be in flight.
                try:
                    outcome = run_setup_wizard(self, self.config, offer_mining_language=True)
                except Exception:
                    logger.exception("Setup wizard failed")
                    return
                self._commit_setup_wizard_outcome(outcome, first_run_offer=True)
        finally:
            self._start_post_setup_boot_once()

    def _maybe_prompt_stale_resources(self) -> None:
        """Dispatch the schema-staleness scan off-thread; prompt in the callback (4.0).

        The probe builds fresh registries and reads every enabled slot's index
        sidecar (per-slot SQLite) across all four indexed families, so it runs
        on a worker thread via ``run_off_thread`` rather than blocking the GUI
        during startup. The prompt is shown from ``_on_stale_resources_scanned``
        on the GUI thread. The ``QTimer.singleShot`` startup deferral is
        unchanged. Prewarm starts from this scan's continuation rather than
        beside it, so every early return here has to start it instead.
        """
        if self._stale_resource_prompt_handled:
            self._start_prewarm()
            return
        from anki_miner.services.audio_packs.registry import stale_enabled_audio_packs
        from anki_miner.services.dictionary.registry import stale_enabled_dicts
        from anki_miner.services.frequency.registry import stale_enabled_freq_sources
        from anki_miner.services.pitch_accent.registry import stale_enabled_pitch_sources

        config = self.config

        def _scan() -> dict[str, list[tuple[str, str]]]:
            # (id, display name) pairs rather than the metas themselves: the
            # prompt needs the name for its body and the id for the repair, and
            # shipping whole dataclasses across the thread hop would tempt
            # callers into reading a snapshot the repair immediately invalidates.
            return {
                "dictionary": [(m.dict_id, m.source_name) for m in stale_enabled_dicts(config)],
                "frequency": [(m.source_id, m.source_name) for m in stale_enabled_freq_sources(config)],
                "pitch": [(m.source_id, m.source_name) for m in stale_enabled_pitch_sources(config)],
                "audio": [(m.pack_id, m.source) for m in stale_enabled_audio_packs(config)],
            }

        run_off_thread(self, _scan, self._on_stale_resources_scanned, self._on_stale_scan_failed)

    def _on_stale_scan_failed(self, message: str) -> None:
        """A scan that could not run reports nothing — and must not strand prewarm."""
        logger.warning("Stale-resource scan failed: %s", message)
        self._start_prewarm()

    def _on_stale_resources_scanned(self, result: object) -> None:
        """GUI-thread continuation: offer one-click repair for every stale family.

        Detection reuses each registry's ``stale_enabled`` seam (per-slot
        ``schema_ok``), not a new scanner. A stale *dictionary* means mining
        drops every word for lack of a definition; a stale *frequency* source
        means cards lose their rank and the rank cutoff silently stops
        filtering; a stale *pitch* source means the pitch field goes blank; a
        stale *audio pack* drops out of the expression-audio chain. All are
        silent and all are fixed by reimporting, so they share one prompt
        rather than queueing a dialog each.

        All four families gate a run; see services/resource_staleness.py.

        Only present-but-stale slots reach here. A family the user never
        configured contributes nothing, which is what keeps frequency, pitch
        and audio optional. "Later" leaves mining gated by the per-run
        pre-checks; the prompt re-offers next launch.

        Also the gate prewarm waits behind: every arm that ends without a repair
        in flight starts it, and the repair chain starts it once it drains.
        """
        if self._stale_resource_prompt_handled:
            self._start_prewarm()
            return
        stale = result if isinstance(result, dict) else {}
        families = [(kind, entries) for kind, entries in stale.items() if entries]
        if not families:
            self._start_prewarm()
            return
        # Set before exec() so a re-entrant 0ms fire inside the modal loop bails.
        self._stale_resource_prompt_handled = True

        headers = {
            "dictionary": self.tr("Dictionaries:"),
            "frequency": self.tr("Frequency sources:"),
            "pitch": self.tr("Pitch accent sources:"),
            "audio": self.tr("Audio packs:"),
        }
        blocks = []
        for kind, entries in families:
            listed = "\n".join(f"  • {name}" for _source_id, name in entries)
            blocks.append(f"{headers[kind]}\n{listed}" if len(families) > 1 else listed)
        body = (
            self.tr("These resources need re-importing after an app upgrade (their index format changed):")
            + "\n\n"
            + "\n\n".join(blocks)
        )
        body += "\n\n" + self.tr("Mining is blocked until you do.")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(self.tr("Resources need re-importing"))
        box.setText(body)
        # Named rather than Yes/No: this button runs every stale family's
        # Reimport All, one batch after another, and "Yes" does not say that —
        # it left the dialog spelling the action out in its own last sentence.
        reimport = box.addButton(self.tr("Reimport All"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(self.tr("Later"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(reimport)
        box.exec()
        if box.clickedButton() is not reimport:
            self._start_prewarm()
            return
        self.ensure_tab("settings")
        idx = self._settings_tab_index()
        if idx < 0:
            self._start_prewarm()
            return
        self.tabs.setCurrentIndex(idx)
        settings_widget = self.tabs.widget(idx)
        trigger = getattr(settings_widget, "trigger_reimport_all", None)
        if not callable(trigger):
            self._start_prewarm()
            return

        # One family at a time, each starting when the previous one's batch
        # reports done. Firing them together would put an ApplicationModal
        # progress dialog per family on screen at once.
        pending = list(families)

        def _run_next() -> None:
            if not pending:
                # Every family is done; the rebuilt chain is the one worth
                # warming, and nothing is holding the indexes any more.
                self._start_prewarm()
                return
            kind, entries = pending.pop(0)
            trigger(frozenset(i for i, _name in entries), kind=kind, on_complete=_run_next)

        _run_next()

    def _show_about(self) -> None:
        """Show the About dialog with the keys bound right now."""
        from anki_miner.gui.widgets.dialogs.about_dialog import AboutDialog

        AboutDialog(__version__, about_rows(resolve_bindings(self.config.key_bindings)), self).exec()

    def _connect_presenter_signals(self) -> None:
        """Connect presenter signals to UI update slots."""
        self.presenter.info_signal.connect(self._on_info_message)
        self.presenter.success_signal.connect(self._on_success_message)
        self.presenter.warning_signal.connect(self._on_warning_message)
        self.presenter.error_signal.connect(self._on_error_message)
        self.presenter.validation_result_signal.connect(self._on_validation_result)
        self.presenter.processing_result_signal.connect(self._on_processing_result)
        self.presenter.run_details_signal.connect(self._on_run_details)

    def _on_info_message(self, message: str) -> None:
        """Handle info message from presenter.

        Args:
            message: Info message to display
        """
        self.status_bar.set_operation(message, "info")

    def _on_success_message(self, message: str) -> None:
        """Handle success message from presenter.

        Args:
            message: Success message to display
        """
        self.status_bar.set_operation(message, "success")

    def _on_warning_message(self, message: str) -> None:
        """Handle warning message from presenter.

        Args:
            message: Warning message to display
        """
        self.status_bar.set_operation(message, "warning")

    def _on_error_message(self, message: str) -> None:
        """Handle error message from presenter.

        Args:
            message: Error message to display
        """
        self.status_bar.set_operation(message, "error")

    def _on_validation_result(self, result: ValidationResult) -> None:
        """Handle validation result from presenter.

        Args:
            result: Validation result to display
        """
        silent = self._validation_silent
        self._validation_silent = False

        if silent:
            if not result.issues:
                logger.info("Startup validation completed: issues=0")
            else:
                errors = result.get_errors()
                warnings = result.get_warnings()
                component_counts = Counter(issue.component for issue in result.issues)
                # Severity drives the level: a missing optional tool (alass,
                # yt-dlp) must not read like AnkiConnect being down. This used
                # to be an unconditional WARNING, so the two were indistinguishable.
                logger.log(
                    logging.ERROR if errors else logging.WARNING,
                    "Startup validation completed: issues=%d errors=%d warnings=%d components=%s",
                    len(result.issues),
                    len(errors),
                    len(warnings),
                    ",".join(f"{name}={count}" for name, count in sorted(component_counts.items())),
                )

        # Update system status indicators
        ankiconnect_ok = all(issue.component != "AnkiConnect" for issue in result.issues)
        ffmpeg_ok = all(issue.component != "ffmpeg" for issue in result.issues)
        self.status_bar.set_system_status(ankiconnect_ok, ffmpeg_ok)
        # The timestamp is taken here, on the GUI thread, when the answer
        # actually reached the user — not inside the worker, where it would age
        # by however long the result queued.
        self._publish_health(self._health_report.with_validation(result, datetime.now()))

        # Route the yt-dlp verdict into Settings → YouTube. Validation is the single
        # producer here on purpose: it already ran `yt-dlp --version` off the GUI
        # thread, so the panel never has to spawn a subprocess on a load path (which
        # the repo's GUI-thread tripwire forbids).
        self._set_ytdlp_status_from_validation(result)

        # Drive the Settings → Anki connection badge so the Anki panel's Refresh
        # (which also reloads the deck and note-type lists) produces visible
        # feedback (T-53, C03). The badge otherwise sticks at
        # "Checking connection..." forever — set_connection_status had no
        # callers. Use the authoritative result.ankiconnect_ok flag.
        self._set_anki_connection_badge("connected" if result.ankiconnect_ok else "disconnected")

        # The launch-time check found Anki closed and the user asked for Anki to
        # be opened. A check the user started (silent is False) never opens it;
        # the opener itself allows one launch per run.
        if silent and not result.ankiconnect_ok and self.config.auto_open_anki:
            self._anki_auto_opener.open()

        # Anki answered, so any screen still showing "could not load decks" was
        # asking a closed Anki and can now be told to ask again. Emitted on
        # every reachable sweep rather than on a down→up edge: the consumers are
        # guarded on their own lists being empty, so a healthy screen no-ops and
        # there is no edge state to keep in sync here.
        if result.ankiconnect_ok:
            self.anki_reachable.emit()

        if result.all_passed:
            self.status_bar.set_operation(self.tr("All system checks passed"), "success")
            self._clear_validation_issue()
        elif not silent:
            # A wall of "- component: message" lines was the whole modal. The
            # sentence says what happened; the component list is the diagnostic
            # and goes behind Details (D24).
            issues_text = "\n".join([f"- {issue.component}: {issue.message}" for issue in result.issues])
            self.show_screen_issue(
                ScreenIssue(
                    summary=self.tr("Some system checks need attention."),
                    details=issues_text,
                    action_id="settings.open",
                    action_text=self.tr("Open Settings"),
                ),
                action=self._open_settings,
            )

    def _set_anki_connection_badge(self, status: str) -> None:
        """Push an AnkiConnect connection status onto the Settings → Anki badge.

        Locates the Settings tab by capability (same self-healing lookup as
        :meth:`_settings_tab_index`, so it survives tab reorders) and forwards
        to ``AnkiSettingsPanel.set_connection_status``. A no-op when the Settings
        tab or its ``anki_panel`` is absent — e.g. mid-teardown or in tests that
        build a bare window — so validation never crashes for want of a badge.
        Kept for replay while Settings is not built yet.

        Args:
            status: one of "connected", "disconnected", "checking", "unknown".
        """
        self._push_settings_status("anki_badge", status)

    def _set_ytdlp_status_from_validation(self, result: object) -> None:
        """Push the yt-dlp validation verdict onto Settings → YouTube.

        Validation is the single producer of this text: it resolves and probes the
        binary off the GUI thread and reports both the version and which tier it came
        from. Having the panel compute it at load time instead would put a
        ``yt-dlp --version`` subprocess on the GUI thread.

        A no-op when the Settings tab is absent (mid-teardown, or a bare window in
        tests), so validation never crashes for want of a status line. Kept for
        replay while Settings is not built yet.
        """
        self._push_settings_status("ytdlp_validation", result)

    def _keep_ytdlp_update_for_settings(self, result: object) -> None:
        """A yt-dlp update result reaches Settings → YouTube through its own
        connection once Settings is built; before that it is kept for replay."""
        index = self._settings_tab_index()
        if index >= 0 and isinstance(self.tabs.widget(index), LazyTabPlaceholder):
            self._settings_replay.append(("ytdlp_update", result))

    def _push_settings_status(self, kind: str, value: object) -> None:
        """Apply one status push to Settings, or keep it until Settings is built."""
        index = self._settings_tab_index()
        if index < 0:
            return
        tab = self.tabs.widget(index)
        if isinstance(tab, LazyTabPlaceholder):
            self._settings_replay.append((kind, value))
        elif tab is not None:
            self._apply_settings_status(tab, kind, value)

    def replay_settings_status(self, tab: QWidget) -> None:
        """Replay, in arrival order, what was pushed while Settings was not built.

        Called by the Settings builder, last, so the built panels show what an
        eager tab would: the connection badge and the yt-dlp line are written
        only by these pushes, never computed by the panels themselves.
        """
        pending, self._settings_replay = self._settings_replay, []
        for kind, value in pending:
            self._apply_settings_status(tab, kind, value)

    @staticmethod
    def _apply_settings_status(tab: QWidget, kind: str, value: object) -> None:
        if kind == "anki_badge":
            panel = getattr(tab, "anki_panel", None)
            if panel is not None:
                panel.set_connection_status(value)
        elif kind == "ytdlp_update":
            from_result = getattr(tab, "set_ytdlp_status_from_result", None)
            if callable(from_result):
                from_result(value)
        elif kind == "ytdlp_validation":
            MainWindow._apply_ytdlp_validation(tab, value)

    @staticmethod
    def _apply_ytdlp_validation(tab: QWidget, result: object) -> None:
        setter = getattr(tab, "set_ytdlp_status", None)
        if setter is None:
            return

        present = getattr(tab, "set_ytdlp_present", None)
        issues = getattr(result, "issues", None) or []
        problems = [issue.message for issue in issues if getattr(issue, "component", "") == "yt-dlp"]
        versions = getattr(result, "tool_versions", None) or {}
        version = versions.get("yt-dlp", "")
        setter(problems[0] if problems else version)
        # An old yt-dlp is an issue with a version: it is there, to be updated.
        if present is not None and YTDLP_BUSY_MESSAGE not in problems:
            present(bool(version))

    def reload_settings_panels(self) -> None:
        """Repaint the Settings tab's panels from the live config.

        ``SettingsTab.update_config`` deliberately SKIPS its reload when an
        incoming diff falls entirely inside its externally-managed allowlist, so
        an unrelated commit cannot destroy unsaved panel edits (OVH-007). A
        settings-profile switch between two profiles that differ only in
        appearance produces exactly that diff, so ``ProfileController`` calls
        this after a durable switch to force the redraw the gate suppressed.

        Same self-healing lookup and same absent-tab tolerance as
        :meth:`_set_anki_connection_badge`.
        """
        idx = self._settings_tab_index()
        if idx < 0:
            return
        reload_panels = getattr(self.tabs.widget(idx), "reload_from_config", None)
        if callable(reload_panels):
            reload_panels(self.config)

    def _on_processing_result(self, result: ProcessingResult) -> None:
        """Count one finished item into the session totals. Nothing more.

        This used to execute a modal ``ResultsDialog`` per result, so a
        twenty-item queue ended in twenty dialogs, each blocking the next until
        it was clicked away (D20). The run's outcome now lands on the screen
        that started it, as an inline receipt; the details surface opens from
        that receipt's **View details**, through :meth:`_on_run_details`.

        Args:
            result: One item's processing result.
        """
        self.status_bar.increment_cards_created(result.cards_created)
        # E09: Analytics has no Refresh button; every finished item makes it stale.
        analytics_index = self._main_tab_index("analytics")
        if analytics_index >= 0:
            mark_stale = getattr(self.tabs.widget(analytics_index), "mark_stale", None)
            if callable(mark_stale):
                mark_stale()

    def _on_run_details(self, result: ProcessingResult) -> None:
        """Open the full details of a finished run, because the user asked.

        Args:
            result: The whole run, aggregated into one result by its receipt.
        """

        from anki_miner.gui.widgets.inline_receipt import InlineReceipt

        originating_receipt = InlineReceipt.current_details_origin()
        originating_run_receipt = originating_receipt.receipt if originating_receipt is not None else None
        # known_words rows have no run identity. The modal dialog blocks new
        # starts; this gate covers mining tasks that were already running.
        mining_task_active = any(
            snapshot.owner.main_tab in {"video", "audiobook", "reading"} for snapshot in self.task_registry.running()
        )

        # Create undo callback. This is the BLOCKING work handed to
        # ResultsDialog, which runs it off the GUI thread (a slow AnkiConnect
        # delete must not freeze the modal dialog) — so it must not touch Qt
        # widgets. The session-counter decrement runs on the GUI thread via the
        # on_undo_committed continuation below.
        def undo_callback(note_ids: list[int]) -> int:
            if self._anki_service is None:
                raise RuntimeError("Anki service is unavailable; check the note-type field mapping.")
            deleted = self._anki_service.delete_notes(note_ids)
            # Revert the session's source='mined' known-words rows so the user
            # can re-mine the same words on the next run (OVH-030). Only the
            # 'mined' rows written by this session are removed — source='user'
            # and source='anki' rows are untouched (Issue #42). Gate on the DB
            # being available, NOT on use_known_words_db: the mining write
            # (episode_processor) records 'mined' rows whenever the DB file
            # exists, regardless of the toggle, so undo must revert under the
            # same condition or it leaves orphaned 'mined' rows that suppress
            # re-mining if the toggle is later enabled (F2). Guard with
            # try/except so a DB failure never crashes the GUI.
            if result.mined_forms:
                try:
                    from anki_miner.gui.utils.service_factory import resolve_known_words_db_path
                    from anki_miner.services.known_word_db import KnownWordDB

                    # The run's own language, not the live one: a receipt
                    # outlives a mining-language switch, and the rows this run
                    # wrote are in that language's DB.
                    run_language = result.mined_forms_language or config_language(self.config)
                    kw_db = KnownWordDB(
                        resolve_known_words_db_path(replace(self.config, language=run_language)),
                        language=run_language,
                    )
                    if kw_db.is_available():
                        kw_db.remove_words(set(result.mined_forms), source="mined")
                except Exception:
                    logger.warning("Undo: could not revert mined words in known_words.db", exc_info=True)
            return deleted

        # Show results dialog with undo support. The dialog runs undo_callback
        # off-thread; on_undo_committed decrements the session counter on the
        # GUI thread once the delete succeeds.
        def on_undo_committed(deleted: int) -> None:
            self.status_bar.increment_cards_created(-deleted)
            if (
                originating_receipt is not None
                and widget_alive(originating_receipt)
                and originating_receipt.receipt is originating_run_receipt
            ):
                originating_receipt.clear()

        dialog = ResultsDialog(
            result,
            self,
            undo_callback=None if mining_task_active else undo_callback,
            on_undo_committed=on_undo_committed,
        )
        dialog.exec()

    def get_config(self) -> AnkiMinerConfig:
        """Get current configuration.

        Returns:
            Current configuration
        """
        return self.config

    def update_config(self, config: AnkiMinerConfig) -> None:
        """Update configuration, save to disk, and propagate to tabs.

        Every path bumps ``config_version`` and emits the post-save committed
        config so in-flight backfill plans stamped with an older version abort.

        Args:
            config: New configuration.
        """
        committed_config = replace(
            config,
            config_version=max(self.config.config_version, config.config_version) + 1,
        )
        try:
            GUIConfigManager.save_config(committed_config)
        except Exception as error:
            raise ConfigCommitError(ConfigCommitResult.pre_save_failure(error)) from error
        self.config = committed_config
        refresh_error: Exception | None = None
        try:
            # Re-key the window-wide shortcuts so a Settings -> Keyboard change
            # is live without a restart.
            self._apply_key_bindings()
            # Rebuild config-bound services so AnkiConnect URL/port edits take
            # effect: validation and the undo-delete AnkiService were frozen to the
            # startup config and would otherwise keep hitting the old endpoint.
            self._build_config_bound_services()
        except Exception as error:
            refresh_error = error
        try:
            self.config_refreshed.emit(committed_config)
        except Exception as error:
            if refresh_error is None:
                refresh_error = error
        if refresh_error is not None:
            raise ConfigCommitError(ConfigCommitResult.post_save_failure(refresh_error)) from refresh_error

    def _build_config_bound_services(self) -> None:
        """(Re)create services bound to the current ``self.config``.

        Called once from ``__init__`` and again from every ``update_config``.
        ``_anki_service`` is the single instance the undo-delete callback in
        ``_on_processing_result`` reuses; ``validation_service`` backs the
        validation worker. Both must reflect the live config so an AnkiConnect
        URL change reaches Undo. The callback dereferences ``self._anki_service``
        lazily, so replacing the attribute here suffices — no stale closure
        captures the old service.
        """
        self.validation_service = ValidationService(self.config)
        # A corrupted anki_fields (missing a required key) makes AnkiService's
        # constructor raise ValueError. This runs inside __init__ and every
        # update_config (a Qt slot), so an unguarded raise is fatal. Guard it —
        # mirror AnkiProbeController — and leave _anki_service None; the Undo
        # callback re-checks for None and surfaces a clear error.
        self._anki_service: AnkiService | None = None
        try:
            self._anki_service = AnkiService(self.config)
        except ValueError as exc:
            logger.warning("Cannot build AnkiService (invalid anki_fields): %s", exc)
            if hasattr(self, "status_bar"):
                self.status_bar.set_operation(
                    self.tr("The Anki field mapping is not usable. Open Settings → Cards & Anki."), "error"
                )

    def release_dictionary_resources(self) -> bool:
        """Ask every tab to release cached dictionary handles.

        Used by the Settings → Remove dictionary flow to drop SQLite handles
        before ``rmtree`` (Issue #30, Win11 file-lock). Returns ``False`` if
        prewarm is running or any tab refused because mining or card backfill
        is using indexed resources, so the caller can surface a clear message
        instead of silently failing.
        """
        if still_running(self.background_tasks.prewarm_worker):
            return False
        for i in range(self.tabs.count()):
            tab = self.tabs.widget(i)
            release = getattr(tab, "release_dictionary_resources", None)
            if callable(release) and not release():
                return False
        return True

    def is_shutting_down(self) -> bool:
        """True once ``closeEvent`` has committed to quitting the application.

        ``QWidget.close()`` reports ``False`` for a close the shutdown policy
        *deferred* as well as for one that was refused: the deferred arm ignores
        the event so Qt keeps the window and its still-running QThreads alive,
        then quits from a poll once the last laggard exits. A caller that reads
        that ``False`` as "the window is staying" undoes work that should still
        happen — the restart-to-apply path (D39b) cancelled its own relaunch
        that way whenever a worker outlived the join grace.
        """
        return self._close_committed

    def closeEvent(self, event) -> None:
        """Handle window close event.

        Delegates the shutdown join policy to the background-task controller:
        every owned and tab-owned worker is joined with a bounded grace, and
        workers that outlive it defer the close (controller hides the window,
        polls, then saves + quits) instead of being abandoned to Qt teardown.

        Args:
            event: Close event
        """
        # First statement in the method: everything below can hide the window,
        # defer, or return, and a close that leaves no trace at all is what
        # made a hung shutdown unreadable. The clock started here is what the
        # immediate arm reports as waited_s.
        close_started_at = time.monotonic()
        log_summary(
            logger,
            "Close requested",
            tabs=self.tabs.count(),
            current=self.tabs.tabText(self.tabs.currentIndex()),
            committed="yes" if self._close_committed else "no",
            health_window="open" if self._system_health_window is not None else "-",
            monitor="open" if self._mini_job_monitor is not None else "-",
            download_window=(
                "open"
                if self._resource_download_session is not None and self._resource_download_session.window is not None
                else "-"
            ),
        )

        # Where the user was, captured BEFORE anything can move or hide the
        # window: background_tasks.shutdown below may hand off to the deferred
        # close path, which hides the window and polls — and a hidden window's
        # geometry is not what the user left behind. One-shot, so a second close
        # attempt during that poll cannot overwrite the good value (D7).
        self._save_session_state()

        # Past this point the application is going, on both arms below: the
        # immediate one accepts the event, and the deferred one ignores it only
        # to keep the running QThreads alive until the poll quits. Callers that
        # asked for the close need to be able to tell those two apart from a
        # genuine refusal — see is_shutting_down.
        self._close_committed = True

        # Claim the one-time optional-boot slot before anything is joined. A
        # first-run wizard can still be open when the app is asked to quit, and
        # its exit path would otherwise start a validation, an update check and
        # a migration into a window that is already shutting down.
        self._post_setup_boot_started = True

        # System Health is a top-level window of its own, so Qt counts it when
        # deciding whether the last window has closed: left open, it keeps the
        # application alive after the main window is gone, showing readiness
        # facts for an app that is no longer running.
        if self._system_health_window is not None:
            self._system_health_window.close()

        # The monitor declines WA_QuitOnClose, so it cannot hold the application
        # open — but a window reporting on a run that is being torn down should
        # not be left on screen while the workers are joined.
        if self._mini_job_monitor is not None:
            self._mini_job_monitor.close()

        # Same reasoning as the monitor above: the download window also
        # declines WA_QuitOnClose, but left open it still reports on a run
        # whose app is going away. Its own worker is cancelled+joined by
        # background_tasks.shutdown below — closing here is Hide, not Cancel,
        # for a live run, which is exactly what a torn-down app needs.
        session = self._resource_download_session
        if session is not None and session.window is not None:
            session.window.close()

        # File pickers are non-blocking now (gui/utils/file_dialogs), so one can
        # still be on screen here. It declines WA_QuitOnClose like the monitor
        # above, but its continuation would land in an application whose panels
        # and workers are about to be torn down — cancel outright, callback and
        # all.
        file_dialogs.cancel_all_pickers()

        # Flush a pending Settings auto-save FIRST. Ordering is load-bearing:
        # background_tasks.shutdown below fans out to SettingsTab.shutdown,
        # which stops debounce scheduling and begins worker teardown; persist
        # edits while the Settings tab is still fully active.
        # The deferred-close path also returns before the save_config at the
        # bottom, so this is the only spot both close paths pass through.
        # Committing routes through config_changed → update_config, which
        # writes gui_config.json and refreshes self.config for both the
        # immediate save below and the deferred _poll_deferred_close save.
        settings_idx = self._settings_tab_index()
        if settings_idx >= 0:
            flush = getattr(self.tabs.widget(settings_idx), "flush_pending_settings", None)
            if callable(flush):
                flush()
        # Same for a number on a work screen that has not settled yet.
        for screen in self.findChildren(QWidget):
            if isinstance(screen, RunOptionsMixin):
                screen.flush_run_options()

        # Stop the main-thread stall watchdog so its monitor thread and
        # heartbeat timer don't outlive shutdown. The monitor is daemon=True as
        # a backstop, but stopping it cleanly avoids a stray WARNING if a worker
        # join briefly blocks the GUI thread during close. Guarded: it may be
        # absent in tests/headless paths that never ran app.main()'s installer.
        watchdog = getattr(self, "_stall_watchdog", None)
        if watchdog is not None:
            watchdog.stop()

        # Stop the one-second task ticker for the same reason, and before the
        # deferred-close path can return: nothing should be repainting a status
        # strip while workers are being joined.
        self.task_registry.shutdown()

        laggards = self.background_tasks.shutdown(self.tabs)
        if laggards:
            self.background_tasks.defer_close(event, laggards)
            return

        # Release persistent per-tab processor dict handles before accepting
        # the close so SQLite connections are freed deterministically rather
        # than at Python GC.  Safe here: all workers are joined above so no
        # live thread is reading through these handles (OVH-061 / Issue #30).
        self.release_dictionary_resources()

        # The immediate arm's counterpart to the deferred one in
        # _poll_deferred_close, logged before the save so a close that hangs in
        # save_config still leaves this line behind.
        log_summary(
            logger,
            "Close finalized",
            deferred="no",
            waited_s=round(time.monotonic() - close_started_at, 1),
            laggards=None,
        )

        # Save configuration before closing
        try:
            GUIConfigManager.save_config(self.config)
        finally:
            event.accept()

    def _on_system_status_clicked(self) -> None:
        """Open System Health (D26).

        The status control used to silently re-run validation, which answered a
        question nobody asked: the two badges beside it already say whether
        AnkiConnect and ffmpeg are up, and nothing showed what else was checked
        or what to do about it. It now opens the screen that does.
        """
        self.open_system_health()

    def open_system_health(self) -> None:
        """Show the permanent readiness screen, building it on first use.

        One parented, modeless instance for the window's lifetime. Closing it
        hides it — it owns no worker, so there is nothing to cancel and nothing
        to rebuild on the way back in.
        """
        window = self._system_health_window
        if window is None:
            from anki_miner.gui.capabilities import CapabilityTarget

            window = SystemHealthWindow(self)
            window.recheck_requested.connect(self._run_validation)
            window.export_requested.connect(self._export_diagnostics)
            window.fix_requested.connect(self.reveal_setting)
            # A HEALTH_FIX_ROUTES row's fix is a whole tab, not a Settings
            # anchor (mokuro's setup card lives on Utilities -> Manga OCR now).
            window.route_requested.connect(lambda m, s: self.reveal_capability(CapabilityTarget(m, s)))
            # The AnkiConnect row's Fix is the wizard's Anki page (B09): the
            # install steps, the Open Anki button and the automatic re-check.
            window.wizard_requested.connect(self._open_setup_wizard_at)
            window.set_export_enabled(not self._diagnostics_export_running)
            self._system_health_window = window
            window.show_health(self._health_report)
        # Outside the build block: every open re-applies the gate, so a language
        # switch between two opens cannot leave a stale row on screen. Per-open
        # is enough — a switch requires idle queues, so the window cannot go
        # stale while a run is live.
        window.set_capabilities(get_profile(config_language(self.config)).capabilities)
        window.show()
        window.raise_()
        window.activateWindow()

    def open_mini_job_monitor(self) -> None:
        """Show the floating job monitor, building it on first use (D53).

        One parented, modeless instance for the window's lifetime. It opens on
        the run the status strip is already naming, so the two start out saying
        the same thing -- but only on the first build: reopening must not throw
        away the job the user went in and picked. Closing it hides it; it owns
        no worker, so there is nothing to cancel on the way out and nothing to
        rebuild on the way back in.
        """
        monitor = self._mini_job_monitor
        if monitor is None:
            monitor = MiniJobMonitor(self.task_registry, self)
            monitor.show_main_window_requested.connect(self.reveal_main_window)
            self._mini_job_monitor = monitor
            displayed = self.status_bar.displayed_run
            if displayed is not None:
                monitor.watch(*displayed)
        monitor.show()
        monitor.raise_()
        monitor.activateWindow()

    def reveal_main_window(self) -> None:
        """Bring the application back to the front, un-minimising it if needed.

        ``showNormal`` rather than ``show`` because the usual reason to press
        the monitor's button is that the main window is minimised, and ``show``
        on a minimised window leaves it minimised.
        """
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _publish_health(self, report: HealthReport) -> None:
        """Record the latest readiness facts and repaint the screen if it is up."""
        self._health_report = report
        self._log_health_snapshot(report)
        if self._system_health_window is not None:
            self._system_health_window.show_health(report)

    def _log_health_snapshot(self, report: HealthReport) -> None:
        """Log complete health state once, then only after a state change."""
        validation_checks = [report.get(key) for key in HEALTH_KEYS if key != "app.updates"]
        if not any(check.state != HEALTH_UNKNOWN for check in validation_checks):
            return

        states = {key: report.get(key).state for key in HEALTH_KEYS}
        if states == self._last_logged_health_states:
            return
        self._last_logged_health_states = states

        rows = []
        for key in HEALTH_KEYS:
            check = report.get(key)
            rows.append((check.key, check.state, check.detail, check.checked_at))
        for line in format_health_lines(rows):
            logger.info("health %s", line)

    def _start_environment_snapshot(self) -> None:
        """Dispatch the blocking environment probes to a worker."""
        # platformName() is GUI-thread only, so it is read HERE and passed in —
        # collect_environment itself stays Qt-free and worker-safe.
        platform_name = QGuiApplication.platformName()
        run_off_thread(
            self,
            lambda: collect_environment(self.config, platform_name=platform_name),
            self._on_environment_snapshot,
        )

    def _on_environment_snapshot(self, result: object) -> None:
        """Log one stable line per collected environment field."""
        if not isinstance(result, EnvironmentSnapshot):
            return
        for line in format_environment_lines(result):
            logger.info("env %s", line)

    def reveal_setting(self, stable_id: str) -> None:
        """Open Settings on the exact control ``stable_id`` addresses (D11).

        The anchor-precise sibling of :meth:`reveal_capability`, and the target
        of every System Health **Fix** button. Resolving an id to a page, a
        scroll position, focus and a highlight stays in ``SettingsTab``; an
        unknown id is ignored there, so a stale deep link cannot crash the UI.
        """
        self.ensure_tab("settings")
        idx = self._settings_tab_index()
        if idx < 0:
            return
        self.tabs.setCurrentIndex(idx)
        jump = getattr(self.tabs.widget(idx), "jump_to_setting", None)
        if callable(jump):
            jump(stable_id)

    def _on_anki_auto_opened(self) -> None:
        """Anki answered after Open Anki at startup: run the checks again, quietly.

        Silent like the startup run it replaces, so an unrelated issue (no
        ffmpeg) is not suddenly announced in a banner the launch suppressed.
        """
        if self.is_shutting_down():
            return
        worker = self.background_tasks.validation_worker
        if still_running(worker):
            # A check the user started (Refresh, Re-check) is still running and
            # may have asked before Anki was up. Run again once it ends; marking
            # silent now would hide that check's own answer.
            assert worker is not None
            worker.finished.connect(self._on_anki_auto_opened)
            return
        self._validation_silent = True
        self._run_validation()

    def _run_validation(self) -> None:
        """Run system validation in background thread."""
        # The controller declines when a validation run is already in flight.
        # The current (config-bound) service is passed per call so the rebuild
        # in _build_config_bound_services reaches the next run.
        if not self.background_tasks.start_validation(self.validation_service):
            self.status_bar.set_operation(self.tr("System checks are already running."), "info")
            return
        # Both the badges and every health row go back to "not known yet". A
        # probe in flight is not a failure, and the previous sweep's answers are
        # no longer the answers to the question now being asked.
        self.status_bar.set_system_status_checking()
        self._publish_health(self._health_report.checking())
        self.status_bar.set_operation(self.tr("Running system checks…"), "info")

    def _on_validation_finished(self, result: ValidationResult) -> None:
        """Handle validation worker completion.

        Args:
            result: Validation result from worker
        """
        # Emit through presenter for main window to handle
        self.presenter.show_validation_result(result)

    def _on_validation_error(self, error_message: str) -> None:
        """Handle validation worker error.

        Args:
            error_message: Error message from worker
        """
        silent = self._validation_silent
        self._validation_silent = False

        self.status_bar.set_operation(self.tr("System check failed. Try again."), "error")
        # The sweep failed, so nothing was learnt: every row goes back to
        # unknown rather than inheriting the failure of the run that carried it.
        self._publish_health(self._health_report.with_validation_error(error_message))
        if not silent:
            self.show_screen_issue(
                ScreenIssue(
                    summary=self.tr("System check failed. Try again."),
                    details=error_message,
                    action_id="validation.retry",
                    action_text=self.tr("Retry"),
                ),
                action=self._run_validation,
            )

    def _maybe_repair_legacy_frequency_source_name(self) -> None:
        """One-time: repair the collapsed "source" label on the legacy source.

        Idempotent and self-guarded on the stored name; fixes a reimport bug
        that collapsed the ``legacy-frequency`` source's display name.
        """
        from anki_miner.services.frequency.legacy_migration import repair_legacy_frequency_source_name

        repair_legacy_frequency_source_name(self.config)

    def _maybe_migrate_legacy_pitch(self) -> None:
        """One-time: fold a legacy single pitch_accent.csv into the pitch chain.

        Synchronous (CSV→sqlite is fast and one-time, so no background worker).
        No-ops once migrated. Persists via ``update_config`` — NOT a bare
        ``GUIConfigManager.save_config`` — so the live session picks the chain
        up immediately (``self.config`` swap + config_version bump +
        ``config_refreshed`` emit); a bare save would leave pitch inactive
        until the next launch.
        """
        from anki_miner.services.pitch_accent.legacy_migration import migrate_legacy_pitch_csv

        migrated = migrate_legacy_pitch_csv(self.config)
        if migrated is not None:
            self.update_config(migrated)
            logger.info("Migrated legacy pitch_accent.csv into pitch/legacy-pitch")

    def _maybe_migrate_jmdict(self) -> None:
        """One-time: migrate legacy JMdict XML into a SQLite index in the background."""
        if self.background_tasks.maybe_migrate_jmdict(self.config):
            self.status_bar.set_operation(self.tr("Preparing the JMdict dictionary…"), "info", transient=False)

    def _on_jmdict_migration_finished(self, dict_id: str, meta: dict) -> None:
        """Notify tabs that they need to rebuild any cached DefinitionService.

        We don't mutate config here — the chain entry is already correct (it
        was the trigger). We re-emit so YouTubeTab (and any future caching
        tab) rebuilds its processor and picks up the newly-available index.
        """
        logger.info("JMdict migration complete: %s (%s entries)", dict_id, meta.get("entry_count"))
        self.status_bar.set_operation(
            tr_format(self.tr("JMdict ready (%1 entries)"), f"{meta.get('entry_count', 0):,}"),
            "info",
        )
        self.config_refreshed.emit(self.config)
        self._repaint_resource_chains()

    def _on_jmdict_migration_unfinished(self, error: str) -> None:
        """Replace the "Preparing…" line when no index came of it."""
        if error:
            self.status_bar.set_operation(self.tr("The JMdict dictionary could not be prepared."), "error")
        else:
            self.status_bar.clear_operation()

    def _check_for_updates(self) -> None:
        """Check for application updates in background thread."""
        self.background_tasks.check_for_updates()

    def _check_for_updates_manual(self) -> None:
        """Help-menu handler: the same check, but it reports what it found.

        The flag is raised here rather than passed into _check_for_updates so
        the silent boot step keeps calling that method with no arguments.
        """
        self._update_check_manual = True
        self._check_for_updates()

    def _maybe_start_ytdlp_update(self) -> None:
        """Kick off the throttled yt-dlp self-update (deferred so the window paints first).

        Extracted from __init__ so the unit-test harness has a single seam to no-op
        (like _check_for_updates / _maybe_migrate_jmdict). Without that seam, every
        real-MainWindow test spawned a live YtdlpUpdateWorker QThread running a blocking
        `yt-dlp --version` subprocess; the autouse _drain_qt_deletes flush could then
        destroy the running QThread mid-subprocess -> SIGABRT. Identical runtime behavior.
        """
        if self.config.auto_update_ytdlp:
            QTimer.singleShot(0, lambda: self.background_tasks.start_ytdlp_update(self.config, force=False))

    def _on_update_check_result(self, info: object) -> None:
        """Handle update check result.

        Args:
            info: An :class:`~anki_miner.services.update_checker.UpdateInfo`
                when a newer release is available, or ``None`` when there is
                no update. Checker failures arrive as exceptions.
        """
        from anki_miner.gui.controllers.app_update_controller import AppUpdateController
        from anki_miner.gui.widgets.update_banner import UpdateBanner
        from anki_miner.services.app_updater import drop_stale_partials
        from anki_miner.services.update_checker import UpdateInfo

        # A menu item that answers nothing visible is the worst kind of
        # misleading, so the manual path reports every outcome. The boot check
        # stays silent: nobody asked it anything.
        manual = self._update_check_manual
        self._update_check_manual = False

        # System Health's Updates row is written on every outcome, including the
        # "nothing newer" one that returns below — a row that only ever changed
        # when an update existed would sit at "not checked yet" forever on an
        # up-to-date install.
        if isinstance(info, UpdateInfo):
            state = HEALTH_WARN
            detail = tr_format(self.tr("Version %1 is available."), info.version)
        elif info is None:
            state = HEALTH_OK
            detail = tr_format(self.tr("Running %1. No newer release was reported."), __version__)
        elif isinstance(info, BaseException):
            state = HEALTH_UNKNOWN
            detail = self.tr("The update check failed; try again later.")
        else:
            return
        self._publish_health(
            self._health_report.with_update_check(state=state, detail=detail, checked_at=datetime.now())
        )

        # A stopped download of a version no longer offered is dead weight.
        if (info is None or isinstance(info, UpdateInfo)) and not still_running(
            self.background_tasks.app_update_worker
        ):
            drop_stale_partials(info)

        if not isinstance(info, UpdateInfo):
            if manual:
                if info is None:
                    self.status_bar.set_operation(tr_format(self.tr("Up to date (%1)"), __version__), "success")
                else:
                    self.status_bar.set_operation(self.tr("The update check failed; try again later."), "error")
            return

        # Honor the user's "skip this version" choice.
        if info.version == self.config.skipped_update_version:
            if manual:
                self.status_bar.set_operation(tr_format(self.tr("Version %1 is available."), info.version), "info")
            return

        # The banner is a singleton: create it once, then reuse it on every
        # subsequent check result via update_info() (property mutation) rather
        # than reconstructing it. Tearing it down with setParent(None) +
        # deleteLater() would race in-flight Qt callbacks. The skip button only
        # hides the banner; it never deleteLater()s it. The in-place flow
        # (Update now / Restart now) is AppUpdateController's; it is built once,
        # with the banner.
        if self._update_banner is None:
            banner = UpdateBanner(info, self)
            banner.skip_requested.connect(self._on_skip_update_requested)
            self._app_update = AppUpdateController(self, banner)
            # After the issue banner: a release announcement never outranks a
            # system problem.
            self.central_layout.insertWidget(1, banner)
            self._update_banner = banner
        else:
            self._update_banner.update_info(info)
            self._update_banner.setVisible(True)

    def _on_ytdlp_update_result(self, result: object) -> None:
        """Handle a yt-dlp background-update result.

        Auto path is no-nag: log always; on ``installed`` show a brief status-bar
        line. No dialog here — the manual path's dialog lives in SettingsTab
        (:meth:`SettingsTab.set_ytdlp_status_from_result`), driven off the same
        signal but gated on a user-initiated click.

        Through the bar's own operation line, never ``QStatusBar.showMessage``:
        that paints under the bar's widgets, which do not stay hidden, so
        "Ready" and the run strip were drawn over the note.
        """
        action = getattr(result, "action", "")
        message = getattr(result, "message", "") or ""
        logger.info("yt-dlp update result: action=%s %s", action, message)
        if action == "installed" and message:
            self.status_bar.set_operation(message, "success")

    def _on_skip_update_requested(self, version: str) -> None:
        """Persist the skipped version and hide the banner.

        Args:
            version: Version string the user chose to skip.
        """
        self.update_config(replace(self.config, skipped_update_version=version))
        if self._update_banner is not None:
            self._update_banner.setVisible(False)

    def _on_theme_changed(self, theme_name: str) -> None:
        """Handle theme change from header widget.

        Args:
            theme_name: Name of the new theme
        """
        # Apply new stylesheet and palette
        app = QApplication.instance()
        if isinstance(app, QApplication):
            Theme.apply_to_app(app, theme_name)

        # Update header to reflect current theme
        self.header.update_theme_selector()

        # Persist active theme to gui_config.json so it survives restart.
        if theme_name != self.config.theme:
            self.update_config(replace(self.config, theme=theme_name))
