"""Exact video window identity for callers supplying prepared media."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path


def _stamp(path: Path) -> list[str | int]:
    info = path.stat()
    return [
        os.path.normcase(os.path.realpath(path)),
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    ]


def plan(
    source: Path,
    ffmpeg: str,
    stream: int,
    picture: str,
    start: str,
    duration: str,
    bitrate: int,
    audio_filter: str,
    sample_rate: str,
    video_filter: str,
) -> dict[str, object] | None:
    binary = shutil.which(ffmpeg) if not os.path.isabs(ffmpeg) else ffmpeg
    if not binary:
        return None
    result: dict[str, object] = {
        "v": 1,
        "source_stamp": _stamp(source),
        "ffmpeg_stamp": _stamp(Path(binary)),
        "picture": picture,
        "start": start,
        "duration": duration,
        "stream": stream,
        "video_filter": video_filter,
        "quality": 2,
        "image": "mjpeg",
        "audio_filter": audio_filter,
        "bitrate": bitrate,
        "rate": sample_rate,
        "channels": 1,
        "codec": "libmp3lame",
    }
    result["key"] = hashlib.sha256(json.dumps(result, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return result
