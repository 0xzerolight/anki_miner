"""Manga OCR tab — a GUI over mokuro (Utilities → Manga OCR).

Pick a folder — one volume of page images, or a series folder of volumes —
and mokuro writes ``<Volume>.mokuro`` beside each one, which Reading → Manga
then mines. No output folder: mokuro's own sibling rule is the consumer's
contract (``services/reading/detector.py``).

Structure and idioms are cloned from
:mod:`anki_miner.gui.widgets.download_tab` (options persistence via
:class:`~anki_miner.gui.utils.run_options.RunOptionsMixin`, off-thread
availability probe, worker lifecycle); the folder scan runs off-thread like
Condense's folder mode.

Guard contract:
- mokuro not found, or a recogniser language's parts missing → Run OCR disabled,
  notice visible (the setup card below installs them).
- Folder missing / empty / not writable → Run aborts with a screen issue.

Worker contract:
- Worker stored on ``self.worker_thread``; the scan's ``run_off_thread`` handle
  on ``self._scan_worker``; both yielded by ``iter_close_workers()``.
"""

from __future__ import annotations

import dataclasses
import os
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, cast

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QCheckBox, QFrame, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import MokuroNotFoundError
from anki_miner.gui.capabilities import CapabilityTarget
from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils.run_off_thread import run_off_thread, still_running
from anki_miner.gui.utils.run_options import RunOptionsMixin
from anki_miner.gui.widgets._tool_tab_base import _ToolTabBase, _ToolTabStrings
from anki_miner.gui.widgets.base import FormPanel, PageWidth, ScreenIssue, configure_card_layout, field_label_width
from anki_miner.gui.widgets.enhanced import FileSelector, ModernButton, SectionHeader
from anki_miner.gui.workers.base_worker import SingleCallWorker
from anki_miner.gui.workers.mokuro_worker import MokuroWorker
from anki_miner.languages.registry import config_language, get_profile
from anki_miner.services import mokuro_installer
from anki_miner.services.mokuro_installer import MangaOcrState, manga_ocr_state
from anki_miner.services.mokuro_runner import MokuroOptions, failure_cause
from anki_miner.services.mokuro_volumes import MokuroVolume, scan_volumes
from anki_miner.services.ocr import ONNXRUNTIME_WHEEL_MB, model_installer
from anki_miner.services.ocr.recognizers import RECOGNIZERS, RecognizerSpec
from anki_miner.utils.i18n import tr_format

if TYPE_CHECKING:
    from anki_miner.gui.workers.base_worker import CancellableWorker


class MokuroTab(RunOptionsMixin, _ToolTabBase):
    """Tab that runs mokuro over a volume or series folder.

    Deliberately has NO output section: mokuro writes each ``.mokuro`` beside
    its input, so ``OUTPUT_HISTORY_KEY`` is empty, ``_custom_output_dir`` stays
    ``None``, and the base's ``output_location_label`` / ``clear_output_button``
    are never created — only the never-connected ``_on_choose_output`` /
    ``_on_clear_output`` touch them.

    Signals:
        run_options_changed: Emitted with a new ``AnkiMinerConfig`` when the user
            toggles "Use GPU when available" (so ``mokuro_use_gpu`` persists).
            A self-built mokuro is ``mokuro_location`` in gui_config.json; the
            GUI no longer edits it (D15 item 3). The Redo box is transient on
            purpose (an overwrite-class option).
        mokuro_install_requested: Emitted with ``reinstall`` when the user
            clicks "Install mokuro" / "Download OCR model" (False) or
            "Reinstall mokuro" (True) on the setup card. The managed install
            targets (``config.bin_root`` for uv, ``config.uv_root`` for the
            environment, the language's recogniser) are resolved by the
            wiring, not this tab.
    """

    PAGE_WIDTH = PageWidth.PAGE
    TASK_ID = "tools.mokuro"
    TASK_OWNER = CapabilityTarget("subtitles", "mokuro")
    #: mokuro writes beside its input; there is no output folder to remember.
    OUTPUT_HISTORY_KEY = ""

    _PROBE_NAME = "mokuro"

    run_options_changed = pyqtSignal(object)  # Emits AnkiMinerConfig
    mokuro_install_requested = pyqtSignal(bool)  # reinstall

    def __init__(
        self,
        config: AnkiMinerConfig,
        parent: QWidget | None = None,
        *,
        suppress_optional_startup: bool = False,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self._suppress_optional_startup = suppress_optional_startup
        self.worker_thread = None
        self._custom_output_dir = None
        self._cancelled = False
        self._total_volumes = 0
        self._run_volumes: list[MokuroVolume] = []
        self._mokuro_is_available = False
        #: The last probe's verdict; the setup card and its Install click read it.
        self._mokuro_state = MangaOcrState(False, False)
        self._mokuro_supported = False if suppress_optional_startup else mokuro_installer.mokuro_install_supported()
        #: True between an Install click and its landing, so a probe running
        #: concurrently (an unrelated config change) cannot re-enable the
        #: button or clobber the "Installing…" status.
        self._mokuro_install_active = False
        #: The user asked to see Install/Reinstall on an installed mokuro (E08).
        self._setup_expanded = False
        self._scan_worker: SingleCallWorker | None = None
        #: True between a Run's folder scan dispatch and its landing, so a
        #: second click cannot queue a second scan.
        self._scan_pending_run = False
        self._preview_generation = 0
        self._strings = _ToolTabStrings(
            progress=self.tr("Progress"),
            done=self.tr("Done"),
            done_prefix=self.tr("Done: "),
            skipped=self.tr("Skipped"),
            skipped_prefix=self.tr("Skipped: "),
            cancel=self.tr("Cancel"),
            cancelling=self.tr("Cancelling…"),
            cancelled=self.tr("Cancelled"),
            failed=self.tr("Failed — see log"),
            partial=self.tr("Finished with errors — see log"),
            run_problem=self.tr("Some volumes could not be processed."),
            run_problem_single=self.tr("This volume could not be processed."),
            complete_line=lambda n: self.tr("Complete — %n volume(s) processed", "", n),
            complete_skipped_line=lambda done, skipped: tr_format(
                self.tr("Complete — %n processed, %1 already had a .mokuro file", "", done), skipped
            ),
            all_skipped_line=lambda n: self.tr(
                "Nothing processed — all %n already have a .mokuro file. Tick Redo to run OCR again.", "", n
            ),
            select_output_folder="",
            output_default="",
            task_title=self.tr("Manga OCR"),
        )
        self._setup_ui()
        self._apply_config_defaults()
        self._refresh_engine_state()

    def _item_total(self) -> int:
        return self._total_volumes

    def _typed_problem_summary(self, exc: BaseException) -> str | None:
        """No repair here: the install lives on this very screen (E13)."""
        if isinstance(exc, MokuroNotFoundError):
            return self.tr("mokuro is not installed. Install it in the Manga OCR setup section.")
        return None

    def _run_problem_issue(self, message: str) -> tuple[ScreenIssue, Callable[[], None] | None]:
        """Name the two failures mokuro's output gives away; its raw text stays the Details."""
        issue, action = super()._run_problem_issue(message)
        cause = failure_cause(message)
        if cause == "gpu_memory":
            summary = self.tr("The graphics card ran out of memory. Untick Use GPU when available and run again.")
        elif cause == "model_download":
            summary = self.tr("The OCR models could not be downloaded. Check your connection.")
        else:
            return issue, action
        return dataclasses.replace(issue, summary=summary), action

    # ------------------------------------------------------------------
    # Config
    # ------------------------------------------------------------------

    def update_config(self, config: AnkiMinerConfig) -> None:
        """Adopt a new config; re-probe only when something other than the run option changed."""
        old_config, self.config = self.config, config
        idle = self.worker_thread is None or not self.worker_thread.isRunning()
        if idle and self.config.mokuro_use_gpu != self.gpu_checkbox.isChecked():
            self._apply_gpu_default()
        # MainWindow bumps config_version on every update, so it never counts as a change.
        masked = dataclasses.replace(
            old_config, mokuro_use_gpu=config.mokuro_use_gpu, config_version=config.config_version
        )
        if masked != config:
            self._refresh_engine_state()

    def notify_install_finished(self, ok: bool) -> None:
        """Clear the in-flight guard and re-enable Install; re-probe only on success.

        Called on BOTH outcomes, unlike the pre-move ``notify_install_finished()``:
        this now also does the job the retired Settings panel's
        ``notify_mokuro_install_finished`` did for a FAILED install, since the
        setup card lives here now. On failure the worker's message is already
        on ``mokuro_status_label`` (the caller's ``set_status`` writes it before
        this runs); a re-probe would overwrite it with "Not installed" within
        milliseconds, so only a successful install re-runs the guard. A success
        also folds an expanded setup card (Change…) back to its one line once
        that probe lands; a failure keeps Install on screen to retry.
        """
        self._mokuro_install_active = False
        self.install_mokuro_button.setEnabled(
            self._mokuro_supported and not still_running(self.worker_thread) and not self._scan_pending_run
        )
        # The failure path does not re-probe, so Run's gate is re-applied here.
        self._apply_run_gate()
        if ok:
            self._setup_expanded = False
            self._refresh_engine_state()

    def _apply_config_defaults(self) -> None:
        """Seed the GPU checkbox from ``self.config``."""
        self._apply_gpu_default()

    def _apply_gpu_default(self) -> None:
        with self.seeding():
            self.gpu_checkbox.setChecked(self.config.mokuro_use_gpu)

    def _on_gpu_changed(self, checked: bool) -> None:
        self.persist_run_options(mokuro_use_gpu=checked)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _setup_ui(self) -> None:
        scroll_area = QScrollArea()
        container = QWidget()
        layout = QVBoxLayout()
        layout.setSpacing(SPACING.sm)
        layout.setContentsMargins(SPACING.md, SPACING.md, SPACING.md, SPACING.md)
        layout.addWidget(self._create_input_section())
        layout.addWidget(self._create_setup_section())
        layout.addWidget(self._create_options_section())
        self._create_action_buttons()
        layout.addWidget(self._create_progress_section())
        layout.addStretch()
        container.setLayout(layout)
        main_layout = QVBoxLayout()
        main_layout.setContentsMargins(0, 0, 0, 0)
        self._install_action_bar(main_layout, scroll_area, container, self.PAGE_WIDTH)
        self.setLayout(main_layout)
        self.install_issue_banner(main_layout)

    def _create_input_section(self) -> QFrame:
        group = QFrame()
        group.setObjectName("card")
        layout = QVBoxLayout()
        configure_card_layout(layout)
        layout.addWidget(SectionHeader(self.tr("Manga")))

        self.engine_notice_label = QLabel(
            self.tr("mokuro is not installed. Install it in the Manga OCR setup section below.")
        )
        self.engine_notice_label.setObjectName("helper-text")
        self.engine_notice_label.setWordWrap(True)
        self.engine_notice_label.hide()
        layout.addWidget(self.engine_notice_label)

        desc = QLabel(
            self.tr(
                "Run mokuro's OCR on a folder of page images, or a series folder of volumes. "
                "Each volume gets a .mokuro file beside it for Reading → Manga."
            )
        )
        desc.setObjectName("helper-text")
        desc.setWordWrap(True)
        layout.addWidget(desc)

        self.folder_selector = FileSelector(
            label=self.tr("Folder:"),
            file_mode=False,
            file_filter="",
            label_width=field_label_width(self.tr("Folder:")),
            history_key="tools.mokuro.inputs",
        )
        self.folder_selector.setToolTip(
            self.tr(
                "A folder of page images (one volume), or a folder whose subfolders and .cbz/.zip files are volumes."
            )
        )
        self.folder_selector.path_changed.connect(self._on_folder_changed)
        layout.addWidget(self.folder_selector)

        self.volumes_label = QLabel("")
        self.volumes_label.setObjectName("helper-text")
        self.volumes_label.setWordWrap(True)
        layout.addWidget(self.volumes_label)

        group.setLayout(layout)
        return group

    def _create_setup_section(self) -> QFrame:
        """The in-app installer (uv-managed environment), collapsed to one line once mokuro is found (E08)."""
        group = QFrame()
        group.setObjectName("card")
        layout = QVBoxLayout()
        configure_card_layout(layout)
        layout.addWidget(SectionHeader(self.tr("Manga OCR setup")))

        # Found: one line (E08). A self-built mokuro is set in gui_config.json
        # (mokuro_location); the path field left the GUI (D15 item 3).
        self.installed_row = QWidget()
        installed = QHBoxLayout(self.installed_row)
        installed.setContentsMargins(0, 0, 0, 0)
        installed.setSpacing(SPACING.xs)
        installed.addWidget(QLabel(self.tr("mokuro is installed")))
        self.change_setup_button = ModernButton(self.tr("Change…"), variant="ghost")
        self.change_setup_button.setToolTip(self.tr("Reinstall mokuro and its OCR engine."))
        self.change_setup_button.clicked.connect(self._on_change_setup_clicked)
        installed.addWidget(self.change_setup_button)
        installed.addStretch()
        self.installed_row.hide()
        layout.addWidget(self.installed_row)

        # Unlike alass, the button exists on every platform: an unsupported
        # platform disables it and says so.
        self.install_mokuro_button = ModernButton(self.tr("Install mokuro"), variant="secondary")
        #: Install/Reinstall's tooltip; "Download OCR model" swaps in its own.
        self._install_tooltip = self.tr(
            "Downloads mokuro and its OCR engine into Anki Miner's folder "
            "— about 3 GB, up to 7 GB with NVIDIA GPU support."
        )
        self.install_mokuro_button.setToolTip(self._install_tooltip)
        self.install_mokuro_button.setEnabled(self._mokuro_supported)
        self.install_mokuro_button.clicked.connect(self._on_mokuro_install_clicked)

        # "Not installed" is a plain fact, not a success: it reads in the one
        # neutral grey C04 and System Health use (E08, FINDINGS overlap 19).
        self.mokuro_status_label = QLabel("")
        self.mokuro_status_label.setObjectName("validation-status")
        self.mokuro_status_label.setProperty("status", "info")

        self.setup_row = QWidget()
        row = QHBoxLayout(self.setup_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.install_mokuro_button)
        row.addWidget(self.mokuro_status_label)
        row.addStretch()
        layout.addWidget(self.setup_row)

        if not self._mokuro_supported:
            self.set_mokuro_status(self.tr("Not available on this platform"))

        group.setLayout(layout)
        return group

    def _create_options_section(self) -> QFrame:
        group = QFrame()
        group.setObjectName("card")
        layout = QVBoxLayout()
        configure_card_layout(layout)
        layout.addWidget(SectionHeader(self.tr("Options")))

        self.gpu_checkbox = QCheckBox(self.tr("Use GPU when available"))
        self.gpu_checkbox.setToolTip(self.tr("Untick to force CPU even when mokuro's torch build can use a GPU."))
        self.gpu_checkbox.toggled.connect(self._on_gpu_changed)
        layout.addWidget(self.gpu_checkbox)

        self.redo_checkbox = QCheckBox(self.tr("Redo volumes that already have a .mokuro file"))
        self.redo_checkbox.setToolTip(
            self.tr("Runs OCR again from scratch, ignoring mokuro's cached page results. Off each launch.")
        )
        layout.addWidget(self.redo_checkbox)

        group.setLayout(layout)
        return group

    def _create_action_buttons(self) -> None:
        self.run_button = ModernButton(self.tr("Run OCR"), variant="primary")
        self.run_button.clicked.connect(self._on_run)
        self._primary_button = self.run_button
        self.cancel_button = ModernButton(self.tr("Cancel"), variant="secondary")
        self.cancel_button.clicked.connect(self._on_cancel)
        self.cancel_button.hide()

    # ------------------------------------------------------------------
    # Engine / availability state
    # ------------------------------------------------------------------

    def _probe_engine(self) -> Callable[[], object]:
        """Probe mokuro availability (the Run OCR guard) for the current config."""
        config = self.config
        return lambda: self._compute_mokuro_available(config)

    def _apply_probe_result(self, result: object) -> None:
        # A bare bool still arrives from the base class's error path
        # (_apply_probe_result(False)); it means "nothing found".
        state = result if isinstance(result, MangaOcrState) else MangaOcrState(bool(result), bool(result))
        self._mokuro_state = state
        self._mokuro_is_available = state.available
        self.engine_notice_label.setText(self._engine_notice_text(state))
        self.engine_notice_label.setVisible(not self._mokuro_is_available)
        self._apply_run_gate()
        self._apply_mokuro_setup_state(state)

    def _apply_run_gate(self) -> None:
        # A probe scheduled before a run started can land after it did. The run
        # owns the button for its whole duration — including the folder scan
        # that precedes the worker, when worker_thread is still None. An
        # in-flight install owns it too: Reinstall's ``uv venv --clear`` wipes
        # the environment the run's mokuro would use (the mirror of Install
        # staying off during a run).
        self.run_button.setEnabled(
            self._mokuro_is_available
            and not still_running(self.worker_thread)
            and not self._scan_pending_run
            and not self._mokuro_install_active
        )

    def _mokuro_ready(self) -> bool:
        return self._mokuro_is_available

    @staticmethod
    def _compute_mokuro_available(config: AnkiMinerConfig) -> MangaOcrState:
        """File probes only (never spawns mokuro: its import costs seconds)."""
        return manga_ocr_state(config)

    def _recognizer(self) -> RecognizerSpec | None:
        """The mining language's PP-OCR recogniser; None for manga-ocr's own language."""
        return RECOGNIZERS.get(get_profile(config_language(self.config)).ocr_recognizer)

    def _engine_notice_text(self, state: MangaOcrState) -> str:
        """Why Run OCR is off. A recogniser language cannot use a PATH or override mokuro."""
        if self._recognizer() is None:
            return self.tr("mokuro is not installed. Install it in the Manga OCR setup section below.")
        if state.mokuro:
            return self.tr("This language needs its OCR model.")
        return self.tr("This language needs Anki Miner's own mokuro. Install it below.")

    # ------------------------------------------------------------------
    # Setup card: in-app install (E08: one line once mokuro is found)
    # ------------------------------------------------------------------

    def _apply_mokuro_setup_state(self, state: MangaOcrState) -> None:
        """Reflect whether Manga OCR can run on the setup card; re-enable Install.

        Ported 1:1 from the retired Settings-panel ``_apply_mokuro_state``:
        for manga-ocr's own language "installed" covers the managed uv
        environment, an explicit path override, and the user's own pip/pipx
        mokuro on PATH — the same chain :meth:`_compute_mokuro_available`
        resolves, so the two can never disagree. A recogniser language with
        the in-app mokuro but not its parts offers "Download OCR model".
        Install stays disabled while: an install is already in flight; the
        platform is unsupported (the construction-time "Not available on this
        platform" status is the only reason on screen for that then, and must
        not be overwritten with "Not installed"); or an OCR run/folder scan is
        in flight — reinstalling mid-run could pull the executable out from
        under the running worker.
        """
        self.installed_row.setVisible(state.available and not self._setup_expanded)
        self.setup_row.setVisible(not state.available or self._setup_expanded)
        if (
            self._mokuro_install_active
            or not self._mokuro_supported
            or still_running(self.worker_thread)
            or self._scan_pending_run
        ):
            self.install_mokuro_button.setEnabled(False)
            return
        self.install_mokuro_button.setEnabled(True)
        recognizer = self._recognizer()
        if state.mokuro and not state.available and recognizer is not None:
            # Only what the install still fetches: the model, the venv's onnxruntime, or both.
            missing = model_installer.missing(self.config.video_ocr_models_root, (recognizer.model,))
            mb = round(sum(s.size_bytes for s in missing) / 1_000_000)
            if not mokuro_installer.onnxruntime_installed(self.config.uv_root):
                mb += ONNXRUNTIME_WHEEL_MB
            self.install_mokuro_button.setText(self.tr("Download OCR model"))
            self.install_mokuro_button.setToolTip(
                tr_format(
                    self.tr(
                        "Downloads the text-recognition model for your mining language (about %1 MB) "
                        "into Anki Miner's folder."
                    ),
                    mb,
                )
            )
            self.set_mokuro_status(self.tr("This language needs its OCR model."))
            return
        self.install_mokuro_button.setToolTip(self._install_tooltip)
        self.install_mokuro_button.setText(
            self.tr("Reinstall mokuro") if state.available else self.tr("Install mokuro")
        )
        self.set_mokuro_status(self.tr("Installed") if state.available else self.tr("Not installed"))

    def _refresh_mokuro_setup_state(self) -> None:
        """Re-apply the setup card's Install gating after a run/scan state change.

        Called at every point the run/scan-in-flight flags change without a
        fresh availability probe landing (run start, scan end, worker end), so
        Install disables for the run's duration and re-enables the moment it
        is over.
        """
        self._apply_mokuro_setup_state(self._mokuro_state)

    def _on_change_setup_clicked(self) -> None:
        """Show Install/Reinstall on an installed mokuro (E08)."""
        self._setup_expanded = True
        self._apply_mokuro_setup_state(self._mokuro_state)

    def _on_mokuro_install_clicked(self) -> None:
        """Disable Install in flight, show a pending status, and request the install.

        Everything present leaves Change… → "Reinstall mokuro" as the only
        reachable button, so a ready state means a reinstall.
        """
        self._mokuro_install_active = True
        self.install_mokuro_button.setEnabled(False)
        self.run_button.setEnabled(False)
        self.set_mokuro_status(self.tr("Installing…"))
        self.mokuro_install_requested.emit(bool(self._mokuro_state))

    def set_mokuro_status(self, text: str) -> None:
        """Set the mokuro status label text (shown beside the Install button).

        "Installed" is the one success; every other line ("Not installed",
        "Installing…", an installer failure, "Not available on this platform")
        reads in the neutral ``validation-status[status="info"]`` grey (E08).
        """
        FormPanel.set_status_text(self.mokuro_status_label, text)
        self.mokuro_status_label.setProperty("status", "success" if text == self.tr("Installed") else "info")
        if style := self.mokuro_status_label.style():
            style.unpolish(self.mokuro_status_label)
            style.polish(self.mokuro_status_label)

    # ------------------------------------------------------------------
    # Folder preview
    # ------------------------------------------------------------------

    def _on_folder_changed(self, path: str) -> None:
        # Bumped before the early return too, so a scan already in flight for a
        # previous path is dropped when the user clears the field.
        self._preview_generation += 1
        generation = self._preview_generation
        folder = Path(path) if path else None
        if folder is None or not folder.is_dir():
            self.volumes_label.setText("")
            return

        def _apply(result: object) -> None:
            if generation != self._preview_generation:
                return
            volumes = cast("list[MokuroVolume]", result)
            done = sum(1 for v in volumes if v.already_processed)
            if not volumes:
                self.volumes_label.setText(self.tr("No manga volumes found in this folder."))
            elif done:
                self.volumes_label.setText(
                    tr_format(self.tr("Volumes found: %1, already processed: %2."), len(volumes), done)
                )
            else:
                self.volumes_label.setText(tr_format(self.tr("Volumes found: %1."), len(volumes)))

        def _on_error(_msg: str) -> None:
            if generation == self._preview_generation:
                self.volumes_label.setText(self.tr("This folder could not be scanned."))

        self._scan_worker = run_off_thread(self, lambda: scan_volumes(folder), _apply, _on_error)

    # ------------------------------------------------------------------
    # Run
    # ------------------------------------------------------------------

    def _on_run(self) -> None:
        if not self._mokuro_ready() or self._mokuro_install_active:
            return
        if self.worker_thread is not None and self.worker_thread.isRunning():
            return
        # Not conjoined with still_running(self._scan_worker): a click delivered
        # after the scan thread stopped but before its queued result_ready ran
        # would pass both and start a second scan — two workers over the same
        # volumes, the first orphaned. The flag alone spans that window; it is
        # cleared by both scan continuations.
        if self._scan_pending_run:
            return
        self._clear_last_attempt()
        self.log_widget.clear_log()
        self.progress_widget.reset()

        folder_str = self.folder_selector.path_or_none()
        if folder_str is None:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Choose a manga folder before running OCR.")))
            return
        folder = Path(folder_str)
        if not folder.is_dir():
            self.show_screen_issue(ScreenIssue(summary=self.tr("That folder no longer exists."), details=folder_str))
            return

        self._scan_pending_run = True
        self.run_button.setEnabled(False)
        self._refresh_mokuro_setup_state()

        def _on_scanned(result: object) -> None:
            self._scan_pending_run = False
            volumes = cast("list[MokuroVolume]", result)
            if not volumes:
                self._apply_run_gate()
                self._refresh_mokuro_setup_state()
                self.show_screen_issue(
                    ScreenIssue(
                        summary=self.tr("No manga volumes found in that folder."),
                        details=self.tr(
                            "A volume is a folder of page images (.jpg, .png, .webp, .avif) or a .cbz/.zip "
                            "archive. A series folder holds one of those per volume."
                        ),
                    )
                )
                return
            # The folder every .mokuro lands in: the picked one for a series, its
            # parent when the picked folder is itself the volume.
            output_dir = volumes[0].output.parent
            if not os.access(output_dir, os.W_OK):
                self._apply_run_gate()
                self._refresh_mokuro_setup_state()
                self.show_screen_issue(
                    ScreenIssue(
                        summary=self.tr("Manga folder is not writable."),
                        details=tr_format(
                            self.tr("mokuro writes its .mokuro files beside the volumes; check permissions for %1."),
                            str(output_dir),
                        ),
                    )
                )
                return
            self._start_worker(volumes)

        def _on_error(msg: str) -> None:
            self._scan_pending_run = False
            self._apply_run_gate()
            self._refresh_mokuro_setup_state()
            self.show_screen_issue(ScreenIssue(summary=self.tr("That folder could not be scanned."), details=msg))

        self._scan_worker = run_off_thread(self, lambda: scan_volumes(folder), _on_scanned, _on_error)

    def _start_worker(self, volumes: list[MokuroVolume]) -> None:
        # Totals first: _begin_tool_run publishes the run, and the registry's
        # first read of _item_total() must already be this run's count.
        self._total_volumes = len(volumes)
        self._run_volumes = volumes
        self._begin_tool_run(len(volumes))
        for volume in volumes:
            note = self.tr(" (already processed)") if volume.already_processed else ""
            self.log_widget.append_info(f"{volume.source.name}{note}")

        worker = MokuroWorker(
            self.config,
            volumes,
            options=MokuroOptions(force_cpu=not self.gpu_checkbox.isChecked(), no_cache=self.redo_checkbox.isChecked()),
            skip_processed=not self.redo_checkbox.isChecked(),
        )
        self._start_queue_worker(worker)
        # After start(), not before: still_running() reads worker.isRunning(),
        # which is False until the thread has actually started.
        self._refresh_mokuro_setup_state()

    def _on_file_started(self, idx: int) -> None:
        self.progress_widget.set_status(tr_format(self.tr("Volume %1 of %2"), str(idx + 1), str(self._total_volumes)))
        if 0 <= idx < len(self._run_volumes):
            self.log_widget.append_info(str(self._run_volumes[idx].source))

    def _on_worker_finished(self) -> None:
        """Release the QThread, then re-apply Run's and Install's gates now the run is truly over.

        ``queue_finished`` can land while ``QThread.isRunning()`` still
        reports True (it fires from the worker thread just before the thread
        actually exits); ``finished`` is the base class's own hook for "the
        thread has actually exited", so it is the correct place to re-apply
        the setup card's run-in-flight gate.
        """
        super()._on_worker_finished()
        # The base slot enabled Run without asking whether mokuro is still usable.
        self._apply_run_gate()
        self._refresh_mokuro_setup_state()

    # ------------------------------------------------------------------
    # Close contract
    # ------------------------------------------------------------------

    def iter_close_workers(self) -> Iterator[CancellableWorker]:
        yield from super().iter_close_workers()
        if still_running(self._scan_worker):
            assert self._scan_worker is not None
            yield self._scan_worker
