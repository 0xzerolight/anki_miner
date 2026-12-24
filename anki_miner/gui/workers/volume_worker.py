"""Worker threads for the Volume tool (Utilities → Volume)."""

import logging

from PyQt6.QtCore import pyqtSignal

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.workers.base_worker import CancellableWorker
from anki_miner.services.anki_service import AnkiService
from anki_miner.services.audio_leveler import VolumePlan, VolumeResult, apply_volume, scan_volume
from anki_miner.utils.logging_ext import log_summary

logger = logging.getLogger(__name__)


class VolumeScanWorker(CancellableWorker):
    """Runs ``scan_volume`` off the GUI thread. Read-only; a cancelled scan emits nothing."""

    progress = pyqtSignal(int, int)  # (clips measured, total clips)
    result_ready = pyqtSignal(object)  # VolumePlan

    def __init__(self, config: AnkiMinerConfig, deck: str | None, parent=None) -> None:
        super().__init__(parent)
        self.config = config
        self.deck = deck

    def run(self) -> None:
        self.log_start("VolumeScanWorker", deck=self.deck, note_type=self.config.anki_note_type)
        try:
            plan = scan_volume(
                AnkiService(self.config),
                self.config,
                self.deck,
                progress=self.progress.emit,
                is_cancelled=self.check_cancelled,
            )
            if not self.check_cancelled():
                log_summary(logger, "VolumeScanWorker done", clips=plan.clips, changes=len(plan.changes))
                self.result_ready.emit(plan)
        except Exception as e:  # noqa: BLE001 — surface every failure to the GUI
            self.report_failure(
                e,
                context="VolumeScanWorker",
                on_error=lambda msg: self.error.emit(f"Volume scan failed: {msg}"),
            )


class VolumeApplyWorker(CancellableWorker):
    """Runs ``apply_volume`` off the GUI thread.

    Cancelling is honoured between rounds of clips and during one; the clips
    already replaced stay replaced, and the partial result is always delivered.
    """

    progress = pyqtSignal(int, int)  # (clips processed, total clips)
    result_ready = pyqtSignal(object)  # VolumeResult
    cancelled = pyqtSignal()

    def __init__(self, config: AnkiMinerConfig, plan: VolumePlan, parent=None) -> None:
        super().__init__(parent)
        self.config = config
        self.plan = plan

    def run(self) -> None:
        self.log_start("VolumeApplyWorker", clips=len(self.plan.changes), deck=self.plan.deck)
        try:
            if self.check_cancelled():
                self.result_ready.emit(VolumeResult(0, 0, ()))
                self.cancelled.emit()
                return
            result = apply_volume(
                AnkiService(self.config),
                self.config,
                self.plan,
                progress=self.progress.emit,
                is_cancelled=self.check_cancelled,
            )
            self.result_ready.emit(result)
            if self.check_cancelled():
                self.cancelled.emit()
            else:
                log_summary(
                    logger,
                    "VolumeApplyWorker done",
                    replaced=result.replaced,
                    stale=result.stale,
                    failed=len(result.failed),
                )
        except Exception as e:  # noqa: BLE001 — surface every failure to the GUI
            self.report_failure(
                e,
                context="VolumeApplyWorker",
                on_error=lambda msg: self.error.emit(f"Volume apply failed: {msg}"),
                on_cancelled=self.cancelled.emit,
            )
