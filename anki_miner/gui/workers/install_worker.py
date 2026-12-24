"""One parametrized install/download worker + the nine per-resource tasks.

Collapses the ex-quintuplet of near-identical worker modules (alass install,
ASR model download, CUDA pack, onnxruntime/VAD pack, Vulkan ggml model, ASR
engine pack) into a single :class:`InstallWorker` driven by a per-tool *task*
callable. The workers
shared a byte-identical run() skeleton (status → install → result_ready) and, for
the three progress-reporting tools, a byte-identical ``_on_progress`` adapter;
only the starting status line, the install call(s), and the success message
differed. Those differences live in the task builders below.

Signal contract (unchanged from the five originals):
    ``status(str)``              — informational status during the install
    ``result_ready(bool, str)``  — (ok, message) when the install completes/fails

The result is carried on ``result_ready`` rather than ``finished`` so the
inherited ``QThread.finished`` (0-arg, fires on real thread exit including the
cancel path) stays free for lifecycle release — matching ValidationWorkerThread,
UpdateWorkerThread, and YtdlpUpdateWorker.

i18n: each task's translated strings are emitted via
``QCoreApplication.translate("<OriginalWorkerContext>", …)`` so they resolve
against the existing catalog entries (which still live under the pre-collapse
worker-class contexts) with zero catalog churn. The shared ``%1 (%2%)`` progress
template is NOT byte-identical across the three original progress contexts
(French carries a non-breaking space and Simplified Chinese fullwidth
parentheses in the Vulkan variant only), so each progress task resolves it
under its own origin context via ``_progress_ctx`` — see :func:`_progress_template`.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import QCoreApplication, pyqtSignal

from anki_miner.gui.workers.base_worker import CancellableWorker
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.logging_ext import log_summary

if TYPE_CHECKING:
    from anki_miner.services.ocr.model_installer import ModelSpec
    from anki_miner.services.ocr.recognizers import RecognizerSpec

logger = logging.getLogger(__name__)

#: A per-tool install step. Given the running worker (for status emits, the
#: shared progress adapter, and the cancel Event), it performs the install and
#: returns the human-readable success message emitted on ``result_ready(True, …)``.
InstallTask = Callable[["InstallWorker"], str]


class InstallWorker(CancellableWorker):
    """Run one resource install/download off the GUI thread.

    Args:
        task: Per-tool install step (see :data:`InstallTask` and the task
            builders below). Executed inside :meth:`run`; any exception it
            raises is surfaced as ``result_ready(False, error_text)``.
        parent: Optional parent QObject.
    """

    #: Informational status message emitted during the install.
    status = pyqtSignal(str)
    #: Emitted when the install completes (ok=True) or fails (ok=False).
    #: The second argument is a human-readable message. Distinct from the
    #: inherited ``QThread.finished`` so the latter stays free for release.
    result_ready = pyqtSignal(bool, str)

    def __init__(self, task: InstallTask, parent=None) -> None:
        """Initialise the install worker."""
        super().__init__(parent)
        self._task = task
        #: Qt context the shared ``%1 (%2%)`` progress template resolves under.
        #: Each progress-reporting task builder overwrites this with its own
        #: origin worker context (the fr/zh_cn variants diverge — non-breaking
        #: space / fullwidth parens — between contexts). alass never emits
        #: progress; the ASR model and the language packs do and deliberately
        #: keep this default, since a context of their own would only duplicate
        #: the same template.
        self._progress_ctx = "CudaPackDownloadWorker"

    @property
    def cancel_event(self) -> threading.Event:
        """The worker's cancellation Event, forwarded to the install task."""
        return self._cancel_event

    def _on_progress(self, downloaded: int, total: int, message: str) -> None:
        """Convert ``(downloaded, total, message)`` into a human status line.

        Byte-identical to the pre-collapse progress adapter shared by the CUDA,
        onnxruntime, and Vulkan workers; the indeterminate tool (alass) simply
        never calls it.
        """
        if total > 0:
            pct = min(100, int(downloaded * 100 / total))
            self.status.emit(tr_format(_progress_template(self._progress_ctx), message, str(pct)))
        else:
            self.status.emit(message)

    def run(self) -> None:
        """Execute the task in the background thread.

        Honours a pre-run cancel, runs the task, and forwards its returned
        success message as ``result_ready(True, message)``. Any exception is
        caught and forwarded as ``result_ready(False, error_text)``. A cancel
        that lands during the task suppresses both emits — matching the five
        originals — so the native ``finished`` alone drives handle release.
        """
        self.log_start(
            "InstallWorker",
            task=getattr(self._task, "__name__", type(self._task).__name__),
        )
        if self.check_cancelled():
            return

        try:
            message = self._task(self)
        except Exception as exc:  # noqa: BLE001 — surface every failure to GUI
            self.report_failure(
                exc,
                context="InstallWorker",
                on_error=lambda msg: self.result_ready.emit(False, msg),
            )
            return

        if not self.check_cancelled():
            self.result_ready.emit(True, message)
            log_summary(logger, "InstallWorker done", succeeded=1)


def _progress_template(context: str) -> str:
    """Translated ``%1 (%2%)`` progress template, resolved under *context*.

    The three pre-collapse progress workers each carry their OWN catalog entry
    for this string, and they are NOT byte-identical: French uses a non-breaking
    space (``%1 (%2\xa0%)``) and Simplified Chinese fullwidth parentheses
    (``%1（%2%）``) for the Vulkan variant only. Resolving under the emitting
    tool's origin context (rather than one canonical context) keeps each locale
    rendering its intended variant. The literal-context ``translate`` calls also
    keep all three catalog entries statically extractable by pylupdate6.
    """
    if context == "OnnxPackDownloadWorker":
        return QCoreApplication.translate("OnnxPackDownloadWorker", "%1 (%2%)")
    if context == "VulkanModelDownloadWorker":
        return QCoreApplication.translate("VulkanModelDownloadWorker", "%1 (%2%)")
    if context == "MokuroInstallWorker":
        return QCoreApplication.translate("MokuroInstallWorker", "%1 (%2%)")
    if context == "VideoOcrInstallWorker":
        return QCoreApplication.translate("VideoOcrInstallWorker", "%1 (%2%)")
    return QCoreApplication.translate("CudaPackDownloadWorker", "%1 (%2%)")


def alass_install_task(bin_root: Path) -> InstallTask:
    """Task: download + install the alass binary (indeterminate, no progress)."""

    def _task(worker: InstallWorker) -> str:
        from anki_miner.services.alass_installer import install_alass

        worker.status.emit(QCoreApplication.translate("AlassInstallWorker", "Downloading alass…"))
        install_alass(bin_root, cancel_event=worker.cancel_event)
        return QCoreApplication.translate("AlassInstallWorker", "alass installed.")

    return _task


def _mokuro_status_translations() -> dict[str, str]:
    """Installer phase line → its translation. Raw uv output lines have no entry."""
    from anki_miner.services import mokuro_installer as mi

    return {
        mi.STATUS_DOWNLOADING_UV: QCoreApplication.translate("MokuroInstallWorker", "Downloading uv…"),
        mi.STATUS_PREPARING_PYTHON: tr_format(
            QCoreApplication.translate("MokuroInstallWorker", "Preparing Python %1…"), mi.MOKURO_PYTHON
        ),
        mi.STATUS_INSTALLING_MOKURO: tr_format(
            QCoreApplication.translate("MokuroInstallWorker", "Installing %1…"), mi.MOKURO_REQUIREMENT
        ),
        mi.STATUS_DOWNLOADING_PACKAGES: QCoreApplication.translate(
            "MokuroInstallWorker", "Downloading packages — torch is large, this can take a while…"
        ),
    }


def mokuro_install_task(
    bin_root: Path, uv_root: Path, models_root: Path, recognizer: RecognizerSpec | None, *, reinstall: bool
) -> InstallTask:
    """Task: whatever this language's Manga OCR is missing.

    A reinstall or a missing in-app mokuro runs the full uv install (unchanged, Japanese's
    path); a recogniser language then adds onnxruntime to the venv if it lacks it (a fresh,
    cleared or older venv) and fetches its model. A managed Japanese venv switching
    language therefore downloads ~15 MB + the model, never torch again.

    The installer is Qt-free and reports its phases as fixed strings; they are
    swapped for translations here. uv's own lines pass through verbatim.
    """

    def _task(worker: InstallWorker) -> str:
        from anki_miner.services import mokuro_installer as mi
        from anki_miner.services.ocr import model_installer
        from anki_miner.utils.mokuro_resolver import managed_mokuro_installed

        worker._progress_ctx = "MokuroInstallWorker"
        translated = _mokuro_status_translations()

        def _status(line: str) -> None:
            worker.status.emit(translated.get(line, line))

        progress, cancel_event = worker._on_progress, worker.cancel_event
        if reinstall or not managed_mokuro_installed(uv_root):
            worker.status.emit(QCoreApplication.translate("MokuroInstallWorker", "Installing mokuro…"))
            mi.install_mokuro(bin_root, uv_root, status=_status, progress=progress, cancel_event=cancel_event)
        if recognizer is not None and not mi.onnxruntime_installed(uv_root):
            worker.status.emit(QCoreApplication.translate("MokuroInstallWorker", "Adding the OCR runtime…"))
            mi.add_onnxruntime(bin_root, uv_root, status=_status, progress=progress, cancel_event=cancel_event)
        if recognizer is not None:
            worker.status.emit(QCoreApplication.translate("MokuroInstallWorker", "Downloading the OCR model…"))
            model_installer.install_models(
                models_root, (recognizer.model,), progress=progress, cancel_event=cancel_event
            )
        return QCoreApplication.translate("MokuroInstallWorker", "mokuro installed.")

    return _task


def asr_download_task(model_name: str, models_root: Path) -> InstallTask:
    """Task: download a faster-whisper model (approximate percentage progress)."""

    def _task(worker: InstallWorker) -> str:
        from anki_miner.services.asr import model_manager

        downloading = tr_format(QCoreApplication.translate("AsrModelDownloadWorker", "Downloading %1…"), model_name)

        def _on_progress(downloaded: int, total: int, _message: str) -> None:
            worker._on_progress(downloaded, total, downloading)

        worker.status.emit(downloading)
        model_manager.download(model_name, models_root, cancel_event=worker.cancel_event, progress=_on_progress)
        return tr_format(QCoreApplication.translate("AsrModelDownloadWorker", "%1 downloaded."), model_name)

    return _task


def cuda_pack_task(cuda_libs_root: Path) -> InstallTask:
    """Task: download + install the cuDNN + cuBLAS pack (percentage progress)."""

    def _task(worker: InstallWorker) -> str:
        from anki_miner.services.asr.cuda_pack_installer import install_cuda_pack

        worker._progress_ctx = "CudaPackDownloadWorker"
        worker.status.emit(QCoreApplication.translate("CudaPackDownloadWorker", "Downloading GPU libraries…"))
        install_cuda_pack(cuda_libs_root, progress=worker._on_progress, cancel_event=worker.cancel_event)
        return QCoreApplication.translate("CudaPackDownloadWorker", "GPU libraries installed.")

    return _task


def language_pack_task(code: str, root: Path, display_name: str) -> InstallTask:
    """Task: download + install one language's dependency pack (percentage progress).

    *display_name* is the language's own name (한국어, 中文), and it is what the
    user sees. The installer is GUI-free and prefixes its progress lines with the
    CODE — ``"KO pack (1/2): downloading"`` — so the prefix is swapped here; the
    rest of the line is kept verbatim, because the ``(i/n)`` count is the one
    part only the installer knows.
    """

    def _task(worker: InstallWorker) -> str:
        from anki_miner.services.language_pack_installer import install_language_pack

        code_prefix = code.upper()

        def _on_progress(downloaded: int, total: int, message: str) -> None:
            if message.startswith(f"{code_prefix} "):
                message = display_name + message[len(code_prefix) :]
            worker._on_progress(downloaded, total, message)

        worker.status.emit(
            tr_format(
                QCoreApplication.translate("LanguagePackDownloadWorker", "Downloading the %1 pack…"),
                display_name,
            )
        )
        install_language_pack(code, root, progress=_on_progress, cancelled_check=worker.cancel_event.is_set)
        return tr_format(
            QCoreApplication.translate("LanguagePackDownloadWorker", "%1 pack installed."),
            display_name,
        )

    return _task


def onnx_pack_task(onnx_pack_root: Path) -> InstallTask:
    """Task: download + install the onnxruntime (Silero VAD) pack (percentage progress)."""

    def _task(worker: InstallWorker) -> str:
        from anki_miner.services.asr.onnx_pack_installer import install_onnx_pack

        worker._progress_ctx = "OnnxPackDownloadWorker"
        worker.status.emit(QCoreApplication.translate("OnnxPackDownloadWorker", "Downloading silence-removal library…"))
        install_onnx_pack(onnx_pack_root, progress=worker._on_progress, cancel_event=worker.cancel_event)
        return QCoreApplication.translate("OnnxPackDownloadWorker", "Silence-removal library installed.")

    return _task


def video_ocr_install_task(onnx_pack_root: Path, models_root: Path, specs: tuple[ModelSpec, ...]) -> InstallTask:
    """Task: the onnxruntime pack when onnxruntime is not importable, then the mining language's OCR models."""

    def _task(worker: InstallWorker) -> str:
        from anki_miner.services.asr import onnx_pack_installer
        from anki_miner.services.ocr import model_installer

        worker._progress_ctx = "VideoOcrInstallWorker"
        if not onnx_pack_installer.onnxruntime_importable(onnx_pack_root):
            worker.status.emit(QCoreApplication.translate("VideoOcrInstallWorker", "Downloading the OCR runtime…"))
            onnx_pack_installer.install_onnx_pack(
                onnx_pack_root, progress=worker._on_progress, cancel_event=worker.cancel_event
            )
        worker.status.emit(QCoreApplication.translate("VideoOcrInstallWorker", "Downloading the OCR models…"))
        model_installer.install_models(
            models_root, specs, progress=worker._on_progress, cancel_event=worker.cancel_event
        )
        return QCoreApplication.translate("VideoOcrInstallWorker", "OCR engine installed.")

    return _task


def asr_pack_task(root: Path) -> InstallTask:
    """Task: download + install the ASR engine pack (percentage progress).

    The installer is GUI-free and prefixes its progress lines with the pack
    code — ``"ASR pack (3/11): downloading"`` — so the prefix is swapped for the
    translated engine name here; the ``(i/n)`` count is kept verbatim because
    only the installer knows it.
    """

    def _task(worker: InstallWorker) -> str:
        from anki_miner.services.asr.asr_pack_installer import install_asr_pack

        engine = QCoreApplication.translate("AsrPackDownloadWorker", "Transcription engine")

        def _on_progress(downloaded: int, total: int, message: str) -> None:
            # "ASR pack (3/11): downloading" -> "Transcription engine pack (3/11): downloading"
            if message.startswith("ASR "):
                message = engine + message[len("ASR") :]
            worker._on_progress(downloaded, total, message)

        worker.status.emit(QCoreApplication.translate("AsrPackDownloadWorker", "Downloading the transcription engine…"))
        install_asr_pack(root, progress=_on_progress, cancelled_check=worker.cancel_event.is_set)
        return QCoreApplication.translate("AsrPackDownloadWorker", "Transcription engine installed successfully.")

    return _task


def vulkan_model_task(asr_model: str, asr_models_root: Path) -> InstallTask:
    """Task: download the whisper.cpp ggml model + Silero VAD (percentage progress).

    One action fetches BOTH files the whisper.cpp backend loads off disk. A
    cancel landing between the two installs short-circuits the VAD download; the
    outer :meth:`InstallWorker.run` then suppresses the success emit.
    """

    def _task(worker: InstallWorker) -> str:
        from anki_miner.services.asr.ggml_model_installer import install_ggml_model, install_vad_model

        worker._progress_ctx = "VulkanModelDownloadWorker"
        worker.status.emit(QCoreApplication.translate("VulkanModelDownloadWorker", "Downloading Vulkan model…"))
        install_ggml_model(asr_model, asr_models_root, progress=worker._on_progress, cancel_event=worker.cancel_event)
        if not worker.check_cancelled():
            install_vad_model(asr_models_root, progress=worker._on_progress, cancel_event=worker.cancel_event)
        return QCoreApplication.translate("VulkanModelDownloadWorker", "Vulkan model installed.")

    return _task
