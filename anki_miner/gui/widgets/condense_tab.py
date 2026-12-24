"""Audio Condenser tab — condense media to dialogue-only audio.

Composes a single-file / folder mode toggle (a media
:class:`~anki_miner.gui.widgets.enhanced.FileSelector` plus an optional subtitle
selector per mode), a single-mode "Tracks…" menu (audio and embedded subtitle
track overrides), inline run options (padding, offset, output format,
condensed-subs toggle), an output-location row with an Overwrite checkbox, a Condense button, a
:class:`~anki_miner.gui.widgets.progress_widget.ProgressWidget` for overall queue
progress, and a :class:`~anki_miner.gui.widgets.log_widget.LogWidget` for per-file
pass/fail lines.

Structure and idioms are cloned from
:mod:`anki_miner.gui.widgets.subtitle_retime_tab` (mode toggle, off-thread
track probing, output-location row, worker lifecycle) — this tab is a sibling.

Guard contract:
- ffmpeg/ffprobe not found → Condense disabled, notice visible.
- Output directory not writable → Condense aborts with a screen issue.

Worker contract:
- Worker stored on ``self.worker_thread``.
- ``iter_close_workers()`` yields the active worker for
  :class:`~anki_miner.gui.controllers.background_tasks.BackgroundTaskController`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, cast

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.capabilities import CapabilityTarget
from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils.run_off_thread import run_off_thread
from anki_miner.gui.utils.run_options import RunOptionsMixin
from anki_miner.gui.widgets._tool_tab_base import _ToolTabBase, _ToolTabStrings
from anki_miner.gui.widgets.base import (
    PageWidth,
    ScreenIssue,
    cap_row_field,
    configure_card_layout,
    field_label,
    field_label_width,
)
from anki_miner.gui.widgets.dialogs import AudioTracksDialog, CondenseMetadataDialog, SubtitleTracksDialog
from anki_miner.gui.widgets.enhanced import (
    FileSelector,
    ModernButton,
    SectionHeader,
    accepts_suffixes,
    make_menu_button,
)
from anki_miner.gui.workers.condense_worker import (
    CondenseItem,
    CondenseOutputCollisionError,
    CondenseWorker,
    plan_condense_outputs,
)
from anki_miner.languages.registry import audio_title_language, config_language, get_profile, subtitle_language
from anki_miner.services.audio_condenser import CondenseStatus, EncoderUnavailableError
from anki_miner.services.audio_tagger import TrackMetadata, prefill_track_metadata
from anki_miner.utils import list_audio_streams
from anki_miner.utils.audio_track_detector import list_subtitle_streams, matches_language_tag, pick_audio_stream
from anki_miner.utils.ffmpeg_resolver import binary_available, resolve_ffmpeg, resolve_ffprobe
from anki_miner.utils.file_pairing import (
    CONDENSE_OUTPUT_EXTENSIONS,
    FilePairMatcher,
    is_condensed_output,
    output_path_identity,
    resolve_output_path,
)
from anki_miner.utils.file_utils import bounded_output_name, is_junk_path, safe_filename
from anki_miner.utils.i18n import tr_format

if TYPE_CHECKING:
    from anki_miner.utils.audio_track_detector import AudioStream, SubtitleStream
    from anki_miner.utils.file_pairing import FilePair

logger = logging.getLogger(__name__)

# Condenser-local media set (D12): the mining VIDEO_EXTENSIONS plus audio-only
# containers. Kept here — NOT in gui/constants.py — so the condenser can accept
# audio inputs and ``.vtt`` subtitles without changing mining behavior.
CONDENSE_VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".mkv", ".avi", ".m4v", ".mov"})
CONDENSE_AUDIO_EXTENSIONS: frozenset[str] = frozenset(
    {".mp3", ".m4a", ".m4b", ".aac", ".flac", ".opus", ".ogg", ".wav"}
)
CONDENSE_MEDIA_EXTENSIONS: frozenset[str] = CONDENSE_VIDEO_EXTENSIONS | CONDENSE_AUDIO_EXTENSIONS
CONDENSE_SUBTITLE_EXTENSIONS: tuple[str, ...] = (".ass", ".ssa", ".srt", ".vtt", ".lrc")


def _build_filter(label: str, extensions: Collection[str]) -> str:
    """Return a Qt file-dialog filter string for *extensions* (condenser-local)."""
    patterns = " ".join(f"*{ext}" for ext in sorted(extensions))
    return f"{label} ({patterns});;All Files (*)"


CONDENSE_MEDIA_FILE_FILTER = _build_filter("Media Files", CONDENSE_MEDIA_EXTENSIONS)
CONDENSE_SUBTITLE_FILE_FILTER = _build_filter("Subtitle Files", CONDENSE_SUBTITLE_EXTENSIONS)

# Option widget ranges.
_PADDING_MIN = 0
_PADDING_MAX = 10_000
_PADDING_STEP = 50
# Offset in seconds, like the mining screens' Subtitle Offset (E15); stored in
# config as milliseconds (condenser_offset_ms), converted at the widget.
_OFFSET_MIN_S = -600.0
_OFFSET_MAX_S = 600.0
_OFFSET_STEP_S = 0.1

#: What this screen saves itself, plus the counter every save raises.
_OWN_FIELDS = (
    "config_version",
    "condenser_padding_ms",
    "condenser_offset_ms",
    "condenser_output_format",
    "condenser_write_subtitles",
    "condenser_tag_outputs",
    "condenser_merge_output",
)


class CondenseTab(RunOptionsMixin, _ToolTabBase):
    """Tab for condensing media files to dialogue-only audio.

    Shared worker-signal slots, output-location slots, progress chrome, and the
    close contract live in :class:`~anki_miner.gui.widgets._tool_tab_base._ToolTabBase`.

    Args:
        config: Frozen application configuration.
        parent: Optional parent widget.

    Signals:
        run_options_changed: Emitted with a new ``AnkiMinerConfig`` when the user
            edits a run option (padding / offset / format / write-subs / tagging /
            merge), so the host persists ``condenser_*`` to ``gui_config.json``
            and they survive restart. The seed guard and the no-op check are
            :class:`~anki_miner.gui.utils.run_options.RunOptionsMixin`'s.
    """

    #: A label beside its control; a wider window buys gutters, not longer inputs.
    PAGE_WIDTH = PageWidth.PAGE

    #: Published so this screen's Cancel gets a live wait clock and the
    #: pinned bar gets a stage and a progress bar (D17, D22).
    TASK_ID = "tools.condense"
    TASK_OWNER = CapabilityTarget("subtitles", "condense")

    #: Where this tool last wrote — remembered separately from its inputs (D7).
    OUTPUT_HISTORY_KEY = "tools.condense.output"

    _PROBE_NAME = "ffmpeg"

    run_options_changed = pyqtSignal(object)  # Emits AnkiMinerConfig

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
        self._total_files: int = 0
        self._cancelled: bool = False
        # Per-run track selections for single-file mode; reset when the media
        # file changes (a pick must not silently carry over to a different file).
        self._audio_track_override: int | None = None
        self._subtitle_track_override: int | None = None
        # ffmpeg availability is cached per-config: probing it (resolve_ffmpeg /
        # resolve_ffprobe + shutil.which / Path.exists) is a PATH scan we must
        # not repeat on every read. Recomputed only here and in update_config().
        self._engine_is_available: bool = False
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
            run_problem=self.tr("Some files could not be condensed."),
            run_problem_single=self.tr("This file could not be condensed."),
            complete_line=lambda n: self.tr("Complete — %n file(s) processed", "", n),
            complete_skipped_line=lambda done, skipped: tr_format(
                self.tr("Complete — %n processed, %1 skipped", "", done), skipped
            ),
            all_skipped_line=lambda n: self.tr(
                "Nothing condensed — all %n skipped because their output already exists. "
                "Enable Overwrite to condense again.",
                "",
                n,
            ),
            select_output_folder=self.tr("Select Output Folder"),
            output_default=self.tr("Next to source"),
            task_title=self.tr("Audio condensing"),
        )

        self._setup_ui()
        self._apply_config_defaults()
        self._refresh_engine_state()

    def _item_total(self) -> int:
        return self._total_files

    def _typed_problem_summary(self, exc: BaseException) -> str | None:
        """ffmpeg-build faults stop the whole queue; say what they mean (E13). No repair."""
        if isinstance(exc, EncoderUnavailableError):
            return self.tr(
                "This ffmpeg build cannot write the chosen format. Pick another format, or install a different ffmpeg build."
            )
        return None

    def _item_status_summary(self, status: object) -> str | None:
        if status is CondenseStatus.NO_SOURCE:
            return self.tr("No subtitles found for this file. Choose a subtitle file.")
        if status is CondenseStatus.SUBTITLE_TRACK_NOT_FOUND:
            return self.tr("The chosen subtitle track is not in this file.")
        if status is CondenseStatus.BITMAP_ONLY:
            return self.tr("This file only has image subtitles, which can't be condensed.")
        if status is CondenseStatus.EXTRACT_FAILED:
            return self.tr("The subtitles inside this file could not be read. Choose a subtitle file.")
        if status is CondenseStatus.NO_DIALOGUE:
            return self.tr("No dialogue found in the subtitles for this file.")
        if status is CondenseStatus.NO_AUDIO:
            return self.tr("This file has no audio track.")
        return None

    def _offset_ms(self) -> int:
        """The offset as config and the worker store it: whole milliseconds."""
        return round(self.offset_spinbox.value() * 1000)

    # ------------------------------------------------------------------
    # Config refresh
    # ------------------------------------------------------------------

    def update_config(self, config: AnkiMinerConfig) -> None:
        """Adopt a new application config (e.g. after the ffmpeg path changes).

        A config change is exactly when ffmpeg can appear/disappear, so the
        availability cache is due a recompute here, except when only this screen's
        own options moved: leaving a number box saves it, and the re-probe would
        disable Condense under the click that left the box. Option-widget
        defaults are re-seeded only when idle AND only when the new config's
        condenser_* values actually differ from the live widgets: a run already
        in flight captured its own values, and an unrelated refresh (e.g. a
        header theme toggle) must not stomp what the user typed but hasn't yet
        committed. A re-seed skipped for a run happens in
        :meth:`_on_worker_finished`.
        """
        old_config, self.config = self.config, self.with_unsaved_run_options(config)
        idle = self.worker_thread is None or not self.worker_thread.isRunning()
        if idle and self._options_differ_from_widgets():
            self._apply_config_defaults()
        masked = replace(old_config, **{name: getattr(self.config, name) for name in _OWN_FIELDS})
        if masked != self.config:
            self._queue_engine_check()

    def _apply_config_defaults(self) -> None:
        """Seed the option widgets from the current config's persisted defaults.

        Inside :meth:`seeding` so the programmatic setValue/setChecked calls
        don't feed back through ``_on_option_changed`` and persist.
        """
        with self.seeding():
            self.padding_spinbox.setValue(self.config.condenser_padding_ms)
            self.offset_spinbox.setValue(self.config.condenser_offset_ms / 1000)
            idx = self.format_combo.findData(self.config.condenser_output_format)
            if idx >= 0:
                self.format_combo.setCurrentIndex(idx)
            self.write_subs_checkbox.setChecked(self.config.condenser_write_subtitles)
            self.tag_outputs_checkbox.setChecked(self.config.condenser_tag_outputs)
            self.merge_checkbox.setChecked(self.config.condenser_merge_output)

    def _options_differ_from_widgets(self) -> bool:
        """Whether the config's condenser_* values differ from the live widgets."""
        return (
            self.config.condenser_padding_ms != self.padding_spinbox.value()
            or self.config.condenser_offset_ms != self._offset_ms()
            or self.config.condenser_output_format != self.format_combo.currentData()
            or self.config.condenser_write_subtitles != self.write_subs_checkbox.isChecked()
            or self.config.condenser_tag_outputs != self.tag_outputs_checkbox.isChecked()
            or self.config.condenser_merge_output != self.merge_checkbox.isChecked()
        )

    def _on_option_changed(self, *_: object) -> None:
        """Persist an edited run option to config so it survives restart.

        Folds all six widgets into the config. :meth:`persist_run_options`
        no-ops while seeding and when nothing moved (the save/refresh loop guard).
        """
        self.persist_run_options(
            condenser_padding_ms=self.padding_spinbox.value(),
            condenser_offset_ms=self._offset_ms(),
            condenser_output_format=self.format_combo.currentData(),
            condenser_write_subtitles=self.write_subs_checkbox.isChecked(),
            condenser_tag_outputs=self.tag_outputs_checkbox.isChecked(),
            condenser_merge_output=self.merge_checkbox.isChecked(),
        )

    def _on_number_changed(self, *_: object) -> None:
        """Persist a stepped number once it settles (every step would save the whole config)."""
        self.persist_run_options_soon(
            condenser_padding_ms=self.padding_spinbox.value(), condenser_offset_ms=self._offset_ms()
        )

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
        layout.addWidget(self._create_options_section())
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

        # ffmpeg notice (shown when ffmpeg/ffprobe unavailable)
        self.engine_notice_label = QLabel(
            self.tr("ffmpeg not found; install it and put it on PATH to enable condensing.")
        )
        self.engine_notice_label.setWordWrap(True)
        self.engine_notice_label.hide()
        layout.addWidget(self.engine_notice_label)

        input_desc = QLabel(self.tr("Condense a video or audio file down to just its spoken dialogue."))
        input_desc.setObjectName("helper-text")
        input_desc.setWordWrap(True)
        layout.addWidget(input_desc)

        # One label column for all four path rows, so every field starts at the
        # same x (E04). Both modes share it: switching mode must not shift them.
        path_label_width = self._label_width()

        self._build_mode_row(
            layout,
            mode_label=self.tr("Mode:"),
            single_label=self.tr("Single File"),
            folder_label=self.tr("Folder"),
            single_tip=self.tr("Condense one selected media file."),
            folder_tip=self.tr("Condense every media file in a selected folder."),
            label_width=path_label_width,
        )

        # Single-mode selectors
        self.media_file_selector = FileSelector(
            label=self.tr("Media File:"),
            label_width=path_label_width,
            file_mode=True,
            file_filter=CONDENSE_MEDIA_FILE_FILTER,
            history_key="tools.condense.inputs",
            drop_validator=accepts_suffixes(
                CONDENSE_MEDIA_EXTENSIONS, self.tr("This field takes a video or audio file.")
            ),
        )
        # E08: the two track overrides are one "Tracks…" menu on this row; a
        # summary line appears only when a track is not automatic.
        self.audio_track_action = QAction(self.tr("Audio track…"), self)
        self.audio_track_action.triggered.connect(self._on_audio_tracks_clicked)
        self.subtitle_track_action = QAction(self.tr("Subtitle track…"), self)
        self.subtitle_track_action.triggered.connect(self._on_subtitle_tracks_clicked)
        self.tracks_button = make_menu_button(
            self.tr("Tracks…"),
            self.tr("Choose which audio or embedded subtitle track to condense."),
            [self.audio_track_action, self.subtitle_track_action],
        )
        self.media_row = QWidget()
        media_row_layout = QHBoxLayout(self.media_row)
        media_row_layout.setContentsMargins(0, 0, 0, 0)
        media_row_layout.setSpacing(SPACING.xs)
        media_row_layout.addWidget(self.media_file_selector, 1)
        media_row_layout.addWidget(self.tracks_button, 0, Qt.AlignmentFlag.AlignTop)
        layout.addWidget(self.media_row)

        self.subtitle_file_selector = FileSelector(
            label=self.tr("Subtitle File:"),
            label_width=path_label_width,
            placeholder=self.tr("Optional — found automatically"),
            file_mode=True,
            file_filter=CONDENSE_SUBTITLE_FILE_FILTER,
            history_key="tools.condense.inputs",
            drop_validator=accepts_suffixes(CONDENSE_SUBTITLE_EXTENSIONS, self.tr("This field takes a subtitle file.")),
        )
        layout.addWidget(self.subtitle_file_selector)

        # Reset the track overrides whenever the media file changes.
        self.media_file_selector.path_changed.connect(self._on_media_path_changed)
        # Picking an explicit subtitle file makes the embedded-track override
        # meaningless, so its row is disabled while a file is selected.
        self.subtitle_file_selector.path_changed.connect(self._on_subtitle_path_changed)

        self.track_summary_label = QLabel("")
        self.track_summary_label.setObjectName("row-meta")
        self.track_summary_label.hide()
        layout.addWidget(self.track_summary_label)

        # Folder-mode selectors (hidden by default)
        self.media_folder_selector = FileSelector(
            label=self.tr("Media Folder:"),
            label_width=path_label_width,
            file_mode=False,
            history_key="tools.condense.inputs",
        )
        self.media_folder_selector.hide()
        layout.addWidget(self.media_folder_selector)

        self.subtitle_folder_selector = FileSelector(
            label=self.tr("Subtitle Folder:"),
            label_width=path_label_width,
            file_mode=False,
            history_key="tools.condense.inputs",
        )
        self.subtitle_folder_selector.hide()
        layout.addWidget(self.subtitle_folder_selector)

        subfolder_hint = QLabel(
            self.tr(
                "Optional. When set, media is paired to subtitles by episode number; otherwise each file auto-detects."
            )
        )
        subfolder_hint.setObjectName("helper-text")
        subfolder_hint.setWordWrap(True)
        subfolder_hint.hide()
        self.subtitle_folder_hint = subfolder_hint
        layout.addWidget(subfolder_hint)

        group.setLayout(layout)
        return group

    def _label_width(self) -> int:
        """The label column the Input and Options cards share."""
        return field_label_width(
            self.tr("Media File:"),
            self.tr("Subtitle File:"),
            self.tr("Media Folder:"),
            self.tr("Subtitle Folder:"),
            self.tr("Padding:"),
            self.tr("Subtitle offset:"),
            self.tr("Format:"),
        )

    def _create_options_section(self) -> QFrame:
        group = QFrame()
        group.setObjectName("card")
        layout = QVBoxLayout()
        configure_card_layout(layout)

        layout.addWidget(SectionHeader(self.tr("Options")))

        label_width = self._label_width()

        # Padding
        padding_row = QHBoxLayout()
        padding_row.setSpacing(SPACING.xs)
        padding_row.addWidget(field_label(self.tr("Padding:"), label_width))
        self.padding_spinbox = QSpinBox()
        self.padding_spinbox.setRange(_PADDING_MIN, _PADDING_MAX)
        self.padding_spinbox.setSingleStep(_PADDING_STEP)
        self.padding_spinbox.setSuffix(self.tr(" ms"))
        self.padding_spinbox.setToolTip(self.tr("Silence kept on each side of every dialogue line before merging."))
        padding_row.addWidget(self.padding_spinbox)
        padding_row.addStretch()
        layout.addLayout(padding_row)

        # Offset: seconds, worded and signed like the mining screens (E15).
        offset_row = QHBoxLayout()
        offset_row.setSpacing(SPACING.xs)
        offset_row.addWidget(field_label(self.tr("Subtitle offset:"), label_width))
        self.offset_spinbox = QDoubleSpinBox()
        self.offset_spinbox.setRange(_OFFSET_MIN_S, _OFFSET_MAX_S)
        # Three decimals: config stores whole milliseconds, so a stored value
        # round-trips instead of rounding to 10 ms on the next edit (B4.4).
        self.offset_spinbox.setDecimals(3)
        self.offset_spinbox.setSingleStep(_OFFSET_STEP_S)
        self.offset_spinbox.setSuffix(self.tr(" seconds"))
        self.offset_spinbox.setToolTip(self.tr("Adjust subtitle timing (positive = later, negative = earlier)"))
        offset_row.addWidget(self.offset_spinbox)
        offset_row.addStretch()
        layout.addLayout(offset_row)

        # Output format
        format_row = QHBoxLayout()
        format_row.setSpacing(SPACING.xs)
        format_row.addWidget(field_label(self.tr("Format:"), label_width))
        self.format_combo = QComboBox()
        self.format_combo.addItem("MP3", "mp3")
        self.format_combo.addItem("Opus", "opus")
        self.format_combo.addItem("FLAC", "flac")
        format_row.addWidget(self.format_combo)
        format_row.addStretch()
        layout.addLayout(format_row)

        # Condensed-subtitle sidecars
        self.write_subs_checkbox = QCheckBox(self.tr("Also write condensed subtitles (SRT + LRC)"))
        self.write_subs_checkbox.setToolTip(
            self.tr("Write time-mapped .srt and .lrc files alongside the condensed audio.")
        )
        layout.addWidget(self.write_subs_checkbox)

        # Metadata tagging (Issue #113)
        self.tag_outputs_checkbox = QCheckBox(self.tr("Tag output files (title, album, artist…)"))
        self.tag_outputs_checkbox.setToolTip(
            self.tr("Review and edit music-library metadata for each output before condensing starts.")
        )
        layout.addWidget(self.tag_outputs_checkbox)

        # Persist any run-option edit to config (survives restart). The seed
        # guard keeps _apply_config_defaults' programmatic writes from persisting.
        for spinbox in (self.padding_spinbox, self.offset_spinbox):
            spinbox.valueChanged.connect(self._on_number_changed)
            spinbox.editingFinished.connect(self.flush_run_options)
        self.format_combo.currentIndexChanged.connect(self._on_option_changed)
        self.write_subs_checkbox.toggled.connect(self._on_option_changed)
        self.tag_outputs_checkbox.toggled.connect(self._on_option_changed)

        group.setLayout(layout)
        return group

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

        # Deliberately NOT persisted, unlike the six run options above. Ticking
        # overwrite in March must not still be ticked in June: off-by-default
        # each launch is the safety property, and a remembered destructive
        # default carries no reminder. Pinned by
        # tests/unit/test_run_option_persistence.py::test_overwrite_is_never_persisted.
        self.overwrite_checkbox = QCheckBox(self.tr("Overwrite existing condensed files"))
        self.overwrite_checkbox.setToolTip(
            self.tr("When unchecked, files whose condensed audio already exists are skipped, not overwritten.")
        )
        layout.addWidget(self.overwrite_checkbox)

        # Folder mode only: join the whole run into one file (F5). The parts are
        # staged in a temp folder by the worker, so only the merged file lands
        # in the output folder.
        self.merge_row_widget = QWidget()
        merge_row = QHBoxLayout(self.merge_row_widget)
        merge_row.setContentsMargins(0, 0, 0, 0)
        merge_row.setSpacing(SPACING.xs)

        self.merge_checkbox = QCheckBox(self.tr("Merge into one file"))
        self.merge_checkbox.setToolTip(
            self.tr("Join every condensed file in the folder into a single output, in queue order.")
        )
        merge_row.addWidget(self.merge_checkbox)

        self.merge_name_edit = QLineEdit()
        self.merge_name_edit.setPlaceholderText(self.tr("Output name (defaults to the folder's name)"))
        self.merge_name_edit.setEnabled(False)
        merge_row.addWidget(self.merge_name_edit, 1)
        cap_row_field(self.merge_name_edit, self.merge_checkbox.sizeHint().width(), SPACING.xs)
        merge_row.addStretch()

        self.merge_checkbox.toggled.connect(self.merge_name_edit.setEnabled)
        self.merge_checkbox.toggled.connect(self._on_option_changed)
        self.merge_row_widget.hide()  # single-file mode is the default
        layout.addWidget(self.merge_row_widget)

        group.setLayout(layout)
        return group

    def _create_action_buttons(self) -> None:
        """Build the two run controls. They live in the pinned bar (D6).

        No Actions card any more: a card whose entire content moved to the bar
        would be a heading over nothing.
        """
        self.condense_button = ModernButton(self.tr("Condense Audio"), variant="primary")
        self.condense_button.clicked.connect(self._on_condense)
        # Base slots (queue-finished re-enable) act on the tool's primary button.
        self._primary_button = self.condense_button

        self.cancel_button = ModernButton(self.tr("Cancel"), variant="secondary")
        self.cancel_button.clicked.connect(self._on_cancel)
        self.cancel_button.hide()

    # ------------------------------------------------------------------
    # Engine / availability state
    # ------------------------------------------------------------------

    def _probe_engine(self) -> Callable[[], object]:
        """Probe ffmpeg availability (the Condense guard) for the current config."""
        config = self.config
        return lambda: self._compute_ffmpeg_available(config)

    def _ffmpeg_available(self) -> bool:
        """Return the cached ffmpeg availability (probed once per config)."""
        return self._engine_is_available

    def _compute_ffmpeg_available(self, config: AnkiMinerConfig) -> bool:
        """Probe whether both ffmpeg and ffprobe are reachable for the config.

        Runs the PATH scan (resolve_ffmpeg / resolve_ffprobe + shutil.which /
        Path.exists). Called only from ``__init__`` and after a config change —
        readers use the cached bool via :meth:`_ffmpeg_available`.
        """
        return self._binary_available(resolve_ffmpeg(config)) and self._binary_available(resolve_ffprobe(config))

    @staticmethod
    def _binary_available(resolved: str) -> bool:
        """Return whether *resolved* (a PATH literal or explicit path) is reachable."""
        return binary_available(resolved)

    # ------------------------------------------------------------------
    # Mode toggle
    # ------------------------------------------------------------------

    def _apply_mode(self, single: bool) -> None:
        # Folder mode auto-detects the track per file; no per-file pick.
        self.media_row.setVisible(single)
        self.media_file_selector.setVisible(single)
        self.subtitle_file_selector.setVisible(single)
        self.media_folder_selector.setVisible(not single)
        self.subtitle_folder_selector.setVisible(not single)
        self.subtitle_folder_hint.setVisible(not single)
        self.merge_row_widget.setVisible(not single)
        self._refresh_track_summary()

    # ------------------------------------------------------------------
    # Track selection (single-file mode)
    # ------------------------------------------------------------------

    def _on_media_path_changed(self, new_path: str) -> None:
        """Reset both track overrides when the media file changes."""
        self._audio_track_override = None
        self._subtitle_track_override = None
        self._refresh_track_summary()

    def _on_subtitle_path_changed(self, new_path: str) -> None:
        """Disable "Subtitle track…" when an explicit subtitle file is picked."""
        self.subtitle_track_action.setEnabled(not new_path.strip())

    def _refresh_track_summary(self) -> None:
        """Say which track is forced, only when one is (E08)."""
        parts: list[str] = []
        if self._audio_track_override is not None:
            parts.append(tr_format(self.tr("Audio: track %1"), str(self._audio_track_override + 1)))
        if self._subtitle_track_override is not None:
            parts.append(tr_format(self.tr("Subtitles: embedded track %1"), str(self._subtitle_track_override + 1)))
        self.track_summary_label.setText(" · ".join(parts))
        self.track_summary_label.setVisible(bool(parts) and self.file_mode_button.isChecked())

    def _report_probe_failure(self, summary: str, details: str) -> None:
        """One shape for both ffprobe failures: sentence here, ffprobe output in Details.

        No repair button: ffmpeg/ffprobe are PATH-or-bundle only and no settings
        panel writes ``config.ffmpeg_location``, so "Open Media Settings" landed
        on a page of card audio/screenshot fields. A banner without a plausible
        repair omits the button.
        """
        self.show_screen_issue(ScreenIssue(summary=summary, details=details))

    def _on_audio_tracks_clicked(self) -> None:
        """Open AudioTracksDialog to pick which audio track to condense."""
        # Not a fresh attempt (D24): opening the picker must not clear a real
        # run failure still on screen.
        media_path = self.media_file_selector.path_or_none()
        if media_path is None:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Choose a media file first.")))
            return
        media_file = Path(media_path)
        if not media_file.is_file():
            self.show_screen_issue(
                ScreenIssue(summary=self.tr("That media file no longer exists."), details=media_path)
            )
            return

        ffprobe_cmd = resolve_ffprobe(self.config)
        # Probe off the GUI thread — ffprobe on a large file can block long
        # enough to freeze the UI. Disable the button so a second click can't
        # spawn a parallel probe; re-enabled in both callbacks.
        self.audio_track_action.setEnabled(False)

        def _probe() -> object:
            return list_audio_streams(media_file, ffprobe_cmd=ffprobe_cmd)

        def _on_streams(result: object) -> None:
            try:
                self.audio_track_action.setEnabled(True)
            except RuntimeError:
                # Tab torn down while the probe was in flight (its C++ button is
                # gone); the queued callback has nothing live to update.
                return
            if self.media_file_selector.path_or_none() != media_path:
                return
            streams = cast("list[AudioStream]", result)
            if not streams:
                QMessageBox.information(
                    self,
                    self.tr("No Audio Tracks"),
                    self.tr("This file has no audio tracks."),
                )
                return

            language = config_language(self.config)
            auto_stream = pick_audio_stream(
                streams, get_profile(language).audio_track_codes, audio_title_language(language)
            )
            dialog = AudioTracksDialog(
                streams=streams,
                current_override=self._audio_track_override,
                auto_detected=auto_stream,
                parent=self,
            )
            if dialog.exec() == AudioTracksDialog.DialogCode.Accepted:
                if self.media_file_selector.path_or_none() != media_path:
                    return
                self._audio_track_override = dialog.selected_override()
                self._refresh_track_summary()

        def _on_probe_error(msg: str) -> None:
            logger.error("Failed to probe audio tracks: %s", msg)
            try:
                self.audio_track_action.setEnabled(True)
            except RuntimeError:
                return
            self._report_probe_failure(self.tr("Audio tracks could not be read."), msg)

        run_off_thread(self, _probe, _on_streams, _on_probe_error)

    def _on_subtitle_tracks_clicked(self) -> None:
        """Open SubtitleTracksDialog to pick which embedded subtitle track to use."""
        # Not a fresh attempt (D24): opening the picker must not clear a real
        # run failure still on screen.
        media_path = self.media_file_selector.path_or_none()
        if media_path is None:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Choose a media file first.")))
            return
        media_file = Path(media_path)
        if not media_file.is_file():
            self.show_screen_issue(
                ScreenIssue(summary=self.tr("That media file no longer exists."), details=media_path)
            )
            return

        ffprobe_cmd = resolve_ffprobe(self.config)
        self.subtitle_track_action.setEnabled(False)

        def _probe() -> object:
            return list_subtitle_streams(media_file, ffprobe_cmd)

        def _on_streams(result: object) -> None:
            try:
                # One action now carries both "probe in flight" and "an explicit
                # subtitle file makes this moot"; re-enable only for the first.
                self.subtitle_track_action.setEnabled(not self.subtitle_file_selector.path_or_none())
            except RuntimeError:
                return
            # The pick belongs to the file that was probed, as in the audio handler.
            if self.media_file_selector.path_or_none() != media_path:
                return
            streams = cast("list[SubtitleStream]", result)
            if not streams:
                QMessageBox.information(
                    self,
                    self.tr("No Subtitle Tracks"),
                    self.tr("No embedded subtitle tracks detected in this file."),
                )
                return

            # Caller computes the auto-detected stream: the first JP-tagged text
            # track, else None (the worker then falls back to the first text track).
            codes = get_profile(config_language(self.config)).audio_track_codes
            auto_stream = next(
                (s for s in streams if s.is_text and matches_language_tag(s.language_tag, codes)),
                None,
            )
            dialog = SubtitleTracksDialog(
                streams=streams,
                current_override=self._subtitle_track_override,
                auto_detected=auto_stream,
                parent=self,
            )
            if dialog.exec() == SubtitleTracksDialog.DialogCode.Accepted:
                if self.media_file_selector.path_or_none() != media_path:
                    return
                self._subtitle_track_override = dialog.selected_override()
                self._refresh_track_summary()

        def _on_probe_error(msg: str) -> None:
            logger.error("Failed to probe subtitle tracks: %s", msg)
            try:
                self.subtitle_track_action.setEnabled(not self.subtitle_file_selector.path_or_none())
            except RuntimeError:
                return
            self._report_probe_failure(self.tr("Subtitle tracks could not be read."), msg)

        run_off_thread(self, _probe, _on_streams, _on_probe_error)

    # ------------------------------------------------------------------
    # Condense
    # ------------------------------------------------------------------

    def _on_condense(self) -> None:
        """Validate then start the CondenseWorker."""
        if not self._ffmpeg_available():
            # Should not happen (button disabled), but guard anyway.
            return

        # Reentrancy guard: a prior run's QThread may still be tearing down when
        # queue_finished re-enabled the button. Never reassign self.worker_thread
        # over a live thread.
        if self.worker_thread is not None and self.worker_thread.isRunning():
            return
        self.flush_run_options()

        # A fresh attempt supersedes the complaint about the last one -- both a
        # refusal ("Choose a media file first") and a problem the previous run
        # logged through `_ToolTabBase._on_log_problem`, which nothing else ever
        # cleared. After the reentrancy guard, before anything that re-raises.
        self._clear_last_attempt()

        # Clear the log before collecting: pair collection logs the pairing
        # summary ("Matched N of M") we must not wipe afterwards.
        self.log_widget.clear_log()
        self.progress_widget.reset()

        if not self.media_file_selector.isHidden():
            # Single-file mode: no directory scan, stays synchronous.
            items = self._collect_single_item()
            if not items:
                return
            self._continue_condense(items, single=True)
            return

        # Folder mode: episode-number pairing scans two directories, which can
        # stall on a network share — run it off the GUI thread and continue
        # from its completion callback. Disabled here (not just at
        # worker-start) so a second click during the scan can't fire a second
        # concurrent scan.
        self.condense_button.setEnabled(False)

        def _on_items(items: list[CondenseItem]) -> None:
            if not items:
                self.condense_button.setEnabled(True)
                return
            # A folder run, whatever mode the toggle shows when the listing lands.
            self._continue_condense(items, single=False)

        self._collect_folder_items_async(_on_items)

    def _plan_merged_output(self, items: list[CondenseItem], out_dir: Path | None, output_format: str) -> Path | None:
        """Resolve the single output path of a merge run, or None to abort.

        The name is what the user typed, else the source folder's own name; an
        existing merged file is a run-level refusal rather than a per-file skip,
        because a merge run that skipped its only output would report success
        and write nothing.
        """
        merge_dir = out_dir if out_dir is not None else items[0].media.parent
        folder_str = self.media_folder_selector.path_or_none()
        default_stem = Path(folder_str).name if folder_str else items[0].media.parent.name
        # safe_filename turns "" into "unnamed", so only sanitize a real entry.
        typed = self.merge_name_edit.text().strip()
        # The name is used whole: Path.stem would cut "Show.S01" to "Show", so two
        # seasons would share one file. Only a typed output extension is dropped.
        stem = safe_filename(typed) if typed else safe_filename(default_stem)
        base, dot, ext = stem.rpartition(".")
        if typed and dot and base and f".{ext.lower()}" in CONDENSE_OUTPUT_EXTENSIONS:
            stem = base
        merge_into = resolve_output_path(merge_dir, bounded_output_name(stem, f".{output_format}", merge_dir))
        if merge_into.exists() and not self.overwrite_checkbox.isChecked():
            self.show_screen_issue(
                ScreenIssue(
                    summary=self.tr("That merged file already exists. Rename it, or tick Overwrite."),
                    details=str(merge_into),
                )
            )
            return None
        return merge_into

    def _continue_condense(self, items: list[CondenseItem], *, single: bool) -> None:
        """Plan outputs, validate, optionally collect metadata, then start the worker.

        *single* is the mode the run was requested in: a folder listing runs off
        the GUI thread, and the toggle may have moved by the time it lands.
        """
        out_dir = self._custom_output_dir
        output_format = str(self.format_combo.currentData())

        merge_into: Path | None = None
        output_paths: list[Path] = []
        if not single and self.merge_checkbox.isChecked():
            merge_into = self._plan_merged_output(items, out_dir, output_format)
            if merge_into is None:
                self.condense_button.setEnabled(True)
                return
            # An earlier run's merged file sits beside its sources, and the scan
            # cannot tell it from them by name. The file this run overwrites is
            # never one of its inputs, or the old season is joined in again.
            merged = output_path_identity(merge_into)
            items = [item for item in items if output_path_identity(item.media) != merged]
            if not items:
                self.show_screen_issue(ScreenIssue(summary=self.tr("No media files were found in that folder.")))
                self.condense_button.setEnabled(True)
                return
            # The parts are staged by the worker in its own temp folder, so
            # there is nothing to plan or collision-check per item here.
        else:
            try:
                output_paths = plan_condense_outputs(items, out_dir, output_format)
            except CondenseOutputCollisionError as exc:
                details = "\n".join(
                    f"{output}: {', '.join(str(source) for source in sources)}"
                    for output, sources in exc.collisions.items()
                )
                self.show_screen_issue(
                    ScreenIssue(
                        summary=self.tr("Multiple media files would write to the same output file."),
                        details=details,
                    )
                )
                self.condense_button.setEnabled(True)
                return

        # Pre-run writable check. When out_dir is None every output lands next to
        # its source media, so check the first item's parent.
        check_dir = out_dir if out_dir is not None else items[0].media.parent
        if not self._output_dir_writable(
            check_dir,
            self.tr("Output folder is not writable."),
            missing_summary=self.tr("That output folder no longer exists."),
        ):
            self.condense_button.setEnabled(True)
            return

        # Metadata editor (Issue #113): after every validation so the user
        # never fills the table only to hit an abort. Cancel aborts the run.
        merge_metadata: TrackMetadata | None = None
        if self.tag_outputs_checkbox.isChecked():
            if merge_into is not None:
                # One output, so one row: the merged file's own name, and no
                # track number (a season is not track 1 of anything).
                prefill = [
                    replace(
                        prefill_track_metadata([items[0].media])[0],
                        title=merge_into.stem,
                        track=None,
                    )
                ]
                dialog = CondenseMetadataDialog([merge_into.name], prefill, parent=self)
                if dialog.exec() != QDialog.DialogCode.Accepted:
                    self.condense_button.setEnabled(True)
                    return
                merge_metadata = dialog.metadata()[0]
            else:
                prefill = prefill_track_metadata([item.media for item in items])
                dialog = CondenseMetadataDialog([item.media.name for item in items], prefill, parent=self)
                if dialog.exec() != QDialog.DialogCode.Accepted:
                    self.condense_button.setEnabled(True)
                    return
                items = [replace(item, metadata=meta) for item, meta in zip(items, dialog.metadata(), strict=True)]

        # The merge is one more step in the run, emitted by the worker as an
        # extra queue item, so the bar counts it.
        total_steps = len(items) + (1 if merge_into is not None else 0)
        self._begin_tool_run(total_steps)
        self._total_files = total_steps

        # Single-file mode honors the per-file track picks; folder mode auto-detects.
        audio_override = self._audio_track_override if single else None
        subtitle_override = self._subtitle_track_override if single else None

        worker = CondenseWorker(
            self.config,
            items,
            output_dir=out_dir,
            output_paths=output_paths or None,
            overwrite=self.overwrite_checkbox.isChecked(),
            padding_ms=self.padding_spinbox.value(),
            offset_ms=self._offset_ms(),
            output_format=output_format,
            bitrate_kbps=self.config.condenser_bitrate_kbps,
            filtered_chars=self.config.condenser_filtered_chars,
            write_subs=self.write_subs_checkbox.isChecked(),
            audio_track_override=audio_override,
            subtitle_track_override=subtitle_override,
            merge_into=merge_into,
            merge_metadata=merge_metadata,
        )
        worker.file_note.connect(self._on_file_note)
        self._start_queue_worker(worker)

    def _collect_single_item(self) -> list[CondenseItem]:
        media_str = self.media_file_selector.path_or_none()
        sub_str = self.subtitle_file_selector.path_or_none()

        if media_str is None:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Choose a media file before condensing.")))
            return []

        media = Path(media_str)
        if not media.is_file():
            self.show_screen_issue(ScreenIssue(summary=self.tr("That media file no longer exists."), details=media_str))
            return []

        external_sub: Path | None = None
        if sub_str is not None:
            sub = Path(sub_str)
            if not sub.is_file():
                self.show_screen_issue(
                    ScreenIssue(summary=self.tr("That subtitle file no longer exists."), details=sub_str)
                )
                return []
            external_sub = sub

        return [CondenseItem(media, external_sub)]

    def _collect_folder_items_async(self, on_items: Callable[[list[CondenseItem]], None]) -> None:
        """Folder mode: resolve+scan off the GUI thread, then call ``on_items``
        on the GUI thread with the collected items (``[]`` on failure —
        screen-issue/log feedback already shown).

        The directory listing(s) can stall on a network share, so only the
        cheap ``is_dir()`` validation below runs synchronously; the scan
        itself is dispatched via :func:`run_off_thread`.
        """
        media_folder_str = self.media_folder_selector.path_or_none()
        sub_folder_str = self.subtitle_folder_selector.path_or_none()

        if media_folder_str is None:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Choose a media folder before condensing.")))
            on_items([])
            return

        media_folder = Path(media_folder_str)
        if not media_folder.is_dir():
            self.show_screen_issue(
                ScreenIssue(summary=self.tr("That media folder no longer exists."), details=media_folder_str)
            )
            on_items([])
            return

        # Optional subtitle folder → episode-number pairing (condenser extension
        # sets, incl. audio inputs and .vtt).
        if sub_folder_str is not None:
            sub_folder = Path(sub_folder_str)
            if not sub_folder.is_dir():
                self.show_screen_issue(
                    ScreenIssue(summary=self.tr("That subtitle folder no longer exists."), details=sub_folder_str)
                )
                on_items([])
                return
            self._pair_folder_items_async(media_folder, sub_folder, on_items)
            return

        # No subtitle folder → per-file auto-detection over the media folder.
        self._scan_folder_async(
            media_folder,
            lambda f: f.suffix.lower() in CONDENSE_MEDIA_EXTENSIONS and not is_condensed_output(f),
            lambda media_files: on_items([CondenseItem(m, None) for m in media_files]),
            empty_summary=self.tr("No media files were found in that folder."),
            failed_summary=self.tr("That media folder could not be scanned."),
        )

    def _pair_folder_items_async(
        self, media_folder: Path, sub_folder: Path, on_items: Callable[[list[CondenseItem]], None]
    ) -> None:
        language = subtitle_language(config_language(self.config))

        def _scan() -> object:
            all_media = sorted(
                f
                for f in media_folder.iterdir()
                if f.is_file()
                and f.suffix.lower() in CONDENSE_MEDIA_EXTENSIONS
                and not is_condensed_output(f)
                and not is_junk_path(f.name)
            )
            file_pairs = FilePairMatcher.find_pairs_by_episode_number(
                media_folder,
                sub_folder,
                video_extensions=CONDENSE_MEDIA_EXTENSIONS,
                subtitle_extensions=CONDENSE_SUBTITLE_EXTENSIONS,
                language=language,
            )
            # An earlier run's output shares its source's episode number and
            # sorts after it ("Ep 01." < "Ep 01_condensed"), so the source keeps
            # the match; the output's own pair is dropped here.
            file_pairs = [fp for fp in file_pairs if not is_condensed_output(fp.video)]
            return all_media, file_pairs

        def _apply(result: object) -> None:
            self._folder_scan_pending = False
            all_media, file_pairs = cast("tuple[list[Path], list[FilePair]]", result)
            if not all_media:
                self.show_screen_issue(ScreenIssue(summary=self.tr("No media files were found in that folder.")))
                on_items([])
                return
            total_media = len(all_media)
            n_matched = len(file_pairs)

            self.log_widget.append_success(
                tr_format(self.tr("Matched %1 of %2 media files."), str(n_matched), str(total_media))
            )

            if n_matched < total_media:
                matched_media = {fp.video for fp in file_pairs}
                names, more = self._capped_names([m for m in all_media if m not in matched_media])
                # WARNING, not ERROR: this fires while collecting items, before
                # the run. An ERROR here raises the run_problem banner, which
                # never self-dismisses, so a fully successful run still ended
                # showing "Some files could not be condensed."
                self.log_widget.append_warning(
                    tr_format(self.tr("No subtitle found for: %1 and %2 more."), names, more)
                    if more
                    else tr_format(self.tr("No subtitle found for: %1."), names)
                )

            if not file_pairs:
                self.show_screen_issue(
                    ScreenIssue(
                        summary=self.tr("No subtitle file could be matched to any media file in those folders.")
                    )
                )
                on_items([])
                return

            on_items([CondenseItem(fp.video, fp.subtitle) for fp in file_pairs])

        def _on_error(msg: str) -> None:
            self._folder_scan_pending = False
            # _scan lists the media folder AND pairs across both, so a failure
            # here is not necessarily the media folder's, and both folders
            # already passed is_dir(). The real message is the Details.
            self.show_screen_issue(ScreenIssue(summary=self.tr("Those folders could not be scanned."), details=msg))
            on_items([])

        self._folder_scan_pending = True
        run_off_thread(self, _scan, _apply, _on_error)

    # ------------------------------------------------------------------
    # Worker signal slots
    # ------------------------------------------------------------------

    def _on_worker_finished(self) -> None:
        """Release the QThread, then adopt options that changed during the run (a profile switch)."""
        super()._on_worker_finished()
        if self._options_differ_from_widgets():
            self._apply_config_defaults()

    def _on_file_started(self, idx: int) -> None:
        self.progress_widget.set_status(
            tr_format(self.tr("Condensing file %1 of %2"), str(idx + 1), str(self._total_files))
        )

    def _on_file_note(self, idx: int, note: str) -> None:
        """Durable per-file detail: a sidecar write or tagging failure.

        Unlike ``file_progress``, this always lands in the run log, so it
        survives past the moment the next file overwrites the transient label.
        """
        self.log_widget.append_warning(note)
