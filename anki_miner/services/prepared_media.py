"""Exact video window identity for callers supplying prepared media."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import shutil
from collections.abc import Mapping
from pathlib import Path

logger = logging.getLogger(__name__)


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


def _decode(value: object) -> bytes:
    if not isinstance(value, str) or len(value) > 2796204:
        raise ValueError("Invalid payload")
    data = base64.b64decode(value, validate=True)
    if not 0 < len(data) <= 2097152:
        raise ValueError("Invalid media size")
    return data


def _valid(picture: bytes, audio: bytes, spec: Mapping[str, object]) -> bool:
    from mutagen.mp3 import MP3
    from PIL import Image

    if not picture.startswith(b"\xff\xd8") or not picture.endswith(b"\xff\xd9"):
        return False
    with Image.open(io.BytesIO(picture), formats=["JPEG"]) as frame:
        if frame.size != (1280, 720):
            return False
        frame.load()
    # Mutagen can report encoded duration including the encoder delay and
    # padding. Use the FFmpeg CBR Info/Lavc frame's gapless sample count.
    pos = audio.find(b"Info\x00\x00\x00\x0f", 21, 4096)
    if pos < 0 or audio[pos + 120 : pos + 124] != b"Lavc":
        return False
    frames = int.from_bytes(audio[pos + 8 : pos + 12], "big")
    size = int.from_bytes(audio[pos + 12 : pos + 16], "big")
    delay_pad = int.from_bytes(audio[pos + 141 : pos + 144], "big")
    samples = frames * 1152 - (delay_pad >> 12) - (delay_pad & 4095)
    if size != len(audio) - (pos - 21) or size != (frames + 1) * int(str(spec["bitrate"])) * 3:
        return False
    info = MP3(io.BytesIO(audio)).info
    return bool(
        info is not None
        and info.bitrate == int(str(spec["bitrate"])) * 1000
        and info.sample_rate == 48000
        and info.channels == 1
        and abs(samples / 48000 - float(str(spec["duration"]))) <= 0.024
    )


def restore(entries: Mapping[str, object], spec: Mapping[str, object], image_path: Path, audio_path: Path) -> bool:
    """Untrusted optional input. Only ever write the ordinary extractor's own paths."""
    key = str(spec["key"])
    entry = entries.get(key)
    if not isinstance(entry, dict):
        return False
    try:
        picture = _decode(entry.get("picture"))
        audio = _decode(entry.get("audio"))
        if hashlib.sha256(key.encode("ascii") + picture + audio).hexdigest() != entry.get("sha256"):
            return False
        if not _valid(picture, audio, spec):
            return False
        for field in ("source_stamp", "ffmpeg_stamp"):
            stamp = spec[field]
            if not isinstance(stamp, list) or _stamp(Path(stamp[0])) != stamp:
                return False
        # The worker publishes neither file until it returns. Roll back only
        # the paths we created, leaving any pre-existing file alone.
        created: list[Path] = []
        try:
            for path, content in ((image_path, picture), (audio_path, audio)):
                with path.open("xb") as output:
                    created.append(path)
                    output.write(content)
        except OSError:
            for path in created:
                path.unlink(missing_ok=True)
            return False
        return True
    except Exception as exc:
        # Format-specific exceptions may include the payload or private paths.
        logger.debug("Prepared media unavailable (%s). Using ordinary extraction.", type(exc).__name__)
        return False
