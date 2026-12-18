"""Prepared pairs are optional, bounded and tied to the exact extraction plan."""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import shutil
import subprocess
from pathlib import Path

import pytest

from anki_miner.services import prepared_media as media


def _plan(root: Path, bitrate=192, stream=1, start="1.0001", duration="1"):
    source = root / "episode.mkv"
    binary = root / "ffmpeg"
    for path in (source, binary):
        if not path.exists():
            path.write_bytes(b"initial")
    return media.plan(source, str(binary), stream, "1.50", start, duration, bitrate, "normalize", "48000", "scale")


def _payload(spec, jpg, mp3):
    key = spec["key"]
    return {
        key: {
            "picture": base64.b64encode(jpg).decode(),
            "audio": base64.b64encode(mp3).decode(),
            "sha256": hashlib.sha256(key.encode() + jpg + mp3).hexdigest(),
        }
    }


def test_key_includes_source_binary_and_exact_parameters(tmp_path):
    original = _plan(tmp_path)
    assert original == _plan(tmp_path)
    for change in ({"stream": 2}, {"start": "1.0002"}, {"bitrate": 96}, {"duration": "2"}):
        assert original["key"] != _plan(tmp_path, **change)["key"]
    (tmp_path / "ffmpeg").write_bytes(b"replacement")
    changed = _plan(tmp_path)
    assert original["key"] != changed["key"]
    (tmp_path / "episode.mkv").write_bytes(b"replacement")
    assert changed["key"] != _plan(tmp_path)["key"]


@pytest.mark.parametrize(
    "entry",
    [
        None,
        123,
        {},
        {"picture": "?"},
        {"picture": "A" * 2796205},
        {"picture": "eA==", "audio": "eQ==", "sha256": "invalid"},
    ],
)
def test_reject_before_media_decode(entry, tmp_path, monkeypatch):
    monkeypatch.setattr(media, "_valid", lambda *_: pytest.fail("decoder must not run"))
    spec = _plan(tmp_path)
    assert not media.restore({spec["key"]: entry}, spec, tmp_path / "out.jpg", tmp_path / "out.mp3")
    assert not list(tmp_path.glob("out.*"))


def test_decoder_failure_logs_only_the_error_type(tmp_path, monkeypatch, caplog):
    spec = _plan(tmp_path)
    entries = _payload(spec, b"private image", b"private audio")

    def fail(*args):
        raise ValueError(f"private data from {tmp_path}")

    monkeypatch.setattr(media, "_valid", fail)
    with caplog.at_level(logging.DEBUG, logger=media.__name__):
        assert not media.restore(entries, spec, tmp_path / "out.jpg", tmp_path / "out.mp3")
    assert "ValueError" in caplog.text
    assert "private" not in caplog.text and str(tmp_path) not in caplog.text
    assert not list(tmp_path.glob("out.*"))


@pytest.mark.parametrize("bitrate", [96, 192])
def test_real_pair_and_misses(tmp_path, bitrate):
    from PIL import Image

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("requires FFmpeg with libmp3lame")
    spec = _plan(tmp_path, bitrate)
    track = tmp_path / "test.mp3"
    subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=1",
            "-acodec",
            "libmp3lame",
            "-b:a",
            f"{bitrate}k",
            "-ar",
            "48000",
            "-ac",
            "1",
            str(track),
        ],
        timeout=15,
        check=True,
    )
    buf = io.BytesIO()
    Image.new("RGB", (1280, 720)).save(buf, "JPEG")
    jpg, mp3 = buf.getvalue(), track.read_bytes()
    picture, audio = tmp_path / "clip.jpg", tmp_path / "clip.mp3"
    for wrong in (_plan(tmp_path, 288 - bitrate), _plan(tmp_path, bitrate, duration="2")):
        assert not media.restore(_payload(wrong, jpg, mp3), wrong, picture, audio)
    for image, sound in ((jpg[:-2], mp3), (jpg, mp3[:-1]), (jpg, b"wrong")):
        assert not media.restore(_payload(spec, image, sound), spec, picture, audio)
    small = io.BytesIO()
    Image.new("RGB", (960, 720)).save(small, "JPEG")
    assert not media._valid(small.getvalue(), mp3, spec)
    assert not media._valid(jpg, mp3.replace(b"Lavc", b"Test"), spec)
    assert media._valid(jpg, mp3, dict(spec, duration="1.023"))
    assert not media._valid(jpg, mp3, dict(spec, duration="1.025"))
    entries = _payload(spec, jpg, mp3)
    occupied = tmp_path / "taken.mp3"
    occupied.write_bytes(b"keep")
    assert not media.restore(entries, spec, picture, occupied)
    assert occupied.read_bytes() == b"keep" and not picture.exists()
    assert not media.restore(entries, _plan(tmp_path, bitrate, stream=2), picture, audio)
    assert not picture.exists() and not audio.exists()
    assert media.restore(entries, spec, picture, audio)
    assert (picture.read_bytes(), audio.read_bytes()) == (jpg, mp3)
    (tmp_path / "episode.mkv").write_bytes(b"updated video")
    assert not media.restore(entries, spec, tmp_path / "other.jpg", tmp_path / "other.mp3")
    assert not list(tmp_path.glob("other.*"))
