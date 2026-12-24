"""Worker that transcribes video files to SRT subtitles using the ASR engine.

The 5-signal contract and per-file queue loop live in
:class:`~anki_miner.gui.workers.file_queue_worker.FileQueueWorker`; the per-file
transcription pipeline (temp-WAV lifecycle, extract → load → transcribe → write,
and the "no speech" decision) lives in
:func:`~anki_miner.services.asr.subtitle_generation.generate_subtitle_one`. This
worker is the signal adapter: it resolves the output path, runs the skip gate,
calls the service, and maps its structured
:class:`~anki_miner.services.asr.subtitle_generation.SubtitleGenStatus` back to
translated messages.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import pyqtSignal

from anki_miner.gui.workers.file_queue_worker import UNMEASURED, FileQueueWorker
from anki_miner.languages.registry import config_language, get_profile
from anki_miner.services.asr.subtitle_generation import (
    SubtitleGenResult,
    SubtitleGenStatus,
    generate_subtitle_one,
)
from anki_miner.utils.file_pairing import resolve_output_path
from anki_miner.utils.i18n import tr_format

if TYPE_CHECKING:
    from anki_miner.services.asr.transcriber import Ct2ModelSession

logger = logging.getLogger(__name__)


class SubtitleGenWorker(FileQueueWorker):
    """Transcribe a list of video files to SRT subtitle files.

    Per file:
    1. Emits ``file_started(idx)``.
    2. If ``<stem>.srt`` already exists and *overwrite* is False — emits
       ``file_skipped(idx, existing_path, reason)`` and continues.
    3. Delegates to
       :func:`~anki_miner.services.asr.subtitle_generation.generate_subtitle_one`,
       which extracts audio, transcribes, and writes the SRT (progress forwarded
       via ``file_progress``).
    4. Maps the returned
       :class:`~anki_miner.services.asr.subtitle_generation.SubtitleGenStatus` to a
       translated ``file_finished`` message.

    Cancel is honored between files and propagated into the extractor /
    transcriber via ``self._cancel_event``.

    After the loop, ``queue_finished()`` is emitted unconditionally.

    Args:
        config: Frozen :class:`~anki_miner.config.AnkiMinerConfig` instance.
        video_files: Ordered list of paths to video files to transcribe.
        output_dir: When given, SRT files are written here instead of next to
            each source video.
        overwrite: When ``True``, existing SRT files are re-generated.
        extractor: Optional :class:`~anki_miner.services.media_extractor.MediaExtractorService`
            instance; one is created from *config* if omitted.
        parent: Optional parent QObject.
    """

    #: The graphics card could not be used, so the run transcribes on the processor (at most once per run).
    gpu_fallback = pyqtSignal()

    def __init__(
        self,
        config,
        video_files: list[Path],
        *,
        output_dir: Path | None = None,
        overwrite: bool = False,
        extractor=None,
        parent=None,
    ) -> None:
        """Initialise the worker."""
        super().__init__(parent)
        self._config = config
        self._video_files = list(video_files)
        self._output_dir = output_dir
        self._overwrite = overwrite

        if extractor is None:
            from anki_miner.services.media_extractor import MediaExtractorService

            self._extractor = MediaExtractorService(config)
        else:
            self._extractor = extractor
        self._ct2_model_session: Ct2ModelSession | None = None

    def _process_queue(self) -> None:
        from anki_miner.services.asr.transcriber import Ct2ModelSession

        session = Ct2ModelSession(on_gpu_fallback=self.gpu_fallback.emit)
        self._ct2_model_session = session
        try:
            super()._process_queue()
        finally:
            self._ct2_model_session = None
            session.release()

    def _queue_items(self) -> list[Path]:
        return self._video_files

    def _process_item(self, idx: int, video_path: Path) -> None:
        # Determine output SRT path, resolved against existing on-disk files
        # so a re-generate overwrites a visually-identical (NFC/NFD- or
        # case-variant) subtitle in place instead of spawning a Windows
        # duplicate. See resolve_output_path.
        out_dir = self._output_dir if self._output_dir is not None else video_path.parent
        out_srt = resolve_output_path(out_dir, video_path.stem + ".srt")

        # Skip-if-exists logic.
        if out_srt.exists() and not self._overwrite:
            logger.debug("subtitle_gen_worker: skipped %s (exists)", out_srt)
            msg = self.tr("already exists")
            self.file_progress.emit(idx, 100, msg)
            self.file_skipped.emit(idx, out_srt, msg)
            return

        self._process_file(idx, video_path, out_srt)

    def _process_file(self, idx: int, video_path: Path, out_srt: Path) -> None:
        """Run :func:`generate_subtitle_one` for one file; never raises (errors forwarded)."""

        def _on_extract_start() -> None:
            self.file_progress.emit(idx, UNMEASURED, tr_format(self.tr("Extracting audio: %1"), video_path.name))

        def _on_transcribe_start() -> None:
            # Extraction and the WAV load are done here; the silence mask, model
            # construction and the first decode window come next and can run for
            # minutes with no segment to report. Without this line the
            # "Extracting audio" message stays up through all of it, and a stall
            # in the transcriber reads as an ffmpeg problem.
            self.file_progress.emit(idx, 0, tr_format(self.tr("Transcribing: %1%"), 0))

        def _transcribe_progress(fraction: float) -> None:
            pct = min(int(fraction * 100), 100)
            self.file_progress.emit(idx, pct, tr_format(self.tr("Transcribing: %1%"), pct))

        try:
            result = generate_subtitle_one(
                self._config,
                self._extractor,
                video_path,
                out_srt,
                on_extract_start=_on_extract_start,
                on_transcribe_start=_on_transcribe_start,
                transcribe_progress_cb=_transcribe_progress,
                cancel_event=self._cancel_event,
                ct2_model_session=self._ct2_model_session,
                language=get_profile(config_language(self._config)).asr_language,
            )
        except Exception as exc:  # noqa: BLE001 — per-file isolation
            logger.exception("subtitle_gen_worker: error on %s", video_path)
            if not self.is_cancelled:
                self.file_finished.emit(idx, None, str(exc))
            return

        self._emit_result(idx, video_path, result)

    def _emit_result(self, idx: int, video_path: Path, result: SubtitleGenResult) -> None:
        """Map a :class:`SubtitleGenResult` status code to translated worker signals."""
        name = video_path.name
        status = result.status
        self.item_status = status

        if status is SubtitleGenStatus.SUCCESS:
            # Force 100% on success.
            self.file_progress.emit(idx, 100, self.tr("Done"))
            self.file_finished.emit(idx, result.out_srt, None)
        elif status is SubtitleGenStatus.CANCELLED:
            # Nothing: a cancel is a run-level outcome, and the tab's status
            # label already says "Cancelled". A per-item error string logged an
            # ERROR line, which raises "Some files could not be transcribed.",
            # and counted the file as failed.
            pass
        elif status is SubtitleGenStatus.NO_SPEECH:
            # A skip, not a failure: extraction, the WAV load and transcription
            # all succeeded — the track was silent or music-only. The base
            # prints the file name itself, so the reason must not repeat it.
            self.file_skipped.emit(idx, video_path, self.tr("no speech detected"))
        elif status is SubtitleGenStatus.NO_AUDIO:
            self.file_finished.emit(idx, None, tr_format(self.tr("%1 has no audio track."), name))
        elif status is SubtitleGenStatus.EXTRACTION_FAILED:
            self.file_finished.emit(idx, None, tr_format(self.tr("Audio extraction failed for %1"), name))
