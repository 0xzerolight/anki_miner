"""Download tab — standalone yt-dlp downloader (Utilities → Download).

Paste URLs (one per line, any yt-dlp-supported site), pick a format preset or
a raw yt-dlp format string, optionally grab subtitles and embed
thumbnail/metadata, and download into a folder of your choice. A plain
downloader tool: nothing here feeds the mining pipeline.

Structure and idioms are cloned from
:mod:`anki_miner.gui.widgets.condense_tab` (options persistence via
:class:`~anki_miner.gui.utils.run_options.RunOptionsMixin`, off-thread
availability probe, output-location row, worker lifecycle) — this tab is a
sibling.

Guard contract:
- yt-dlp not found → Download disabled, notice visible.
- Output directory not writable → Download aborts, error logged.

Worker contract:
- Worker stored on ``self.worker_thread``.
- ``iter_close_workers()`` yields the active worker for
  :class:`~anki_miner.gui.controllers.background_tasks.BackgroundTaskController`.
"""

from __future__ import annotations

import dataclasses
import logging
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import urlsplit

from PyQt6.QtCore import QStandardPaths, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import YtdlpNotFoundError
from anki_miner.gui.capabilities import CapabilityTarget
from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils.dialog_paths import display_path
from anki_miner.gui.utils.language_names import (
    COMMON_SUBTITLE_LANGS,
    language_display_name,
    parse_lang_list,
)
from anki_miner.gui.utils.run_off_thread import still_running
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
from anki_miner.gui.widgets.base.ytdlp_availability import YtdlpAvailabilityMixin, YtdlpStrings
from anki_miner.gui.widgets.dialogs.language_picker_dialog import LanguagePickerDialog
from anki_miner.gui.widgets.dialogs.playlist_picker_dialog import PlaylistPickerDialog
from anki_miner.gui.widgets.enhanced import ModernButton, SectionHeader
from anki_miner.gui.workers.base_worker import CancellableWorker
from anki_miner.gui.workers.download_probe_worker import (
    DownloadPlaylistResolveWorker,
    DownloadTracksProbeWorker,
)
from anki_miner.gui.workers.download_worker import DownloadWorker
from anki_miner.languages.registry import config_language, get_profile
from anki_miner.services.audio_fetch_common import redact_url_for_log
from anki_miner.services.media_downloader import (
    FORMAT_PRESETS,
    PLAYLIST_PROBE_MAX,
    SUBTITLES_ONLY_PRESET,
    DownloadOptions,
    DownloadPlaylist,
    MediaDownloaderService,
    UrlTracks,
)
from anki_miner.utils.i18n import tr_format

logger = logging.getLogger(__name__)

#: The Quality combo's last item (E08): the raw yt-dlp format string. Only the
#: combo carries it; config keeps ``downloader_format_preset`` (the last real
#: preset) and ``downloader_custom_format`` (non-empty means raw mode), exactly
#: as before, so a stored custom format selects this item on load.
CUSTOM_FORMAT_ITEM = "__custom__"


class DownloadTab(RunOptionsMixin, YtdlpAvailabilityMixin, _ToolTabBase):
    """Tab for downloading media from URLs via yt-dlp.

    Shared worker-signal slots, output-location slots, progress chrome, and the
    close contract live in :class:`~anki_miner.gui.widgets._tool_tab_base._ToolTabBase`.

    Args:
        config: Frozen application configuration.
        parent: Optional parent widget.

    Signals:
        run_options_changed: Emitted with a new ``AnkiMinerConfig`` when the user
            edits a run option (preset / custom format / subs / embeds), so the
            host persists ``downloader_*`` to ``gui_config.json`` and they
            survive restart. Same mechanism as ``CondenseTab``.
    """

    #: A label beside its control; a wider window buys gutters, not longer inputs.
    PAGE_WIDTH = PageWidth.PAGE

    #: Published so this screen's Cancel gets a live wait clock and the
    #: pinned bar gets a stage and a progress bar (D17, D22).
    TASK_ID = "tools.download"
    TASK_OWNER = CapabilityTarget("subtitles", "download")

    #: Where this tool last wrote — remembered separately from its inputs (D7).
    OUTPUT_HISTORY_KEY = "tools.download.output"

    _PROBE_NAME = "yt-dlp"

    run_options_changed = pyqtSignal(object)  # Emits AnkiMinerConfig

    #: The banner's "Download yt-dlp" repair. gui/app.py routes it to
    #: BackgroundTaskController.start_ytdlp_update(force=True) — this screen owns
    #: no worker of its own.
    ytdlp_download_requested = pyqtSignal()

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
        self._total_urls: int = 0
        self._run_urls: list[str] = []
        self._cancelled: bool = False
        # The raw --sub-langs value. Held here rather than read off a widget:
        # the picker can return a yt-dlp expression no combo could represent.
        self._sub_langs: str = config.downloader_subtitle_langs
        # Last successful track probe, offered to the subtitle picker so it can
        # show what this URL really carries. Session-only.
        self._detected: UrlTracks | None = None
        self._probe_worker: DownloadTracksProbeWorker | None = None
        self._playlist_worker: DownloadPlaylistResolveWorker | None = None
        # The URL text of the line the in-flight resolve will replace. Text,
        # not an index: the user can edit the box while the probe runs.
        self._pending_playlist_url: str = ""
        # Playlist URL -> next entry position to fetch. A URL is present only
        # while its last batch was truncated; session-only.
        self._playlist_cursor: dict[str, int] = {}
        # yt-dlp availability is cached per-config: resolving it re-hashes the
        # managed binary, so it must not run on every read. Recomputed only in
        # __init__ and update_config(); the copy lives here so each literal stays
        # in this tab's tr-context.
        self._ytdlp_strings = YtdlpStrings(
            missing=self.tr("yt-dlp is not installed, so downloads cannot run."),
            download_action=self.tr("Download yt-dlp"),
            downloading=self.tr("Downloading yt-dlp…"),
            failed=self.tr("yt-dlp could not be downloaded."),
            retry_action=self.tr("Try again"),
        )
        default_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
        self._default_download_dir = Path(default_dir) if default_dir else Path.home()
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
            run_problem=self.tr("Some URLs could not be downloaded."),
            run_problem_single=self.tr("This URL could not be downloaded."),
            complete_line=lambda n: self.tr("Complete — %n downloaded", "", n),
            complete_skipped_line=lambda done, skipped: tr_format(
                self.tr("Complete — %n downloaded, %1 already present", "", done), skipped
            ),
            all_skipped_line=lambda n: self.tr(
                "Nothing downloaded — all %n already present in the download folder.", "", n
            ),
            select_output_folder=self.tr("Select Download Folder"),
            output_default=display_path(self._default_download_dir),
            output_default_path=str(self._default_download_dir),
            task_title=self.tr("Media download"),
        )

        self._setup_ui()
        self._apply_config_defaults()
        self._refresh_engine_state()

    def _item_total(self) -> int:
        return self._total_urls

    def _typed_problem_summary(self, exc: BaseException) -> str | None:
        if isinstance(exc, YtdlpNotFoundError):
            return self.tr("yt-dlp is not installed, so downloads cannot run.")
        return None

    def _problem_repair(self) -> tuple[str, str, Callable[[], None]] | None:
        """Most download failures are an out-of-date yt-dlp (E13)."""
        return (
            "tools.download.ytdlp",
            self.tr("Update yt-dlp"),
            lambda: self._reveal_setting("youtube.ytdlp_update"),
        )

    # ------------------------------------------------------------------
    # Config refresh
    # ------------------------------------------------------------------

    #: True once a config with other downloader_* values arrived during a run.
    _reseed_after_run: bool = False

    def update_config(self, config: AnkiMinerConfig) -> None:
        """Adopt a new application config (e.g. after the yt-dlp path changes).

        Only a non-``downloader_*`` field can make yt-dlp appear/disappear, so
        the availability probe (a managed-binary re-hash) is skipped when the
        incoming config differs solely in those fields. Option-widget defaults
        are re-seeded only when idle AND actually differing — a run in flight
        captured its own values, and a refresh must not stomp uncommitted edits.
        Options that change mid-run (a profile switch) are re-seeded when the
        run ends. A mining-language switch re-seeds even mid-run: the subtitle
        and audio languages are language-scoped, and the run already holds its
        own DownloadOptions.
        """
        old_config, self.config = self.config, config
        idle = self.worker_thread is None or not self.worker_thread.isRunning()
        language_switched = config_language(old_config) != config_language(config)
        if language_switched or (idle and self._options_differ_from_widgets()):
            self._apply_config_defaults()
        downloader_fields = {f.name for f in dataclasses.fields(config) if f.name.startswith("downloader_")}
        if not idle and any(getattr(old_config, name) != getattr(config, name) for name in downloader_fields):
            self._reseed_after_run = True
        # MainWindow bumps config_version on every update, so it never counts as a change.
        masked = dataclasses.replace(
            old_config,
            config_version=config.config_version,
            **{name: getattr(config, name) for name in downloader_fields},
        )
        if masked != config:
            self._refresh_engine_state()

    def _ensure_audio_lang_item(self, code: str, suffix: str = "") -> None:
        """Add *code* to the audio combo if it is missing, without persisting.

        Shared by the config seed (a detected-only code saved last session is
        not in the curated list) and the track probe. Seeding nests: the config
        seed calls this from inside its own seeding block.
        """
        if not code or self.audio_lang_combo.findData(code) >= 0:
            return
        with self.seeding():
            self.audio_lang_combo.addItem(f"{language_display_name(code)}  ({code}){suffix}", code)

    def _apply_config_defaults(self) -> None:
        """Seed the option widgets from the current config's persisted defaults."""
        with self.seeding():
            # A stored "Subtitles only" keeps precedence over a leftover custom
            # string: older builds persisted the string under every preset, and
            # loading such a config as Custom would download media.
            if self.config.downloader_custom_format and self.config.downloader_format_preset != SUBTITLES_ONLY_PRESET:
                self.preset_combo.setCurrentIndex(self.preset_combo.findData(CUSTOM_FORMAT_ITEM))
            else:
                idx = self.preset_combo.findData(self.config.downloader_format_preset)
                self.preset_combo.setCurrentIndex(idx if idx >= 0 else 0)
            self.custom_format_edit.setText(self.config.downloader_custom_format)
            self._sub_langs = self.config.downloader_subtitle_langs
            self._refresh_sub_langs_button()
            self._ensure_audio_lang_item(self.config.downloader_audio_lang)
            audio_idx = self.audio_lang_combo.findData(self.config.downloader_audio_lang)
            self.audio_lang_combo.setCurrentIndex(audio_idx if audio_idx >= 0 else 0)
            self.embed_thumbnail_checkbox.setChecked(self.config.downloader_embed_thumbnail)
            self.embed_metadata_checkbox.setChecked(self.config.downloader_embed_metadata)
            # Must run last: it reads self.config.downloader_write_subtitles for
            # the non-subtitles-only branch, and overrides the checkbox itself
            # for the subtitles-only one.
            self._apply_preset_controls(str(self.preset_combo.currentData()))

    def _options_differ_from_widgets(self) -> bool:
        """Whether the config's downloader_* values differ from the live
        widgets, compared post-normalization (the form `_on_option_changed`
        writes), so uncommitted whitespace never counts as a difference.

        While the 'Subtitles only' preset is selected, the checkbox is forced
        checked for display only — its real, persisted value never changes —
        so it is excluded from the comparison the same way `_on_option_changed`
        excludes it from what it persists.
        """
        is_subs_only = self.preset_combo.currentData() == SUBTITLES_ONLY_PRESET
        return (
            self.config.downloader_format_preset != self._effective_preset()
            or self.config.downloader_custom_format != self._effective_custom_format()
            or (not is_subs_only and self.config.downloader_write_subtitles != self.write_subs_checkbox.isChecked())
            or self.config.downloader_subtitle_langs != self._normalized_sub_langs()
            or self.config.downloader_audio_lang != self._selected_audio_lang()
            or self.config.downloader_embed_thumbnail != self.embed_thumbnail_checkbox.isChecked()
            or self.config.downloader_embed_metadata != self.embed_metadata_checkbox.isChecked()
        )

    def _normalized_sub_langs(self) -> str:
        """The committed ``--sub-langs`` value.

        The single definition of the empty-selection fallback, which used to be
        duplicated across the diff, the persist slot and the options builder.
        ``--sub-langs ""`` is not a valid invocation, so an empty selection
        cannot reach yt-dlp; it falls back to the mining language's own default.
        """
        return self._sub_langs.strip() or str(
            get_profile(config_language(self.config)).scoped_defaults["downloader_subtitle_langs"]
        )

    def _selected_audio_lang(self) -> str:
        return str(self.audio_lang_combo.currentData() or "")

    def _custom_selected(self) -> bool:
        return bool(self.preset_combo.currentData() == CUSTOM_FORMAT_ITEM)

    def _effective_custom_format(self) -> str:
        """The raw format a run uses and config stores: only while Custom is chosen."""
        return self.custom_format_edit.text().strip() if self._custom_selected() else ""

    def _effective_preset(self) -> str:
        """The preset key config stores: the chosen one, or the stored one under Custom.

        A typed custom format is never stored beside "Subtitles only": the load
        rule in ``_apply_config_defaults`` reads that pair as an old leftover
        and drops the format.
        """
        data = str(self.preset_combo.currentData())
        if data != CUSTOM_FORMAT_ITEM:
            return data
        stored = self.config.downloader_format_preset
        return "best" if stored == SUBTITLES_ONLY_PRESET and self._effective_custom_format() else stored

    def _on_option_changed(self, *_: object) -> None:
        """Persist an edited run option to config so it survives restart.

        While the 'Subtitles only' preset is selected, the "Download
        subtitles" checkbox is forced checked for display only (see
        ``_apply_preset_controls``) — persisting that forced value would
        overwrite what the user actually had, so this reuses the config's
        current value instead, and it comes back untouched when another
        preset is chosen.
        """
        is_subs_only = self.preset_combo.currentData() == SUBTITLES_ONLY_PRESET
        write_subtitles = (
            self.config.downloader_write_subtitles if is_subs_only else self.write_subs_checkbox.isChecked()
        )
        self.persist_run_options(
            downloader_format_preset=self._effective_preset(),
            downloader_custom_format=self._effective_custom_format(),
            downloader_write_subtitles=write_subtitles,
            downloader_subtitle_langs=self._normalized_sub_langs(),
            downloader_audio_lang=self._selected_audio_lang(),
            downloader_embed_thumbnail=self.embed_thumbnail_checkbox.isChecked(),
            downloader_embed_metadata=self.embed_metadata_checkbox.isChecked(),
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

        layout.addWidget(SectionHeader(self.tr("URLs")))

        input_desc = QLabel(self.tr("Download videos or audio from any site yt-dlp supports, without mining."))
        input_desc.setObjectName("helper-text")
        input_desc.setWordWrap(True)
        layout.addWidget(input_desc)

        self.url_input = QPlainTextEdit()
        self.url_input.setPlaceholderText(self.tr("One URL per line"))
        # Tab must move focus, not insert a literal tab (keyboard-only flow).
        self.url_input.setTabChangesFocus(True)
        self.url_input.setFixedHeight(self.url_input.fontMetrics().lineSpacing() * 6 + 16)
        self.url_input.textChanged.connect(self._refresh_url_actions)
        layout.addWidget(self.url_input)

        url_actions = QHBoxLayout()
        url_actions.setSpacing(SPACING.xs)
        self.expand_playlist_button = ModernButton(self.tr("Expand Playlist…"), variant="secondary")
        self.expand_playlist_button.setToolTip(
            self.tr(
                "Replace the URL line the cursor is on with the playlist's "
                "individual videos, so you can pick which ones to download."
            )
        )
        self.expand_playlist_button.clicked.connect(self._on_expand_playlist)
        url_actions.addWidget(self.expand_playlist_button)

        self.detect_button = ModernButton(self.tr("Detect Tracks"), variant="secondary")
        self.detect_button.setToolTip(self.tr("Ask the first URL which subtitle and audio languages it offers."))
        self.detect_button.clicked.connect(self._on_detect_tracks)
        url_actions.addWidget(self.detect_button)
        url_actions.addStretch()
        layout.addLayout(url_actions)

        group.setLayout(layout)
        self._refresh_url_actions()
        return group

    def _create_options_section(self) -> QFrame:
        group = QFrame()
        group.setObjectName("card")
        layout = QVBoxLayout()
        configure_card_layout(layout)

        layout.addWidget(SectionHeader(self.tr("Options")))

        label_width = field_label_width(self.tr("Quality:"), self.tr("Custom format:"), self.tr("Audio language:"))

        quality_row = QHBoxLayout()
        quality_row.setSpacing(SPACING.xs)
        quality_row.addWidget(field_label(self.tr("Quality:"), label_width))
        self.preset_combo = QComboBox()
        self.preset_combo.addItem(self.tr("Best available"), "best")
        self.preset_combo.addItem(self.tr("Up to 1440p"), "1440p")
        self.preset_combo.addItem(self.tr("Up to 1080p"), "1080p")
        self.preset_combo.addItem(self.tr("Up to 720p"), "720p")
        self.preset_combo.addItem(self.tr("Audio only (MP3)"), "audio_mp3")
        self.preset_combo.addItem(self.tr("Audio only (M4A)"), "audio_m4a")
        self.preset_combo.addItem(self.tr("Subtitles only"), SUBTITLES_ONLY_PRESET)
        self.preset_combo.addItem(self.tr("Custom format…"), CUSTOM_FORMAT_ITEM)
        self.preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        self.preset_combo.currentIndexChanged.connect(self._on_option_changed)
        quality_row.addWidget(self.preset_combo)
        quality_row.addStretch()
        layout.addLayout(quality_row)

        # E08: the raw format lives inside the Quality choice it replaces, not in
        # a second row that silently overrode the one above it.
        self.custom_format_row = QWidget()
        custom_row = QHBoxLayout(self.custom_format_row)
        custom_row.setContentsMargins(0, 0, 0, 0)
        custom_row.setSpacing(SPACING.xs)
        custom_row.addWidget(field_label(self.tr("Custom format:"), label_width))
        self.custom_format_edit = QLineEdit()
        self.custom_format_edit.setPlaceholderText(self.tr("yt-dlp format string, e.g. bv*[height<=480]+ba"))
        # editingFinished (not textChanged): persisting every keystroke would
        # write gui_config.json once per character.
        self.custom_format_edit.editingFinished.connect(self._on_option_changed)
        custom_row.addWidget(self.custom_format_edit, 1)
        cap_row_field(self.custom_format_edit, label_width, SPACING.xs)
        custom_row.addStretch()
        self.custom_format_row.hide()
        layout.addWidget(self.custom_format_row)

        subs_row = QHBoxLayout()
        subs_row.setSpacing(SPACING.xs)
        self.write_subs_checkbox = QCheckBox(self.tr("Download subtitles"))
        self.write_subs_checkbox.setToolTip(
            self.tr("Save subtitles next to the media file. Prefers manual subtitles, falls back to automatic.")
        )
        self.write_subs_checkbox.toggled.connect(self._on_write_subs_toggled)
        self.write_subs_checkbox.toggled.connect(self._on_option_changed)
        subs_row.addWidget(self.write_subs_checkbox)
        subs_row.addWidget(QLabel(self.tr("Languages:")))
        self.sub_langs_button = ModernButton(self.tr("Choose…"), variant="secondary")
        self.sub_langs_button.setToolTip(self.tr("Pick subtitle languages by name."))
        self.sub_langs_button.setEnabled(False)
        self.sub_langs_button.clicked.connect(self._on_choose_sub_langs)
        subs_row.addWidget(self.sub_langs_button)
        subs_row.addStretch()
        layout.addLayout(subs_row)

        audio_row = QHBoxLayout()
        audio_row.setSpacing(SPACING.xs)
        audio_row.addWidget(field_label(self.tr("Audio language:"), label_width))
        self.audio_lang_combo = QComboBox()
        self.audio_lang_combo.setToolTip(
            self.tr(
                "Preferred audio track on videos that carry several. A video "
                "without this language still downloads, with its default audio."
            )
        )
        self.audio_lang_combo.addItem(self.tr("Any (best available)"), "")
        for code in COMMON_SUBTITLE_LANGS:
            self.audio_lang_combo.addItem(f"{language_display_name(code)}  ({code})", code)
        self.audio_lang_combo.currentIndexChanged.connect(self._on_option_changed)
        audio_row.addWidget(self.audio_lang_combo)
        audio_row.addStretch()
        layout.addLayout(audio_row)

        self.embed_thumbnail_checkbox = QCheckBox(self.tr("Embed thumbnail"))
        self.embed_thumbnail_checkbox.toggled.connect(self._on_option_changed)
        layout.addWidget(self.embed_thumbnail_checkbox)

        self.embed_metadata_checkbox = QCheckBox(self.tr("Embed title and metadata"))
        self.embed_metadata_checkbox.toggled.connect(self._on_option_changed)
        layout.addWidget(self.embed_metadata_checkbox)

        group.setLayout(layout)
        return group

    def _on_write_subs_toggled(self, checked: bool) -> None:
        self.sub_langs_button.setEnabled(checked)

    def _on_preset_changed(self, _index: int) -> None:
        """Show/hide the controls the 'Subtitles only' preset makes moot.

        Runs before ``_on_option_changed`` (connected second on the same
        signal), so persistence always sees the freshly-applied widget state.
        """
        with self.seeding():
            self._apply_preset_controls(str(self.preset_combo.currentData()))
        if self._custom_selected() and not self._seeding:
            self.custom_format_edit.setFocus()

    def _apply_preset_controls(self, preset_key: str) -> None:
        """Enable/disable the controls 'Subtitles only' makes moot.

        Subtitles-only forces "Download subtitles" checked for display, but
        never through the value ``_on_option_changed`` persists — that method
        skips ``downloader_write_subtitles`` while this preset is active, so
        switching to another preset restores exactly what the user had.

        The custom-format row shows only while "Custom format…" is chosen; its
        text is kept for the session so choosing it again restores it (E08).
        """
        self.custom_format_row.setVisible(preset_key == CUSTOM_FORMAT_ITEM)
        is_subs_only = preset_key == SUBTITLES_ONLY_PRESET
        self.audio_lang_combo.setEnabled(not is_subs_only)
        self.embed_thumbnail_checkbox.setEnabled(not is_subs_only)
        self.embed_metadata_checkbox.setEnabled(not is_subs_only)
        self.write_subs_checkbox.setEnabled(not is_subs_only)
        checked = True if is_subs_only else self.config.downloader_write_subtitles
        self.write_subs_checkbox.setChecked(checked)
        self.sub_langs_button.setEnabled(checked)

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

        group.setLayout(layout)
        return group

    def _create_action_buttons(self) -> None:
        """Build the two run controls. They live in the pinned bar (D6)."""
        self.download_button = ModernButton(self.tr("Download"), variant="primary")
        self.download_button.clicked.connect(self._on_download)
        self._primary_button = self.download_button

        self.cancel_button = ModernButton(self.tr("Cancel"), variant="secondary")
        self.cancel_button.clicked.connect(self._on_cancel)
        self.cancel_button.hide()

    # ------------------------------------------------------------------
    # Engine / availability state
    # ------------------------------------------------------------------

    def _probe_engine(self) -> Callable[[], object]:
        """Probe yt-dlp availability (the Download guard) for the current config."""
        config = self.config
        return lambda: self._compute_ytdlp_available(config)

    def _apply_probe_result(self, result: object) -> None:
        """Apply an availability-probe outcome, never enabling Download mid-run.

        A probe scheduled before a download started can land after it did — the
        button is pinned disabled for the run's duration regardless of what this
        probe found. The banner itself is the mixin's.
        """
        super()._apply_probe_result(result)
        self.download_button.setEnabled(self._ytdlp_ready() and not still_running(self.worker_thread))
        self._refresh_url_actions()

    def _refresh_ytdlp_state(self) -> None:
        """Mixin hook: this tab's engine probe IS the yt-dlp probe."""
        self._refresh_engine_state()

    def _emit_ytdlp_download_requested(self) -> None:
        """Mixin hook: ask the window to run the updater."""
        self.ytdlp_download_requested.emit()

    # ------------------------------------------------------------------
    # Run
    # ------------------------------------------------------------------

    def _on_download(self) -> None:
        """Validate then start the DownloadWorker."""
        if not self._ytdlp_ready():
            # Should not happen (button disabled), but guard anyway.
            return

        # Reentrancy guard: never reassign self.worker_thread over a live thread.
        if self.worker_thread is not None and self.worker_thread.isRunning():
            return

        # A fresh attempt supersedes the complaint about the last one (D24).
        self._clear_last_attempt()

        self.log_widget.clear_log()
        self.progress_widget.reset()

        urls = self._collect_urls()
        if not urls:
            return

        dest = self._custom_output_dir or self._default_download_dir
        # Pre-run writable check against the nearest existing directory (the
        # worker mkdir-s the destination itself).
        check_dir = dest if dest.exists() else dest.parent
        if not os.access(check_dir, os.W_OK):
            self.show_screen_issue(
                ScreenIssue(
                    summary=self.tr("Download folder is not writable."),
                    details=tr_format(self.tr("Check permissions for %1."), str(dest)),
                )
            )
            return

        self._begin_tool_run(len(urls))
        self._total_urls = len(urls)
        self._run_urls = urls

        worker = DownloadWorker(
            self.config,
            urls,
            dest_dir=dest,
            options=self._build_options(),
        )
        self._start_queue_worker(worker)

    def _collect_urls(self) -> list[str]:
        """Return the validated URL list, or [] after raising a screen issue."""
        urls: list[str] = []
        bad: list[str] = []
        for raw_line in self.url_input.toPlainText().splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = urlsplit(line)
            # http(s) only, and never a '-'-leading token that yt-dlp could
            # parse as an option (T-34 belt-and-braces; the command also uses
            # the '--' separator).
            if parts.scheme in ("http", "https") and parts.netloc and not line.startswith("-"):
                urls.append(line)
            else:
                bad.append(line)
        if bad:
            self.show_screen_issue(
                ScreenIssue(
                    summary=self.tr("Some lines are not valid URLs."),
                    details="\n".join(bad),
                )
            )
            return []
        if not urls:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Paste at least one URL to download.")))
            return []
        return urls

    def _build_options(self) -> DownloadOptions:
        """Map the option widgets to DownloadOptions.

        The custom format string applies only while "Custom format…" is the
        chosen Quality item (E08), so text left in the hidden field is never
        silently applied. There, a non-empty string replaces the preset
        entirely, including audio extraction — raw mode, the user controls
        everything; an empty one falls back to the stored preset.
        """
        key = self._effective_preset()
        custom = self._effective_custom_format()
        # Custom with nothing typed falls back to the stored preset, and that
        # includes a stored "Subtitles only".
        subtitles_only = not custom and key == SUBTITLES_ONLY_PRESET
        if custom:
            selector, audio_format = custom, None
        elif subtitles_only:
            selector, audio_format = "", None
        else:
            selector, audio_format = FORMAT_PRESETS.get(key, FORMAT_PRESETS["best"])
        return DownloadOptions(
            format_selector=selector,
            extract_audio_format=None if subtitles_only else audio_format,
            write_subtitles=True if subtitles_only else self.write_subs_checkbox.isChecked(),
            subtitle_langs=self._normalized_sub_langs(),
            # Raw mode owns the whole selector, audio included: composing a
            # language filter into a string the user hand-wrote would break the
            # contract the custom-format field advertises.
            audio_lang="" if (custom or subtitles_only) else self._selected_audio_lang(),
            embed_thumbnail=False if subtitles_only else self.embed_thumbnail_checkbox.isChecked(),
            embed_metadata=False if subtitles_only else self.embed_metadata_checkbox.isChecked(),
            subtitles_only=subtitles_only,
        )

    # ------------------------------------------------------------------
    # Language pickers
    # ------------------------------------------------------------------

    def _refresh_sub_langs_button(self) -> None:
        """Show the current selection as names, or verbatim if it is raw."""
        value = self._normalized_sub_langs()
        codes = parse_lang_list(value)
        if codes is None:
            # A yt-dlp expression has no name; show what the user actually set.
            self.sub_langs_button.setText(value)
            return
        self.sub_langs_button.setText(", ".join(language_display_name(code) for code in codes))

    def _set_sub_langs(self, value: str) -> None:
        """Adopt a new ``--sub-langs`` value and persist it."""
        self._sub_langs = value
        self._refresh_sub_langs_button()
        self._on_option_changed()

    def _on_choose_sub_langs(self) -> None:
        """Open the language picker, seeded with the current value."""
        dialog = LanguagePickerDialog(self._sub_langs, detected=self._detected, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._set_sub_langs(dialog.selected_langs())

    # ------------------------------------------------------------------
    # Track detection
    # ------------------------------------------------------------------

    def _refresh_url_actions(self) -> None:
        """Enable the two URL-scoped actions only when they can do something."""
        has_url = bool(self._valid_urls())
        idle = not still_running(self.worker_thread)
        ready = self._ytdlp_ready() and has_url and idle
        self.detect_button.setEnabled(ready and not still_running(self._probe_worker))
        self.expand_playlist_button.setEnabled(ready and not still_running(self._playlist_worker))

    def _valid_urls(self) -> list[str]:
        """Every http(s) line in the box, without raising a screen issue."""
        urls: list[str] = []
        for raw_line in self.url_input.toPlainText().splitlines():
            line = raw_line.strip()
            if not line or line.startswith("-"):
                continue
            parts = urlsplit(line)
            if parts.scheme in ("http", "https") and parts.netloc:
                urls.append(line)
        return urls

    def _on_detect_tracks(self) -> None:
        """Probe the first URL for the languages it actually offers."""
        urls = self._valid_urls()
        if not urls or still_running(self._probe_worker):
            return
        self.clear_screen_issue()
        self.detect_button.setEnabled(False)
        self.log_widget.append_info(self.tr("Checking available tracks…"))
        worker = DownloadTracksProbeWorker(MediaDownloaderService(self.config), urls[0], parent=self)
        # The URL rides along so a result for a line edited away mid-probe is dropped.
        worker.tracks_probed.connect(lambda tracks, url=urls[0]: self._on_tracks_probed_for(url, tracks))
        worker.probe_error.connect(lambda message, url=urls[0]: self._on_tracks_error_for(url, message))
        worker.finished.connect(self._on_probe_finished)
        self._probe_worker = worker
        worker.start()

    def _tracks_probe_url_gone(self, url: str) -> bool:
        """True, after logging it, when *url* was edited out of the box mid-probe.

        Shared by the result and the error slot: a probe outcome for a line
        the user has since removed is dropped either way, and neither a stale
        track list nor a stale error belongs on screen.
        """
        if url in self._valid_urls():
            return False
        logger.info("track probe outcome dropped: its URL is no longer in the box")
        self.log_widget.append_info(
            self.tr("The URL that was checked is no longer in the list; its tracks were ignored.")
        )
        self._refresh_url_actions()
        return True

    def _on_tracks_probed_for(self, url: str, tracks: object) -> None:
        """Adopt a probe result only while its URL is still in the box."""
        if self._tracks_probe_url_gone(url):
            return
        self._on_tracks_probed(tracks)

    def _on_tracks_error_for(self, url: str, message: str) -> None:
        """Report a probe failure only while its URL is still in the box."""
        if self._tracks_probe_url_gone(url):
            return
        self._on_tracks_error(message)

    def _on_tracks_probed(self, tracks: object) -> None:
        """Adopt a probe result: remember it, and offer its audio languages."""
        if not isinstance(tracks, UrlTracks):  # pragma: no cover - signal guard
            return
        self._detected = tracks
        for code in tracks.audio_langs:
            self._ensure_audio_lang_item(code, self.tr("  · on this URL"))
        self.log_widget.append_success(
            tr_format(
                self.tr("Tracks found — subtitles: %1; audio: %2"),
                ", ".join(tracks.manual_sub_langs + tracks.auto_sub_langs) or self.tr("none"),
                ", ".join(tracks.audio_langs) or self.tr("none"),
            )
        )
        self._refresh_url_actions()

    def _on_tracks_error(self, message: str) -> None:
        """Report a failed track probe without blocking the download."""
        self.show_screen_issue(ScreenIssue(summary=self.tr("Could not read this URL's tracks."), details=message))
        self._refresh_url_actions()

    def _on_probe_finished(self) -> None:
        """Drop the probe handle once its QThread emits finished."""
        worker = self._probe_worker
        self._probe_worker = None
        if worker is not None:
            worker.deleteLater()
        self._refresh_url_actions()

    # ------------------------------------------------------------------
    # Playlist expansion
    # ------------------------------------------------------------------

    def _on_expand_playlist(self) -> None:
        """Resolve the playlist on the cursor's line into its entries.

        The cursor's line, not "the only URL": expanding one playlist fills the
        box with its videos, and a second playlist must still be expandable
        afterwards.
        """
        if still_running(self._playlist_worker):
            return
        line_index = self.url_input.textCursor().blockNumber()
        lines = self.url_input.toPlainText().splitlines()
        candidate = lines[line_index].strip() if 0 <= line_index < len(lines) else ""
        parts = urlsplit(candidate) if candidate else None
        if parts is None or parts.scheme not in ("http", "https") or not parts.netloc:
            self.show_screen_issue(ScreenIssue(summary=self.tr("Put the cursor on the playlist URL line.")))
            return

        self.clear_screen_issue()
        self._pending_playlist_url = candidate
        self.expand_playlist_button.setEnabled(False)
        self.log_widget.append_info(self.tr("Resolving playlist…"))
        worker = DownloadPlaylistResolveWorker(
            MediaDownloaderService(self.config),
            candidate,
            PLAYLIST_PROBE_MAX,
            start=self._playlist_cursor.get(candidate, 1),
            parent=self,
        )
        worker.playlist_resolved.connect(self._on_playlist_resolved)
        worker.probe_error.connect(self._on_playlist_error)
        worker.finished.connect(self._on_playlist_finished)
        self._playlist_worker = worker
        worker.start()

    def _on_playlist_resolved(self, playlist: object) -> None:
        """Let the user pick entries, then write them into the URL box.

        A truncated batch remembers where the next one starts, keyed by the
        playlist URL: pasting the URL again and expanding it continues instead
        of showing the same first page. The line itself is replaced as always —
        a bare playlist URL left in the box would download the whole playlist
        (``--no-playlist`` only applies to a URL that names a video AND a list).
        """
        if not isinstance(playlist, DownloadPlaylist):  # pragma: no cover - signal guard
            return
        url = self._pending_playlist_url
        lines = [line.strip() for line in self.url_input.toPlainText().splitlines()]
        if url not in lines:
            logger.info("playlist line was removed during the resolve; nothing added")
            self.log_widget.append_info(self.tr("Playlist line was removed; nothing added."))
            self._refresh_url_actions()
            return
        line_index = lines.index(url)
        dialog = PlaylistPickerDialog(playlist, truncated=playlist.truncated, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            self.log_widget.append_info(self.tr("Playlist expansion cancelled."))
            return
        chosen = dialog.selected_urls()
        added = self._replace_line(line_index, chosen)
        skipped = len(chosen) - added
        self.log_widget.append_success(tr_format(self.tr("Added %1 videos from '%2'."), str(added), playlist.title))
        if skipped:
            self.log_widget.append_info(tr_format(self.tr("Skipped %1 already in the list."), str(skipped)))
        if playlist.truncated:
            # Advance by the RAW window the probe asked for (limit positions),
            # not by the usable count: a private entry inside the window must
            # not make the next page re-fetch positions already seen.
            next_start = self._playlist_cursor.get(url, 1) + PLAYLIST_PROBE_MAX
            self._playlist_cursor[url] = next_start
            self.log_widget.append_info(
                tr_format(self.tr("Paste the playlist URL again and expand it for videos %1 onward."), str(next_start))
            )
        else:
            self._playlist_cursor.pop(url, None)
        self._refresh_url_actions()

    def _replace_line(self, line_index: int, urls: list[str]) -> int:
        """Swap one URL line for *urls*, dropping any already in the box.

        Returns the number of lines actually inserted. Rewriting the whole text
        rather than editing through a QTextCursor keeps the dedup rule in one
        readable place; the box holds at most a few hundred short lines.
        """
        lines = self.url_input.toPlainText().splitlines()
        if not 0 <= line_index < len(lines):
            return 0
        others = {line.strip() for i, line in enumerate(lines) if i != line_index and line.strip()}
        fresh = [url for url in urls if url not in others]
        lines[line_index : line_index + 1] = fresh
        self.url_input.setPlainText("\n".join(line for line in lines if line.strip()))
        return len(fresh)

    def _on_playlist_error(self, message: str) -> None:
        """Report a failed resolve — most often "that URL is not a playlist"."""
        # A page past the end ("The playlist is empty.") or any other failure
        # forgets the cursor, so the next expansion of this URL starts over.
        self._playlist_cursor.pop(self._pending_playlist_url, None)
        self.show_screen_issue(ScreenIssue(summary=self.tr("Could not expand that playlist."), details=message))
        self._refresh_url_actions()

    def _on_playlist_finished(self) -> None:
        """Drop the resolve handle once its QThread emits finished."""
        worker = self._playlist_worker
        self._playlist_worker = None
        if worker is not None:
            worker.deleteLater()
        self._refresh_url_actions()

    def iter_close_workers(self) -> Iterator[CancellableWorker]:
        """Yield the base's workers plus this tab's two probe threads."""
        yield from super().iter_close_workers()
        for worker in (self._probe_worker, self._playlist_worker):
            if still_running(worker):
                assert worker is not None
                yield worker

    def _on_worker_finished(self) -> None:
        """Release the QThread, then re-enable what the run held disabled."""
        super()._on_worker_finished()
        # Only for options another screen changed: at an ordinary run end a
        # custom format still being typed also differs from the config.
        if self._reseed_after_run and self._options_differ_from_widgets():
            self._apply_config_defaults()
        self._reseed_after_run = False
        self._refresh_url_actions()

    def _on_file_started(self, idx: int) -> None:
        self.progress_widget.set_status(tr_format(self.tr("Downloading %1 of %2"), str(idx + 1), str(self._total_urls)))
        if 0 <= idx < len(self._run_urls):
            self.log_widget.append_info(redact_url_for_log(self._run_urls[idx]))
