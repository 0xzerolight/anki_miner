"""Settings tab with category organization using extracted panels."""

import dataclasses
import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import fields, replace
from functools import partial
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable

from PyQt6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QRect, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QFont
from PyQt6.QtWidgets import (
    QAbstractScrollArea,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from anki_miner.config import (
    AnkiMinerConfig,
    AudioSourceEntry,
    ChainEntry,
    FreqEntry,
    PitchSourceEntry,
    create_default_config,
    insert_above_first_enabled_fallback,
)
from anki_miner.config.paths import ANKI_MINER_HOME
from anki_miner.gui.controllers.anki_probe_controller import AnkiProbeController
from anki_miner.gui.controllers.audio_pack_import_flow import AudioPackImportFlow
from anki_miner.gui.controllers.dictionary_import_flow import DictionaryImportFlow
from anki_miner.gui.controllers.frequency_import_flow import FrequencyImportFlow
from anki_miner.gui.controllers.import_flow_common import ReimportAllFlow
from anki_miner.gui.controllers.pitch_import_flow import PitchImportFlow
from anki_miner.gui.controllers.resource_bundle_flow import ResourceBundleFlow
from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils import file_dialogs
from anki_miner.gui.utils.config_commit import ConfigCommitError, ConfigCommitResult
from anki_miner.gui.utils.config_manager import GUIConfigManager
from anki_miner.gui.utils.dialog_paths import resolve_start_dir
from anki_miner.gui.utils.qt_helpers import install_no_scroll_on_inputs
from anki_miner.gui.utils.run_off_thread import run_off_thread
from anki_miner.gui.widgets.base import (
    PageWidth,
    ScreenIssue,
    ScreenIssueHost,
    SettingAnchor,
    SettingAnchorHost,
    capped_page_column,
    configure_scrolled_page,
)
from anki_miner.gui.widgets.panels import (
    AnkiSettingsPanel,
    AudioPackSettingsPanel,
    DictionarySettingsPanel,
    FilteringSettingsPanel,
    FrequencySettingsPanel,
    KeyboardSettingsPanel,
    MediaSettingsPanel,
    MiningLanguageSettingsPanel,
    PitchSettingsPanel,
    SentencesSettingsPanel,
    UISettingsPanel,
    UtilitiesSettingsPanel,
    YouTubeSettingsPanel,
)
from anki_miner.gui.widgets.panels.chain_settings_panel_base import ChainSettingsPanelBase, MutationToken
from anki_miner.gui.widgets.panels.subtitles_settings_panel import SubtitlesSettingsPanel
from anki_miner.gui.widgets.settings_search import (
    BREADCRUMB_SEPARATOR,
    SEARCH_HIT_MS,
    SettingSearchEntry,
    SettingSearchSource,
    SettingsSearchBox,
    build_entries,
    flash_search_hit,
)
from anki_miner.services.audio_packs.registry import AudioPackRegistry
from anki_miner.services.expression_audio_fetcher import MISS_MARKER_KINDS, purge_miss_markers
from anki_miner.services.frequency.registry import FrequencySourceRegistry
from anki_miner.services.known_word_db import KnownWordDB
from anki_miner.services.pitch_accent.registry import PitchSourceRegistry
from anki_miner.services.resource_bundle import BundleInstallResult, apply_install_to_config
from anki_miner.services.subtitle_parser import compile_subtitle_regex_filter
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.logging_ext import capped, log_summary, suppressed

logger = logging.getLogger(__name__)

# Debounce for the Settings auto-save: a burst of edits coalesces into one
# commit this many ms after the last change. Long enough to not commit per
# keystroke, short enough that settings apply near-immediately.
_AUTOSAVE_DEBOUNCE_MS = 1000

# The action id of the issue a panel posts when another panel's run refuses its
# click; the panel's next attempt clears that issue and nothing else.
_PANEL_BUSY_ACTION = "chain.busy"

# Width ceiling for the settings navigator, in multiples of its own rendered
# line height. Read through font metrics rather than written as a pixel constant
# so the rail tracks the UI text scale.
#
# Line height, NOT `averageCharWidth()`: that metric is an advance average taken
# over the face's own glyph repertoire, so it collapses on a Latin face and
# doubles on a CJK one — 11px on DejaVu Sans against 21px on Noto Sans CJK JP at
# the same pixel size. The rail was therefore 336px on a desktop that resolves
# `Sans Serif` to Noto and 176px on one that resolves it to DejaVu, for the same
# text at the same scale. `height()` tracks the point size and stays within a
# quarter of itself across those two faces.
_NAV_WIDTH_LINES = 11

# Destinations a mining language can lack entirely, keyed by their stable
# navigator key over the profile capability that keeps them on the rail. The
# panel-level gate (gui/utils/language_gate.py) hides rows inside a page; this
# is the same decision one level up, for a page whose whole subject a language
# does not have. Its rows are QListWidgetItems rather than widgets, so the
# capability check is spelled out in _apply_navigator_language_gate instead of
# going through apply_language_gate.
_LANGUAGE_GATED_DESTINATIONS: dict[str, str] = {"pitch": "pitch"}


@runtime_checkable
class _SavePathPanel(Protocol):
    """Structural interface for panels that participate in the Save round-trip.

    Implemented by :class:`AnkiSettingsPanel`, :class:`MediaSettingsPanel`,
    :class:`MiningLanguageSettingsPanel`, :class:`FilteringSettingsPanel`,
    :class:`SentencesSettingsPanel`, :class:`YouTubeSettingsPanel`, and
    :class:`SubtitlesSettingsPanel`.
    """

    def load_from_config(self, config: AnkiMinerConfig) -> None: ...

    def contribute(self, config: AnkiMinerConfig) -> AnkiMinerConfig: ...


@runtime_checkable
class _ConfirmationSurface(Protocol):
    """A whole-profile action's surface that shows its own clean-finish flash (the Profile Manager)."""

    def flash_status(self, text: str) -> None: ...


def make_resource_bundle_actions(parent: QObject) -> tuple[QAction, QAction]:
    """Tools → Export / Import Resources (D14), with their text and tooltips.

    Module-level so the window can put them in its menu at start, before
    Settings is built (R4-05); the context stays "SettingsTab", so the
    translation catalogs keep the same messages.
    """
    export_action = QAction(QCoreApplication.translate("SettingsTab", "Export Resources…"), parent)
    export_action.setToolTip(
        QCoreApplication.translate(
            "SettingsTab",
            "Save this language's dictionaries, frequency and pitch lists, ignore list and word lists to one file.",
        )
    )
    import_action = QAction(QCoreApplication.translate("SettingsTab", "Import Resources…"), parent)
    import_action.setToolTip(
        QCoreApplication.translate(
            "SettingsTab", "Install resources from a bundle file. Nothing you already have is replaced."
        )
    )
    return export_action, import_action


class SettingsTab(ScreenIssueHost, SettingAnchorHost, QWidget):
    """Settings tab with category organization.

    Uses extracted panel components for cleaner architecture: one panel per
    destination, reached from a grouped navigator down the side (see
    :meth:`_build_navigator`). Every setting stays visible; nothing is hidden
    behind a Basic/Advanced disclosure.

    Whole-profile actions (D14): ``export_settings``, ``import_settings`` and
    ``reset_settings`` are public so the Profile Manager can run them and report
    on its own banner; ``export_resources_action`` / ``import_resources_action``
    are the Tools menu's resource items (``make_resource_bundle_actions``), run
    through ``export_resources`` / ``import_resources``.

    Signals:
        validation_requested: Emitted when validation should be triggered
        config_changed: Emitted when configuration is saved (passes new config)
        ytdlp_update_requested: Emitted when the YouTube panel's "Update yt-dlp
            now" button is clicked (manual, forced).
        asr_download_requested: Emitted when the Subtitles panel's "Download
            model" button is clicked. Carries the selected model name.
        alass_download_requested: Emitted when the Subtitles panel's "Download
            alass" button is clicked.
        cuda_pack_download_requested: Emitted when the Subtitles panel's
            "Download GPU acceleration" button is clicked.
        vad_pack_download_requested: Emitted when the Subtitles panel's
            "Download silence removal" button is clicked.
        asr_pack_download_requested: Emitted when the Subtitles panel's
            "Set up speech-to-text" button is clicked.
        vulkan_model_download_requested: Emitted when the Subtitles panel's
            "Download Vulkan model" button is clicked. Carries the selected
            acoustic model name.
        mining_language_requested: Re-emitted from the Mining Language panel's
            language selector. The window runs the guard and commits, because a
            switch clears queues and reloads every panel in this tab.
        language_pack_download_requested: Emitted with a language code when the
            Mining Language page's "Download and switch" is clicked.
        resource_family_download_requested: An empty Dictionaries, Frequency or
            Pitch Accent page asked for its own family's recommended download;
            carries the catalogue kind. The window runs it (TX.3.02).
        resource_update_requested: Dictionaries → Update Now was clicked; the
            window checks every updatable resource and installs what is newer.
    """

    #: A label beside its control; a wider window buys gutters, not longer inputs.
    PAGE_WIDTH = PageWidth.PAGE

    ANCHOR_NAMESPACE = "app"

    validation_requested = pyqtSignal()
    config_changed = pyqtSignal(object)  # Emits AnkiMinerConfig
    ytdlp_update_requested = pyqtSignal()
    asr_download_requested = pyqtSignal(str)  # Emits model name
    alass_download_requested = pyqtSignal()
    cuda_pack_download_requested = pyqtSignal()
    vad_pack_download_requested = pyqtSignal()
    asr_pack_download_requested = pyqtSignal()
    vulkan_model_download_requested = pyqtSignal(str)  # Emits model name
    mining_language_requested = pyqtSignal(str)  # Emits the requested language code
    language_pack_download_requested = pyqtSignal(str)  # Emits the language code
    resource_family_download_requested = pyqtSignal(str)  # "dict" | "freq" | "pitch" (C09)
    resource_update_requested = pyqtSignal()  # Settings → Dictionaries → Update Now

    # Fields written OUTSIDE the Settings Save path (theme selector, update
    # banner, first-run flags).  An update_config call that touches ONLY these
    # fields must NOT reload the panel widgets — that would destroy unsaved edits
    # the user has made in the Settings tab (OVH-007).
    #
    # The second group is the options the work screens save as they are used. No
    # Settings page has a control for them, so a reload would redraw nothing.
    # Take a field out of here when a page gains a control for it
    # (`youtube_align_captions` is absent because the YouTube page has one).
    _EXTERNAL_ONLY_FIELDS: frozenset[str] = frozenset(
        {
            "theme",
            "theme_favorites",
            "ui_language",
            "skipped_update_version",
            "last_known_version",
            "first_run_shortcut_done",
            "first_run_setup_done",
            "config_version",
            # Work-screen options
            "review_words_before_mining",
            "youtube_subtitle_source",
            "deck_builder_mode",
            "deck_builder_top_n",
            "deck_builder_coverage_pct",
            "deck_builder_skip_known",
            "condenser_padding_ms",
            "condenser_offset_ms",
            "condenser_output_format",
            "condenser_write_subtitles",
            "condenser_tag_outputs",
            "condenser_merge_output",
            "downloader_format_preset",
            "downloader_custom_format",
            "downloader_write_subtitles",
            "downloader_subtitle_langs",
            "downloader_audio_lang",
            "downloader_embed_thumbnail",
            "downloader_embed_metadata",
            "mokuro_use_gpu",
            "video_ocr_region",
            "backfill_field_groups",
        }
    )

    # UI-appearance fields kept by Reset to Defaults (Issue #99) IN ADDITION to
    # GUIConfigManager.machine_specific_fields().  These are portable (so not
    # machine-specific), but they are applied live by the UI panel / Theme
    # singleton, not repainted by _load_config — resetting them would leave the
    # running session's theme/font unchanged yet persist defaults, silently
    # wiping the user's theme on the next launch.  Preserving them (as
    # _on_import_settings already does) keeps Reset safe and predictable.
    #
    # `language` (the MINING language) rides along for the same reason as
    # `ui_language`, plus one of its own: `language_stash` is machine-specific
    # and therefore preserved, so resetting `language` out from under it would
    # leave the stash holding a parked snapshot for the language now active —
    # the one thing that field's invariant forbids.
    #
    # `key_bindings` is kept for its own reason: Reset exists to recover the
    # behavioural settings a stray scroll can corrupt (Issue #99), no scroll can
    # change a key, and the Keyboard page has a Restore defaults of its own.
    _RESET_PRESERVE_UI: frozenset[str] = frozenset(
        {"theme", "theme_favorites", "ui_zoom", "ui_language", "language", "key_bindings"}
    )

    def __init__(
        self,
        config: AnkiMinerConfig,
        parent: QWidget | None = None,
        *,
        commit_config: Callable[[AnkiMinerConfig], None] | None = None,
        commit_language_import: Callable[[AnkiMinerConfig], bool] | None = None,
        suppress_optional_startup: bool = False,
        resource_actions: tuple[QAction, QAction] | None = None,
    ) -> None:
        """Initialize the settings tab.

        Args:
            config: Current configuration
            parent: Optional parent widget
            commit_config: Synchronous config commit used by auto-save and
                import flows.
                Defaults to ``config_changed.emit`` for standalone tabs.
            commit_language_import: Commits a settings import that changes the
                mining language the way a language switch does (busy refusals,
                queue rule, hooks); returns whether it landed. ``None`` (a
                standalone tab) commits through ``config_changed`` instead.
            resource_actions: The window's Tools → Export / Import Resources
                actions, made before this tab is built and already wired to
                ``export_resources`` / ``import_resources``. ``None`` (a
                standalone tab) makes and wires its own.
        """
        super().__init__(parent)
        self.config = config
        self._suppress_optional_startup = suppress_optional_startup
        self._resource_actions = resource_actions
        self._commit_config: Callable[[AnkiMinerConfig], None] = (
            commit_config if commit_config is not None else self.config_changed.emit
        )
        self._commit_language_import = commit_language_import
        # True between a manual "Update yt-dlp now" click and its result, so the
        # shared result signal can surface a dialog on the manual path only.
        self._ytdlp_manual_pending = False
        # Auto-save guards. _loading suppresses edit signals fired by
        # programmatic widget repopulation (_load_config, selector re-syncs);
        # _committing suppresses re-entry when the debounce fires while a
        # commit is already in flight.
        self._loading = False
        self._committing = False
        self._settings_dirty = False
        # Settings search (D11). The index is built at the END of construction,
        # not here: anchors resolve their text lazily and must be read after the
        # translators are installed, or the index is English for everyone.
        self._search_entries: dict[str, SettingSearchEntry] = {}
        self._pending_search_jump: SettingSearchEntry | None = None
        #: Test seam — zero clears the jump mark on the next event-loop turn.
        self._search_hit_ms = SEARCH_HIT_MS
        # One known-words clear at a time, across Known Words dialogs: a dialog
        # reopened during a slow clear starts with Rebuild off (B3.7a).
        self._known_words_rebuild_in_flight = False
        self._setup_ui()
        for panel in (self.dictionary_panel, self.audio_panel, self.frequency_panel, self.pitch_panel):
            panel.set_mutation_preflight(partial(self._commit_for_panel_mutation, panel))
        self.dictionary_panel.set_remove_chain_commit(self._commit_dictionary_removal)
        self.audio_panel.set_remove_chain_commit(self._commit_audio_removal)
        self.frequency_panel.set_remove_chain_commit(self._commit_frequency_removal)
        self.pitch_panel.set_remove_chain_commit(self._commit_pitch_removal)
        # Controllers (T-66) own worker lifecycles + dialogs; the tab keeps
        # widgets, signal wiring, and config assembly. Dependency is one-way:
        # tab → controller → workers/services (tab-owned collaboration points
        # are injected as callables).
        # Dictionary add/reimport orchestration, incl. the Reimport-All
        # chained state machine and its predecessor deferral (T-09).
        self._dict_import_flow = DictionaryImportFlow(
            parent=self,
            panel=self.dictionary_panel,
            get_config=lambda: self.config,
            persist_chain=self._persist_chain_change,
            notify_config_changed=lambda: self.config_changed.emit(self.config),
        )
        # Audio pack add/reimport orchestration.
        self._audio_pack_import_flow = AudioPackImportFlow(
            parent=self,
            panel=self.audio_panel,
            get_config=lambda: self.config,
            persist_chain=self._persist_audio_chain_change,
            notify_config_changed=lambda: self.config_changed.emit(self.config),
        )
        # Frequency source add/reimport orchestration.
        self._frequency_import_flow = FrequencyImportFlow(
            parent=self,
            panel=self.frequency_panel,
            get_config=lambda: self.config,
            persist_chain=self._persist_frequency_chain_change,
            notify_config_changed=lambda: self.config_changed.emit(self.config),
        )
        # Pitch source add/reimport orchestration.
        self._pitch_import_flow = PitchImportFlow(
            parent=self,
            panel=self.pitch_panel,
            get_config=lambda: self.config,
            persist_chain=self._persist_pitch_chain_change,
            notify_config_changed=lambda: self.config_changed.emit(self.config),
        )
        # Resource bundle export/import (Export ▾ / Import ▾ → Resources…). It
        # holds the dictionary, frequency and pitch panels' mutation lock for its run.
        self._resource_bundle_tokens: list[tuple[ChainSettingsPanelBase, MutationToken]] = []
        self._resource_bundle_flow = ResourceBundleFlow(
            parent=self,
            get_config=lambda: self.config,
            acquire=self._acquire_resource_bundle_lock,
            release=self._release_resource_bundle_lock,
            on_imported=self._apply_resource_import,
            wordlists_root=ANKI_MINER_HOME / "wordlists",
        )
        # AnkiConnect probe workers (fetch fields / fetch decks / styling);
        # their live handles surface through iter_close_workers (T-12).
        self._anki_probe = AnkiProbeController(
            parent=self,
            anki_panel=self.anki_panel,
            filtering_panel=self.filtering_panel,
            sentences_panel=self.sentences_panel,
            get_config=lambda: self.config,
        )
        # Ordered list of panels that participate in the Save round-trip.
        # _load_config calls load_from_config on each; commit_settings folds
        # contribute() over them.  Dictionary/audio chain panels and the UI
        # panel are intentionally excluded — they persist via their own signals.
        self._save_panels: list[_SavePathPanel] = [
            self.anki_panel,
            self.media_panel,
            self.mining_language_panel,
            self.filtering_panel,
            self.sentences_panel,
            self.youtube_panel,
            self.subtitles_panel,
        ]
        self._connect_signals()
        self._load_config()

        # Debounced auto-save: any edit in the save-path panels restarts this
        # timer; expiry commits everything at once. Created and wired AFTER the
        # initial _load_config so construction can't arm it.
        self._debounce_timer = QTimer(self)
        self._debounce_timer.setSingleShot(True)
        self._debounce_timer.setInterval(_AUTOSAVE_DEBOUNCE_MS)
        self._debounce_timer.timeout.connect(self._on_debounce_timeout)
        # The issue shown for the current streak of failed auto-saves, None
        # while saves succeed: the retry runs every second, so the banner and
        # the log line come once per streak, not once per retry.
        self._autosave_failure: ScreenIssue | None = None
        self._wire_edit_signals()

        # A search jump lands one turn late on purpose: the page it selects has
        # not been laid out yet when open_subtab returns, so scrolling the
        # control into view now would measure a geometry that no longer holds.
        self._search_jump_timer = QTimer(self)
        self._search_jump_timer.setSingleShot(True)
        self._search_jump_timer.timeout.connect(self._reveal_pending_setting)
        self.refresh_setting_search_index()

    def _setup_ui(self) -> None:
        """Set up the user interface."""
        layout = QVBoxLayout()
        layout.setSpacing(SPACING.sm)
        # Inset on all four edges: the navigator is a side rail, so unlike the
        # old sub-tab bar nothing here has to sit flush under the top-level tab
        # bar. The bottom chrome (update checkbox + Export/Import row) and the
        # panel forms keep the same margins they always had.
        layout.setContentsMargins(SPACING.md, SPACING.sm, SPACING.md, SPACING.md)

        # One banner for the whole tab (D24). Export/import, the known-words
        # maintenance actions and the AnkiConnect deck probe all report here;
        # the panels that own a repair of their own (the four chain lists,
        # Appearance) carry their own nearer banner and are found first.
        self.install_issue_banner(layout)

        # Grouped navigator (D10). Ten equally-weighted tabs carried no
        # hierarchy, and in a long locale at a large text size the strip
        # overflowed into scroll arrows that put whole categories out of reach.
        # A vertical list grows downward and scrolls a row into view on demand,
        # so every destination stays addressable at any width.
        self.nav_list = QListWidget()
        self.pages = QStackedWidget()

        # Create panels using extracted components
        self.anki_panel = AnkiSettingsPanel()
        self.media_panel = MediaSettingsPanel()
        self.dictionary_panel = DictionarySettingsPanel(self.config.dicts_root)
        self.audio_panel = AudioPackSettingsPanel(self.config.audio_packs_root)
        self.frequency_panel = FrequencySettingsPanel(self.config.freqs_root)
        self.pitch_panel = PitchSettingsPanel(self.config.pitch_root)
        self.mining_language_panel = MiningLanguageSettingsPanel()
        self.filtering_panel = FilteringSettingsPanel()
        self.sentences_panel = SentencesSettingsPanel()
        self.youtube_panel = YouTubeSettingsPanel()
        self.subtitles_panel = SubtitlesSettingsPanel(suppress_optional_startup=self._suppress_optional_startup)
        self.ui_panel = UISettingsPanel(
            self.config.themes_root,
            self.config.ui_zoom,
            self.config.ui_language,
        )
        self.utilities_panel = UtilitiesSettingsPanel()
        self.keyboard_panel = KeyboardSettingsPanel()

        self._build_navigator()

        # Search the settings by name (D11). Above the navigator because it
        # addresses every destination, not the one currently open. It reveals
        # nothing that was hidden — every setting is on its page already — it
        # only saves the walk to the right page.
        self.search_box = SettingsSearchBox()
        self.search_box.setting_activated.connect(self.jump_to_setting)
        self.ignore_setting_widget(self.search_box, "finds settings; is not one itself")
        # The auto-save confirmation lives at the right end of the search row
        # (D14): the footer it shared with the whole-profile actions is gone.
        # Flashed by _flash_save_status() and auto-cleared by a timer;
        # validation warnings park here sticky.
        self.save_status_label = QLabel("")
        self.save_status_label.setObjectName("settings-save-status")
        self._save_status_timer = QTimer(self)
        self._save_status_timer.setSingleShot(True)
        self._save_status_timer.timeout.connect(lambda: self.save_status_label.setText(""))
        search_row = QHBoxLayout()
        search_row.setSpacing(SPACING.sm)
        # One readable measure and no wider, so the "Saved" note beside it comes
        # and goes without resizing the field.
        self.search_box.ensurePolished()
        self.search_box.setFixedWidth(60 * self.search_box.fontMetrics().horizontalAdvance("0"))
        search_row.addWidget(self.search_box)
        search_row.addWidget(self.save_status_label, 0, Qt.AlignmentFlag.AlignVCenter)
        search_row.addStretch(1)
        layout.addLayout(search_row)

        # Retained: _on_settings_subtab_changed and open_ui_subtab key off the
        # UI page; reading it from the map keeps a single source of truth.
        self._ui_subtab_index = self._subtab_index["ui"]
        # Reset the theme preview baseline when the user navigates away from
        # General so a later visit reverts to their last-chosen theme, not
        # session start. Connected after the navigator is populated,
        # so selecting the first destination can't fire it during construction.
        self.pages.currentChanged.connect(self._on_settings_subtab_changed)

        body = QHBoxLayout()
        body.setSpacing(SPACING.md)
        body.addWidget(self.nav_list)
        body.addWidget(self.pages, 1)
        layout.addLayout(body)

        # Resource bundles (the active language's dictionaries, frequency and
        # pitch lists, ignore list and word lists in one file). The window puts
        # these two in its Tools menu (D14); this tab runs them and enables them,
        # because the bundle flow holds its chain panels' mutation lock while it
        # runs. The window makes them before this tab exists (R4-05).
        if self._resource_actions is not None:
            self.export_resources_action, self.import_resources_action = self._resource_actions
        else:
            self.export_resources_action, self.import_resources_action = make_resource_bundle_actions(self)
            self.export_resources_action.triggered.connect(self.export_resources)
            self.import_resources_action.triggered.connect(self.import_resources)

        # Cap the whole screen, not the panels inside it. Settings is the one
        # page with a side rail, so capping each panel at the page measure would
        # have made the tab rail-plus-a-column wide -- wider than every other
        # screen, which is the width jump this change exists to remove. The
        # per-panel caps below stay, they just stop binding: the viewport left
        # over after the rail is already narrower than they are.
        body_widget = QWidget()
        body_widget.setLayout(layout)
        outer = QVBoxLayout()
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(capped_page_column(body_widget, self.PAGE_WIDTH))
        self.setLayout(outer)

    def _build_navigator(self) -> None:
        """Fill the navigator with five headings over 14 destinations (D10).

        Populates ``self.nav_list`` and ``self.pages`` together and records the
        stable key → page index map in ``_subtab_index``, which callers
        (``MainWindow.reveal_capability``, the Usage Guide browser, the theme
        shortcut) address settings by. Display names are presentation only: no
        navigation path reads a row's text.

        Headings are inert rows — disabled and unselectable — so arrow-key
        navigation steps over them and no selection can land on one.
        """
        self.nav_list.setObjectName("settings-nav")
        # Wrap rather than elide: a long translated destination name has to stay
        # readable, and the rail is width-capped just below.
        self.nav_list.setWordWrap(True)
        self.nav_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.nav_list.setSizeAdjustPolicy(QAbstractScrollArea.SizeAdjustPolicy.AdjustToContents)
        self.nav_list.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Expanding)
        self.nav_list.setFrameShape(QFrame.Shape.NoFrame)
        self.nav_list.ensurePolished()
        # Width is set by _fit_navigator() once the destinations exist: it is
        # measured from their rendered labels, which cannot be done here.
        self.ignore_setting_widget(
            self.nav_list,
            "navigation between settings pages, not a setting itself",
        )

        groups: tuple[tuple[str, tuple[tuple[str, str, QWidget], ...]], ...] = (
            (
                self.tr("Cards"),
                (
                    ("anki", self.tr("Cards & Anki"), self.anki_panel),
                    ("media", self.tr("Card Media"), self.media_panel),
                ),
            ),
            (
                self.tr("Resources"),
                (
                    ("dictionaries", self.tr("Dictionaries"), self.dictionary_panel),
                    ("audio", self.tr("Word Audio"), self.audio_panel),
                    ("frequency", self.tr("Frequency"), self.frequency_panel),
                    ("pitch", self.tr("Pitch Accent"), self.pitch_panel),
                ),
            ),
            (
                self.tr("Mining"),
                (
                    ("mining_language", self.tr("Mining Language"), self.mining_language_panel),
                    ("filtering", self.tr("Word Filters"), self.filtering_panel),
                    ("sentences", self.tr("Sentences"), self.sentences_panel),
                ),
            ),
            (
                self.tr("Integrations"),
                (
                    ("youtube", self.tr("YouTube"), self.youtube_panel),
                    ("subtitles", self.tr("Transcription & Alignment"), self.subtitles_panel),
                ),
            ),
            (
                self.tr("App"),
                (
                    ("ui", self.tr("General"), self.ui_panel),
                    ("utilities", self.tr("Utilities"), self.utilities_panel),
                    ("keyboard", self.tr("Keyboard"), self.keyboard_panel),
                ),
            ),
        )

        heading_font = QFont(self.nav_list.font())
        heading_font.setBold(True)
        self._subtab_index: dict[str, int] = {}
        # Where each destination sits, as the user reads it. Search shows this
        # under a result so a stable key never has to be explained to anyone.
        self._page_breadcrumbs: dict[str, str] = {}
        first_destination_row: int | None = None
        for heading, destinations in groups:
            item = QListWidgetItem(heading)
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            item.setFont(heading_font)
            self.nav_list.addItem(item)
            for key, label, panel in destinations:
                row = QListWidgetItem(label)
                row.setData(Qt.ItemDataRole.UserRole, key)
                self.nav_list.addItem(row)
                self._subtab_index[key] = self.pages.addWidget(self._wrap_in_scroll_area(panel))
                self._page_breadcrumbs[key] = f"{heading}{BREADCRUMB_SEPARATOR}{label}"
                if first_destination_row is None:
                    first_destination_row = self.nav_list.count() - 1

        self.nav_list.currentItemChanged.connect(self._on_nav_item_changed)
        if first_destination_row is not None:
            self.nav_list.setCurrentRow(first_destination_row)
        self._fit_navigator()

    def _fit_navigator(self) -> None:
        """Size the rail to its destinations and wrap whatever does not fit.

        Two halves, and both are load-bearing:

        *Width* is the widest destination as the view itself would lay it out
        (``sizeHintForColumn``, which asks the delegate and so already carries
        the QSS item padding), capped at the line-height budget above. Sizing
        from the labels means an English build gets a rail no wider than it
        needs, instead of a fixed character budget that is arbitrary in both
        directions.

        *Wrapping* is what ``setWordWrap(True)`` alone does not buy. A
        ``QListView`` lays rows out at the delegate's unconstrained hint, so a
        translated name simply made its row wider than the rail — and with the
        horizontal scrollbar off (it is: the rail is navigation, not a
        scroller), the overflow was clipped rather than reachable. Giving each
        item an explicit hint bounded to the content width is what makes the
        delegate wrap onto a second line instead.

        The vertical scrollbar's extent is reserved unconditionally: whether it
        appears depends on the wrapped heights this method is still computing,
        and a row that is a few px narrower than the viewport costs nothing
        while a row wider than it is the defect.
        """
        nav = self.nav_list
        # Drop any hint a previous pass installed first. An item size hint
        # overrides the delegate's, so measuring without clearing would measure
        # the last result rather than the labels at the current font.
        for row in range(nav.count()):
            stale = nav.item(row)
            if stale is not None:
                stale.setSizeHint(QSize())

        metrics = nav.fontMetrics()
        frame = 2 * nav.frameWidth()
        style = nav.style()
        scrollbar = style.pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent, None, nav) if style else 0

        budget = metrics.height() * _NAV_WIDTH_LINES
        width = min(nav.sizeHintForColumn(0) + frame + scrollbar, budget)
        nav.setMaximumWidth(width)

        content = max(1, width - frame - scrollbar)
        for row in range(nav.count()):
            item = nav.item(row)
            if item is None:
                continue
            # Per item, not once: headings and destinations carry different
            # horizontal padding (the heading outdent in common.qss).
            hint = nav.sizeHintForIndex(nav.indexFromItem(item))
            padding = QSize(
                max(0, hint.width() - metrics.horizontalAdvance(item.text())),
                max(0, hint.height() - metrics.height()),
            )
            wrapped = metrics.boundingRect(
                QRect(0, 0, max(1, content - padding.width()), 0),
                Qt.TextFlag.TextWordWrap,
                item.text(),
            )
            item.setSizeHint(QSize(content, wrapped.height() + padding.height()))

    def _apply_navigator_language_gate(self) -> None:
        """Keep the rail to the destinations the active mining language has.

        Re-derived on every ``_load_config``, like the panels' own gate, and
        two-way for the same reason: a switch away and back has to put the row
        back rather than leave it hidden until the next launch.

        A hidden row that is still the selected one would leave its page on
        screen with nothing on the rail pointing at it, so the selection moves
        to the first destination that survived. The page itself stays built and
        indexed — a deep link to a setting on it still resolves.
        """
        from anki_miner.languages.registry import config_language, get_profile

        capabilities = get_profile(config_language(self.config)).capabilities
        hid_current = False
        for key, capability in _LANGUAGE_GATED_DESTINATIONS.items():
            item = self._nav_item(key)
            if item is None:
                continue
            item.setHidden(capability not in capabilities)
            hid_current = hid_current or (item.isHidden() and item is self.nav_list.currentItem())
        if hid_current:
            self.nav_list.setCurrentItem(self._first_visible_destination())

    def _first_visible_destination(self) -> QListWidgetItem | None:
        """The topmost navigator row that is a destination and is on the rail."""
        for row in range(self.nav_list.count()):
            item = self.nav_list.item(row)
            if item is not None and not item.isHidden() and item.data(Qt.ItemDataRole.UserRole):
                return item
        return None

    def _gated_away_destinations(self) -> frozenset[str]:
        """The stable keys whose rows the language gate has taken off the rail."""
        return frozenset(
            key for key in _LANGUAGE_GATED_DESTINATIONS if (item := self._nav_item(key)) is not None and item.isHidden()
        )

    def _nav_item(self, key: str) -> QListWidgetItem | None:
        """The navigator row carrying ``key``, or ``None`` if there is none."""
        for row in range(self.nav_list.count()):
            item = self.nav_list.item(row)
            if item is not None and item.data(Qt.ItemDataRole.UserRole) == key:
                return item
        return None

    def _on_nav_item_changed(self, current: QListWidgetItem | None, _previous: QListWidgetItem | None) -> None:
        """Show the page belonging to the newly selected destination."""
        key = current.data(Qt.ItemDataRole.UserRole) if current is not None else None
        index = self._subtab_index.get(key) if key else None
        if index is not None:
            self.pages.setCurrentIndex(index)

    def _connect_signals(self) -> None:
        """Connect panel signals to tab handlers."""
        # Anki panel signals
        # Lambda, not `.connect(self._anki_probe.refresh_name_lists)`: connecting
        # the bound method captures the function object at connect time, so a
        # later patch.object(tab._anki_probe, "refresh_name_lists") does NOT
        # intercept it — the signal still calls the real method, which starts two
        # AnkiConnect QThreads and fails the test on the socket tripwire. Late
        # attribute lookup through a lambda is patchable.
        self.anki_panel.name_lists_requested.connect(lambda: self._anki_probe.refresh_name_lists())
        self.anki_panel.test_connection_requested.connect(self.validation_requested.emit)
        self.anki_panel.fetch_fields_requested.connect(self._anki_probe.fetch_fields)

        # Dictionary panel signals — wire Add/Reimport to the import flow
        # controller, which owns the worker dialogs (T-66).
        self.dictionary_panel.add_dict_requested.connect(self._dict_import_flow.add_dict)
        self.dictionary_panel.reimport_dict_requested.connect(self._dict_import_flow.reimport_dict)
        self.dictionary_panel.reimport_all_requested.connect(self._dict_import_flow.reimport_all)
        self.dictionary_panel.rescan_requested.connect(self._dict_import_flow.restore_unlisted)
        # Persist chain immediately after reorder/toggle.
        # Use a NARROW persist of just the chain — NOT the full Save pipeline
        # (T-08): the commit pipeline has unrelated validation gates (bad
        # dicts_root, missing cookies file, invalid regex, pitch/freq import
        # failure), any of which would skip persisting a removal and leave the
        # deleted dict_id orphaned — the exact Issue #30 bug this wiring
        # prevents — while its success path silently commits every panel's
        # unsaved edits.
        self.dictionary_panel.chain_changed.connect(
            lambda: self._persist_chain_change(self.dictionary_panel.get_chain())
        )
        # C09: an empty chain page downloads its own family only.
        for chain_panel in (self.dictionary_panel, self.frequency_panel, self.pitch_panel):
            chain_panel.download_recommended_requested.connect(self.resource_family_download_requested)
        self.dictionary_panel.update_now_requested.connect(self.resource_update_requested)

        # Audio panel signals — wire Add/Reimport to the import flow controller.
        self.audio_panel.add_pack_requested.connect(self._audio_pack_import_flow.add_pack)
        self.audio_panel.add_android_db_requested.connect(self._audio_pack_import_flow.add_android_db)
        self.audio_panel.reimport_pack_requested.connect(self._audio_pack_import_flow.reimport_pack)
        self.audio_panel.reimport_all_requested.connect(self._audio_pack_import_flow.reimport_all)
        self.audio_panel.restore_requested.connect(self._restore_audio_from_disk)
        # Persist chain immediately after reorder/toggle.
        self.audio_panel.chain_changed.connect(lambda: self._persist_audio_chain_change(self.audio_panel.get_chain()))
        self.audio_panel.retry_missing_audio_requested.connect(self._on_retry_missing_audio)

        # Frequency panel signals — wire Add/Reimport to the import flow.
        self.frequency_panel.add_source_requested.connect(self._frequency_import_flow.add_source)
        self.frequency_panel.reimport_source_requested.connect(self._frequency_import_flow.reimport_source)
        self.frequency_panel.reimport_all_requested.connect(self._frequency_import_flow.reimport_all)
        self.frequency_panel.restore_requested.connect(self._restore_frequency_from_disk)
        # Persist chain immediately after reorder/toggle.
        self.frequency_panel.chain_changed.connect(
            lambda: self._persist_frequency_chain_change(self.frequency_panel.get_chain())
        )

        # Pitch panel signals — same wiring as frequency.
        self.pitch_panel.add_source_requested.connect(self._pitch_import_flow.add_source)
        self.pitch_panel.reimport_source_requested.connect(self._pitch_import_flow.reimport_source)
        self.pitch_panel.reimport_all_requested.connect(self._pitch_import_flow.reimport_all)
        self.pitch_panel.restore_requested.connect(self._restore_pitch_from_disk)
        self.pitch_panel.chain_changed.connect(lambda: self._persist_pitch_chain_change(self.pitch_panel.get_chain()))

        # Filtering panel: excluded-decks picker + Manage Known Words, which carries the cache rebuild (C13).
        self.filtering_panel.fetch_decks_requested.connect(self._anki_probe.fetch_decks)
        self.filtering_panel.manage_known_words_requested.connect(self._on_manage_known_words)

        # Mining Language panel: the guarded switch proposal + the language packs.
        self.mining_language_panel.mining_language_requested.connect(self.mining_language_requested)
        self.mining_language_panel.language_pack_download_requested.connect(self._on_language_pack_download_clicked)

        # UI panel persists immediately on any change (live-preview model).
        self.ui_panel.state_changed.connect(self._on_theme_state_changed)
        self.ui_panel.zoom_changed.connect(self._on_zoom_changed)
        self.utilities_panel.hidden_utilities_changed.connect(self._on_hidden_utilities_changed)
        self.ui_panel.language_changed.connect(self._on_language_changed)
        self.keyboard_panel.key_bindings_changed.connect(self._on_key_bindings_changed)
        # YouTube panel: manual "Update yt-dlp now" → re-emit to MainWindow
        # (app.py routes it to background_tasks.start_ytdlp_update(force=True)).
        self.youtube_panel.update_ytdlp_requested.connect(self._on_ytdlp_update_clicked)

        # Subtitles panel: "Download model" / "Download alass" → re-emit to
        # MainWindow (or caller), which owns the background download workers.
        self.subtitles_panel.asr_download_requested.connect(self._on_asr_download_clicked)
        self.subtitles_panel.alass_download_requested.connect(self._on_alass_download_clicked)
        self.subtitles_panel.cuda_pack_download_requested.connect(self._on_cuda_pack_download_clicked)
        self.subtitles_panel.vad_pack_download_requested.connect(self._on_vad_pack_download_clicked)
        self.subtitles_panel.asr_pack_download_requested.connect(self._on_asr_pack_download_clicked)
        self.subtitles_panel.vulkan_model_download_requested.connect(self._on_vulkan_download_clicked)
        self.subtitles_panel.setting_rows_changed.connect(self.refresh_setting_search_index)

    def _start_restore_scan(
        self,
        panel: ChainSettingsPanelBase,
        work: Callable[[], object],
        on_done: Callable[[object], None],
        error_summary: str,
    ) -> None:
        if not panel.prepare_for_mutation():
            return
        token = panel.hold_mutation("restore")

        def finish(result: object) -> None:
            try:
                on_done(result)
            finally:
                panel.release(token)

        def fail(message: str) -> None:
            try:
                panel.show_screen_issue(ScreenIssue(summary=error_summary, details=message))
            finally:
                panel.release(token)

        try:
            run_off_thread(self, work, finish, fail)
        except Exception as error:  # noqa: BLE001 - dispatch failure is shown inline
            fail(str(error))

    def _show_nothing_to_restore(self, body: str) -> None:
        """Report that a Restore from Disk scan found nothing to add.

        Restore only re-adds sources present on disk but absent from the chain;
        ``unlisted()`` further drops anything schema-stale. After a schema bump
        that makes an empty result the *normal* outcome for everyone, so a
        silent return read as a dead button (the v2.10.0 report). Says so
        instead, and names Reimport All, which is what repairs a stale index.
        Mirrors ``DictionaryImportFlow.restore_unlisted``, which always spoke.
        """
        QMessageBox.information(self, self.tr("Nothing to restore"), body)

    def _restore_chain_from_disk(
        self,
        panel: AudioPackSettingsPanel | FrequencySettingsPanel | PitchSettingsPanel,
        *,
        get_root: Callable[[], Path],
        chain_field: str,
        registry_cls: type[AudioPackRegistry] | type[FrequencySourceRegistry] | type[PitchSourceRegistry],
        make_chain: Callable[[tuple[Any, ...], list[Any]], tuple[Any, ...]],
        persist: Callable[[Any], None],
        nothing_body: str,
        failed_summary: str,
        scan_failed_summary: str,
    ) -> None:
        """Re-add the sources on disk that ``panel``'s chain does not list.

        The off-thread scan runs against the root and chain captured now; its
        result is dropped if either changed meanwhile. The three strings arrive
        as ``self.tr`` literals from each family's slot, so they keep the
        SettingsTab translation context.
        """
        scan_root = get_root()
        scan_chain = panel.get_chain()
        changes: dict[str, Any] = {chain_field: scan_chain}
        panel_config = replace(self.config, **changes)

        def scan() -> object:
            registry = registry_cls(scan_root)
            registry.load()
            return registry.unlisted(panel_config)

        def apply(result: object) -> None:
            if get_root() != scan_root or panel.get_chain() != scan_chain:
                return
            metas = cast(list[Any], result)
            if not metas:
                self._show_nothing_to_restore(nothing_body)
                return
            new_chain = make_chain(scan_chain, metas)
            try:
                persist(new_chain)
            except Exception as error:  # noqa: BLE001 - persistence boundary
                panel.show_screen_issue(ScreenIssue(summary=failed_summary, details=str(error)))
                return
            panel.set_chain(new_chain)
            panel.refresh_registry()

        self._start_restore_scan(panel, scan, apply, scan_failed_summary)

    def _restore_audio_from_disk(self) -> None:
        self._restore_chain_from_disk(
            self.audio_panel,
            get_root=lambda: self.config.audio_packs_root,
            chain_field="expression_audio_chain",
            registry_cls=AudioPackRegistry,
            make_chain=lambda chain, packs: insert_above_first_enabled_fallback(
                chain, [AudioSourceEntry(kind="pack", pack_id=pack.pack_id, enabled=True) for pack in packs]
            ),
            persist=self._persist_audio_chain_change,
            nothing_body=self.tr(
                "Every audio pack found in the storage folder is already listed.\n\n"
                "A pack that stopped working after an app upgrade is repaired by "
                "Re-import on its row, not by restoring it."
            ),
            failed_summary=self.tr("The audio packs could not be restored."),
            scan_failed_summary=self.tr("Installed audio packs could not be checked."),
        )

    def _restore_frequency_from_disk(self) -> None:
        self._restore_chain_from_disk(
            self.frequency_panel,
            get_root=lambda: self.config.freqs_root,
            chain_field="frequency_chain",
            registry_cls=FrequencySourceRegistry,
            make_chain=lambda chain, sources: (*chain, *(FreqEntry(source.source_id) for source in sources)),
            persist=self._persist_frequency_chain_change,
            nothing_body=self.tr(
                "Every frequency source found in the storage folder is already listed.\n\n"
                "A source that stopped working after an app upgrade is repaired by "
                "Reimport All, not by restoring it."
            ),
            failed_summary=self.tr("The frequency sources could not be restored."),
            scan_failed_summary=self.tr("Installed frequency sources could not be checked."),
        )

    def _restore_pitch_from_disk(self) -> None:
        self._restore_chain_from_disk(
            self.pitch_panel,
            get_root=lambda: self.config.pitch_root,
            chain_field="pitch_chain",
            registry_cls=PitchSourceRegistry,
            make_chain=lambda chain, sources: (*chain, *(PitchSourceEntry(source.source_id) for source in sources)),
            persist=self._persist_pitch_chain_change,
            nothing_body=self.tr(
                "Every pitch accent source found in the storage folder is already listed.\n\n"
                "A source that stopped working after an app upgrade is repaired by "
                "Reimport All, not by restoring it."
            ),
            failed_summary=self.tr("The pitch accent sources could not be restored."),
            scan_failed_summary=self.tr("Installed pitch accent sources could not be checked."),
        )

    def _wire_edit_signals(self) -> None:
        """Arm the auto-save debounce on any user edit in the save-path panels.

        Uses recursive ``findChildren`` — load-bearing: the FileSelectors
        embedded in the Filtering panel (blacklist, whitelist) expose edits
        only through their NESTED QLineEdit; a direct-children walk would
        silently never auto-save those fields.
        Redundant arming (e.g. a spinbox's inner line edit) is harmless — the
        slot just restarts the timer. Programmatic repopulation is filtered by
        the ``_loading`` guard, not here.
        """
        from PyQt6.QtWidgets import QComboBox, QDoubleSpinBox, QLineEdit, QListWidget, QSpinBox

        # mining_language_panel is deliberately absent from this whole-panel
        # scan: its own mining_language_combo proposes a guarded switch which
        # commits its own config, so arming the debounce on it would re-save
        # the pre-switch panel state on top of it. Its two variant combos DO
        # take part in the Save round-trip (T10) and are wired individually
        # below instead.
        panels: tuple[QWidget, ...] = (
            self.anki_panel,
            self.media_panel,
            self.filtering_panel,
            self.sentences_panel,
            self.youtube_panel,
            self.subtitles_panel,
        )
        for panel in panels:
            for line_edit in panel.findChildren(QLineEdit):
                line_edit.textChanged.connect(self._on_settings_edited)
            for checkbox in panel.findChildren(QCheckBox):
                checkbox.toggled.connect(self._on_settings_edited)
            for spinbox in panel.findChildren(QSpinBox):
                spinbox.valueChanged.connect(self._on_settings_edited)
            for double_spinbox in panel.findChildren(QDoubleSpinBox):
                double_spinbox.valueChanged.connect(self._on_settings_edited)
            for combo in panel.findChildren(QComboBox):
                combo.currentIndexChanged.connect(self._on_settings_edited)
            for list_widget in panel.findChildren(QListWidget):
                # Excluded-decks list mutates via Add/Remove buttons, so the
                # widget itself has no edit signal — watch its model instead.
                model = list_widget.model()
                if model is not None:
                    model.rowsInserted.connect(self._on_settings_edited)
                    model.rowsRemoved.connect(self._on_settings_edited)

        # A cookies file picked or dropped through the YouTube combo is not a
        # widget value the scan above sees (C10).
        self.youtube_panel.edited.connect(self._on_settings_edited)

        # Partly checked -> checked emits no toggled() (Qt keeps isChecked()
        # True for a partial box), so the names box is watched on its state.
        self.filtering_panel.names_checkbox.checkStateChanged.connect(self._on_settings_edited)

        # Fields outside the save panels that commit through the same path.
        # check_for_updates_checkbox lives on the UI panel (T11) but the panel
        # itself stays out of _save_panels — it persists everything else via
        # its own signals — so it is wired individually here, like the
        # mining_language variant combos below.
        self.ui_panel.check_for_updates_checkbox.toggled.connect(self._on_settings_edited)
        self.dictionary_panel.dicts_root_selector.path_changed.connect(self._on_settings_edited)
        self.dictionary_panel.auto_update_checkbox.toggled.connect(self._on_settings_edited)

        # mining_language_panel's two variant combos, individually (see the
        # comment above): only they participate in the Save round-trip.
        self.mining_language_panel.script_variant_combo.currentIndexChanged.connect(self._on_settings_edited)
        self.mining_language_panel.regional_variant_combo.currentIndexChanged.connect(self._on_settings_edited)

    def _on_settings_edited(self, *_args) -> None:
        """Restart the auto-save debounce on a user edit (no-op while loading)."""
        if self._loading:
            return
        self._settings_dirty = True
        self._debounce_timer.start()

    def _on_ytdlp_update_clicked(self) -> None:
        """Mark the next yt-dlp result as user-initiated, then request the update.

        The manual path may surface a message box on failure; the auto (startup)
        path must stay silent. The flag distinguishes them on the shared result
        signal — see :meth:`set_ytdlp_status_from_result`.
        """
        self._ytdlp_manual_pending = True
        self.youtube_panel.set_ytdlp_status(self.tr("Updating yt-dlp…"))
        self.ytdlp_update_requested.emit()

    def _on_asr_download_clicked(self, model_name: str) -> None:
        """Set a pending status and re-emit so the caller can start the download.

        The wiring (SettingsTab → caller → InstallWorker) mirrors the
        ytdlp_update_requested pattern: the tab updates its own status label and
        re-emits; the download itself is owned by the caller (MainWindow /
        background_tasks).
        """
        self.subtitles_panel.set_model_status(self.tr("Downloading…"))
        self.asr_download_requested.emit(model_name)

    def _on_alass_download_clicked(self) -> None:
        """Set a pending status and re-emit so the caller can start the download.

        Mirrors :meth:`_on_asr_download_clicked`: the download itself is owned by
        the caller (MainWindow / background_tasks).
        """
        self.subtitles_panel.set_alass_status(self.tr("Downloading…"))
        self.alass_download_requested.emit()

    def _on_cuda_pack_download_clicked(self) -> None:
        """Set a pending status and re-emit so the caller can start the download.

        Mirrors :meth:`_on_alass_download_clicked`: the download itself is owned
        by the caller (MainWindow / background_tasks).
        """
        self.subtitles_panel.set_cuda_pack_status(self.tr("Downloading…"))
        self.cuda_pack_download_requested.emit()

    def _on_language_pack_download_clicked(self, code: str) -> None:
        """Set a pending status and re-emit so the caller can start the download.

        Mirrors :meth:`_on_cuda_pack_download_clicked`: the download itself is
        owned by the caller (MainWindow / background_tasks). Carries the language
        code through: any listed language may be the one that needs its pack.
        """
        self.mining_language_panel.set_language_pack_status(code, self.tr("Downloading…"))
        self.language_pack_download_requested.emit(code)

    def notify_language_pack_download_finished(self, code: str) -> None:
        """Re-probe the panel after a pack lands, then re-index the search box.

        The index is built once, and the language list the download changed
        feeds the selector's search text. Without the rebuild the index keeps
        the list as it was before the pack landed.
        """
        self.mining_language_panel.notify_language_pack_download_finished(code)
        self.refresh_setting_search_index()

    def _on_vad_pack_download_clicked(self) -> None:
        """Set a pending status and re-emit so the caller can start the download.

        Mirrors :meth:`_on_cuda_pack_download_clicked`: the download itself is
        owned by the caller (MainWindow / background_tasks).
        """
        self.subtitles_panel.set_vad_pack_status(self.tr("Downloading…"))
        self.vad_pack_download_requested.emit()

    def _on_asr_pack_download_clicked(self) -> None:
        """Set a pending status and re-emit so the caller can start the download.

        Mirrors :meth:`_on_vad_pack_download_clicked`: the download itself is
        owned by the caller (MainWindow / background_tasks).
        """
        self.subtitles_panel.set_asr_pack_status(self.tr("Downloading…"))
        self.asr_pack_download_requested.emit()

    def notify_asr_pack_download_finished(self, ok: bool) -> None:
        """Forward the finish (with its outcome) to the panel, then re-index search.

        The engine button hides once the engine is importable and the model
        row enables; search visibility is resolved when the index is built, so
        it is rebuilt here like after a language pack.
        """
        self.subtitles_panel.notify_asr_pack_download_finished(ok)
        self.refresh_setting_search_index()

    def _on_vulkan_download_clicked(self, model_name: str) -> None:
        """Set a pending status and re-emit so the caller can start the download.

        Mirrors :meth:`_on_vad_pack_download_clicked`: the download itself is
        owned by the caller (MainWindow / background_tasks). Carries the selected
        acoustic model name through to the wiring.
        """
        self.subtitles_panel.set_vulkan_status(self.tr("Downloading…"))
        self.vulkan_model_download_requested.emit(model_name)

    def set_asr_model_status(self, text: str) -> None:
        """Forward an ASR model download status line to the Subtitles panel."""
        self.subtitles_panel.set_model_status(text)

    def set_alass_status(self, text: str) -> None:
        """Forward an alass download status line to the Subtitles panel."""
        self.subtitles_panel.set_alass_status(text)

    def set_cuda_pack_status(self, text: str) -> None:
        """Forward a GPU-pack download status line to the Subtitles panel."""
        self.subtitles_panel.set_cuda_pack_status(text)

    def set_language_pack_status(self, code: str, text: str) -> None:
        """Forward a language-pack status line to the Mining Language page's pending download row."""
        self.mining_language_panel.set_language_pack_status(code, text)

    def set_vad_pack_status(self, text: str) -> None:
        """Forward a VAD-pack download status line to the Subtitles panel."""
        self.subtitles_panel.set_vad_pack_status(text)

    def set_asr_pack_status(self, text: str) -> None:
        """Forward an engine-pack download status line to the Subtitles panel."""
        self.subtitles_panel.set_asr_pack_status(text)

    def set_vulkan_status(self, text: str) -> None:
        """Forward a Vulkan model download status line to the Subtitles panel."""
        self.subtitles_panel.set_vulkan_status(text)

    def ensure_anki_name_lists(self) -> None:
        """Re-fetch the deck / note-type lists if they never arrived.

        The public door for ``MainWindow.anki_reachable``: the probe controller
        is private, and a validation sweep that has just reached Anki is the one
        event that can clear a "Could not load decks" line on a Settings tab
        that is already open (its ``showEvent`` will not fire again).
        """
        self._anki_probe.ensure_name_lists()

    def set_ytdlp_status(self, text: str) -> None:
        """Forward a yt-dlp updater status line to the YouTube panel."""
        self.youtube_panel.set_ytdlp_status(text)

    def set_ytdlp_present(self, present: bool) -> None:
        """Forward the yt-dlp presence verdict to the YouTube panel."""
        self.youtube_panel.set_ytdlp_present(present)

    def set_ytdlp_status_from_result(self, result: object) -> None:
        """Update the YouTube panel status from a yt-dlp update result.

        Always refreshes the status line. On a user-initiated (manual) trigger,
        also pops a warning dialog for ``failed`` / ``unavailable``; the auto
        startup path stays silent (no-nag).
        """
        message = getattr(result, "message", "") or ""
        action = getattr(result, "action", "")
        reason = {
            "offline": self.tr("No internet connection."),
            "rate_limited": self.tr("GitHub is limiting requests. Try again in an hour."),
            "publishing": self.tr("The new version is still being published. Try again later."),
            "no_build": self.tr("There is no yt-dlp build for this system. Install yt-dlp and put it on your PATH."),
            "bad_answer": self.tr("GitHub did not give a usable answer. Try again later."),
        }.get(getattr(result, "reason", ""), "")
        self.youtube_panel.set_ytdlp_status(reason or message)
        if action in ("installed", "up_to_date"):
            self.youtube_panel.set_ytdlp_present(True)

        manual = getattr(self, "_ytdlp_manual_pending", False)
        self._ytdlp_manual_pending = False
        if manual and action in ("failed", "unavailable"):
            headline = self.tr("yt-dlp could not be updated.")
            self.show_screen_issue(
                ScreenIssue(
                    summary=f"{headline} {reason}" if reason else headline,
                    details="" if reason else message,
                )
            )

    def _wrap_in_scroll_area(self, widget: QWidget) -> QScrollArea:
        """Wrap a widget in a scrollable container.

        Args:
            widget: Widget to wrap

        Returns:
            QScrollArea containing the widget
        """
        scroll_area = QScrollArea()
        configure_scrolled_page(scroll_area, widget, self.PAGE_WIDTH)
        # Issue #99: keep hover-scroll from mutating spin/combo values in the panel.
        install_no_scroll_on_inputs(widget)
        return scroll_area

    def showEvent(self, a0) -> None:  # noqa: N802 - Qt override
        """Fetch the deck / note-type lists unless they are already loaded.

        Fires whenever the tab becomes VISIBLE — including from a tab switch on
        an already-visible window, not just an explicit ``show()``. Any test
        that makes this tab visible must stub ``refresh_name_lists`` or it will
        open a real AnkiConnect socket and trip the network guard.

        The guard lives in ``ensure_name_lists``, keyed on lists actually
        arriving rather than on having asked: a fetch that failed because Anki
        was not running yet must be retried on the next visit, or its "Could
        not load decks" line stays on screen for the life of the process.
        """
        super().showEvent(a0)
        # Again here, not only at construction: the rail is measured from its
        # own font metrics, and a widget built before it is polished can be
        # carrying the application default rather than the themed face.
        self._fit_navigator()
        self._anki_probe.ensure_name_lists()

    def _load_config(self) -> None:
        """Load current configuration into UI.

        Save-path panels (Anki, Media, Mining Language, Filtering, Sentences,
        YouTube, Subtitles) are loaded via the symmetric ``load_from_config``
        contract so each panel owns its fields in one place (OVH-019).
        Dictionary/audio chain panels and the UI panel (which owns Check for
        updates, T11) persist via their own paths and are handled directly
        here.

        Runs under the ``_loading`` guard: the setText/setChecked/setValue
        calls below fire the same change signals user edits do, and must not
        arm the auto-save debounce (a reload would otherwise commit itself).
        """
        self._loading = True
        try:
            # Save-path panels — each owns its field list.
            for panel in self._save_panels:
                panel.load_from_config(self.config)

            # Dictionary chain (not part of the Save round-trip — persisted
            # immediately via chain_changed / _persist_chain_change).
            self.dictionary_panel.set_dicts_root(self.config.dicts_root)
            self.dictionary_panel.set_chain(self.config.dictionary_chain)
            self.dictionary_panel.auto_update_checkbox.setChecked(self.config.auto_update_dictionaries)

            # Audio source chain (same — immediate persist via its own signal).
            # The root goes first so the chain renders against the current root
            # and only one rescan is triggered.
            self.audio_panel.set_packs_root(self.config.audio_packs_root)
            self.audio_panel.set_chain(self.config.expression_audio_chain)
            # The Edge read-aloud kind is offered only for a language that names
            # an Edge voice; the voice is profile data, not a setting.
            from anki_miner.languages.registry import config_language, get_profile

            self.audio_panel.set_edge_tts_available(bool(get_profile(config_language(self.config)).audio.edge_voice))
            # F-16: Wikimedia Commons is offered where the language names Commons prefixes.
            self.audio_panel.set_wikimedia_available(
                bool(get_profile(config_language(self.config)).audio.resolved_wikimedia_prefixes(self.config))
            )

            # Frequency source chain lives in the Frequency tab; the chain persists
            # immediately via its own signal. Frequency activation is derived from an
            # enabled source being present (config.frequency_active) — no toggle. The
            # max-rank threshold is owned by filtering_panel and already loaded above.
            self.frequency_panel.set_freqs_root(self.config.freqs_root)
            self.frequency_panel.set_chain(self.config.frequency_chain)

            # Pitch source chain (same — immediate persist via its own signal).
            # Activation is derived from an enabled source (config.pitch_active).
            self.pitch_panel.set_pitch_root(self.config.pitch_root)
            self.pitch_panel.set_chain(self.config.pitch_chain)
            # C09: the empty state offers a download only for a family the
            # active language's catalogue actually has.
            catalog_kinds = {spec.kind for spec in get_profile(config_language(self.config)).catalog}
            self.dictionary_panel.set_recommended_available("dict" in catalog_kinds)
            self.frequency_panel.set_recommended_available("freq" in catalog_kinds)
            self.pitch_panel.set_recommended_available("pitch" in catalog_kinds)

            # UI panel is outside _save_panels (it persists via its own signals),
            # so it owns its whole repaint here — signal-safe by construction.
            # It also owns Check for updates (T11, moved here from the tab);
            # its value is part of this same repaint, not a separate step.
            self.ui_panel.load_from_config(self.config)

            # The Utilities page commits each toggle itself (outside _save_panels),
            # so its repaint is here. Never emits.
            self.utilities_panel.load_from_config(self.config)

            # The Keyboard page is outside _save_panels too (it commits each
            # accepted key itself), so its repaint is here. Never emits.
            self.keyboard_panel.load_from_config(self.config)

            # Last, and beside the panels' own gate: every page has been
            # repainted for the incoming language by now, so a selection this
            # moves lands on a page that is already current.
            self._apply_navigator_language_gate()
        finally:
            self._loading = False

    def set_mining_language(self, code: str) -> None:
        """Point the selector at the language that is actually live.

        Also re-indexes search. The window calls this after adopting the new
        config, so the language gate has already moved its rows by now, and the
        index carries a visibility verdict that is otherwise a switch out of
        date — the incoming language's rows on screen and unsearchable, the
        outgoing language's gone and still listed.
        """
        self.mining_language_panel.set_mining_language(code)
        self.refresh_setting_search_index()

    def open_subtab(self, key: str) -> None:
        """Switch the settings navigator to the destination named by ``key``.

        ``key`` is a stable identifier from
        :data:`anki_miner.gui.capabilities.SETTINGS_SUBTABS` (e.g. ``"filtering"``,
        ``"anki"``). Unknown keys are ignored so a stale caller can't crash the UI.

        Moves the *selection*, which drives the page through
        :meth:`_on_nav_item_changed`, and scrolls the row into view so a deep
        link lands somewhere the user can see they arrived.
        """
        item = self._nav_item(key)
        if item is not None:
            self.nav_list.setCurrentItem(item)
            self.nav_list.scrollToItem(item)

    def current_subtab_key(self) -> str | None:
        """The stable key of the destination on show, or ``None``.

        The inverse of :meth:`open_subtab`, used to persist where the user was
        (D7). Read off the selected navigator row's ``UserRole`` data, never its
        displayed text, which moves with the UI language.
        """
        item = self.nav_list.currentItem()
        key = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        return key if isinstance(key, str) and key else None

    def setting_anchor_hosts(self) -> tuple[SettingAnchorHost, ...]:
        """Every panel that registers setting anchors, in navigator order."""
        return (
            self.anki_panel,
            self.media_panel,
            self.dictionary_panel,
            self.audio_panel,
            self.frequency_panel,
            self.pitch_panel,
            self.mining_language_panel,
            self.filtering_panel,
            self.sentences_panel,
            self.youtube_panel,
            self.subtitles_panel,
            self.ui_panel,
            self.utilities_panel,
            self.keyboard_panel,
        )

    def setting_anchors(self) -> tuple[SettingAnchor, ...]:
        """Every addressable setting, aggregated across every panel (D11).

        The tab itself registers no anchors of its own (T11 moved the last
        one, Check for updates, onto the UI panel) — every setting lives on a
        panel now, so this is purely the panel loop.

        Collected on demand rather than at import, so a search index built by
        the caller sees whatever translator ``app.py`` installed.
        """
        anchors: list[SettingAnchor] = []
        for host in self.setting_anchor_hosts():
            anchors.extend(host.setting_anchors())
        return tuple(anchors)

    def setting_ignore_reasons(self) -> Mapping[QWidget, str]:
        """Widgets across Settings deliberately excluded from anchoring.

        Aggregated like :meth:`setting_anchors`, so the two views never disagree
        about which surfaces were consulted.
        """
        reasons: dict[QWidget, str] = dict(super().setting_ignore_reasons())
        for host in self.setting_anchor_hosts():
            reasons.update(host.setting_ignore_reasons())
        return reasons

    # ------------------------------------------------------------------
    # Settings search (D11)
    # ------------------------------------------------------------------

    def setting_search_sources(self) -> tuple[SettingSearchSource, ...]:
        """Every page's anchors paired with the breadcrumb they live under.

        A panel's ``ANCHOR_NAMESPACE`` is its navigator key, which is what makes
        an anchor id self-locating: ``filtering.max_frequency_spinbox`` names
        both the page to open and the control to focus. The tab itself
        registers no anchors of its own (see :meth:`setting_anchors`), so
        every source here is panel-owned — there is no separate
        no-page/always-visible source to carry.

        Each source names the surface its anchors are laid out on, which is what
        the index resolves visibility against: the language gate hides rows on
        the panel, and only a panel-relative check sees that while the tab is
        still unshown.
        """
        sources: list[SettingSearchSource] = []
        for host in self.setting_anchor_hosts():
            key = host.ANCHOR_NAMESPACE
            sources.append(
                SettingSearchSource(
                    page_key=key,
                    breadcrumb=self._page_breadcrumbs[key],
                    anchors=host.setting_anchors(),
                    # Every host is a FormPanel; SettingAnchorHost is the mixin
                    # in front of the Qt base, so the widget half needs saying.
                    host=cast("QWidget", host),
                )
            )
        return tuple(sources)

    def setting_search_entries(self) -> tuple[SettingSearchEntry, ...]:
        """Every addressable setting, in navigator order.

        The address book, not the result list: :meth:`jump_to_setting` resolves
        System Health's Fix deep links against it, and those must keep landing
        whatever the active language hides.
        """
        return tuple(self._search_entries.values())

    def refresh_setting_search_index(self) -> None:
        """Rebuild the search index from the anchors registered right now.

        Called at the end of construction, when the translators are in place,
        and again whenever the mining language changes — the gate moves rows,
        and visibility is resolved at index time. Call it too after registering
        or dropping anchors; nothing rebuilds it implicitly, because nothing
        else knows when the set changed.

        The two halves are deliberately different sets. Everything stays
        addressable by id; only what is on screen is offered as a result,
        because search reveals nothing and a jump to a hidden control scrolls,
        focuses and flashes something the user cannot see.
        """
        entries = build_entries(self.setting_search_sources())
        # A whole destination the gate took off the rail answers the same way a
        # gated row does. Its controls are still laid out on their page, so the
        # per-anchor check cannot see it — the page is what is gone, and a
        # result leading there would switch to a page the rail cannot return to.
        gated_away = self._gated_away_destinations()
        if gated_away:
            entries = tuple(
                replace(entry, visible=False) if entry.page_key in gated_away else entry for entry in entries
            )
        self._search_entries = {entry.stable_id: entry for entry in entries}
        self.search_box.set_entries(tuple(entry for entry in entries if entry.visible))

    def jump_to_setting(self, stable_id: str) -> None:
        """Open the page holding ``stable_id`` and reveal that exact control.

        Unknown ids are ignored so a stale deep link cannot crash the UI. The
        reveal itself is deferred one turn — see ``_search_jump_timer``.
        """
        entry = self._search_entries.get(stable_id)
        if entry is None:
            return
        if entry.page_key:
            self.open_subtab(entry.page_key)
        self._pending_search_jump = entry
        self._search_jump_timer.start(0)

    def _reveal_pending_setting(self) -> None:
        """Scroll to, focus, and mark the control a jump selected."""
        entry = self._pending_search_jump
        self._pending_search_jump = None
        if entry is None:
            return
        anchor = entry.anchor
        page = self.pages.widget(self._subtab_index[entry.page_key]) if entry.page_key else None
        if isinstance(page, QScrollArea):
            # General builds its theme gallery when first shown, and the layout
            # requests that posts can still be queued here: the page would be
            # measured, and scrolled, at its height without the gallery.
            QCoreApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest.value)
            target, content = anchor.scroll_widget, page.widget()
            viewport, bar = page.viewport(), page.verticalScrollBar()
            page.ensureWidgetVisible(target)
            # Qt centres a target taller than the page, which puts the start of
            # the gallery, and the card that takes focus, above the top edge.
            if content is not None and viewport is not None and bar is not None and target.height() > viewport.height():
                bar.setValue(target.mapTo(content, QPoint(0, 0)).y())
        focus: QWidget | None = anchor.focus_widget
        if not anchor.focus_widget.isVisibleTo(self):
            # The control an anchor names can be hidden by its own state: an
            # empty chain shows a one-line empty state instead of its list, an
            # installed download hides its button. Focus asked of a hidden
            # widget lands nowhere the user can see, and Qt hands it over
            # whenever that widget next appears. Take the first visible control
            # in the same block instead, or move no focus when it has none (B3.5b).
            focus = next(
                (
                    child
                    for child in anchor.widget.findChildren(QWidget)
                    if child.isVisibleTo(self) and child.isEnabled() and child.focusPolicy() & Qt.FocusPolicy.TabFocus
                ),
                None,
            )
        if focus is not None:
            focus.setFocus(Qt.FocusReason.ShortcutFocusReason)
        flash_search_hit(anchor.highlight_widget, duration_ms=self._search_hit_ms)

    def trigger_reimport_all(
        self,
        only_ids: frozenset[str] | None = None,
        *,
        kind: str = "dictionary",
        on_complete: Callable[[], None] | None = None,
    ) -> None:
        """Run one family's Reimport All flow (4.0 migration prompt hook).

        Public entry point the startup schema-staleness prompt calls after the
        user opts to reimport now. ``only_ids`` keeps that repair scoped to the
        stale slots found by the startup scan; ``None`` preserves manual
        Reimport All behavior. ``kind`` selects the family, and ``on_complete``
        lets the prompt chain the next one when this batch finishes.

        Delegates to the same ``reimport_all`` each panel button drives, so the
        one-click migration and the manual path share one implementation.
        """
        flows: dict[str, tuple[str, ReimportAllFlow, ChainSettingsPanelBase]] = {
            "dictionary": ("dictionaries", self._dict_import_flow, self.dictionary_panel),
            "frequency": ("frequency", self._frequency_import_flow, self.frequency_panel),
            "pitch": ("pitch", self._pitch_import_flow, self.pitch_panel),
            "audio": ("audio", self._audio_pack_import_flow, self.audio_panel),
        }
        subtab, flow, panel = flows[kind]
        self.open_subtab(subtab)

        def start() -> None:
            if on_complete is None:
                flow.reimport_all(only_ids=only_ids)
                return
            # The batch reports done while it still holds the panel's tokens; the
            # next family's mutation would be refused until they are released.
            flow.reimport_all(only_ids=only_ids, on_complete=lambda: panel.call_when_idle(on_complete))

        # Opening a page for the first time starts its registry scan, whose
        # token would refuse the batch.
        panel.call_when_idle(start)

    def set_dictionary_mutation_preflight(self, callback: Callable[[], bool] | None) -> None:
        """Install the startup-migration preflight for dictionary mutations."""
        self.dictionary_panel.set_external_mutation_preflight(callback)

    def open_ui_subtab(self) -> None:
        """Switch to General (language, zoom, themes, updates, workers).

        Thin wrapper over :meth:`open_subtab` kept because MainWindow's
        ``_settings_tab_index`` uses this method name as the capability marker
        that identifies the Settings tab, and the 'All themes…' header sentinel
        calls it directly. The ``"ui"`` key is unchanged by the D10 rename.
        """
        self.open_subtab("ui")

    def _on_settings_subtab_changed(self, index: int) -> None:
        """Reset the UI panel's theme preview baseline when leaving its page."""
        if index != self._ui_subtab_index:
            self.ui_panel.reset_baseline()

    def _commit_immediate_config(
        self,
        config: AnkiMinerConfig,
        commit: Callable[[AnkiMinerConfig], None],
    ) -> None:
        """Mark a narrow immediate write so its synchronous echo is adoption-only."""
        was_committing = self._committing
        self._committing = True
        try:
            commit(config)
        finally:
            self._committing = was_committing

    def _on_theme_state_changed(self, active: str, favorites: tuple) -> None:
        """Forward Themes panel changes through ``config_changed``.

        The Themes panel writes through Theme directly (live preview); this
        slot mirrors the change into ``self.config`` and re-emits so the
        existing ``config_changed`` → ``MainWindow.update_config`` chain
        persists to ``gui_config.json`` without duplicate logic.
        """
        new_config = replace(self.config, theme=active, theme_favorites=tuple(favorites))
        self._commit_immediate_config(new_config, self.config_changed.emit)

    def _on_zoom_changed(self, zoom: float) -> None:
        """Persist a whole-UI zoom change immediately (applies on next launch).

        Zoom is injected as QT_SCALE_FACTOR before QApplication is built, so
        unlike theme there is no live restyle — the Themes panel reveals a
        restart note and this slot only folds ``ui_zoom`` into the config.
        """
        new_config = replace(self.config, ui_zoom=zoom)
        self._commit_immediate_config(new_config, self.config_changed.emit)

    def _on_language_changed(self, language: str) -> None:
        """Persist a UI-language change immediately (applies on next launch)."""
        new_config = replace(self.config, ui_language=language)
        self._commit_immediate_config(new_config, self.config_changed.emit)

    def _on_hidden_utilities_changed(self, hidden: tuple) -> None:
        """Persist which Utilities tools are hidden (applies at once).

        The Utilities tab follows the committed config through
        ``config_refreshed`` → ``SubtitlesTab.update_config``, so nothing here
        touches it directly.
        """
        new_config = replace(self.config, hidden_utilities=tuple(hidden))
        self._commit_immediate_config(new_config, self.config_changed.emit)

    def _on_key_bindings_changed(self, overrides: dict) -> None:
        """Persist the Keyboard page's overrides at once.

        MainWindow re-keys its own shortcuts in ``update_config``; the Word
        Curator reads the committed config the next time one opens.
        """
        new_config = replace(self.config, key_bindings=dict(overrides))
        self._commit_immediate_config(new_config, self.config_changed.emit)

    def commit_settings(self) -> None:
        """Commit the save-path panels through ``commit_config``.

        Public entry point for tests; the auto-save debounce timer and the
        close flush go through :meth:`_commit_settings_and_log`.
        """
        self._commit_settings()

    def flush_pending_settings(self) -> None:
        """Commit a pending debounced edit immediately (close-time flush).

        MainWindow.closeEvent calls this at its very TOP — before the
        background-task shutdown fan-out reaches :meth:`shutdown`, and before
        the deferred-close path returns without ever reaching the final save.
        Committing here routes through config_changed →
        MainWindow.update_config, which writes gui_config.json and updates
        MainWindow.config, so both close paths persist the edit.
        """
        # May mark the tab dirty: a rank still being typed has not reported yet.
        self.filtering_panel.commit_typed_ranks()
        if self._settings_dirty:
            self._debounce_timer.stop()
            self._commit_settings_and_log(closing=True)

    def _on_debounce_timeout(self) -> None:
        self._commit_settings_and_log()

    def _commit_settings_and_log(self, *, closing: bool = False) -> None:
        """Run a commit from a timer or closeEvent, where a raise has no caller.

        ``_commit_settings`` has already restored the dirty flag and re-armed
        the retry when it raises; letting the error escape would only hand it
        to the excepthook on every retry. A failure that left the edit unsaved
        starts a streak: shown on the banner and logged once, and again only by
        the close flush, whose edits are lost.
        """
        try:
            self._commit_settings(closing=closing)
        except Exception as error:  # noqa: BLE001 - restored and re-armed by _commit_settings
            unsaved = not (isinstance(error, ConfigCommitError) and error.result.persisted)
            if unsaved and self._autosave_failure is not None and not closing:
                return
            log_summary(
                logger,
                "Settings auto-save failed",
                level=logging.WARNING,
                dirty_fields=self._pending_field_names(),
                retry=self._debounce_timer.isActive(),
                error=f"{type(error).__name__}: {error}",
            )
            if unsaved and self._autosave_failure is None:
                self._autosave_failure = ScreenIssue(
                    summary=self.tr(
                        "Settings could not be saved. Anki Miner keeps retrying; closing it now loses your latest changes."
                    ),
                    details=f"{type(error).__name__}: {error}",
                )
                self.show_screen_issue(self._autosave_failure)

    def _end_autosave_failure_streak(self) -> None:
        """Clear the failed-save issue once a save reaches disk, unless another issue replaced it."""
        failure, self._autosave_failure = self._autosave_failure, None
        banner = self.issue_banner()
        if failure is not None and banner is not None and banner.current_issue() is failure:
            self.clear_screen_issue()

    def _pending_field_names(self) -> list[str]:
        """Config fields the panels currently propose changing, for a log line.

        ``contribute`` is a pure widget read that returns a new frozen config, so
        folding it here costs nothing and cannot disturb the commit it is
        reporting on. The names are what makes "my settings don't stick"
        actionable: a refusal that lists ``anki_deck_name`` is a different bug
        report from one that lists ``dicts_root``. Bounded by ``capped`` so a
        wholesale reload cannot put a hundred names on one line, and guarded
        because a diagnostic must never be the thing that raises.
        """
        names: list[str] = []
        with suppressed(logger, "collecting pending settings field names"):
            proposed = self.config
            for panel in self._save_panels:
                proposed = panel.contribute(proposed)
            names = [
                spec.name
                for spec in fields(self.config)
                if getattr(proposed, spec.name) != getattr(self.config, spec.name)
            ]
            # UI panel field outside _save_panels (T11): Check for updates
            # persists straight from its widget in _commit_settings, not
            # through a panel's contribute().
            if self.ui_panel.check_for_updates_checkbox.isChecked() != self.config.check_for_updates:
                names.append("check_for_updates")
            if self.dictionary_panel.auto_update_checkbox.isChecked() != self.config.auto_update_dictionaries:
                names.append("auto_update_dictionaries")
        return capped(sorted(names))

    def commit_pending_settings_for_mutation(self) -> bool:
        """Commit pending edits normally before a root-bound mutation.

        Refuse re-entry or an already-owned panel without consuming the
        debounce timer.

        Every refusal is logged with the arm that produced it. All four return
        the same ``False`` to the caller and leave the same silent screen, so
        without the ``reason`` field "the setting I typed did not stick" cannot
        be told apart from a commit that never ran, one the disk rejected, and
        one that raised.
        """
        if self._committing or any(
            panel.has_active_mutation()
            for panel in (self.dictionary_panel, self.audio_panel, self.frequency_panel, self.pitch_panel)
        ):
            if self._settings_dirty:
                self._debounce_timer.start()
            log_summary(
                logger,
                "Settings flush refused",
                level=logging.WARNING,
                reason="active_mutation",
                dirty_fields=self._pending_field_names(),
                committing=self._committing,
                error=None,
            )
            return False
        if not self._settings_dirty:
            return True
        try:
            committed = self._commit_settings()
        except ConfigCommitError as error:
            log_summary(
                logger,
                "Settings flush refused",
                level=logging.WARNING,
                reason="commit_error_persisted" if error.result.persisted else "commit_error_retry",
                dirty_fields=self._pending_field_names(),
                error=f"{type(error).__name__}: {error}",
            )
            if error.result.persisted:
                return False
            self._debounce_timer.start()
            return False
        except Exception as error:  # noqa: BLE001 - unknown commit phase must refuse the mutation
            log_summary(
                logger,
                "Settings flush refused",
                level=logging.WARNING,
                reason="commit_raised",
                dirty_fields=self._pending_field_names(),
                error=f"{type(error).__name__}: {error}",
            )
            self._debounce_timer.start()
            return False
        return committed and not self._settings_dirty

    def _commit_for_panel_mutation(self, panel: ChainSettingsPanelBase) -> bool:
        """The preflight behind one panel's own controls, which says why it refused.

        A run locks the controls of the panel it holds, not the other three, so
        a click there reached the refusal and looked dead (D24).
        """
        banner = panel.issue_banner()
        current = banner.current_issue() if banner is not None else None
        if current is not None and current.action_id == _PANEL_BUSY_ACTION:
            panel.clear_screen_issue()
        if self.commit_pending_settings_for_mutation():
            return True
        if any(
            other.has_active_mutation()
            for other in (self.dictionary_panel, self.audio_panel, self.frequency_panel, self.pitch_panel)
        ):
            panel.show_screen_issue(
                ScreenIssue(
                    # MainWindow's sentence for the same refusal, already translated.
                    summary=QCoreApplication.translate(
                        "MainWindow",
                        "Settings are busy with a download or import. Try again when it finishes.",
                    ),
                    action_id=_PANEL_BUSY_ACTION,
                )
            )
        return False

    def _commit_settings(self, *, closing: bool = False) -> bool:
        """Debounced auto-save commit with per-field validation.

        Unlike the old Save-button flow (modal warning + whole-save abort),
        an invalid field must NOT block unrelated edits: under silent
        auto-save a stale invalid value (deleted cookies.txt, bad regex —
        both gates fire even when untouched) would otherwise stop EVERY
        setting from persisting, with only a small label as evidence. Each
        failing field keeps its last-good value from ``self.config``, the
        rest commits, and a sticky inline warning names what was kept.

        ``closing`` (the close flush) has no later retry, so while a panel owns
        mutation authority it commits everything except the fields that
        authority guards, instead of refusing.
        """
        resources_busy = any(
            panel.has_active_mutation()
            for panel in (self.dictionary_panel, self.audio_panel, self.frequency_panel, self.pitch_panel)
        )
        if self._committing or (resources_busy and not closing):
            # The debounce fired while a commit is in flight, or while a panel
            # owns indexed-resource mutation authority — retry afterwards.
            if self._settings_dirty:
                self._debounce_timer.start()
            return False
        self._committing = True
        dirty_before_commit = self._settings_dirty
        try:
            # This commit consumes whatever edits armed the timer — cancel a
            # still-pending expiry so it can't fire a redundant second commit.
            self._debounce_timer.stop()
            self._settings_dirty = False
            self._commit_settings_locked(hold_resources=resources_busy)
        except ConfigCommitError as error:
            if not error.result.persisted:
                self._settings_dirty = dirty_before_commit or self._settings_dirty
                if self._settings_dirty:
                    self._debounce_timer.start()
            raise
        except Exception:
            self._settings_dirty = dirty_before_commit or self._settings_dirty
            if self._settings_dirty:
                self._debounce_timer.start()
            raise
        finally:
            self._committing = False
        return True

    def _commit_settings_locked(self, *, hold_resources: bool = False) -> None:
        # If the user just re-enabled startup checks (False -> True), clear any
        # previously skipped version so a fresh check runs next launch.
        was_enabled = self.config.check_for_updates
        now_enabled = self.ui_panel.check_for_updates_checkbox.isChecked()
        skipped_update_version = self.config.skipped_update_version
        if now_enabled and not was_enabled:
            skipped_update_version = ""

        # Human-readable names of fields whose edit was kept back (last-good
        # value re-used) because validation failed. Drives the sticky warning.
        kept_back: list[str] = []

        # Validate dictionary storage folder (Issue #45). Only enforced when
        # the user has changed the path — reuse-of-current always passes so a
        # transiently-unavailable mount (external SSD) doesn't block other
        # unrelated edits from saving.
        # hold_resources: a panel mutation owns the root and the chains, so
        # they stay at their committed values.
        new_dicts_root = self.config.dicts_root if hold_resources else self.dictionary_panel.get_dicts_root()
        if new_dicts_root != self.config.dicts_root and (
            not new_dicts_root.is_dir() or not os.access(new_dicts_root, os.W_OK)
        ):
            kept_back.append(self.tr("dictionary folder (Dictionaries)"))
            new_dicts_root = self.config.dicts_root
        dicts_root_changed = new_dicts_root != self.config.dicts_root

        # Fold: each panel's contribute() returns a new frozen config with its
        # own fields applied.  Panels outside the Save round-trip (dictionary /
        # audio / frequency chain, themes) are handled separately below.
        new_config = self.config
        for panel in self._save_panels:
            new_config = panel.contribute(new_config)

        # Validate the YouTube cookies file (Issue #62). yt-dlp would otherwise
        # fail mid-fetch with a cryptic message; catch a bad path up front.
        # An empty field is valid (no cookies file).
        cookies_file = self.youtube_panel.get_cookies_file()
        if cookies_file and not Path(cookies_file).is_file():
            kept_back.append(self.tr("cookies file (YouTube)"))
            new_config = replace(new_config, youtube_cookies_file=self.config.youtube_cookies_file)

        # Validate subtitle regex filter before persistence, even while disabled.
        # The toggle, pattern AND replacement are kept back together — the
        # replacement is folded in by the sentences panel's contribute(), so
        # reverting only pattern+toggle would leave the last-good pattern paired
        # with a new replacement the user never previewed.
        subtitle_regex = self.sentences_panel.get_subtitle_regex_filter()
        subtitle_regex_replacement = self.sentences_panel.get_subtitle_regex_replacement()
        if subtitle_regex or subtitle_regex_replacement:
            try:
                compile_subtitle_regex_filter(subtitle_regex, subtitle_regex_replacement)
            except ValueError as error:
                # Verbatim, both halves: the reverted pattern is the one thing
                # the sticky warning cannot show, and it is what a support
                # reply has to quote back.
                log_summary(
                    logger,
                    "Subtitle regex rejected",
                    level=logging.WARNING,
                    source="commit",
                    pattern=subtitle_regex,
                    replacement=subtitle_regex_replacement,
                    error=f"{type(error).__name__}: {error}",
                )
                kept_back.append(self.tr("subtitle regex (Sentences)"))
                new_config = replace(
                    new_config,
                    subtitle_regex_filter=self.config.subtitle_regex_filter,
                    subtitle_regex_replacement=self.config.subtitle_regex_replacement,
                    use_subtitle_regex_filter=self.config.use_subtitle_regex_filter,
                )

        new_config = replace(
            new_config,
            # Dictionary storage folder (Issue #45). Validated above; reuse of
            # current value passes through unchanged.
            dicts_root=new_dicts_root,
            # UI panel field outside _save_panels (T11): Check for updates.
            # max_parallel_workers is config-only (D15 item 5) and is carried
            # through untouched.
            check_for_updates=now_enabled,
            skipped_update_version=skipped_update_version,
            # Dictionary-panel field outside _save_panels, like dicts_root.
            auto_update_dictionaries=self.dictionary_panel.auto_update_checkbox.isChecked(),
        )

        # Async import flows can complete between the start-of-Save snapshot
        # and this point. Re-read all immediate-persist chains only now so a
        # completion mid-Save cannot be overwritten by a stale snapshot.
        if not hold_resources:
            new_config = replace(
                new_config,
                dictionary_chain=self.dictionary_panel.get_chain(),
                frequency_chain=self.frequency_panel.get_chain(),
                expression_audio_chain=self.audio_panel.get_chain(),
                pitch_chain=self.pitch_panel.get_chain(),
            )

        # Commit synchronously, never through a signal emit: Qt hands a slot's
        # ConfigCommitError to the excepthook, so a failed save would read as
        # saved below and _commit_settings could not restore dirty and retry.
        try:
            self._commit_config(new_config)
        except ConfigCommitError as error:
            if error.result.persisted:
                self._end_autosave_failure_streak()
                self._sync_persisted_config(new_config)
                if dicts_root_changed:
                    self._loading = True
                    try:
                        self.dictionary_panel.set_dicts_root(new_dicts_root)
                    finally:
                        self._loading = False
            raise
        self._end_autosave_failure_streak()

        # Sync the dictionary panel only after configuration persistence
        # succeeds, so a failed save cannot transfer mutation authority to an
        # uncommitted root. Under _loading because set_dicts_root re-emits the
        # selector's path_changed.
        if dicts_root_changed:
            self._loading = True
            try:
                self.dictionary_panel.set_dicts_root(new_dicts_root)
            finally:
                self._loading = False
        if kept_back:
            # Sticky (no auto-clear): stays visible until the next fully-valid
            # commit replaces it with the ✓ flash.
            self._save_status_timer.stop()
            self.save_status_label.setText(tr_format(self.tr("⚠ Saved — kept previous: %1"), ", ".join(kept_back)))
        else:
            self._flash_save_status(self.tr("✓ Saved"))

    def export_resources(self) -> None:
        """Tools → Export Resources…: write the active language's resource bundle."""
        self._resource_bundle_flow.export_resources()

    def import_resources(self) -> None:
        """Tools → Import Resources…: install a resource bundle."""
        self._resource_bundle_flow.import_resources()

    def _acquire_resource_bundle_lock(self) -> bool:
        """Commit pending edits and lock the three chain panels, as their own imports do.

        Refused while any of them is mid-mutation. The two actions stay live in
        the Tools menu then, unlike a panel's own Add, so the refusal is said.
        """
        panels: tuple[ChainSettingsPanelBase, ...] = (self.dictionary_panel, self.frequency_panel, self.pitch_panel)
        if self._resource_bundle_tokens:
            return False
        if not all(panel.prepare_for_mutation() for panel in panels):
            # The startup JMdict migration's refusal is reported by its preflight.
            if not self.dictionary_panel.has_active_mutation("jmdict-migration"):
                self._resource_bundle_flow.report_busy()
            return False
        self._resource_bundle_tokens = [(panel, panel.hold_mutation("bundle")) for panel in panels]
        self.export_resources_action.setEnabled(False)
        self.import_resources_action.setEnabled(False)
        return True

    def _release_resource_bundle_lock(self) -> None:
        tokens, self._resource_bundle_tokens = self._resource_bundle_tokens, []
        for panel, token in tokens:
            panel.release(token)
        self.export_resources_action.setEnabled(True)
        self.import_resources_action.setEnabled(True)

    def _apply_resource_import(self, result: BundleInstallResult) -> None:
        """Chain what a resource bundle installed, then repaint every page.

        Pending edits were committed when the lock was taken, and the lock plus
        the modal progress dialog kept new ones out, so the repaint loses nothing.
        """
        new_config = apply_install_to_config(self.config, result)
        self._commit_immediate_config(new_config, self._commit_config)
        self._load_config()
        for panel in (self.dictionary_panel, self.frequency_panel, self.pitch_panel):
            panel.refresh_registry()

    def _on_export_settings(self, surface: QWidget | None = None) -> None:
        """Export a portable settings file (machine-specific fields stripped)."""
        parent, issues = self._surface(surface)

        def _on_picked(target: str) -> None:
            if not target:
                return
            # Auto-save holds an edit back while a download or import runs.
            self.flush_pending_settings()
            try:
                GUIConfigManager.export_config(self.config, Path(target))
            except OSError as e:
                # The path and the errno are what a bug report needs and what a
                # reader does not: Details, not the sentence (D24).
                issues.show_screen_issue(
                    ScreenIssue(
                        summary=self.tr("Settings could not be exported."),
                        details=f"{target}: {e}",
                        action_id="settings.export-retry",
                        action_text=self.tr("Retry"),
                    ),
                    action=lambda: self._on_export_settings(surface),
                )
                return
            issues.clear_screen_issue()
            QMessageBox.information(
                parent,
                self.tr("Settings Exported"),
                tr_format(self.tr("Portable settings written to %1."), target),
            )

        file_dialogs.pick_save_file(
            parent,
            self.tr("Export Settings"),
            str(Path(resolve_start_dir(None, file_mode=True)) / "anki_miner_settings.json"),
            self.tr("JSON Files (*.json);;All Files (*)"),
            on_done=_on_picked,
        )

    def _on_import_settings(self, surface: QWidget | None = None) -> None:
        """Overlay a settings file onto the current config (confirm first).

        Values in the file override the current settings; anything missing
        from the file — including every machine-specific field the export
        strips — keeps its current value. Applies via the same
        ``config_changed`` path as a commit, then reloads every panel.
        """
        parent, _issues = self._surface(surface)
        file_dialogs.pick_open_file(
            parent,
            self.tr("Import Settings"),
            resolve_start_dir(None, file_mode=True),
            self.tr("JSON Files (*.json);;All Files (*)"),
            on_done=lambda source: self._apply_settings_import(source, surface),
        )

    def _apply_settings_import(self, source: str, surface: QWidget | None = None) -> None:
        """Confirm and apply a settings file chosen by ``_on_import_settings``.

        Split out of the picker slot because the picker is non-blocking now: the
        continuation is a callback, and this body is far too long to read as a
        closure.
        """
        if not source:
            return
        parent, issues = self._surface(surface)
        reply = QMessageBox.question(
            parent,
            self.tr("Import Settings?"),
            tr_format(
                self.tr(
                    "Apply settings from %1?\n\n"
                    "Imported values override your current settings; anything "
                    "not in the file is kept."
                ),
                source,
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        log_summary(
            logger,
            "Confirm",
            action="import_settings",
            answer="yes" if reply == QMessageBox.StandardButton.Yes else "no",
            scope=source,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        # An edit auto-save holds back during a download or import would be lost
        # to the reload below; it is kept like any other current value.
        self.flush_pending_settings()
        try:
            import_result = GUIConfigManager.import_config(Path(source), self.config)
        except (json.JSONDecodeError, TypeError, ValueError, OSError) as e:
            issues.show_screen_issue(
                ScreenIssue(
                    summary=self.tr("Settings could not be imported."),
                    details=f"{source}: {e}",
                    action_id="settings.import-retry",
                    action_text=self.tr("Retry"),
                ),
                action=lambda: self._on_import_settings(surface),
            )
            return
        issues.clear_screen_issue()
        new_config = import_result.config
        # Validate imported subtitle-regex semantics the same way the commit path does.
        # import_config validates the field types but does not compile the pattern, so
        # an invalid pattern would otherwise persist even while disabled. Reject
        # it here and warn the user, so the failure is surfaced rather than stored.
        if new_config.subtitle_regex_filter or new_config.subtitle_regex_replacement:
            try:
                compile_subtitle_regex_filter(new_config.subtitle_regex_filter, new_config.subtitle_regex_replacement)
            except ValueError as e:
                log_summary(
                    logger,
                    "Subtitle regex rejected",
                    level=logging.WARNING,
                    source="import",
                    pattern=new_config.subtitle_regex_filter,
                    replacement=new_config.subtitle_regex_replacement,
                    error=f"{type(e).__name__}: {e}",
                )
                new_config = replace(
                    new_config,
                    subtitle_regex_filter=self.config.subtitle_regex_filter,
                    subtitle_regex_replacement=self.config.subtitle_regex_replacement,
                    use_subtitle_regex_filter=self.config.use_subtitle_regex_filter,
                )
                issues.show_screen_issue(
                    ScreenIssue(
                        summary=self.tr(
                            "The imported subtitle regex filter was rejected; your previous filter was kept."
                        ),
                        details=str(e),
                    )
                )
        # Import can touch any field — full reload, unlike the targeted
        # auto-save commit. Another mining language is a language switch: the
        # window may refuse it (mining, a dictionary mutation, declined queue
        # flush), and then nothing was imported.
        if new_config.language != self.config.language and self._commit_language_import is not None:
            if not self._commit_language_import(new_config):
                return
        else:
            error = self._commit_whole_config(new_config)
            if error is not None:
                issues.show_screen_issue(
                    ScreenIssue(
                        summary=self.tr("Settings could not be imported."),
                        details=f"{source}: {error}",
                        action_id="settings.import-retry",
                        action_text=self.tr("Retry"),
                    ),
                    action=lambda: self._on_import_settings(surface),
                )
                return
        self._load_config()
        if import_result.invalid_fields or import_result.notices:
            summary: list[str] = []
            if import_result.invalid_fields:
                summary.append(self.tr("Some imported settings were invalid and kept their current values."))
            for notice in import_result.notices:
                if notice == ("Auto-update of yt-dlp was disabled (settings imported from an older version)."):
                    summary.append(
                        self.tr("Auto-update of yt-dlp was disabled (settings imported from an older version).")
                    )
                elif notice == ("Settings from version 2.8.3 were mapped conservatively to schema 2."):
                    summary.append(self.tr("Settings from version 2.8.3 were applied conservatively."))
                else:
                    summary.append(notice)
            # The rejected field names are raw config keys off the incoming
            # JSON, so they belong behind Details, not in the sentence the user
            # reads first (A8-34). QMessageBox.information has no detailed-text
            # argument, hence the constructed box.
            box = QMessageBox(parent)
            box.setIcon(QMessageBox.Icon.Information)
            box.setWindowTitle(self.tr("Settings Imported"))
            box.setText("\n\n".join(summary))
            if import_result.invalid_fields:
                box.setDetailedText(", ".join(import_result.invalid_fields))
            box.exec()
        else:
            self._flash_save_status(self.tr("✓ Imported"), surface)

    def _commit_whole_config(self, config: AnkiMinerConfig) -> ConfigCommitError | None:
        """Commit an imported or reset config; return the error when it did not reach disk.

        Through ``_commit_config`` and not ``config_changed``: a failed save must
        come back here, or the caller confirms something that never happened. A
        failure after the save has kept the settings, so it is only logged.
        """
        try:
            self._commit_immediate_config(config, self._commit_config)
        except ConfigCommitError as error:
            if not error.result.persisted:
                return error
            logger.warning("Settings saved, but the app could not fully refresh: %s", error, exc_info=True)
        self._sync_persisted_config(config)
        return None

    def _on_reset_to_defaults_clicked(self, surface: QWidget | None = None) -> None:
        """Reset settings to defaults after an explicit confirm (Issue #99).

        Deliberately safe: cancels any pending debounced edit first, confirms
        with No as the default button, and preserves machine-specific fields
        (installed dictionary/audio/frequency chains, paths, first-run state)
        plus the UI-appearance fields (theme/font/zoom/language) — so a reset
        can neither wipe installed resources nor silently drop the user's theme
        on the next launch. Only the behavioural settings that Issue #99's
        scroll-through can corrupt are returned to defaults.
        """
        parent, issues = self._surface(surface)
        if self._debounce_timer.isActive():
            # A pending edit would re-commit ~1s later and clobber the reset.
            self._debounce_timer.stop()
        reply = QMessageBox.question(
            parent,
            self.tr("Reset Settings"),
            self.tr("Reset all settings to their defaults?\n\nYour installed resources and your theme are kept."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,  # safe default focus / Enter target
        )
        log_summary(
            logger,
            "Confirm",
            action="reset_settings",
            answer="yes" if reply == QMessageBox.StandardButton.Yes else "no",
            scope="behavioural settings",
        )
        if reply != QMessageBox.StandardButton.Yes:
            if self._settings_dirty:
                self._debounce_timer.start()
            return
        from anki_miner.languages.registry import config_language, get_profile

        preserve = GUIConfigManager.machine_specific_fields() | self._RESET_PRESERVE_UI
        preserved = {name: getattr(self.config, name) for name in preserve}
        # The dataclass defaults are Japanese. `language` is preserved, so the
        # scoped fields must come from that language's own defaults, exactly as
        # a first visit to it would give, or a German profile resets to Japanese
        # POS tags and mines nothing. The machine-specific scoped names (the
        # chains, the word-list paths) stay preserved and are skipped here.
        scoped = get_profile(config_language(self.config)).scoped_defaults
        scoped_values: dict[str, Any] = {k: v for k, v in scoped.items() if k not in preserve}
        base = replace(create_default_config(), **scoped_values)
        error = self._commit_whole_config(replace(base, **preserved))
        if error is not None:
            if self._settings_dirty:
                self._debounce_timer.start()
            issues.show_screen_issue(
                ScreenIssue(
                    summary=self.tr("Settings could not be reset."),
                    details=str(error),
                    action_id="settings.reset-retry",
                    action_text=self.tr("Retry"),
                ),
                action=lambda: self._on_reset_to_defaults_clicked(surface),
            )
            return
        issues.clear_screen_issue()
        self._load_config()  # repaint the reset panels (under the _loading guard)
        self._settings_dirty = False
        self._flash_save_status(self.tr("✓ Reset to defaults"), surface)

    def _flash_save_status(self, text: str, surface: QWidget | None = None) -> None:
        """Show a transient, non-modal confirmation at the end of the search row.

        Restarts the auto-clear timer on each call so repeated saves keep the
        message visible for the full duration. A whole-profile action run from
        the Profile Manager confirms there instead: this row is behind that
        modal dialog.
        """
        if isinstance(surface, _ConfirmationSurface):
            surface.flash_status(text)
            return
        self.save_status_label.setText(text)
        self._save_status_timer.stop()
        self._save_status_timer.start(2500)

    # ------------------------------------------------------------------
    # Whole-profile actions (D14): run from the Profile Manager
    # ------------------------------------------------------------------

    def export_settings(self, surface: QWidget | None = None) -> None:
        """Export a portable settings file; report on ``surface`` when it has a banner."""
        self._on_export_settings(surface)

    def import_settings(self, surface: QWidget | None = None) -> None:
        """Import a settings file (confirm first); report on ``surface`` when it has a banner."""
        self._on_import_settings(surface)

    def reset_settings(self, surface: QWidget | None = None) -> None:
        """Reset behavioural settings to defaults (confirm first), dialogs parented to ``surface``."""
        self._on_reset_to_defaults_clicked(surface)

    def _surface(self, surface: QWidget | None) -> tuple[QWidget, ScreenIssueHost]:
        """Where a whole-profile action shows dialogs and problems.

        The Profile Manager passes itself: the tab's own banner is behind that
        modal dialog, so a failure reported there would go unseen (D14).
        """
        if surface is not None and isinstance(surface, ScreenIssueHost):
            return surface, surface
        return self, self

    def update_config(self, config: AnkiMinerConfig) -> None:
        """Update configuration from external source.

        A synchronous echo from this tab's own commit is adoption-only: the
        widgets already contain the values that were just saved. External
        refreshes still follow the field-diff rules below.

        Skips reloading the panel widgets when the incoming config differs from
        the current one ONLY in externally-managed fields (theme, first-run
        flags, update-banner fields, the work screens' own options — see
        ``_EXTERNAL_ONLY_FIELDS``).
        This preserves unsaved edits the user has made in the Settings tab when,
        for example, a theme change arrives via config_refreshed (OVH-007).

        Genuinely panel-relevant changes (e.g. JMdict migration updates
        dicts_root) still trigger the full reload. A caller that means "adopt
        this whole config and redraw regardless" wants
        :meth:`reload_from_config` — the allowlist here is not a hint, and a
        settings-profile switch has to bypass it.

        Args:
            config: New configuration to load
        """
        if self._committing:
            self.config = config
            # Not a widget value: whether a source is enabled comes from the
            # Frequency page's chain, so Word Filters has to be told.
            self.filtering_panel.set_frequency_active(config.frequency_active)
            return
        changed = {
            f.name for f in dataclasses.fields(config) if getattr(config, f.name) != getattr(self.config, f.name)
        }
        self.config = config
        if not changed or changed <= self._EXTERNAL_ONLY_FIELDS:
            # No panel-relevant field changed: either identical config (no-op
            # refresh) or every diff is in the externally-managed allowlist.
            # Skip reload to preserve in-progress widget edits.
            return
        self._load_config()

    def reload_from_config(self, config: AnkiMinerConfig) -> None:
        """Adopt ``config`` and repaint every panel, allowlist or not.

        The explicit counterpart to :meth:`update_config`, whose
        ``_EXTERNAL_ONLY_FIELDS`` short-circuit exists to protect unsaved panel
        edits during unrelated commits (OVH-007) and must stay exactly as it is.
        A settings-profile switch is the case that gate gets wrong: two profiles
        differing only in theme / favorites / language produce a
        diff that lies ENTIRELY inside the allowlist (the version stamps ride in
        it too), so the panels would keep rendering the profile the user just
        left — a stale language and zoom combo, a hidden restart note, and a
        theme tree drawing the outgoing favorites while the ``Theme`` singleton
        already holds the incoming ones, so the next star click toggles the
        opposite of what is drawn.

        Callers must own the WHOLE config: this discards in-progress panel edits
        by design, which is why it is a separate entry point rather than a flag.

        The theme Revert baseline is re-pointed unconditionally afterwards.
        ``UISettingsPanel._load_config`` re-points it only when the incoming
        theme differs from the one the panel last made live — a guard that is
        right for an ordinary reload but wrong here: if the incoming profile's
        theme happens to equal the one being previewed, an external swap reads
        as the panel's own preview and the baseline stays on the OUTGOING
        profile's theme, so Revert then applies AND persists a theme the
        incoming profile never had. A whole-config adoption is by definition
        external, so there is nothing to protect.

        Args:
            config: Configuration to render; becomes ``self.config``.
        """
        self.config = config
        self._load_config()
        self.ui_panel.reset_baseline()

    def iter_close_workers(self) -> tuple:
        """Live worker handles MainWindow must join on close (T-12).

        Chains the four AnkiConnect probe workers (T-66) with the active
        import workers from all four import flows (OVH-004, 059, 060) so
        ``BackgroundTaskController._join_worker_for_close`` sees every live
        Settings-tab QThread.  ``None`` entries (idle flows) are filtered
        by ``_join_worker_for_close``.
        """
        return (
            *self._anki_probe.iter_close_workers(),
            *self._dict_import_flow.iter_close_workers(),
            *self._audio_pack_import_flow.iter_close_workers(),
            *self._frequency_import_flow.iter_close_workers(),
            *self._pitch_import_flow.iter_close_workers(),
            *self._resource_bundle_flow.iter_close_workers(),
        )

    def shutdown(self) -> None:
        """Cancel active import batches and AnkiConnect workers without waiting.

        Explicit-teardown entry point mirroring the YouTube tab. Import batch
        cancellation runs before the shared close policy enumerates and joins
        workers; probe cancellation delegates to :class:`AnkiProbeController`.

        Also stops the auto-save debounce so an armed timer can never fire
        into a torn-down widget (the pytest-qt ``_drain_qt_deletes`` segfault
        class). Pending edits are persisted by ``flush_pending_settings``,
        which MainWindow.closeEvent runs BEFORE the shutdown fan-out reaches
        this method.
        """
        self._debounce_timer.stop()
        self._dict_import_flow.cancel_active_batch()
        self._audio_pack_import_flow.cancel_active_batch()
        self._frequency_import_flow.cancel_active_batch()
        self._pitch_import_flow.cancel_active_batch()
        self._anki_probe.shutdown()

    # === Dictionary chain persistence ===

    def _sync_persisted_config(self, config: AnkiMinerConfig) -> None:
        """Keep durable content while preserving any committed version stamp."""
        self.config = replace(
            config,
            config_version=max(self.config.config_version, config.config_version),
        )

    def _commit_remove_config(self, config: AnkiMinerConfig) -> ConfigCommitResult:
        """Commit one remove and normalize its durable failure boundary.

        Both failure arms are logged: the caller turns a ``ConfigCommitResult``
        into a row that stays on screen, which reads the same whether the write
        failed before or after the disk. The bare arm carries ``exc_info`` —
        anything reaching it is outside the commit protocol and the stack is the
        only way to find it.
        """
        try:
            self._commit_immediate_config(config, self._commit_config)
        except ConfigCommitError as error:
            if error.result.persisted:
                self._sync_persisted_config(config)
            log_summary(
                logger,
                "Resource removal refused",
                level=logging.WARNING,
                persisted=error.result.persisted,
                error=f"{type(error).__name__}: {error}",
            )
            return error.result
        except Exception as error:
            logger.warning(
                "Resource removal refused: persisted=False error=%s: %s",
                type(error).__name__,
                error,
                exc_info=True,
            )
            return ConfigCommitResult.pre_save_failure(error)
        return ConfigCommitResult.committed()

    def _commit_dictionary_removal(self, new_chain: tuple[object, ...]) -> ConfigCommitResult:
        chain = cast(tuple[ChainEntry, ...], new_chain)
        return self._commit_remove_config(replace(self.config, dictionary_chain=chain))

    def _commit_audio_removal(self, new_chain: tuple[object, ...]) -> ConfigCommitResult:
        chain = cast(tuple[AudioSourceEntry, ...], new_chain)
        return self._commit_remove_config(replace(self.config, expression_audio_chain=chain))

    def _commit_frequency_removal(self, new_chain: tuple[object, ...]) -> ConfigCommitResult:
        chain = cast(tuple[FreqEntry, ...], new_chain)
        return self._commit_remove_config(replace(self.config, frequency_chain=chain))

    def _commit_pitch_removal(self, new_chain: tuple[object, ...]) -> ConfigCommitResult:
        chain = cast(tuple[PitchSourceEntry, ...], new_chain)
        return self._commit_remove_config(replace(self.config, pitch_chain=chain))

    def adopt_rebuilt_indexes(self) -> None:
        """Repaint the three resource chains after slots were rebuilt in place (a dictionary update).

        The chains themselves did not change, so update_config's allowlist
        short-circuit skips _load_config and the rows would keep their old
        titles. Same steps as ImportFlow._adopt_rebuilt_index, for every family.
        """
        for panel in (self.dictionary_panel, self.frequency_panel, self.pitch_panel):
            chain = panel.get_chain()
            panel.refresh_registry()
            panel.set_chain(chain)

    def _persist_chain_change(self, new_chain: tuple[ChainEntry, ...]) -> None:
        """Save a chain mutation to disk and notify listeners.

        Called after a successful import or panel reorder/toggle so the
        freshly imported dictionary is reachable on the very next lookup —
        without requiring a manual Save. Without this, the dict folder exists on
        disk but is absent from dictionary_chain in gui_config, i.e. invisible to
        DictionaryRegistry.build_provider_chain.

        A chain change alters which dictionaries' scoped CSS is embedded in each
        field's trailing ``<style>`` block, but that block is assembled per-episode at
        card-creation time (``EpisodeProcessor._phase5_create``), so nothing
        needs to sync to Anki here.
        """
        new_config = replace(self.config, dictionary_chain=new_chain)
        self._commit_immediate_config(new_config, self._commit_config)

    def _persist_audio_chain_change(self, new_chain: tuple[AudioSourceEntry, ...]) -> None:
        """Save an audio chain mutation to disk and notify listeners.

        Called after a successful audio pack import or panel reorder/toggle so
        the freshly-imported pack is reachable on the very next lookup without
        requiring the user to click Save in Settings.
        """
        new_config = replace(self.config, expression_audio_chain=new_chain)
        self._commit_immediate_config(new_config, self._commit_config)

    def _on_retry_missing_audio(self) -> None:
        """Clear JPod101 and Wikimedia ``.miss`` markers so absent words are re-tried.

        Replaces the old folklore of deleting the ``audio_cache`` dir by hand.
        The unlink sweep runs off the GUI thread (run_off_thread convention);
        the removed count is confirmed in a dialog on completion.
        """
        cache_dirs = [ANKI_MINER_HOME / "audio_cache" / kind for kind in MISS_MARKER_KINDS]
        self.audio_panel.set_retry_missing_enabled(False)
        run_off_thread(
            self,
            lambda: sum(purge_miss_markers(cache_dir) for cache_dir in cache_dirs),
            self._on_retry_missing_audio_done,
            self._on_retry_missing_audio_error,
        )

    def _on_retry_missing_audio_done(self, removed: object) -> None:
        """Re-enable the button and report how many markers were cleared."""
        self.audio_panel.set_retry_missing_enabled(True)
        count = removed if isinstance(removed, int) else 0
        QMessageBox.information(
            self,
            self.tr("Retry missing expression audio"),
            tr_format(
                self.tr("Missing-audio markers cleared: %1. Those words are re-tried on the next run."),
                count,
            ),
        )

    def _on_retry_missing_audio_error(self, msg: str) -> None:
        """Re-enable the button and surface an unexpected sweep failure."""
        self.audio_panel.set_retry_missing_enabled(True)
        self.show_screen_issue(
            ScreenIssue(
                summary=self.tr("The missing-audio markers could not be cleared."),
                details=msg,
            )
        )

    def _persist_frequency_chain_change(self, new_chain: tuple[FreqEntry, ...]) -> None:
        """Save a frequency chain mutation to disk and notify listeners.

        Called after a successful frequency-source import or panel reorder/toggle
        so the freshly-imported source is reachable on the very next run without
        requiring the user to click Save in Settings.
        """
        new_config = replace(self.config, frequency_chain=new_chain)
        self._commit_immediate_config(new_config, self._commit_config)

    def _persist_pitch_chain_change(self, new_chain: tuple[PitchSourceEntry, ...]) -> None:
        """Save a pitch chain mutation to disk and notify listeners.

        Called after a successful pitch-source import or panel reorder/toggle
        so the freshly-imported source is reachable on the very next run without
        requiring the user to click Save in Settings.
        """
        new_config = replace(self.config, pitch_chain=new_chain)
        self._commit_immediate_config(new_config, self._commit_config)

    # === Known words handlers (Issues #38 / #42) ===

    def _on_rebuild_known_words(
        self, on_finished: Callable[[], None] | None = None, surface: QWidget | None = None
    ) -> None:
        """Clear the local known-words cache after user confirmation.

        The cache is additive (see :class:`KnownWordDB`), so removing a deck's
        words after it was already synced requires a full rebuild. The next
        mining run re-syncs from Anki with the current exclusions applied.

        ``on_finished`` runs exactly once when this attempt is over (declined,
        failed to start, or the off-thread clear ended); the Known Words dialog
        uses it to re-enable its button and refresh its counts (C13).

        ``surface`` is the Known Words dialog the rebuild was started from: the
        confirm, a failure and the result show there while it is open, not on
        this tab behind it (B3.7b).
        """
        from anki_miner.gui.utils.service_factory import resolve_known_words_db_path
        from anki_miner.languages.registry import config_language

        confirm = QMessageBox.question(
            self._known_words_surface(surface)[0],
            self.tr("Rebuild Known Words DB"),
            self.tr(
                "Clear the local known-words cache? It will re-sync from Anki on the "
                "next mining run, applying your current deck exclusions. Words you "
                "added yourself from the Word Curator are kept."
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        log_summary(
            logger,
            "Confirm",
            action="rebuild_known_words",
            answer="yes" if confirm == QMessageBox.StandardButton.Yes else "no",
            scope=resolve_known_words_db_path(self.config),
        )
        if confirm != QMessageBox.StandardButton.Yes:
            if on_finished is not None:
                on_finished()
            return

        try:
            db = KnownWordDB(resolve_known_words_db_path(self.config), language=config_language(self.config))
        except Exception as error:  # noqa: BLE001 - preserve the existing constructor boundary
            self._on_rebuild_known_words_error(str(error), surface)
            if on_finished is not None:
                on_finished()
            return

        def work() -> int:
            db.initialize()
            # Preserve the user-curated ignore list (Issue #42); only the
            # Anki-synced rows are rebuilt from Anki on the next run.
            return db.clear(preserve_user=True)

        self._known_words_rebuild_in_flight = True
        run_off_thread(
            self,
            work,
            lambda removed: self._on_rebuild_known_words_succeeded(
                lambda parent: QMessageBox.information(
                    parent,
                    self.tr("Rebuild Known Words DB"),
                    tr_format(
                        self.tr("Cached words cleared: %1. The cache rebuilds on the next run."),
                        removed,
                    ),
                ),
                surface,
            ),
            lambda message: self._on_rebuild_known_words_error(message, surface),
            on_finished=lambda: self._on_rebuild_known_words_finished(on_finished),
        )

    def _known_words_surface(self, surface: QWidget | None) -> tuple[QWidget, ScreenIssueHost]:
        """The Known Words dialog while it is open, else this tab (B3.7b).

        Resolved when each message is shown, not when the rebuild starts: a slow
        clear can outlive the dialog, and a closed dialog's banner is never seen.
        """
        return self._surface(surface if surface is not None and surface.isVisible() else None)

    def _on_rebuild_known_words_succeeded(
        self, notify: Callable[[QWidget], object], surface: QWidget | None = None
    ) -> None:
        parent, issues = self._known_words_surface(surface)
        issues.clear_screen_issue()
        notify(parent)

    def _on_rebuild_known_words_error(self, message: str, surface: QWidget | None = None) -> None:
        _parent, issues = self._known_words_surface(surface)
        issues.show_screen_issue(
            ScreenIssue(
                summary=self.tr("The known-words cache could not be cleared."),
                details=message,
            )
        )

    def _on_rebuild_known_words_finished(self, on_finished: Callable[[], None] | None = None) -> None:
        """Tell whoever asked (the Known Words dialog) that the rebuild is over."""
        self._known_words_rebuild_in_flight = False
        if on_finished is not None:
            on_finished()

    def _on_manage_known_words(self) -> None:
        """Open the Manage Known Words dialog (Issue #42)."""
        from anki_miner.gui.utils.service_factory import resolve_known_words_db_path
        from anki_miner.gui.widgets.dialogs.known_words_dialog import KnownWordsManagerDialog
        from anki_miner.languages.registry import config_language, get_profile

        try:
            db = KnownWordDB(resolve_known_words_db_path(self.config), language=config_language(self.config))
            language = config_language(self.config)
            dialog = KnownWordsManagerDialog(
                db,
                self,
                language=language,
                content_style=get_profile(language).content_style,
                excluded_decks=tuple(self.config.excluded_decks),
                # The dialog is the rebuild's surface (B3.7b); the name is bound
                # by the time its button can be clicked.
                on_rebuild=lambda done: self._on_rebuild_known_words(on_finished=done, surface=dialog),
                rebuild_enabled=self.filtering_panel.get_use_known_words_db()
                and not self._known_words_rebuild_in_flight,
            )
            dialog.exec()
        except Exception as e:  # noqa: BLE001 — surface any DB failure to the user
            self.show_screen_issue(
                ScreenIssue(
                    summary=self.tr("The known words list could not be opened."),
                    details=str(e),
                )
            )
