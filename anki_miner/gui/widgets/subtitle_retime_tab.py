"""Subtitle Retime tab — retime subtitle files against their videos.

Composes four :class:`~anki_miner.gui.widgets.enhanced.FileSelector` instances
(single-file / folder mode toggle — video + subtitle selectors per mode), a
reference row, an output-location row, an Overwrite checkbox, a Retime button, a
:class:`~anki_miner.gui.widgets.progress_widget.ProgressWidget` for overall queue
progress, and a :class:`~anki_miner.gui.widgets.log_widget.LogWidget` for
per-pair pass/fail lines.

There are no alignment knobs here or anywhere: the retime pipeline
(services/subtitle_retimer.py) tunes itself — engine chain (ffsubsync, then
alass, then ffsubsync again), dialogue-only cleaning, and result validation
with a keep-original guarantee. The one decision on this screen is which
files.

Guard contract:
- alass not found → notice visible; retiming stays enabled (ffsubsync-only).
- Output directory not writable → Retime aborts with a screen issue.

Worker contract:
- Worker stored on ``self.worker_thread``.
- ``iter_close_workers()`` yields the active worker for
  :class:`~anki_miner.gui.controllers.background_tasks.BackgroundTaskController`.
"""

from __future__ import annotations

import dataclasses
import logging
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, cast

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMessageBox,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.capabilities import CapabilityTarget
from anki_miner.gui.constants import RETIME_SUBTITLE_EXTENSIONS, RETIME_SUBTITLE_FILE_FILTER, VIDEO_FILE_FILTER
from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils.run_off_thread import run_off_thread, still_running
from anki_miner.gui.widgets._tool_tab_base import _ToolTabBase, _ToolTabStrings
from anki_miner.gui.widgets.base import (
    PageWidth,
    ScreenIssue,
    cap_row_field,
    configure_card_layout,
    field_label,
    field_label_width,
)
from anki_miner.gui.widgets.dialogs import RetimeReferenceDialog, build_reference_choices
from anki_miner.gui.widgets.enhanced import FileSelector, ModernButton, SectionHeader, accepts_suffixes
from anki_miner.gui.workers.subtitle_retime_worker import SubtitleRetimeWorker
from anki_miner.languages.registry import config_language, subtitle_language
from anki_miner.services.retime_reference import list_reference_subtitle_streams
from anki_miner.utils import list_audio_streams
from anki_miner.utils.alass_resolver import resolve_alass
from anki_miner.utils.ffmpeg_resolver import resolve_ffprobe
from anki_miner.utils.file_pairing import FilePairMatcher
from anki_miner.utils.file_utils import is_junk_path
from anki_miner.utils.i18n import tr_format

if TYPE_CHECKING:
    from anki_miner.gui.widgets.dialogs import ReferenceChoice
    from anki_miner.services.retime_reference import ReferenceOverride
    from anki_miner.utils.file_pairing import FilePair

logger = logging.getLogger(__name__)


class SubtitleRetimeTab(_ToolTabBase):
    """Tab for retiming subtitle files to video using alass.

    Shared worker-signal slots, output-location slots, progress chrome, and the
    close contract live in :class:`~anki_miner.gui.widgets._tool_tab_base._ToolTabBase`.

    Args:
        config: Frozen application configuration.
        parent: Optional parent widget.
    """

    #: A label beside its control; a wider window buys gutters, not longer inputs.
    PAGE_WIDTH = PageWidth.PAGE

    #: Published so this screen's Cancel gets a live wait clock and the
    #: pinned bar gets a stage and a progress bar (D17, D22).
    TASK_ID = "tools.retime"
    TASK_OWNER = CapabilityTarget("subtitles", "retime")

    #: Where this tool last wrote — remembered separately from its inputs (D7).
    OUTPUT_HISTORY_KEY = "tools.retime.output"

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
        self._custom_output_dir: Path | None = None
        self._total_pairs: int = 0
        self._cancelled: bool = False
        # Per-run reference selection for single-file mode (an embedded subtitle
        # or audio track), or None for auto. Reset when the video changes.
        self._reference_override: ReferenceOverride | None = None
        # alass availability is cached per-config: probing it (resolve_alass +
        # shutil.which / Path.exists) is a PATH scan we must not repeat on every
        # _alass_available() read. Recomputed only here and after a config change.
        self._alass_is_available: bool = False
        # Built here (not in the base) so each literal stays in this tab's
        # tr-context — see _ToolTabBase for the rationale.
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
            run_problem=self.tr("Some files could not be retimed."),
            run_problem_single=self.tr("This file could not be retimed."),
            complete_line=lambda n: self.tr("Complete — %n file(s) processed", "", n),
            complete_skipped_line=lambda done, skipped: tr_format(
                self.tr("Complete — %n processed, %1 skipped", "", done), skipped
            ),
            all_skipped_line=lambda n: self.tr(
                "No files retimed — all %n skipped because their output already exists. "
                "Enable Overwrite to replace it.",
                "",
                n,
            ),
            select_output_folder=self.tr("Select Output Folder"),
            output_default=self.tr("Next to source video, as name_retimed.srt"),
            output_custom_template=self.tr("%1, as name_retimed.srt"),
            task_title=self.tr("Subtitle retiming"),
        )

        self._setup_ui()
        self._refresh_engine_state()

    def _item_total(self) -> int:
        return self._total_pairs

    def _run_problem_issue(self, message: str) -> tuple[ScreenIssue, Callable[[], None] | None]:
        """The retimer's own reason for a one-file run is the summary; what each engine said stays the Details."""
        from anki_miner.services.subtitle_retimer import (  # the worker's lazy import
            no_audio_reason,
            no_fit_reason,
            no_lines_reason,
        )

        issue, action = super()._run_problem_issue(message)
        if self._item_total() == 1:
            for reason in (no_fit_reason(), no_audio_reason(), no_lines_reason()):
                if reason in message:
                    issue = dataclasses.replace(issue, summary=reason)
        return issue, action

    def _problem_repair(self) -> tuple[str, str, Callable[[], None]] | None:
        """Retiming falls back to ffsubsync alone without alass; offer alass then (E13)."""
        if self._alass_available():
            return None
        return (
            "tools.retime.alass",
            self.tr("Download alass"),
            lambda: self._reveal_setting("subtitles.alass_download"),
        )

    # ------------------------------------------------------------------
    # Config refresh
    # ------------------------------------------------------------------

    def update_config(self, config: AnkiMinerConfig) -> None:
        """Adopt a new application config (e.g. after the alass path changes).

        Wired to ``settings_tab.config_changed`` and ``window.config_refreshed``
        so a path change in Settings is reflected in the availability guard.
        A run already in flight keeps the config it captured at construction.
        """
        old_config, self.config = self.config, config
        # The pairing prefers the mining language's subtitles.
        if config_language(old_config) != config_language(config):
            self._refresh_pair_preview()
        # A config change is exactly when alass can appear/disappear (in-app
        # download flips alass_location/bin_root, or the user edits the path),
        # so the cached verdict is due a recompute.
        self._queue_engine_check()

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
        layout.addWidget(self._create_output_section())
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

        layout.addWidget(SectionHeader(self.tr("Input")))

        # Input description
        input_desc = QLabel(self.tr("Resync a subtitle file to its video by matching audio."))
        input_desc.setObjectName("helper-text")
        input_desc.setWordWrap(True)
        layout.addWidget(input_desc)

        # One label column for all four path rows, so every field starts at the
        # same x (E04). Both modes share it: switching mode must not shift them.
        path_label_width = field_label_width(
            self.tr("Video File:"),
            self.tr("Subtitle File:"),
            self.tr("Video Folder:"),
            self.tr("Subtitle Folder:"),
            self.tr("Align against:"),
        )

        self._build_mode_row(
            layout,
            mode_label=self.tr("Mode:"),
            single_label=self.tr("Single File"),
            folder_label=self.tr("Folder"),
            single_tip=self.tr("Retime one subtitle file against one video."),
            folder_tip=self.tr("Retime a folder of subtitles, paired to videos by episode number."),
            label_width=path_label_width,
        )

        # Single-mode selectors
        self.video_file_selector = FileSelector(
            label=self.tr("Video File:"),
            label_width=path_label_width,
            file_mode=True,
            file_filter=VIDEO_FILE_FILTER,
            history_key="tools.retime.inputs",
            drop_validator=accepts_suffixes(
                FilePairMatcher.VIDEO_EXTENSIONS, self.tr("This field takes a video file.")
            ),
        )
        layout.addWidget(self.video_file_selector)

        self.subtitle_file_selector = FileSelector(
            label=self.tr("Subtitle File:"),
            label_width=path_label_width,
            file_mode=True,
            file_filter=RETIME_SUBTITLE_FILE_FILTER,
            history_key="tools.retime.inputs",
            drop_validator=accepts_suffixes(RETIME_SUBTITLE_EXTENSIONS, self.tr("This field takes a subtitle file.")),
        )
        layout.addWidget(self.subtitle_file_selector)

        # Reset the reference override whenever the video changes (selection is
        # per-run and must not silently carry over to a different file).
        self.video_file_selector.path_changed.connect(self._on_video_path_changed)

        # Single-mode reference override row. One row for both kinds of
        # reference: alass takes an embedded subtitle track or audio, and which
        # of the two is used is an implementation detail the user only overrides
        # when auto-selection picks badly.
        self.track_row_widget = QWidget()
        cap_row_field(self.track_row_widget, 0)
        track_row = QHBoxLayout(self.track_row_widget)
        track_row.setContentsMargins(0, 0, 0, 0)
        track_row.setSpacing(SPACING.xs)
        track_row.addWidget(field_label(self.tr("Align against:"), path_label_width))
        self.reference_label = QLabel(self._auto_reference_text())
        self.reference_label.setObjectName("output-location-value")
        track_row.addWidget(self.reference_label, 1)
        self.tracks_button = ModernButton(self.tr("Change…"), variant="secondary")
        self.tracks_button.setToolTip(self.tr("Choose which embedded track to align the subtitle against."))
        self.tracks_button.clicked.connect(self._on_tracks_clicked)
        track_row.addWidget(self.tracks_button)
        layout.addWidget(self.track_row_widget)

        # Folder-mode selectors (hidden by default)
        self.video_folder_selector = FileSelector(
            label=self.tr("Video Folder:"),
            label_width=path_label_width,
            file_mode=False,
            history_key="tools.retime.inputs",
        )
        self.video_folder_selector.hide()
        layout.addWidget(self.video_folder_selector)

        self.subtitle_folder_selector = FileSelector(
            label=self.tr("Subtitle Folder:"),
            label_width=path_label_width,
            file_mode=False,
            history_key="tools.retime.inputs",
        )
        self.subtitle_folder_selector.hide()
        layout.addWidget(self.subtitle_folder_selector)

        # Pair preview (folder mode): shows exactly which subtitle each video
        # will be paired with BEFORE the run, so a mispairing (the silent
        # destroyer of whole-season retimes) is visible up front.
        self.pair_preview_label = QLabel(self.tr("Matched pairs:"))
        self.pair_preview_label.hide()
        layout.addWidget(self.pair_preview_label)
        self.pair_preview = QListWidget()
        self.pair_preview.setObjectName("pair-preview")
        self.pair_preview.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.pair_preview.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.pair_preview.hide()
        layout.addWidget(self.pair_preview)
        self.video_folder_selector.path_changed.connect(lambda _p: self._refresh_pair_preview())
        self.subtitle_folder_selector.path_changed.connect(lambda _p: self._refresh_pair_preview())

        group.setLayout(layout)
        return group

    def _refresh_pair_preview(self) -> None:
        """Recompute and show the folder-mode video↔subtitle pairing preview.

        The scan (FilePairMatcher + a directory listing) runs off the GUI
        thread — it can stall on a network share — and its result is dropped
        if the folder selection or the mining language changed while it was in flight.
        """
        if self.video_folder_selector.isHidden():
            self.pair_preview.hide()
            self.pair_preview_label.hide()
            return
        video_folder_str = self.video_folder_selector.path_or_none()
        sub_folder_str = self.subtitle_folder_selector.path_or_none()
        if video_folder_str is None or sub_folder_str is None:
            self.pair_preview.hide()
            self.pair_preview_label.hide()
            return

        video_folder = Path(video_folder_str)
        sub_folder = Path(sub_folder_str)
        language = subtitle_language(config_language(self.config))

        def _scan() -> object:
            # prefer_retimed=False: mining wants the retimed subtitle, this tab
            # wants the one it was made from. Without it a second run over the
            # same folder would retime its own output.
            pairs = FilePairMatcher.find_pairs_by_episode_number(
                video_folder,
                sub_folder,
                subtitle_extensions=RETIME_SUBTITLE_EXTENSIONS,
                prefer_retimed=False,
                language=language,
            )
            try:
                unmatched = sorted(
                    f.name
                    for f in video_folder.iterdir()
                    if f.is_file() and f.suffix.lower() in FilePairMatcher.VIDEO_EXTENSIONS and not is_junk_path(f.name)
                )
            except OSError:
                unmatched = []
            return pairs, unmatched

        def _apply(result: object) -> None:
            # Stale guard: the folder selection or the language may have changed mid-scan.
            if self.video_folder_selector.path_or_none() != video_folder_str:
                return
            if self.subtitle_folder_selector.path_or_none() != sub_folder_str:
                return
            if subtitle_language(config_language(self.config)) != language:
                return
            pairs, unmatched = cast("tuple[list, list[str]]", result)
            self.pair_preview.clear()
            for pair in pairs:
                self.pair_preview.addItem(f"{pair.video.name}  ←  {pair.subtitle.name}")
            matched_names = {pair.video.name for pair in pairs}
            for name in unmatched:
                if name not in matched_names:
                    self.pair_preview.addItem(tr_format(self.tr("%1  —  no matching subtitle"), name))

            self.pair_preview_label.setText(tr_format(self.tr("Matched pairs (%1):"), str(len(pairs))))
            self.pair_preview_label.show()
            self.pair_preview.show()
            # As tall as its rows; past seven it scrolls.
            rows = min(self.pair_preview.count(), 7)
            row_height = max(self.pair_preview.sizeHintForRow(0), 0)
            self.pair_preview.setFixedHeight(rows * row_height + 2 * self.pair_preview.frameWidth())

        def _on_error(_msg: str) -> None:
            # Stale guard, same as _apply. A failed scan must not leave a
            # PREVIOUS successful scan's pairs on screen looking current.
            if self.video_folder_selector.path_or_none() != video_folder_str:
                return
            if self.subtitle_folder_selector.path_or_none() != sub_folder_str:
                return
            if subtitle_language(config_language(self.config)) != language:
                return
            self.pair_preview.clear()
            self.pair_preview.hide()
            self.pair_preview_label.hide()

        run_off_thread(self, _scan, _apply, _on_error)

    def _create_output_section(self) -> QFrame:
        group = QFrame()
        group.setObjectName("card")
        layout = QVBoxLayout()
        configure_card_layout(layout)

        layout.addWidget(SectionHeader(self.tr("Output")))

        self._build_output_row(
            layout,
            output_label=self.tr("Output:"),
            choose_label=self.tr("Choose Folder…"),
            reset_label=self.tr("Reset"),
        )

        # Overwrite checkbox
        # Deliberately NOT persisted. Off-by-default each launch is the safety
        # property: a remembered destructive default carries no reminder. Pinned
        # by tests/unit/test_run_option_persistence.py::test_overwrite_is_never_persisted.
        self.overwrite_checkbox = QCheckBox(self.tr("Overwrite existing retimed files"))
        self.overwrite_checkbox.setToolTip(
            self.tr("When unchecked, pairs whose output subtitle already exists are skipped, not overwritten.")
        )
        layout.addWidget(self.overwrite_checkbox)

        group.setLayout(layout)
        return group

    def _create_action_buttons(self) -> None:
        """Build the two run controls. They live in the pinned bar (D6).

        No Actions card any more: a card whose entire content moved to the bar
        would be a heading over nothing.
        """
        self.retime_button = ModernButton(self.tr("Retime Subtitles"), variant="primary")
        self.retime_button.clicked.connect(self._on_retime)
        # Base slots (queue-finished re-enable) act on the tool's primary button.
        self._primary_button = self.retime_button

        self.cancel_button = ModernButton(self.tr("Cancel"), variant="secondary")
        self.cancel_button.clicked.connect(self._on_cancel)
        self.cancel_button.hide()

    # ------------------------------------------------------------------
    # Engine / availability state
    # ------------------------------------------------------------------

    def _refresh_engine_state(self) -> None:
        """Probe alass availability off-thread and cache the verdict.

        alass is optional now: ffsubsync ships with the app as the primary
        engine, so a missing alass shortens the fallback chain instead of
        disabling retiming. The probe only feeds the failure banner's
        "Download alass" repair (E13); a missing alass is not announced up
        front (E08).
        """
        config = self.config
        # A folder scan in flight keeps Retime disabled until it starts or refuses,
        # and a run owns it until it ends.
        self.retime_button.setEnabled(not self._folder_scan_pending and not still_running(self.worker_thread))
        if self._suppress_optional_startup:
            return

        def _apply(result: object) -> None:
            self._alass_is_available = bool(result)

        def _on_error(message: str) -> None:
            logger.warning("alass availability probe failed: %s", message)
            _apply(False)

        self._run_availability_scan(lambda: self._compute_alass_available(config), _apply, _on_error)

    def _alass_available(self) -> bool:
        """Return the cached alass availability (probed once per config)."""
        return self._alass_is_available

    def _compute_alass_available(self, config: AnkiMinerConfig) -> bool:
        """Probe whether the alass binary is reachable for the current config.

        Runs the PATH scan (resolve_alass + shutil.which / Path.exists). Called
        only from ``__init__`` and after a config change — readers use the cached
        ``self._alass_is_available`` via :meth:`_alass_available`.
        """
        resolved = resolve_alass(config)
        if resolved == "alass":
            # PATH fallback — check shutil.which
            return shutil.which("alass") is not None
        # Explicit path (config override or bundled)
        return Path(resolved).exists()

    # ------------------------------------------------------------------
    # Mode toggle
    # ------------------------------------------------------------------

    def _apply_mode(self, single: bool) -> None:
        self.video_file_selector.setVisible(single)
        self.subtitle_file_selector.setVisible(single)
        # Folder mode resolves the reference per video; no per-file pick.
        self.track_row_widget.setVisible(single)
        self.video_folder_selector.setVisible(not single)
        self.subtitle_folder_selector.setVisible(not single)
        if single:
            self.pair_preview.hide()
            self.pair_preview_label.hide()
        else:
            self._refresh_pair_preview()

    def set_single_inputs(self, video_path: Path, subtitle_path: Path) -> None:
        """Prefill single-file mode with an exact pair (D35 hand-off).

        Called when the subtitle timing viewer's "Align automatically" closes:
        the user already chose both files there, so nothing is re-derived and
        nothing runs — the tool is simply put in front of them, loaded, with
        Retime left for them to press.

        Args:
            video_path: The video the subtitle should be matched against.
            subtitle_path: The subtitle file to retime.
        """
        self._on_file_mode()
        # set_path goes through the field, so path_changed fires and the
        # per-run reference pick is dropped with the video it belonged to.
        self.video_file_selector.set_path(str(video_path))
        self.subtitle_file_selector.set_path(str(subtitle_path))

    # ------------------------------------------------------------------
    # Reference selection (single-file mode)
    # ------------------------------------------------------------------

    def _auto_reference_text(self) -> str:
        """Label for the default, un-overridden reference."""
        return self.tr("Auto - embedded subtitles, or audio")

    def _on_video_path_changed(self, new_path: str) -> None:
        """Reset the reference override when the video file changes."""
        self._reference_override = None
        self.reference_label.setText(self._auto_reference_text())

    def _on_tracks_clicked(self) -> None:
        """Open RetimeReferenceDialog to pick what alass aligns against."""
        # Not a fresh attempt (D24): opening the picker must not clear a real
        # run failure still on screen.
        video_path = self.video_file_selector.path_or_none()
        if video_path is None:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Choose a video file first.")))
            return
        video_file = Path(video_path)
        if not video_file.is_file():
            self.show_screen_issue(
                ScreenIssue(summary=self.tr("That video file no longer exists."), details=video_path)
            )
            return

        config = self.config

        # Probe off the GUI thread — ffprobe on a large file can block long
        # enough to freeze the UI. Disable the button so a second click can't
        # spawn a parallel probe; re-enabled in both callbacks.
        self.tracks_button.setEnabled(False)

        def _probe() -> object:
            # Subtitle streams come back in reference-preference order, so the
            # list the user reads matches the order auto-selection would try.
            return build_reference_choices(
                list_reference_subtitle_streams(config, video_file),
                list_audio_streams(video_file, ffprobe_cmd=resolve_ffprobe(config)),
            )

        def _on_choices(result: object) -> None:
            try:
                self.tracks_button.setEnabled(True)
            except RuntimeError:
                # Tab torn down while the probe was in flight (its C++ button is
                # gone); the queued callback has nothing live to update.
                return
            if self.video_file_selector.path_or_none() != video_path:
                return
            choices = cast("list[ReferenceChoice]", result)
            if not choices:
                QMessageBox.information(
                    self,
                    self.tr("No Tracks"),
                    self.tr("This file has no audio or subtitle tracks."),
                )
                return

            dialog = RetimeReferenceDialog(
                streams=choices,
                current_override=self._position_of(choices, self._reference_override),
                auto_detected=None,
                parent=self,
            )
            if dialog.exec() != RetimeReferenceDialog.DialogCode.Accepted:
                return
            if self.video_file_selector.path_or_none() != video_path:
                return

            position = dialog.selected_override()
            if position is None:
                self._reference_override = None
                self.reference_label.setText(self._auto_reference_text())
                return
            picked = choices[position]
            self._reference_override = picked.to_override()
            self.reference_label.setText(
                tr_format(
                    self.tr("Subtitle track %1") if picked.kind == "subtitle" else self.tr("Audio track %1"),
                    str(picked.stream_index + 1),
                )
            )

        def _on_probe_error(msg: str) -> None:
            logger.error("Failed to probe reference tracks: %s", msg)
            try:
                self.tracks_button.setEnabled(True)
            except RuntimeError:
                # Tab torn down while the probe was in flight; nothing to surface.
                return
            # No repair button: ffmpeg/ffprobe are PATH-or-bundle only and no
            # settings panel writes config.ffmpeg_location, so "Open Media
            # Settings" landed on a page of card audio/screenshot fields. A
            # banner without a plausible repair omits the button.
            self.show_screen_issue(ScreenIssue(summary=self.tr("Tracks could not be read."), details=msg))

        run_off_thread(self, _probe, _on_choices, _on_probe_error)

    @staticmethod
    def _position_of(choices: list[ReferenceChoice], override: ReferenceOverride | None) -> int | None:
        """Return the row *override* corresponds to, or None for Auto.

        The picker round-trips a row position, but the override we hold names a
        stream, so a re-opened dialog has to map back. A stale override (the
        track vanished) yields None, which the picker preselects as Auto.
        """
        if override is None:
            return None
        return next(
            (c.position for c in choices if c.kind == override.kind and c.stream_index == override.index),
            None,
        )

    # ------------------------------------------------------------------
    # Retime
    # ------------------------------------------------------------------

    def _on_retime(self) -> None:
        """Validate then start the SubtitleRetimeWorker."""
        # Reentrancy guard: a prior run's QThread may still be tearing down when
        # queue_finished re-enabled the button. Never reassign self.worker_thread
        # over a live thread.
        if self.worker_thread is not None and self.worker_thread.isRunning():
            return

        # A fresh attempt supersedes the complaint about the last one -- both a
        # refusal ("Choose a video file first") and a problem the previous run
        # logged through `_ToolTabBase._on_log_problem`, which nothing else ever
        # cleared. After the reentrancy guard, before anything that re-raises.
        self._clear_last_attempt()

        # Clear the log before collecting: pair collection logs the pairing
        # summary ("Matched N of M") we must not wipe afterwards.
        self.log_widget.clear_log()
        self.progress_widget.reset()

        if not self.video_file_selector.isHidden():
            # Single-file mode: no directory scan, stays synchronous.
            pairs = self._collect_single_pair()
            if not pairs:
                return
            self._start_retime_worker(pairs, single=True)
            return

        # Folder mode: episode-number pairing scans two directories, which can
        # stall on a network share — run it off the GUI thread and start the
        # worker from its completion callback. Disabled here (not just at
        # worker-start) so a second click during the scan can't fire a second
        # concurrent scan.
        self.retime_button.setEnabled(False)

        def _on_pairs(pairs: list[tuple[Path, Path]]) -> None:
            if not pairs:
                self.retime_button.setEnabled(True)
                return
            # A folder run, whatever mode the toggle shows when the listing lands.
            self._start_retime_worker(pairs, single=False)

        self._collect_folder_pairs_async(_on_pairs)

    def _start_retime_worker(self, pairs: list[tuple[Path, Path]], *, single: bool) -> None:
        """Resolve the output dir, check it's writable, then build+start the worker.

        *single* is the mode the run was requested in, not the toggle's state
        when a folder listing lands.
        """
        # Resolve output directory
        if self._custom_output_dir is not None:
            out_dir: Path | None = self._custom_output_dir
        else:
            out_dir = None

        # Pre-run writable check. When out_dir is None every output lands
        # next to its source video, so check the first video's parent.
        check_dir = out_dir if out_dir is not None else pairs[0][0].parent
        if not self._output_dir_writable(
            check_dir,
            self.tr("Output folder is not writable."),
            missing_summary=self.tr("That output folder no longer exists."),
        ):
            self.retime_button.setEnabled(True)
            return

        # Build and start worker
        self._begin_tool_run(len(pairs))
        self._total_pairs = len(pairs)

        # Single-file mode honors the per-file reference pick; a folder's videos
        # each get their own auto-resolution, so one override cannot apply.
        reference_override = self._reference_override if single else None

        worker = SubtitleRetimeWorker(
            self.config,
            pairs,
            output_dir=out_dir,
            overwrite=self.overwrite_checkbox.isChecked(),
            reference_override=reference_override,
        )
        worker.file_note.connect(self._on_file_note)
        self._start_queue_worker(worker)

    def _collect_single_pair(self) -> list[tuple[Path, Path]]:
        """Single-file mode: return [(video, subtitle)], or [] on failure."""
        video_str = self.video_file_selector.path_or_none()
        sub_str = self.subtitle_file_selector.path_or_none()

        if video_str is None:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Choose a video file before retiming subtitles.")))
            return []
        if sub_str is None:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Choose a subtitle file before retiming subtitles.")))
            return []

        video = Path(video_str)
        sub = Path(sub_str)

        if not video.is_file():
            self.show_screen_issue(ScreenIssue(summary=self.tr("That video file no longer exists."), details=video_str))
            return []
        if not sub.is_file():
            self.show_screen_issue(
                ScreenIssue(summary=self.tr("That subtitle file no longer exists."), details=sub_str)
            )
            return []

        return [(video, sub)]

    def _collect_folder_pairs_async(self, on_pairs: Callable[[list[tuple[Path, Path]]], None]) -> None:
        """Folder mode: resolve+scan both folders off the GUI thread, then call
        ``on_pairs`` on the GUI thread with the matched (video, subtitle) pairs
        (``[]`` when collection fails — screen-issue/log feedback already shown).

        The two directory listings (episode-number pairing plus the raw video
        count for the log message) can stall on a network share, so only the
        cheap ``is_dir()`` validation above runs synchronously; the scan itself
        is dispatched via :func:`run_off_thread`.
        """
        video_folder_str = self.video_folder_selector.path_or_none()
        sub_folder_str = self.subtitle_folder_selector.path_or_none()

        if video_folder_str is None:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Choose a video folder before retiming subtitles.")))
            on_pairs([])
            return
        if sub_folder_str is None:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Choose a subtitle folder before retiming subtitles.")))
            on_pairs([])
            return

        video_folder = Path(video_folder_str)
        sub_folder = Path(sub_folder_str)

        if not video_folder.is_dir():
            self.show_screen_issue(
                ScreenIssue(summary=self.tr("That video folder no longer exists."), details=video_folder_str)
            )
            on_pairs([])
            return
        if not sub_folder.is_dir():
            self.show_screen_issue(
                ScreenIssue(summary=self.tr("That subtitle folder no longer exists."), details=sub_folder_str)
            )
            on_pairs([])
            return

        language = subtitle_language(config_language(self.config))

        def _scan() -> object:
            all_videos = sorted(
                f
                for f in video_folder.iterdir()
                if f.is_file() and f.suffix.lower() in FilePairMatcher.VIDEO_EXTENSIONS and not is_junk_path(f.name)
            )
            # Same pairing as the preview above: no SAMI, prefer_retimed=False.
            file_pairs = FilePairMatcher.find_pairs_by_episode_number(
                video_folder,
                sub_folder,
                subtitle_extensions=RETIME_SUBTITLE_EXTENSIONS,
                prefer_retimed=False,
                language=language,
            )
            return all_videos, file_pairs

        def _apply(result: object) -> None:
            self._folder_scan_pending = False
            all_videos, file_pairs = cast("tuple[list[Path], list[FilePair]]", result)
            if not all_videos:
                self.show_screen_issue(ScreenIssue(summary=self.tr("No videos were found in that folder.")))
                on_pairs([])
                return
            total_videos = len(all_videos)
            n_matched = len(file_pairs)

            self.log_widget.append_success(
                tr_format(self.tr("Matched %1 of %2 video files."), str(n_matched), str(total_videos))
            )

            if n_matched < total_videos:
                matched_videos = {fp.video for fp in file_pairs}
                names, more = self._capped_names([v for v in all_videos if v not in matched_videos])
                # WARNING, not ERROR: this fires while collecting pairs, before
                # the run. An ERROR here raises the run_problem banner, which
                # never self-dismisses, so a run whose every matched pair
                # succeeded still ended showing "Some files could not be retimed."
                self.log_widget.append_warning(
                    tr_format(self.tr("No subtitle found for: %1 and %2 more."), names, more)
                    if more
                    else tr_format(self.tr("No subtitle found for: %1."), names)
                )

            if not file_pairs:
                self.show_screen_issue(
                    ScreenIssue(
                        summary=self.tr("No subtitle file could be matched to any video file in those folders.")
                    )
                )
                on_pairs([])
                return

            on_pairs([(fp.video, fp.subtitle) for fp in file_pairs])

        def _on_error(msg: str) -> None:
            self._folder_scan_pending = False
            # _scan lists the video folder AND pairs across both, so a failure
            # here is not necessarily the video folder's — and both folders
            # passed is_dir() above, so neither was unreachable. The real
            # message is what the user cannot see, so it is the Details.
            self.show_screen_issue(ScreenIssue(summary=self.tr("Those folders could not be scanned."), details=msg))
            on_pairs([])

        self._folder_scan_pending = True
        run_off_thread(self, _scan, _apply, _on_error)

    # ------------------------------------------------------------------
    # Worker signal slots
    # ------------------------------------------------------------------

    def _on_file_started(self, idx: int) -> None:
        self.progress_widget.set_status(
            tr_format(self.tr("Retiming file %1 of %2"), str(idx + 1), str(self._total_pairs))
        )

    def _on_file_note(self, idx: int, note: str) -> None:
        """Durable per-file detail (C-7/C-10): the engine that won. Unlike
        ``file_progress``, this always lands in the Activity log, so it survives
        past the moment the next status update overwrites the transient label.
        """
        self.log_widget.append_info(note)
