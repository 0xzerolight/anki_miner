"""Subtitles settings panel.

One panel covering both halves of the Subtitles feature, mirroring the unified
Subtitles main tab:

- **Speech-to-text (ASR)** — in-app engine download (the faster-whisper pack a
  bundled install fetches on demand), Whisper model selection + in-app model
  download. Where the pack cannot be offered the panel says so plainly, and a
  source install without the ``[asr]`` extra gets the pip command instead.
- **Alignment (alass)** — optional binary-path override plus an in-app
  "Download alass" button on the platforms that ship a binary (Linux/Windows).
  macOS has no upstream binary, so it shows Homebrew guidance instead. The
  three alignment knobs (split penalty, frame-rate correction, single-offset)
  that used to live on the Retime screen are gone — the retime pipeline is
  self-tuning now.

Manga OCR (mokuro) setup used to live here too; it moved onto the Utilities →
Manga OCR tab itself (:class:`~anki_miner.gui.widgets.mokuro_tab.MokuroTab`),
next to the "Run OCR" button it enables.
"""

import importlib.util
import logging
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from PyQt6.QtCore import QT_TRANSLATE_NOOP, QCoreApplication, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

from anki_miner.gui.utils.language_gate import field_row_widgets
from anki_miner.gui.utils.run_off_thread import run_off_thread
from anki_miner.gui.widgets.base import FormPanel
from anki_miner.gui.widgets.enhanced import FileSelector, ModernButton
from anki_miner.services import alass_installer
from anki_miner.services.asr import (
    _engine,
    asr_pack_installer,
    cuda_pack_installer,
    ggml_model_installer,
    model_manager,
    onnx_pack_installer,
)
from anki_miner.utils import alass_resolver
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.logging_ext import suppressed

logger = logging.getLogger(__name__)

# Ordered (display_label, config_value) pairs for the ASR model dropdown.
_MODEL_OPTIONS: list[tuple[str, str]] = [
    ("large-v3", "large-v3"),
    ("small", "small"),
]

# Ordered (display_label, config_value) pairs for the ASR device dropdown that
# are offered on every platform (CT2 backend: auto/cuda/cpu). Labels are
# translated where the combo is filled; only "Auto" has words to translate.
_DEVICE_OPTIONS: list[tuple[str, str]] = [
    (QT_TRANSLATE_NOOP("SubtitlesSettingsPanel", "Auto (GPU if available)"), "auto"),
    ("GPU (CUDA)", "cuda"),
    ("CPU", "cpu"),
]

# The Vulkan engine only runs on Windows/Linux; macOS stays on CT2/Metal and
# must not offer it.
_VULKAN_DEVICE_OPTION: tuple[str, str] = ("GPU (Vulkan - AMD/Intel/NVIDIA)", "vulkan")


def _device_options(vulkan_available: bool = False) -> list[tuple[str, str]]:
    """Return the ASR device (label, value) pairs to offer.

    The Vulkan option is appended only when *vulkan_available* is True. The
    caller folds in both the platform check (macOS has no Vulkan path) and the
    whisper.cpp backend presence (``_engine.whisper_cpp_available()``), so the
    option is shown only where it can actually run.
    """
    options = list(_DEVICE_OPTIONS)
    if vulkan_available:
        options.append(_VULKAN_DEVICE_OPTION)
    return options


# Exact command that installs the optional speech-to-text engine. Shown
# verbatim (and copyable) when faster-whisper is not importable.
_ASR_INSTALL_COMMAND = 'pip install "anki-miner[asr]"'

# Homebrew command for alass on macOS, where no upstream binary is published.
_ALASS_BREW_COMMAND = "brew install alass"


@dataclass(frozen=True)
class _AsrState:
    """Immutable snapshot of the ASR/alass availability probes.

    Gathered on a worker thread (see :meth:`SubtitlesSettingsPanel._probe_state`)
    so the heavy parts — the CUDA device count (a child process, via
    ``_engine.cuda_device_count_isolated``), ``find_spec`` via ``_engine.available``, and
    the recursive ``model_manager.is_downloaded`` disk walk — never block the GUI
    thread (notably at app startup, when SettingsTab is built eagerly).

    Carries only the probe results read by the GUI-thread applier
    (:meth:`SubtitlesSettingsPanel._on_state_ready`). ``cuda_libs_root`` is
    needed there to drive the CUDA-pack button; the other request inputs
    (``name``/``models_root``/``bin_root``) are read live from ``self`` on
    re-dispatch and so are not carried on the snapshot. ``asr_pack_installed``
    is the engine pack's on-disk state (``asr_pack_installer.is_installed``),
    distinct from ``engine_available`` (importable right now).
    """

    cuda_libs_root: object
    engine_available: bool
    asr_pack_installed: bool
    cuda_device_count: int
    model_downloaded: bool
    cuda_pack_installed: bool
    alass_installed: bool
    onnxruntime_importable: bool
    vad_pack_installed: bool
    vulkan_installed: bool


class SubtitlesSettingsPanel(FormPanel):
    """Settings panel for subtitle generation (ASR) and retiming (alass)."""

    ANCHOR_NAMESPACE = "subtitles"

    #: Emitted when the user clicks "Download model"; carries the selected model
    #: name. Wiring (SettingsTab → download flow) lives outside the panel.
    asr_download_requested = pyqtSignal(str)
    #: Emitted when the user clicks "Download alass"; the managed install target
    #: (``config.bin_root``) is resolved by the wiring, not the panel.
    alass_download_requested = pyqtSignal()
    #: Emitted when the user clicks "Download GPU acceleration"; the managed
    #: install target (``config.cuda_libs_root``) is resolved by the wiring.
    cuda_pack_download_requested = pyqtSignal()
    #: Emitted when the user clicks "Download silence removal"; the managed
    #: install target (``config.onnx_pack_root``) is resolved by the wiring.
    vad_pack_download_requested = pyqtSignal()
    #: Emitted when the user clicks "Set up speech-to-text"; the managed
    #: install target (``asr_pack_installer.asr_pack_root()``) is resolved by
    #: the wiring.
    asr_pack_download_requested = pyqtSignal()
    #: Emitted when the user clicks "Download Vulkan model"; carries the selected
    #: acoustic model name. The install root (``config.asr_models_root``) is
    #: resolved by the wiring. One action fetches BOTH the ggml acoustic model
    #: and the Silero VAD.
    vulkan_model_download_requested = pyqtSignal(str)
    #: The probe showed or hid a row settings search indexes (Model download
    #: follows engine availability). Search resolves visibility when its index
    #: is built, and this row moves after that, so SettingsTab re-indexes.
    setting_rows_changed = pyqtSignal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        suppress_optional_startup: bool = False,
    ) -> None:
        """Initialize the Subtitles settings panel."""
        super().__init__(self.tr("Transcription & Alignment"), parent=parent)
        self._suppress_optional_startup = suppress_optional_startup
        self._models_root = None
        self._bin_root: Path | None = None
        self._alass_location: Path | None = None
        self._cuda_libs_root: Path | None = None
        self._onnx_pack_root: Path | None = None
        self._alass_supported = False if suppress_optional_startup else alass_installer.alass_install_supported()
        # D15 item 4: where "Download alass" exists (Windows, Linux) the path
        # override leaves the GUI; macOS keeps it, because Homebrew installs to
        # /opt/homebrew/bin, which a Finder-launched app does not search. Read
        # from the platform check, not _alass_supported, which startup
        # suppression also turns off. Suppressed startup (the installer smoke)
        # must not run that check at all; without the row, contribute leaves
        # alass_location as loaded, so nothing is lost.
        self._alass_path_offered = False if suppress_optional_startup else not alass_installer.alass_install_supported()
        # Vulkan ASR is "offerable" only where it can actually run: non-macOS AND
        # the whisper.cpp Vulkan backend lib (libggml-vulkan) is installed. That
        # lib ships only in the bundled release (built from source with the Vulkan
        # SDK) — the PyPI pywhispercpp wheel is CPU-only — so on a plain pip
        # install this is False and BOTH the "GPU (Vulkan)" device option and the
        # "Download Vulkan model" button are omitted (selecting Vulkan there would
        # silently fall back to CT2 anyway). whisper_cpp_available() is a cheap
        # file-on-disk probe (find_spec + glob, sub-ms, never raises) keyed on lib
        # PRESENCE, not GPU count; a backend-present-but-deviceless box still shows
        # the option and correctly cascades to CPU at transcribe time. Computed
        # once here because device_combo is built a single time at construction,
        # before any off-thread _AsrState probe runs.
        self._vulkan_offerable = (
            not suppress_optional_startup and sys.platform != "darwin" and _engine.whisper_cpp_available()
        )
        # Device options offered here (Vulkan appended only when offerable).
        # Computed once so the dropdown, set_device/get_device, and the
        # load_from_config hygiene check all share one source of truth.
        self._device_options = _device_options(vulkan_available=self._vulkan_offerable)
        # In-flight guards: a download disables its button until the worker
        # finishes. Without these, any state refresh re-run (config reload
        # mid-download) would re-enable the button and clobber the status label.
        self._asr_download_active = False
        self._alass_download_active = False
        self._cuda_pack_active = False
        self._vad_pack_active = False
        self._asr_pack_active = False
        # Set by the one "Set up speech-to-text" click when the selected model is
        # not downloaded yet: the model download then follows the engine by
        # itself (C11). Cleared when it starts or when the engine download fails.
        self._model_after_engine = False
        self._vulkan_active = False
        # Off-thread state probe coordination. The heavy probes (ctranslate2
        # import + CUDA init, find_spec, model.bin disk walk) run on a worker;
        # _state_in_flight + _state_refresh_pending give the same single-shot
        # re-dispatch the other settings panels use, so a reload mid-probe isn't
        # dropped and the latest config wins.
        self._state_in_flight = False
        self._state_refresh_pending = False
        # Latest (name, models_root, cuda_libs_root) requested while a probe was
        # in flight; bin_root is read live from self._bin_root on re-dispatch.
        self._pending_state_request: tuple[str, object, object] | None = None
        # Process-lifetime caches: GPU hardware presence and faster-whisper
        # importability are stable, so the first successful probe is reused on
        # later reloads — re-importing ctranslate2 each time is the freeze we're
        # fixing (dropped again by notify_asr_pack_download_finished, the one
        # event that changes them). The install/download flags are NOT cached
        # (they change after a download) and are re-probed every refresh.
        self._engine_available_cache: bool | None = None
        self._cuda_device_count_cache: int | None = None
        # One-shot: set when a pack install finishes while a probe is still in
        # flight. That probe was dispatched with the OLD caches (engine absent)
        # and would re-store them on landing, and the queued re-dispatch would
        # then read them back and never probe again. _on_state_ready honours the
        # flag by not caching that one result; the re-dispatch probes afresh.
        self._discard_next_probe_caches = False
        # Last-known install/download flags from the most recent SUCCESSFUL probe.
        # A probe *failure* (_on_state_error) must not claim an installed model /
        # pack is missing: forcing these to False mislabels an on-disk model as
        # "Not installed" and disables its button until a later probe succeeds.
        # On error we reuse these instead (default False before any probe lands).
        self._model_downloaded_cache = False
        self._cuda_pack_installed_cache = False
        self._vad_pack_installed_cache = False
        self._asr_pack_installed_cache = False
        self._alass_installed_cache = False
        self._vulkan_installed_cache = False
        self._setup_fields()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _setup_fields(self) -> None:
        """Build the Speech-to-text, add-ons, and Alignment sections."""
        self._setup_asr_section()
        self._setup_addons_section()
        self._setup_alass_section()
        self.add_stretch()

    def _add_help(self, text: str) -> QLabel:
        """Add a visible muted help line as its own full-width form row.

        Reuses the QLabel#helper-text QSS. add_field("", label) renders it as the
        first/next form ROW (directly under the heading / its download row); the
        returned label lets callers that need lockstep visibility store it.
        """
        label = QLabel(text)
        label.setObjectName("helper-text")
        self.add_field("", label)
        return label

    def _setup_asr_section(self) -> None:
        """Engine download row, model/device dropdowns, their GPU downloads, and engine guidance."""
        self.add_section(self.tr("Speech-to-text"))

        # The engine itself. Bundled installs download it here — it is an
        # on-demand pack (services/asr/asr_pack_installer.py), not bundle content;
        # a pip install with the [asr] extra has it importable and never sees
        # this row. Gated in _apply_engine_state on importability + support.
        # The caption names the selected model's size too, so it is set once the
        # model combo exists (_refresh_setup_button_text).
        self.download_engine_button = ModernButton("", variant="secondary")
        self.download_engine_button.setToolTip(
            self.tr(
                "Download the speech-to-text engine and the selected Whisper model into Anki Miner's folder. "
                "Generate Subtitles and Audiobook Sync need both."
            )
        )
        self.download_engine_button.clicked.connect(self._on_asr_pack_download_clicked)

        self.engine_status_label = QLabel("")
        self.engine_status_label.setObjectName("validation-status")

        # Guidance shown when the pack cannot be offered on this build. Same HBox
        # as the button/status so it renders in the field column; mutually
        # exclusive with the button. Toggled in _apply_engine_state.
        self._engine_guidance_label = QLabel("")
        self._engine_guidance_label.setWordWrap(True)
        self._engine_guidance_label.setVisible(False)

        engine_container = QWidget()
        engine_row = QHBoxLayout(engine_container)
        engine_row.setContentsMargins(0, 0, 0, 0)
        engine_row.addWidget(self.download_engine_button)
        # Before the status label, whose empty box would push it off the column.
        engine_row.addWidget(self._engine_guidance_label, 1)
        engine_row.addWidget(self.engine_status_label)
        engine_row.addStretch()
        self.add_field(
            self.tr("Transcription engine"),
            engine_container,
            anchor="transcription_engine",
            anchor_focus=self.download_engine_button,
            anchor_text=lambda: (
                self.download_engine_button.text(),
                self.download_engine_button.toolTip(),
                "Download transcription engine",
            ),
        )

        self.model_combo = QComboBox()
        for label, _value in _MODEL_OPTIONS:
            self.model_combo.addItem(label)
        self._refresh_setup_button_text()
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)
        self.add_field(
            self.tr("Transcription model"),
            self.model_combo,
            helper=self.tr("large-v3 is the most accurate; small is much faster."),
            anchor_text=lambda: ("ASR model",),
        )

        self.device_combo = QComboBox()
        for label, _value in self._device_options:
            self.device_combo.addItem(QCoreApplication.translate("SubtitlesSettingsPanel", label))
        self.add_field(
            self.tr("Run transcription on"),
            self.device_combo,
            helper=self.tr("Auto uses the GPU when available, else CPU. Each GPU option needs its own download below."),
            anchor_text=lambda: ("ASR device",),
        )

        # GPU acceleration pack download. Mirrors the model-download row; gated by
        # _refresh_cuda_pack_status on platform support + NVIDIA-GPU presence.
        # Sits directly under the device row, as the device choice's own
        # CUDA-specific download, rather than in the general add-ons section below.
        self.download_cuda_button = ModernButton(self.tr("Download GPU acceleration"), variant="secondary")
        self.download_cuda_button.setToolTip(
            self.tr(
                "Download the cuDNN + cuBLAS GPU libraries into Anki Miner's folder. "
                "Required for GPU (CUDA) transcription on bundled installs."
            )
        )
        self.download_cuda_button.clicked.connect(self._on_cuda_pack_download_clicked)

        self.cuda_status_label = QLabel("")
        self.cuda_status_label.setObjectName("validation-status")

        # Short guidance shown when GPU acceleration is unavailable (no support
        # on this platform, or no NVIDIA GPU detected). Lives in the same HBox as
        # the button/status so it renders in the field column beside the "GPU
        # acceleration" label, not on a full-width row below it (a hidden button
        # takes zero layout space). Mutually exclusive with the help line below;
        # both toggled in _apply_cuda_pack_state.
        self._cuda_guidance_label = QLabel("")
        self._cuda_guidance_label.setWordWrap(True)
        self._cuda_guidance_label.setVisible(False)

        cuda_container = QWidget()
        cuda_row = QHBoxLayout(cuda_container)
        cuda_row.setContentsMargins(0, 0, 0, 0)
        cuda_row.addWidget(self.download_cuda_button)
        # Before the status label, whose empty box would push it off the column.
        cuda_row.addWidget(self._cuda_guidance_label, 1)
        cuda_row.addWidget(self.cuda_status_label)
        cuda_row.addStretch()
        self.add_field(
            self.tr("GPU acceleration"),
            cuda_container,
            anchor="gpu_acceleration",
            anchor_focus=self.download_cuda_button,
            anchor_text=lambda: (self.download_cuda_button.text(), self.download_cuda_button.toolTip()),
        )
        # Shown in lockstep with (the inverse of) its guidance label; see _apply_cuda_pack_state.
        self._cuda_help_label = self._add_help(self.tr("Faster transcription on NVIDIA GPUs (CUDA)."))

        # Vulkan model download. One action fetches BOTH the ggml acoustic model
        # and the Silero VAD the whisper.cpp (Vulkan/CPU) backend loads off disk.
        # The button + its row are omitted unless Vulkan is offerable (non-macOS
        # AND the backend lib is installed) — downloading the ggml weights is
        # pointless when the engine can't load them; the attributes stay set to
        # None so set_vulkan_status/notify can no-op safely. Sits directly under
        # the CUDA row: both are device-specific downloads for the choice above.
        self.download_vulkan_button: ModernButton | None = None
        self.vulkan_status_label: QLabel | None = None
        if self._vulkan_offerable:
            self.download_vulkan_button = ModernButton(self.tr("Download Vulkan model"), variant="secondary")
            self.download_vulkan_button.setToolTip(
                self.tr(
                    "Download the whisper.cpp ggml model and Silero VAD into Anki Miner's folder. "
                    "Required for GPU (Vulkan) transcription on AMD/Intel/NVIDIA cards."
                )
            )
            self.download_vulkan_button.clicked.connect(self._on_vulkan_download_clicked)

            self.vulkan_status_label = QLabel("")
            self.vulkan_status_label.setObjectName("validation-status")

            vulkan_container = QWidget()
            vulkan_row = QHBoxLayout(vulkan_container)
            vulkan_row.setContentsMargins(0, 0, 0, 0)
            vulkan_row.addWidget(self.download_vulkan_button)
            vulkan_row.addWidget(self.vulkan_status_label)
            vulkan_row.addStretch()
            vulkan_button = self.download_vulkan_button
            self.add_field(
                self.tr("Vulkan model"),
                vulkan_container,
                anchor="vulkan_model",
                anchor_focus=vulkan_button,
                anchor_text=lambda: (vulkan_button.text(), vulkan_button.toolTip()),
            )

        self.download_model_button = ModernButton(self._model_button_text(), variant="secondary")
        self.download_model_button.setToolTip(
            self.tr(
                "Download the selected Whisper model weights into Anki Miner's ASR models folder. "
                "Required before subtitle generation can run."
            )
        )
        self.download_model_button.clicked.connect(self._on_download_clicked)

        self.model_status_label = QLabel("")
        self.model_status_label.setObjectName("validation-status")

        download_container = QWidget()
        download_row = QHBoxLayout(download_container)
        download_row.setContentsMargins(0, 0, 0, 0)
        download_row.addWidget(self.download_model_button)
        download_row.addWidget(self.model_status_label)
        download_row.addStretch()
        self.add_field(
            self.tr("Model download"),
            download_container,
            anchor="model_download",
            anchor_focus=self.download_model_button,
            anchor_text=lambda: (self.download_model_button.text(), self.download_model_button.toolTip()),
        )
        # Hidden until the engine imports: before that the one setup button
        # above covers the model too (C11).
        self._model_row_widgets = field_row_widgets(self, download_container)

        # Guidance shown only when faster-whisper is not installed AND the engine
        # pack cannot be offered here (a source install on a Python the pack does
        # not pin) — point them at the pip extra instead of surfacing a cryptic
        # ImportError after a dead "Download model" click.
        self._asr_engine_guidance = self._build_engine_guidance()
        self.add_field(
            "",
            self._asr_engine_guidance,
            anchor_ignore="conditional install instructions, not a setting",
        )

    def _setup_addons_section(self) -> None:
        """Optional transcription quality pack: silence removal (VAD).

        The GPU-specific downloads (CUDA pack, Vulkan model) live under the
        device row in the Speech-to-text section instead — they're the device
        choice's own downloads, not a general add-on.
        """
        self.add_section(self.tr("Transcription add-ons (optional)"))

        # Silence removal (VAD) pack download. onnxruntime powers Whisper's VAD,
        # which strips silence/music so it is not transcribed as hallucinated
        # text. It ships with source ([asr]) installs; bundled installs download
        # it here. Gated by _refresh_vad_pack_status on importability + platform.
        self.download_vad_button = ModernButton(self.tr("Download silence removal"), variant="secondary")
        self.download_vad_button.setToolTip(
            self.tr(
                "Download the silence-removal (VAD) library into Anki Miner's folder. "
                "It prevents silence and music being transcribed as garbage text."
            )
        )
        self.download_vad_button.clicked.connect(self._on_vad_pack_download_clicked)

        self.vad_status_label = QLabel("")
        self.vad_status_label.setObjectName("validation-status")

        # Guidance shown when VAD is already available (no download needed) or
        # unavailable on this platform. Lives in the same HBox as the button/status
        # so it renders in the field column beside the "Silence removal" label, not
        # on a full-width row below it (a hidden button takes zero layout space).
        # Mutually exclusive with the help line below; both toggled in
        # _apply_vad_pack_state.
        self._vad_guidance_label = QLabel("")
        self._vad_guidance_label.setWordWrap(True)
        self._vad_guidance_label.setVisible(False)

        vad_container = QWidget()
        vad_row = QHBoxLayout(vad_container)
        vad_row.setContentsMargins(0, 0, 0, 0)
        vad_row.addWidget(self.download_vad_button)
        # Before the status label, whose empty box would push it off the column.
        vad_row.addWidget(self._vad_guidance_label, 1)
        vad_row.addWidget(self.vad_status_label)
        vad_row.addStretch()
        self.add_field(
            self.tr("Silence removal"),
            vad_container,
            anchor="silence_removal",
            anchor_focus=self.download_vad_button,
            anchor_text=lambda: (self.download_vad_button.text(), self.download_vad_button.toolTip()),
        )
        # Shown in lockstep with (the inverse of) its guidance label; see _apply_vad_pack_state.
        self._vad_help_label = self._add_help(
            self.tr("Skips music and silence so they are not transcribed as garbage.")
        )

    def _setup_alass_section(self) -> None:
        """alass download (Windows, Linux) or Homebrew guidance plus the path override (macOS)."""
        self.add_section(self.tr("Alignment"))

        if self._alass_path_offered:
            self.alass_selector = FileSelector(
                label="",
                file_mode=True,
                file_filter="All Files (*)",
                placeholder=self.tr("Optional: path to the alass executable"),
            )
            self.add_field(
                self.tr("alass binary"),
                self.alass_selector,
                helper=self.tr("Leave blank to use the downloaded, bundled, or PATH alass."),
            )

        if self._alass_supported:
            self.download_alass_button = ModernButton(self.tr("Download alass"), variant="secondary")
            self.download_alass_button.setToolTip(
                self.tr(
                    "Download the alass subtitle-alignment binary into Anki Miner's bin folder. "
                    "Required for subtitle retiming unless alass is already on your PATH."
                )
            )
            self.download_alass_button.clicked.connect(self._on_alass_download_clicked)

            self.alass_status_label = QLabel("")
            self.alass_status_label.setObjectName("validation-status")

            alass_container = QWidget()
            alass_row = QHBoxLayout(alass_container)
            alass_row.setContentsMargins(0, 0, 0, 0)
            alass_row.addWidget(self.download_alass_button)
            alass_row.addWidget(self.alass_status_label)
            alass_row.addStretch()
            alass_button = self.download_alass_button
            self.add_field(
                self.tr("Subtitle aligner"),
                alass_container,
                anchor="alass_download",
                anchor_focus=alass_button,
                anchor_text=lambda: (alass_button.text(), alass_button.toolTip(), "alass"),
            )
        else:
            # macOS: no upstream v2.0.0 binary — point users at Homebrew.
            guidance = self._build_guidance(
                self.tr("No alass binary is published for macOS. Install it with Homebrew:"),
                _ALASS_BREW_COMMAND,
            )
            self.add_field("", guidance, anchor_ignore="platform install instructions, not a setting")

        # The three alass alignment knobs that used to live here were removed:
        # the retime pipeline is self-tuning (engine chain + result validation
        # in services/subtitle_retimer.py), and the old single-offset default
        # silently destroyed cross-release retimes.

    def _build_engine_guidance(self) -> QWidget:
        """Build the (initially hidden) source-install guidance block.

        Shown only on a source install whose Python the engine pack does not
        pin (the pack ships the bundle's cp312 wheels): the remedy there is the
        pip extra. A packaged app gets the download row above instead.
        """
        guidance = self._build_guidance(
            self.tr("Subtitle generation needs the faster-whisper engine. Install it with:"), _ASR_INSTALL_COMMAND
        )
        guidance.setVisible(False)
        return guidance

    def _build_guidance(self, message: str, command: str) -> QWidget:
        """A wrapped message label above a read-only command row with a Copy button."""
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)

        message_label = QLabel(message)
        message_label.setWordWrap(True)
        layout.addWidget(message_label)

        command_row = QWidget()
        row_layout = QHBoxLayout(command_row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        command_field = QLineEdit(command)
        command_field.setReadOnly(True)
        command_field.setObjectName("command-text")
        copy_button = ModernButton(self.tr("Copy"), variant="secondary")
        copy_button.clicked.connect(lambda: self._copy_to_clipboard(command))
        row_layout.addWidget(command_field)
        row_layout.addWidget(copy_button)
        layout.addWidget(command_row)

        return container

    @staticmethod
    def _copy_to_clipboard(text: str) -> None:
        """Copy *text* to the system clipboard, if one is available."""
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(text)

    # ------------------------------------------------------------------
    # ASR download flow
    # ------------------------------------------------------------------

    def _on_download_clicked(self) -> None:
        """Emit the download request, or surface engine guidance if unavailable."""
        if not self._engine_available_now():
            # Should be unreachable (the button is disabled when unavailable),
            # but guard so a stray click never starts a doomed worker. Uses the
            # cached probe result so the GUI thread never re-imports the engine.
            self._asr_engine_guidance.setVisible(True)
            return
        # Disable while in flight so a second click isn't silently swallowed by
        # the controller's isRunning guard. The flag keeps it disabled across any
        # _refresh_status re-run (config reload); cleared by
        # notify_asr_download_finished.
        self._asr_download_active = True
        self.download_model_button.setEnabled(False)
        self.asr_download_requested.emit(self.model_combo.currentText())

    def set_model_status(self, text: str) -> None:
        """Set the ASR status label text (shown next to the Download button)."""
        self.set_status_text(self.model_status_label, text, status=self._install_status_kind(text))

    def set_model(self, value: str) -> None:
        """Select the dropdown entry matching *value*; falls back to 'large-v3'."""
        for index, (_label, option_value) in enumerate(_MODEL_OPTIONS):
            if option_value == value:
                self.model_combo.setCurrentIndex(index)
                return
        self.model_combo.setCurrentIndex(0)

    def get_model(self) -> str:
        """Return the config value currently selected in the dropdown."""
        index = self.model_combo.currentIndex()
        if 0 <= index < len(_MODEL_OPTIONS):
            return _MODEL_OPTIONS[index][1]
        return "large-v3"

    def set_device(self, value: str) -> None:
        """Select the device dropdown entry matching *value*; falls back to 'auto'."""
        for index, (_label, option_value) in enumerate(self._device_options):
            if option_value == value:
                self.device_combo.setCurrentIndex(index)
                return
        self.device_combo.setCurrentIndex(0)

    def get_device(self) -> str:
        """Return the device config value currently selected in the dropdown."""
        index = self.device_combo.currentIndex()
        if 0 <= index < len(self._device_options):
            return self._device_options[index][1]
        return "auto"

    def _engine_available_now(self) -> bool:
        """Cached faster-whisper availability for GUI-thread guards.

        Returns the last off-thread probe result; falls back to ``False`` until
        the first probe lands so a click can never start a doomed worker before
        the engine state is known.
        """
        return bool(self._engine_available_cache)

    @staticmethod
    def _asr_pack_offerable() -> bool:
        """True when this build can download the engine pack: a frozen bundle on a pinned platform/Python.

        A source install never gets the row, whatever its Python: its remedy is
        the pip extra, and the pack pins the bundle's cp312 wheels only.
        """
        return bool(getattr(sys, "frozen", False)) and asr_pack_installer.asr_pack_supported()

    def _onnxruntime_importable_now(self) -> bool:
        """Best-effort onnxruntime importability for the probe-error fallback.

        ``find_spec`` is light (a sys.path scan, no import); only used on the rare
        probe-failure path, so a direct check here is fine on the GUI thread.
        """
        importable = False
        # bucket B: an absent or unprobeable optional VAD runtime is a normal fallback.
        with suppressed(logger, "probing optional onnxruntime availability"):
            importable = importlib.util.find_spec("onnxruntime") is not None
        return importable

    def notify_asr_download_finished(self, name: str, models_root, ok: bool = True) -> None:
        """Clear the in-flight guard and refresh the button/status after a download.

        Wired to the download worker's finish callback. On success, re-probes
        the model-downloaded flag (off-thread) so the label/button reflect the
        new on-disk state. On failure (``ok=False``) it must NOT re-probe: the
        worker's error message was just written to the status label, and the
        re-probe would overwrite it with "Not installed" within milliseconds —
        the user sees the click "do nothing". A failed download cannot have
        changed on-disk state, so only the button is restored.
        """
        self._asr_download_active = False
        self._models_root = models_root
        if not ok:
            self.download_model_button.setEnabled(self._engine_available_now())
            return
        # Probe the model selected NOW, not ``name``: the combo stays live during a
        # download, and the probe a mid-download switch queued was swallowed by the
        # in-flight guard, so the row must describe the current pick.
        self._refresh_state_async(self.get_model(), models_root, self._cuda_libs_root)

    # ------------------------------------------------------------------
    # alass download flow
    # ------------------------------------------------------------------

    def _on_alass_download_clicked(self) -> None:
        """Disable the button in flight and request the alass download."""
        self._alass_download_active = True
        self.download_alass_button.setEnabled(False)
        self.alass_download_requested.emit()

    def notify_alass_download_finished(self, ok: bool = True) -> None:
        """Clear the in-flight guard and refresh the alass button after a download.

        On success, re-probes the managed-binary presence (off-thread) so the
        label/button reflect the new on-disk state. On failure only the button is
        restored: a re-probe would overwrite the error (the same rule as
        ``notify_asr_download_finished``).
        """
        self._alass_download_active = False
        if not ok:
            self.download_alass_button.setEnabled(True)
            return
        self._refresh_state_async(self.get_model(), self._models_root, self._cuda_libs_root)

    def set_alass_status(self, text: str) -> None:
        """Set the alass status label text (no-op on unsupported platforms)."""
        if self._alass_supported:
            self.set_status_text(self.alass_status_label, text, status=self._install_status_kind(text))

    def _install_status_kind(self, text: str) -> str:
        """Colour for an install status line: green only for "Installed" (C04).

        Every other line -- "Not installed", "Downloading…", a download error
        passed through from a worker -- renders neutral.
        """
        return "success" if text == self.tr("Installed") else "info"

    def _apply_alass_state(self, installed: bool) -> None:
        """Reflect whether alass is reachable; offer the download only while it is not.

        Applies a pre-probed ``installed`` flag (gathered off-thread). Preserves
        every branch from the old synchronous path: unsupported platform / no
        bin_root → no-op; download in flight → keep disabled + status intact.
        """
        if not self._alass_supported or self._bin_root is None:
            return
        if self._alass_download_active:
            # Download in flight: keep disabled and leave "Downloading…" intact.
            self.download_alass_button.setEnabled(False)
            return
        self.download_alass_button.setEnabled(True)
        self.download_alass_button.setVisible(not installed)
        if installed:
            # "Installed" covers a managed download, a bundled binary, a PATH
            # binary, or an explicit path — anywhere alass is reachable.
            self.set_alass_status(self.tr("Installed"))
        else:
            self.set_alass_status(self.tr("Not installed"))

    # ------------------------------------------------------------------
    # GPU acceleration pack download flow
    # ------------------------------------------------------------------

    def _on_cuda_pack_download_clicked(self) -> None:
        """Disable the button in flight and request the GPU pack download.

        Guards like :meth:`_on_download_clicked`: a click while GPU acceleration
        is unsupported or no GPU is present is a no-op (the button is disabled in
        those states, but guard so a stray click never starts a doomed worker).
        """
        # Uses the cheap platform check + the cached GPU-count probe so the GUI
        # thread never re-imports ctranslate2 on a click.
        if not cuda_pack_installer.cuda_pack_supported() or (self._cuda_device_count_cache or 0) <= 0:
            self._refresh_state_async(self.get_model(), self._models_root, self._cuda_libs_root)
            return
        self._cuda_pack_active = True
        self.download_cuda_button.setEnabled(False)
        self.cuda_pack_download_requested.emit()

    def set_cuda_pack_status(self, text: str) -> None:
        """Set the GPU-pack status label text (shown next to the Download button)."""
        self.set_status_text(self.cuda_status_label, text, status=self._install_status_kind(text))

    def notify_cuda_pack_download_finished(self, cuda_libs_root, ok: bool = True) -> None:
        """Clear the in-flight guard and refresh the GPU-pack button after a download.

        Wired to the download worker's finish callback (success or failure). On
        success, re-probes the install flag (off-thread) so the label/button
        reflect the new on-disk state. On failure only the button is restored: a
        re-probe would overwrite the error (the same rule as
        ``notify_asr_download_finished``).
        """
        self._cuda_pack_active = False
        self._cuda_libs_root = cuda_libs_root
        if not ok:
            self.download_cuda_button.setEnabled(True)
            return
        self._refresh_state_async(self.get_model(), self._models_root, cuda_libs_root)

    def _apply_cuda_pack_state(self, cuda_libs_root, device_count: int, installed: bool) -> None:
        """Gate the GPU-pack button on platform support + NVIDIA-GPU presence.

        Applies pre-probed ``device_count`` / ``installed`` values (gathered
        off-thread). Preserves every branch of the old synchronous path:

        * a download in flight keeps the button disabled and the status intact;
        * unsupported platform → hide+disable the button, show guidance;
        * supported but no GPU → disable the button, show guidance;
        * supported and a GPU is present → reflect the installed state, with the
          button only while the pack is missing.
        """
        self._cuda_libs_root = cuda_libs_root
        if self._cuda_pack_active:
            # A download is in flight: keep the button disabled and leave the
            # "Downloading…" status untouched, regardless of config reloads.
            self.download_cuda_button.setEnabled(False)
            return

        # cuda_pack_supported() is cheap (sys.platform) — fine on the GUI thread.
        supported = cuda_pack_installer.cuda_pack_supported()
        if not supported:
            self.download_cuda_button.setEnabled(False)
            self.download_cuda_button.setVisible(False)
            self.set_cuda_pack_status("")
            self._cuda_guidance_label.setText(self.tr("GPU acceleration is not available on this platform."))
            self._cuda_guidance_label.setVisible(True)
            self._cuda_help_label.setVisible(False)
            return

        if device_count <= 0:
            self.download_cuda_button.setVisible(True)
            self.download_cuda_button.setEnabled(False)
            self.set_cuda_pack_status("")
            self._cuda_guidance_label.setText(self.tr("No NVIDIA GPU detected. This pack needs an NVIDIA card."))
            self._cuda_guidance_label.setVisible(True)
            self._cuda_help_label.setVisible(False)
            return

        self._cuda_guidance_label.setVisible(False)
        self._cuda_help_label.setVisible(True)
        self.download_cuda_button.setEnabled(True)
        self.download_cuda_button.setVisible(not installed)
        if cuda_libs_root is None:
            return
        if installed:
            self.set_cuda_pack_status(self.tr("Installed"))
        else:
            self.set_cuda_pack_status(self.tr("Not installed"))

    # ------------------------------------------------------------------
    # Vulkan model download flow
    # ------------------------------------------------------------------

    def _on_vulkan_download_clicked(self) -> None:
        """Disable the button in flight and request the Vulkan model download.

        Carries the selected acoustic model name; the install root
        (``config.asr_models_root``) is resolved by the wiring. One action fetches
        BOTH the ggml acoustic model and the Silero VAD.
        """
        if self.download_vulkan_button is None:
            return
        self._vulkan_active = True
        self.download_vulkan_button.setEnabled(False)
        self.vulkan_model_download_requested.emit(self.get_model())

    def set_vulkan_status(self, text: str) -> None:
        """Set the Vulkan status label text (no-op when the button is omitted)."""
        if self.vulkan_status_label is not None:
            self.set_status_text(self.vulkan_status_label, text, status=self._install_status_kind(text))

    def notify_vulkan_download_finished(self, ok: bool, msg: str) -> None:
        """Clear the in-flight guard and refresh the Vulkan row after a download.

        Wired to the download worker's finish callback (success or failure). A
        failure shows the worker's message verbatim and re-enables the button: a
        re-probe would overwrite the error, and on-disk state cannot have
        changed. A success re-probes the model selected NOW (the ggml weights are
        per model and the combo stays live during a download), so the row never
        claims the download's model for a different pick. A no-op on macOS where
        the button is omitted.
        """
        self._vulkan_active = False
        self.set_vulkan_status(msg)
        if not ok:
            if self.download_vulkan_button is not None:
                self.download_vulkan_button.setEnabled(True)
                self.download_vulkan_button.setVisible(True)
            return
        self._refresh_state_async(self.get_model(), self._models_root, self._cuda_libs_root)

    def _apply_vulkan_state(self, installed: bool) -> None:
        """Reflect whether the Vulkan model (ggml + VAD) is present; button only while missing.

        Applies a pre-probed ``installed`` flag (gathered off-thread = both
        ``is_ggml_downloaded`` AND ``is_vad_downloaded``). A no-op on macOS where
        the button is omitted; a download in flight keeps the button disabled and
        leaves any "Downloading…"/result status untouched.
        """
        if self.download_vulkan_button is None:
            return
        if self._vulkan_active:
            self.download_vulkan_button.setEnabled(False)
            return
        self.download_vulkan_button.setEnabled(True)
        self.download_vulkan_button.setVisible(not installed)
        if installed:
            self.set_vulkan_status(self.tr("Installed"))
        else:
            self.set_vulkan_status(self.tr("Not installed"))

    # ------------------------------------------------------------------
    # Off-thread availability/state probe
    # ------------------------------------------------------------------

    def _refresh_state_async(self, name: str, models_root, cuda_libs_root) -> None:
        """Probe engine/GPU/model/install state off the GUI thread, then apply it.

        The heavy probes (the CUDA count's child process via
        ``cuda_device_count_isolated``, ``find_spec`` via ``available``, the recursive
        ``model.bin`` disk walk) run on a worker so the GUI thread — including
        app startup — never blocks on them.

        While a probe is in flight the download buttons stay disabled and a
        neutral "Checking…" status shows, so a click can't race the probe. A
        refresh requested mid-flight is not dropped: the latest request is
        stashed and re-dispatched once on completion (single-shot), so the newest
        config/disk state wins.
        """
        if self._state_in_flight:
            self._state_refresh_pending = True
            self._pending_state_request = (name, models_root, cuda_libs_root)
            return

        self._state_in_flight = True
        self._show_checking_status()

        bin_root = self._bin_root
        alass_location = self._alass_location
        onnx_pack_root = self._onnx_pack_root
        alass_supported = self._alass_supported
        vulkan_offerable = self._vulkan_offerable
        # Reuse cached process-lifetime probes; re-probe install/download flags.
        engine_cache = self._engine_available_cache
        cuda_cache = self._cuda_device_count_cache

        def _probe() -> _AsrState:
            # Each probe is guarded independently so one failure doesn't lose the
            # rest (mirrors the old per-call try/except guards).
            if engine_cache is not None:
                engine_available = engine_cache
            else:
                try:
                    engine_available = _engine.available()
                except Exception as exc:  # noqa: BLE001 — bucket A: the ASR feature is disabled.
                    logger.warning(
                        "ASR probe degraded: service=%s error=%s",
                        "asr_engine",
                        type(exc).__name__,
                    )
                    engine_available = False

            # The pack's on-disk state: cheap dir checks plus a find_spec per
            # component (installer.is_installed), off-thread with the rest.
            asr_pack_installed = False
            try:
                asr_pack_installed = asr_pack_installer.is_installed()
            except Exception as exc:  # noqa: BLE001 — bucket A: pack state falls back to missing.
                logger.warning(
                    "ASR probe degraded: service=%s error=%s",
                    "asr_pack",
                    type(exc).__name__,
                )
                asr_pack_installed = False

            if cuda_cache is not None:
                cuda_device_count = cuda_cache
            else:
                try:
                    # In a child process: the in-process count holds the GIL
                    # through CUDA init and froze the window at startup (perf).
                    cuda_device_count = _engine.cuda_device_count_isolated()
                except Exception as exc:  # noqa: BLE001 — bucket A: CUDA is silently disabled.
                    logger.warning(
                        "ASR probe degraded: service=%s error=%s",
                        "cuda_device",
                        type(exc).__name__,
                    )
                    cuda_device_count = 0

            model_downloaded = False
            if engine_available and models_root is not None:
                try:
                    model_downloaded = model_manager.is_downloaded(name, models_root)
                except Exception as exc:  # noqa: BLE001 — bucket A: model state falls back to missing.
                    logger.warning(
                        "ASR probe degraded: service=%s error=%s",
                        "asr_model",
                        type(exc).__name__,
                    )
                    model_downloaded = False

            cuda_pack_installed = False
            if cuda_libs_root is not None:
                try:
                    cuda_pack_installed = cuda_pack_installer.is_installed(cuda_libs_root)
                except Exception as exc:  # noqa: BLE001 — bucket A: CUDA pack state falls back to missing.
                    logger.warning(
                        "ASR probe degraded: service=%s error=%s",
                        "cuda_pack",
                        type(exc).__name__,
                    )
                    cuda_pack_installed = False

            alass_installed = False
            if alass_supported and bin_root is not None:
                try:
                    # Probe actual resolvability (override / bundled / managed /
                    # PATH), not just the managed-download dir — otherwise a
                    # bundled or PATH alass is mislabeled "Not installed" while
                    # the retime tab (which uses the same resolver) works fine.
                    alass_installed = alass_resolver.alass_available(alass_location, bin_root)
                except Exception as exc:  # noqa: BLE001 — bucket A: alass falls back to unavailable.
                    logger.warning(
                        "ASR probe degraded: service=%s error=%s",
                        "alass",
                        type(exc).__name__,
                    )
                    alass_installed = False

            # onnxruntime importability (find_spec scans sys.path) is the heavy
            # VAD probe; the install flag is a cheap dir check.
            onnxruntime_importable = False
            # bucket B: an absent or unprobeable optional VAD runtime is a normal fallback.
            with suppressed(logger, "probing optional onnxruntime availability"):
                onnxruntime_importable = importlib.util.find_spec("onnxruntime") is not None

            vad_pack_installed = False
            if onnx_pack_root is not None:
                try:
                    vad_pack_installed = onnx_pack_installer.is_installed(onnx_pack_root)
                except Exception as exc:  # noqa: BLE001 — bucket A: VAD pack state falls back to missing.
                    logger.warning(
                        "ASR probe degraded: service=%s error=%s",
                        "vad_pack",
                        type(exc).__name__,
                    )
                    vad_pack_installed = False

            # The Vulkan model is "installed" only when BOTH ggml files are
            # present: the acoustic model for the selected model AND the shared
            # Silero VAD. Each presence check is a cheap dir stat.
            vulkan_installed = False
            if vulkan_offerable and models_root is not None:
                try:
                    vulkan_installed = ggml_model_installer.is_ggml_downloaded(
                        name, models_root
                    ) and ggml_model_installer.is_vad_downloaded(models_root)
                except Exception as exc:  # noqa: BLE001 — bucket A: Vulkan model state falls back to missing.
                    logger.warning(
                        "ASR probe degraded: service=%s error=%s",
                        "vulkan_model",
                        type(exc).__name__,
                    )
                    vulkan_installed = False

            return _AsrState(
                cuda_libs_root=cuda_libs_root,
                engine_available=engine_available,
                asr_pack_installed=asr_pack_installed,
                cuda_device_count=cuda_device_count,
                model_downloaded=model_downloaded,
                cuda_pack_installed=cuda_pack_installed,
                alass_installed=alass_installed,
                onnxruntime_importable=onnxruntime_importable,
                vad_pack_installed=vad_pack_installed,
                vulkan_installed=vulkan_installed,
            )

        run_off_thread(self, _probe, self._on_state_ready, self._on_state_error)

    def _show_checking_status(self) -> None:
        """Disable the download buttons + show a neutral status while probing.

        Enable state only: an installed row's hidden button stays hidden until the
        probe answers "missing", so a model switch does not flash it into view.
        """
        if not self._asr_download_active:
            self.download_model_button.setEnabled(False)
        if not self._cuda_pack_active:
            self.download_cuda_button.setEnabled(False)
        if not self._vad_pack_active:
            self.download_vad_button.setEnabled(False)
        if not self._asr_pack_active:
            self.download_engine_button.setEnabled(False)
        if self.download_vulkan_button is not None and not self._vulkan_active:
            self.download_vulkan_button.setEnabled(False)
        if self._alass_supported and not self._alass_download_active:
            self.download_alass_button.setEnabled(False)

    def _on_state_ready(self, state: object) -> None:
        """Apply a probed :class:`_AsrState` snapshot on the GUI thread."""
        self._state_in_flight = False
        result = cast("_AsrState", state)

        # Cache the stable probes for later reloads (avoids re-importing
        # ctranslate2 / re-running find_spec each time).
        if self._discard_next_probe_caches:
            # This probe was dispatched before the pack landed (see
            # notify_asr_pack_download_finished); its engine/CUDA answers are
            # stale, and the re-dispatch below probes with the caches empty.
            self._discard_next_probe_caches = False
        else:
            self._engine_available_cache = result.engine_available
            self._cuda_device_count_cache = result.cuda_device_count
        # Remember the install/download flags so a later probe FAILURE can fall
        # back to this last-known-good state instead of asserting "missing".
        self._model_downloaded_cache = result.model_downloaded
        self._cuda_pack_installed_cache = result.cuda_pack_installed
        self._vad_pack_installed_cache = result.vad_pack_installed
        self._asr_pack_installed_cache = result.asr_pack_installed
        self._alass_installed_cache = result.alass_installed
        self._vulkan_installed_cache = result.vulkan_installed

        self._apply_engine_state(result.engine_available, result.asr_pack_installed)
        self._apply_model_state(result.engine_available, result.model_downloaded)
        self._apply_cuda_pack_state(result.cuda_libs_root, result.cuda_device_count, result.cuda_pack_installed)
        self._apply_vad_pack_state(result.onnxruntime_importable, result.vad_pack_installed)
        self._apply_alass_state(result.alass_installed)
        self._apply_vulkan_state(result.vulkan_installed)

        self._redispatch_pending_state()

    def _on_state_error(self, msg: str) -> None:
        """Surface a probe failure without leaving the panel stuck on Checking…."""
        self._state_in_flight = False
        # A probe that FAILS after notify_asr_pack_download_finished(True) stores
        # nothing, so the one-shot flag must not survive to discard the next
        # (good) probe's caches.
        self._discard_next_probe_caches = False
        logger.warning("ASR state probe failed: %s", msg)
        # Fall back to the last-known-good install/download flags rather than
        # forcing False — a probe failure is not evidence that an installed
        # model/pack disappeared, and asserting "missing" would mislabel them and
        # lock their buttons until a later probe succeeds.
        self._apply_engine_state(self._engine_available_now(), self._asr_pack_installed_cache)
        self._apply_model_state(self._engine_available_now(), self._model_downloaded_cache)
        self._apply_cuda_pack_state(
            self._cuda_libs_root, self._cuda_device_count_cache or 0, self._cuda_pack_installed_cache
        )
        self._apply_vad_pack_state(self._onnxruntime_importable_now(), self._vad_pack_installed_cache)
        self._apply_alass_state(self._alass_installed_cache)
        self._apply_vulkan_state(self._vulkan_installed_cache)
        self._redispatch_pending_state()

    def _redispatch_pending_state(self) -> None:
        """Re-run one refresh if a reload was requested while a probe was in flight.

        Single-shot: the flag is cleared before dispatch, so only refreshes
        requested *during* this dispatch can queue another.
        """
        if not self._state_refresh_pending or self._pending_state_request is None:
            return
        self._state_refresh_pending = False
        name, models_root, cuda_libs_root = self._pending_state_request
        self._pending_state_request = None
        self._refresh_state_async(name, models_root, cuda_libs_root)

    def _apply_engine_state(self, engine_available: bool, pack_installed: bool) -> None:
        """Gate the engine row's button/help/guidance and the source-install block.

        Applies pre-probed values (gathered off-thread). The row label never
        hides (the settings-search index built at construction points at it);
        the button, its help line and the guidance toggle, as on the VAD row:

        * engine importable (pip [asr], or the pack already on sys.path) → no
          button, no help line, status "Installed": there is nothing to install;
        * a download in flight keeps the button disabled and the status intact;
        * pack supported here (a frozen bundle on a pinned platform/Python) → the
          installed state, with the button only while the pack is missing;
        * unsupported: a frozen build says so beside the label; a source install
          shows the pip command block instead (the pack pins cp312 wheels, so a
          dev on another Python installs the extra).
        """
        if engine_available:
            self.download_engine_button.setVisible(False)
            self.download_engine_button.setEnabled(False)
            self._engine_guidance_label.setVisible(False)
            self.set_asr_pack_status(self.tr("Installed"))
            self._asr_engine_guidance.setVisible(False)
            return
        if self._asr_pack_active:
            # A download is in flight: keep the button disabled and leave the
            # "Downloading…" status untouched, regardless of config reloads.
            self.download_engine_button.setEnabled(False)
            return

        # asr_pack_supported() is cheap (sys.platform/version) — fine on the GUI thread.
        frozen = bool(getattr(sys, "frozen", False))
        supported = self._asr_pack_offerable()
        self._asr_engine_guidance.setVisible(not supported and not frozen)
        if not supported:
            self.download_engine_button.setEnabled(False)
            self.download_engine_button.setVisible(False)
            self.set_asr_pack_status("")
            self._engine_guidance_label.setText(self.tr("Local transcription is not available for this build."))
            self._engine_guidance_label.setVisible(frozen)
            return

        self._engine_guidance_label.setVisible(False)
        self._refresh_setup_button_text()
        self.download_engine_button.setVisible(not pack_installed)
        self.download_engine_button.setEnabled(True)
        if pack_installed:
            self.set_asr_pack_status(self.tr("Installed"))
        else:
            self.set_asr_pack_status(self.tr("Not installed"))

    def _apply_model_state(self, engine_available: bool, model_downloaded: bool) -> None:
        """Reflect download state and gate the button on engine availability.

        Applies pre-probed values. The button is enabled only when the engine is
        importable — without it a model download cannot run — and shown only
        while the selected model is not on disk. Preserves the
        in-flight guard: a download in flight keeps the button disabled and the
        "Downloading…" status untouched. Hidden until the engine imports; after
        the one setup click it starts the model download itself (C11).
        """
        row_shown = engine_available or self._asr_download_active
        # [-1] is the field half of the (label, field) row.
        row_moved = self._model_row_widgets[-1].isHidden() == row_shown
        for widget in self._model_row_widgets:
            widget.setVisible(row_shown)
        if row_moved:
            self.setting_rows_changed.emit()
        if self._asr_download_active:
            self.download_model_button.setEnabled(False)
            return
        if self._model_after_engine and engine_available:
            # The one setup click asked for both downloads (C11).
            self._model_after_engine = False
            if not model_downloaded:
                self._on_download_clicked()
                return
        self.download_model_button.setEnabled(engine_available)
        self.download_model_button.setVisible(not model_downloaded)
        if not engine_available:
            self.set_model_status("")
            return
        if model_downloaded:
            self.set_model_status(self.tr("Installed"))
        else:
            self.set_model_status(self.tr("Not installed"))

    # ------------------------------------------------------------------
    # Transcription engine (ASR pack) download flow
    # ------------------------------------------------------------------

    def _setup_button_text(self) -> str:
        """ "Set up speech-to-text (about N MB)": engine plus the model still missing."""
        model_mb = 0 if self._model_downloaded_cache else model_manager.MODEL_APPROX_MB.get(self.get_model(), 0)
        total = asr_pack_installer.PACK.approx_download_mb + model_mb
        return tr_format(self.tr("Set up speech-to-text (about %1 MB)"), str(total))

    def _model_button_text(self) -> str:
        """ "Download model (about N MB)" for the selected model."""
        size = model_manager.MODEL_APPROX_MB.get(self.get_model())
        if size is None:
            return self.tr("Download model")
        return tr_format(self.tr("Download model (about %1 MB)"), size)

    def _refresh_setup_button_text(self) -> None:
        self.download_engine_button.setText(self._setup_button_text())

    def _on_model_changed(self, _index: int) -> None:
        """A different model was picked: the status beside Download must describe it.

        The auto-save echo never reaches load_from_config (SettingsTab adopts its
        own commit without reloading), so this is the only place a user's pick
        can re-probe the install state. The probe is off-thread and coalesces.
        """
        self._refresh_setup_button_text()
        self.download_model_button.setText(self._model_button_text())
        self._refresh_state_async(self.get_model(), self._models_root, self._cuda_libs_root)

    def _on_asr_pack_download_clicked(self) -> None:
        """Disable the button in flight and request the engine pack download.

        A click while the pack is unsupported is a no-op (the button is hidden
        in that state, but guard so a stray call never starts a doomed worker).
        """
        if not self._asr_pack_offerable():
            self._refresh_state_async(self.get_model(), self._models_root, self._cuda_libs_root)
            return
        self._model_after_engine = not self._model_downloaded_cache
        self._asr_pack_active = True
        self.download_engine_button.setEnabled(False)
        self.asr_pack_download_requested.emit()

    def set_asr_pack_status(self, text: str) -> None:
        """Set the engine-pack status label text (shown next to the Download button)."""
        self.set_status_text(self.engine_status_label, text, status=self._install_status_kind(text))

    def notify_asr_pack_download_finished(self, ok: bool) -> None:
        """Clear the in-flight guard after an engine pack download; re-probe on success.

        Wired to the download worker's finish callback, AFTER the wiring put the
        pack root on ``sys.path``. On success the two process-lifetime caches
        are dropped first — engine importability is exactly what just changed,
        and the CUDA probe imports ctranslate2 — and if a probe is still in
        flight it is told not to re-store its stale answers. On failure
        (``ok=False``) nothing is re-probed: the worker's error message was just
        written to the status label, and a re-probe would overwrite it with
        "Not installed" within milliseconds — the user sees the click "do
        nothing" (the same rule as ``notify_asr_download_finished``). A failed
        download cannot have changed on-disk state, so only the button is
        restored.
        """
        self._asr_pack_active = False
        if not ok:
            self._model_after_engine = False
            self.download_engine_button.setEnabled(self._asr_pack_offerable())
            return
        self._engine_available_cache = None
        self._cuda_device_count_cache = None
        if self._state_in_flight:
            self._discard_next_probe_caches = True
        self._refresh_state_async(self.get_model(), self._models_root, self._cuda_libs_root)

    # ------------------------------------------------------------------
    # Silence-removal (VAD) pack download flow
    # ------------------------------------------------------------------

    def _on_vad_pack_download_clicked(self) -> None:
        """Disable the button in flight and request the VAD pack download.

        A click while the pack is unsupported is a no-op (the button is disabled
        in that state, but guard so a stray click never starts a doomed worker).
        ``onnx_pack_supported()`` is cheap (sys.platform/version), so no off-thread
        probe is needed on the click path.
        """
        if not onnx_pack_installer.onnx_pack_supported():
            self._refresh_state_async(self.get_model(), self._models_root, self._cuda_libs_root)
            return
        self._vad_pack_active = True
        self.download_vad_button.setEnabled(False)
        self.vad_pack_download_requested.emit()

    def set_vad_pack_status(self, text: str) -> None:
        """Set the VAD-pack status label text (shown next to the Download button)."""
        self.set_status_text(self.vad_status_label, text, status=self._install_status_kind(text))

    def notify_vad_pack_download_finished(self, onnx_pack_root, ok: bool = True) -> None:
        """Clear the in-flight guard and refresh the VAD-pack button after a download.

        Wired to the download worker's finish callback (success or failure). On
        success, re-probes onnxruntime importability + the install flag
        (off-thread) so the label/button reflect the new on-disk state. On failure
        only the button is restored: a re-probe would overwrite the error (the
        same rule as ``notify_asr_download_finished``). The Video OCR setup leaves
        ``ok`` alone: it can install this pack and still fail on its models.
        """
        self._vad_pack_active = False
        self._onnx_pack_root = onnx_pack_root
        if not ok:
            self.download_vad_button.setEnabled(True)
            return
        self._refresh_state_async(self.get_model(), self._models_root, self._cuda_libs_root)

    def _apply_vad_pack_state(self, onnxruntime_importable: bool, installed: bool) -> None:
        """Gate the VAD-pack button on onnxruntime availability + platform support.

        Applies pre-probed ``onnxruntime_importable`` / ``installed`` values
        (gathered off-thread):

        * a download in flight keeps the button disabled and the status intact;
        * onnxruntime already importable (source [asr] install) → hide the button,
          say silence removal is available;
        * unsupported platform/Python → hide+disable the button, show guidance;
        * supported → reflect the installed state, with the button only while
          the pack is missing.
        """
        if self._vad_pack_active:
            # A download is in flight: keep the button disabled and leave the
            # "Downloading…" status untouched, regardless of config reloads.
            self.download_vad_button.setEnabled(False)
            return

        if onnxruntime_importable:
            self.download_vad_button.setEnabled(False)
            self.download_vad_button.setVisible(False)
            self.set_vad_pack_status("")
            self._vad_guidance_label.setText(self.tr("Silence removal is available."))
            self._vad_guidance_label.setVisible(True)
            self._vad_help_label.setVisible(False)
            return

        # onnx_pack_supported() is cheap (sys.platform/version) — fine on the GUI thread.
        if not onnx_pack_installer.onnx_pack_supported():
            self.download_vad_button.setEnabled(False)
            self.download_vad_button.setVisible(False)
            self.set_vad_pack_status("")
            self._vad_guidance_label.setText(self.tr("Silence removal is not available on this platform."))
            self._vad_guidance_label.setVisible(True)
            self._vad_help_label.setVisible(False)
            return

        self.download_vad_button.setVisible(not installed)
        self._vad_guidance_label.setVisible(False)
        self._vad_help_label.setVisible(True)
        self.download_vad_button.setEnabled(True)
        if installed:
            self.set_vad_pack_status(self.tr("Installed"))
        else:
            self.set_vad_pack_status(self.tr("Not installed"))

    # ------------------------------------------------------------------
    # Config marshalling contract
    # ------------------------------------------------------------------

    def load_from_config(self, config) -> None:
        """Populate all widgets from *config*.

        Called by :meth:`SettingsTab._load_config` as part of the panel loop.
        The availability/state probes run off the GUI thread (this is the
        startup-freeze fix), so the labels/buttons settle a moment after load.
        """
        # ASR
        self._models_root = config.asr_models_root
        # Signals blocked: this method probes the loaded model itself at the end
        # (or deliberately not at all under suppress_optional_startup), so the
        # programmatic selection must not start a probe of its own.
        self.model_combo.blockSignals(True)
        try:
            self.set_model(config.asr_model)
        finally:
            self.model_combo.blockSignals(False)
        self._refresh_setup_button_text()
        self.download_model_button.setText(self._model_button_text())
        # Persisted-device hygiene: a value not offered on this platform (e.g. a
        # config carrying "vulkan" opened on macOS, or any unknown value) must
        # not silently round-trip. Fall back to "auto" so get_device()/contribute()
        # then persist "auto" instead of the stale/foreign value.
        available_devices = {value for _label, value in self._device_options}
        self.set_device(config.asr_device if config.asr_device in available_devices else "auto")
        # alass
        if self._alass_path_offered:
            self.alass_selector.set_path(str(config.alass_location) if config.alass_location else "")
        self._bin_root = config.bin_root
        self._alass_location = config.alass_location
        self._onnx_pack_root = config.onnx_pack_root
        # Before the probe: a model change while it runs queues a second one
        # with these roots.
        self._cuda_libs_root = config.cuda_libs_root
        # One unified off-thread probe drives every status label + button state.
        if self._suppress_optional_startup:
            self._show_checking_status()
        else:
            self._refresh_state_async(config.asr_model, config.asr_models_root, config.cuda_libs_root)

    def contribute(self, config):
        """Return a new config with this panel's fields applied.

        Uses ``dataclasses.replace`` so the frozen-config invariant is
        preserved. Called by :meth:`SettingsTab.commit_settings` as part of
        the contribute fold.
        """
        updated = replace(config, asr_model=self.get_model(), asr_device=self.get_device())
        if not self._alass_path_offered:
            # The row is not on this platform; a hand-set path is kept (D15 item 4).
            return updated
        path = self.alass_selector.path_or_none()
        return replace(updated, alass_location=Path(path) if path is not None else None)
