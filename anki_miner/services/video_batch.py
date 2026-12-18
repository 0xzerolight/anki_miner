"""Opt-in short video cuts. No persistent state, media cache or background workers."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

from anki_miner.models import MediaData
from anki_miner.services.video_seeks import seek_starts
from anki_miner.utils.ffmpeg_resolver import resolve_ffprobe
from anki_miner.utils.process_supervisor import SupervisedState, run_supervised

if TYPE_CHECKING:
    from anki_miner.services.media_extractor import MediaExtractorService, _FfmpegProcRegistry

logger = logging.getLogger(__name__)
_MODES = {"pair", "shared", "dxva2"}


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


@dataclass
class _Group:
    cuts: list[Cut]
    lock: threading.Lock = field(default_factory=threading.Lock)
    done: bool | None = None


def _groups(source: Path, probe: str, cuts: list[Cut]) -> dict[Cut, _Group]:
    # A fractional millisecond may land on another frame. Never round it.
    by_time: dict[int, Cut] = {}
    for cut in cuts:
        if 0 <= cut.frame < 86400 and 0 < cut.duration <= 10:
            exact = Decimal(str(cut.frame)) * 1000
            if exact == int(exact):
                by_time[int(exact)] = cut
    starts = seek_starts(source, probe, sorted(by_time))
    result: dict[Cut, _Group] = {}
    active: list[int] = []
    for ms, packet in starts.items():
        if not active or starts[active[0]] != packet or ms - active[0] > 10000 or len(active) == 4:
            active = [ms]
            group = _Group([by_time[ms]])
        elif ms - active[-1] >= 80:
            active.append(ms)
            group.cuts.append(by_time[ms])
            result[group.cuts[0]] = result[group.cuts[-1]] = group
    return result


def _select(picture: list[str], cuts: list[Cut], folder: Path) -> None:
    # After accurate seeking, pts is relative to the first requested time.
    offsets = [round((cut.frame - cuts[0].frame) * 1000) for cut in cuts[1:]]
    terms = ["isnan(prev_pts)"] + [f"gte(pts,{t})*lt(prev_pts,{t})" for t in offsets]
    vf = picture.index("-vf") + 1
    # The input stream uses millisecond ticks, but FFmpeg may negotiate a
    # different time base between filters. Set it explicitly before select.
    picture[vf] = "settb=1/1000,select='" + "+".join(terms) + "'," + picture[vf]
    picture[picture.index("-frames:v") + 1] = str(len(cuts))
    pos = picture.index("-i")
    picture[pos:pos] = ["-t", f"{(offsets[-1] + 500) / 1000:.3f}"]
    picture[-1:] = ["-fps_mode", "passthrough", str(folder / "%d.jpg")]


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
        self.threads = 1 if mode == "dxva2" else min(threads or 3, 3)
        self._decoder = threading.Lock() if mode == "dxva2" else None
        self.mode = mode
        self._lock = threading.Lock()
        self._pending: list[Cut] = []
        self._groups: dict[Cut, _Group] = {}
        self._disabled = threading.Event()
        self._identity: tuple[int, ...] | None = None

    def prepare(self, cuts: list[Cut]) -> None:
        self._pending = cuts

    def _ready(self) -> bool:
        # Workers for this batch alone share the bounded probe. No global locks.
        with self._lock:
            if self.registry.cancelled:
                return False
            if self._identity is None:
                if self._disabled.is_set():
                    return False
                identity = _stamp(self.source)
                if not _supported(resolve_ffprobe(self.service.config), self.source):
                    logger.info("Source did not pass the batch video probe. Using ordinary extraction.")
                    self._disabled.set()
                    return False
                if self._pending and not self.registry.cancelled:
                    self._groups = _groups(self.source, resolve_ffprobe(self.service.config), self._pending)
                self._identity = identity
            return self._identity == _stamp(self.source)

    def take(self, cut: Cut) -> MediaData | None:
        if not 0 < cut.duration <= 30:
            return None
        try:
            if not self._ready():
                return None
            group = self._groups.get(cut) or _Group([cut])
            # Any member can produce the entire group. Nobody waits on a
            # task queued behind them, even in a single-worker executor.
            with group.lock:
                if group.done is None:
                    group.done = False
                    # Limit only hardware encodes, never the fallback pool.
                    with self._decoder if self._decoder is not None else nullcontext():
                        if self._disabled.is_set() or self.registry.cancelled:
                            return None
                        try:
                            with tempfile.TemporaryDirectory(dir=cut.picture.parent) as tmp:
                                group.done = self._encode(group.cuts, Path(tmp))
                        finally:
                            if not group.done:
                                self._disabled.set()
                if group.done and not self.registry.cancelled:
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
        if len(cuts) > 1:
            _select(picture, cuts, folder)
        if self.mode == "dxva2":
            # Require real hardware frames. Drivers unable to deliver them
            # fail the batch attempt and the normal software commands retry.
            picture[1:1] = ["-hwaccel", "dxva2", "-hwaccel_device", "0", "-hwaccel_output_format", "dxva2_vld"]
            vf = picture.index("-vf") + 1
            picture[vf] = "hwdownload,format=nv12,format=yuv420p," + picture[vf]
        cmd = _command(picture, sounds)
        if self.registry.cancelled or not self.service._run_ffmpeg(
            cmd, "Shared media" if len(cuts) > 1 else "Paired media", timeout=30, proc_registry=self.registry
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
