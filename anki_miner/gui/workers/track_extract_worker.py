"""Worker for Utilities → Tracks: save the ticked tracks of each video.

Each video is probed again (a folder's episodes need not share a layout), its
ticked positions are matched, and every track is one ffmpeg copy through
:class:`~anki_miner.services.track_extractor.TrackExtractorService`. Every
track gets its own ``file_note`` line, so a run over a season says exactly
which episode lacked which track.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from PyQt6.QtCore import pyqtSignal

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import FfmpegNotFoundError
from anki_miner.gui.workers.file_queue_worker import FileQueueWorker
from anki_miner.services.track_extractor import (
    ExtractStatus,
    PlannedTrack,
    TrackExtractorService,
    TrackRef,
    destination_family,
    plan_outputs,
    same_language,
)
from anki_miner.utils.i18n import tr_format


class TrackExtractWorker(FileQueueWorker):
    """Save each video's ticked tracks; one ``file_note`` per track."""

    #: (idx, message): one line per track, saved, skipped or missing.
    file_note = pyqtSignal(int, str)
    #: ffmpeg cannot start: every remaining video would fail the same way.
    _FATAL_QUEUE_EXCEPTIONS = (FfmpegNotFoundError,)
    #: Four videos at once (owner ruling 2026-11-29). Videos whose tracks can
    #: land under one name share a chain: see :meth:`_item_chain_key`.
    _MAX_PARALLEL_ITEMS = 4

    def __init__(
        self,
        config: AnkiMinerConfig,
        videos: Sequence[Path],
        ticked: Sequence[TrackRef],
        *,
        output_dir: Path | None = None,
        overwrite: bool = False,
        expected_languages: Mapping[TrackRef, str | None] | None = None,
        service: TrackExtractorService | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._videos = list(videos)
        self._ticked = tuple(ticked)
        self._output_dir = output_dir
        self._overwrite = overwrite
        #: The language each ticked track had in the listed video. A folder of
        #: mixed releases can reorder tracks, so position N may hold another
        #: language further in; that is saved (positions are the rule) but said.
        self._expected_languages = dict(expected_languages or {})
        self._service = service or TrackExtractorService(config)
        #: Destinations this run wrote: EP01.mkv and EP01.mp4 in one folder must not overwrite each other.
        #: Shared by the pool threads; a set's add and ``in`` are atomic, and the
        #: chain key keeps every video that could claim one name in one chain.
        self._claimed: set[Path] = set()

    def _queue_items(self) -> list[Path]:
        return self._videos

    def _item_chain_key(self, idx: int, video: Path) -> tuple[str, str]:
        """Videos whose tracks can be saved under one name run one after another, in queue order.

        So the "already saved from another video in this run" skip still keeps
        the first video's track, as it does one video at a time.
        """
        return str((self._output_dir or video.parent).resolve()), destination_family(video.stem)

    def _label(self, ref: TrackRef) -> str:
        if ref.kind == "subtitle":
            return tr_format(self.tr("Subtitle %1"), ref.position + 1)
        return tr_format(self.tr("Audio %1"), ref.position + 1)

    def _process_item(self, idx: int, video: Path) -> None:
        out_dir = self._output_dir or video.parent
        planned, missing = plan_outputs(video, self._service.probe(video), self._ticked, out_dir)
        for ref in missing:
            self._emit(self.file_note, idx, tr_format(self.tr("%1 has no %2 — skipped"), video.name, self._label(ref)))
        saved = 0
        failures: list[str] = []
        for n, plan in enumerate(planned):
            if self.is_cancelled:
                return
            reason = self._skip_reason(video, plan)
            if reason is not None:
                self._emit(self.file_note, idx, reason)
                continue
            language_note = self._language_note(video, plan)
            if language_note is not None:
                self._emit(self.file_note, idx, language_note)
            self._emit(
                self.file_progress, idx, n * 100 // len(planned), tr_format(self.tr("Saving %1"), plan.dest.name)
            )
            result = self._service.extract(video, plan, cancel_event=self._cancel_event)
            if result.status is ExtractStatus.CANCELLED:
                return
            if result.status is ExtractStatus.FAILED:
                failures.append(
                    tr_format(
                        self.tr("%1: %2 could not be saved: %3"), video.name, self._label(plan.ref), result.reason
                    )
                )
                continue
            self._claimed.add(plan.dest.resolve())
            saved += 1
            if result.reason:
                # Saved, but from a damaged source: the track may be missing its end.
                note = tr_format(self.tr("Saved %1, but ffmpeg reported: %2"), plan.dest.name, result.reason)
            else:
                note = tr_format(self.tr("Saved %1"), plan.dest.name)
            self._emit(self.file_note, idx, note)
        if failures:
            self._emit(self.file_finished, idx, None, "\n".join(failures))
        elif saved:
            self._emit(self.file_finished, idx, video, None)
        else:
            self._emit(self.file_skipped, idx, video, self.tr("No ticked track was saved"))

    def _language_note(self, video: Path, plan: PlannedTrack) -> str | None:
        """Say so when this video's track carries another language than the listed one."""
        expected = self._expected_languages.get(plan.ref)
        actual = plan.stream.language_tag
        if not expected or not actual or "und" in (expected.lower(), actual.lower()):
            return None
        if same_language(expected, actual):
            return None
        return tr_format(
            self.tr("%1: %2 is tagged %3 here, not %4 as in the listed video"),
            video.name,
            self._label(plan.ref),
            actual,
            expected,
        )

    def _skip_reason(self, video: Path, plan: PlannedTrack) -> str | None:
        """Why this track must not be written, or None to write it."""
        dest = plan.dest
        if not dest.exists():
            return None
        try:
            same_as_source = dest.samefile(video)
        except OSError:
            same_as_source = False
        if same_as_source:
            return tr_format(self.tr("%1 would replace the video itself — skipped"), dest.name)
        if dest.resolve() in self._claimed:
            return tr_format(self.tr("%1 was already saved from another video in this run — skipped"), dest.name)
        if not self._overwrite:
            return tr_format(self.tr("%1 already exists — tick Overwrite to replace it"), dest.name)
        return None
