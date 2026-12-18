"""Opt-in short video cuts. No persistent state, media cache or background workers."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from anki_miner.models import MediaData
from anki_miner.utils.ffmpeg_resolver import resolve_ffprobe
from anki_miner.utils.process_supervisor import SupervisedState, run_supervised

if TYPE_CHECKING:
    from anki_miner.services.media_extractor import MediaExtractorService, _FfmpegProcRegistry

logger = logging.getLogger(__name__)
_MODES = {"pair"}


def _local(path: Path) -> bool:
    """Only enable on the tested disk type. Reject mapped drives and UNC targets."""
    if sys.platform != "win32" or not path.is_absolute() or path.drive.startswith("\\\\"):
        return False
    import ctypes

    try:
        root = path.resolve(strict=True).anchor
        return len(root) == 3 and ctypes.windll.kernel32.GetDriveTypeW(root) == 3
    except (AttributeError, OSError, RuntimeError, ValueError):
        return False


def _stamp(path: Path) -> tuple[int, ...]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _supported(probe: str, source: Path) -> bool:
    """Do not replace FFmpeg's automatic video selection on ambiguous sources."""
    result = run_supervised(
        [
            probe,
            "-v",
            "error",
            "-select_streams",
            "v",
            "-show_entries",
            "format=format_name,start_time:stream=codec_name,pix_fmt,field_order,start_time,time_base,width,height:stream_side_data=side_data_type",
            "-of",
            "json",
            str(source),
        ],
        timeout_s=1,
        op="ffprobe-video-batch",
    )
    if result.state is not SupervisedState.COMPLETED or result.returncode != 0 or result.stderr:
        return False
    data = json.loads(result.stdout)
    streams = data["streams"]
    if len(streams) != 1:
        return False
    video = streams[0]
    return (
        data["format"]["format_name"] == "matroska,webm"
        and data["format"]["start_time"] == video["start_time"] == "0.000000"
        and video["time_base"] == "1/1000"
        and video["codec_name"] == "h264"
        and video["pix_fmt"] == "yuv420p"
        and video["field_order"] == "progressive"
        and 0 < video["width"] <= 1920
        and 0 < video["height"] <= 1080
        and not video.get("side_data_list")
    )


@dataclass(frozen=True)
class Cut:
    frame: float
    start: float
    duration: float
    picture: Path
    clip: Path


def _bounded_audio(options: list[str]) -> list[str]:
    """Split large loudnorm flushes after the fades. Never pad the final block."""
    if "-af" in options and "-acodec" in options and options[options.index("-acodec") + 1] == "libmp3lame":
        chain = options.index("-af") + 1
        if options[chain].startswith("loudnorm="):
            options[chain] += ",asetnsamples=n=8192:p=0"
    return options


def _command(picture: list[str], sounds: list[list[str]]) -> list[str]:
    """One process, independent input seeks. Keep the track, chapters and output options."""
    vi = picture.index("-i") + 2
    inputs = picture[:vi]
    inputs[1:1] = ["-xerror", "-filter_threads", "1"]
    outputs = ["-map", "0:v:0", *picture[vi:]]
    for number, sound in enumerate(sounds, 1):
        ai = sound.index("-i") + 2
        if (
            sound[:3] != [picture[0], "-y", "-ss"]
            or sound[ai - 1] != picture[vi - 1]
            or sound[ai] != "-map"
            or not sound[ai + 1].startswith("0:")
            or not sound[ai + 1][2:].isdecimal()
        ):
            raise ValueError("unresolved audio stream or mismatched source")
        inputs.extend(["-threads", "1", *sound[2:ai]])
        outputs.extend(
            ["-map", str(number) + sound[ai + 1][1:], "-map_chapters", str(number), *_bounded_audio(sound[ai + 2 :])]
        )
    return inputs + outputs


class Batch:
    """One validated source per invocation. Ordinary extraction owns every miss."""

    def __init__(
        self,
        service: MediaExtractorService,
        source: Path,
        track: int | None,
        registry: _FfmpegProcRegistry,
        threads: int | None,
        mode: str,
    ):
        self.service = service
        self.source = source
        self.track = track
        self.registry = registry
        self.threads = min(threads or 3, 3)
        self.mode = mode
        self._lock = threading.Lock()
        self._disabled = threading.Event()
        self._identity: tuple[int, ...] | None = None

    def _ready(self) -> bool:
        # Workers for this batch alone share the bounded probe. No global locks.
        with self._lock:
            if self._disabled.is_set() or self.registry.cancelled:
                return False
            if self._identity is None:
                identity = _stamp(self.source)
                if not _supported(resolve_ffprobe(self.service.config), self.source):
                    logger.info("Source did not pass the batch video probe. Using ordinary extraction.")
                    self._disabled.set()
                    return False
                self._identity = identity
            return self._identity == _stamp(self.source)

    def take(self, cut: Cut) -> MediaData | None:
        if not 0 < cut.duration <= 30:
            return None
        try:
            if not self._ready():
                return None
            with tempfile.TemporaryDirectory(dir=cut.picture.parent) as tmp:
                folder = Path(tmp)
                if self._encode([cut], folder):
                    return MediaData(
                        screenshot_path=cut.picture,
                        audio_path=cut.clip,
                        screenshot_filename=cut.picture.name,
                        audio_filename=cut.clip.name,
                    )
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            subprocess.SubprocessError,
        ) as exc:
            logger.info("Batch video unavailable (%s). Using ordinary extraction.", type(exc).__name__)
        self._disabled.set()
        return None

    def _encode(self, cuts: list[Cut], folder: Path) -> bool:
        first = cuts[0]
        frame = folder / "1.jpg"
        picture = self.service._still_command(self.source, first.frame, frame, self.threads)
        sounds = []
        staged = []
        for number, cut in enumerate(cuts, 1):
            clip = folder / f"{number}{cut.clip.suffix}"
            sound = self.service._audio_command(self.source, cut.start, cut.duration, clip, self.track)
            if sound is None:
                return False
            sounds.append(sound)
            staged.extend([(folder / f"{number}.jpg", cut.picture), (clip, cut.clip)])
        cmd = _command(picture, sounds)
        if self.registry.cancelled or not self.service._run_ffmpeg(
            cmd, "Paired media", timeout=30, proc_registry=self.registry
        ):
            return False
        if not all(0 < path.stat().st_size <= 2 * 1024 * 1024 for path, _ in staged):
            return False
        if self.registry.cancelled or _stamp(self.source) != self._identity:
            return False
        for path, destination in staged:
            path.replace(destination)
        return True


def create(
    service: MediaExtractorService, source: Path, track: int | None, registry: _FfmpegProcRegistry, threads: int | None
) -> Batch | None:
    mode = os.environ.get("ANKI_MINER_VIDEO_BATCH", "")
    if mode not in _MODES or source.suffix.lower() != ".mkv" or not _local(source):
        return None
    return Batch(service, source, track, registry, threads, mode)
