"""A by-path media chunk gets time to finish (perf audit R3-02).

Anki stores each file of a by-path ``multi`` before it answers, and the current
AnkiConnect lists the whole media folder per file, so a 50-file chunk can take
well over 30 s on a big collection. Under a flat 30 s timeout that read as
"Anki cannot read the path", and every file went again inline.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
import requests

from anki_miner.exceptions import AnkiConnectionError
from anki_miner.services import anki_media_store
from anki_miner.services.anki_media_store import AnkiMediaStore


def _files(tmp_path: Path, count: int) -> dict[str, Path]:
    files = {}
    for i in range(count):
        path = tmp_path / f"clip_{i}.mp3"
        path.write_bytes(f"audio-{i}".encode())
        files[path.name] = path
    return files


class _SlowAnki:
    """A ``post_multi`` stand-in: Anki takes ``seconds_per_file`` per stored file.

    A request whose timeout is shorter than that fails the way requests does
    (a read timeout), else every action succeeds under the name it was sent.
    """

    def __init__(self, seconds_per_file: float) -> None:
        self.seconds_per_file = seconds_per_file
        self.calls: list[tuple[str, int, int]] = []

    def __call__(self, url: str, actions: list[dict], timeout: int = 30) -> list:
        kind = "path" if all("path" in a["params"] for a in actions) else "data"
        self.calls.append((kind, len(actions), timeout))
        if self.seconds_per_file * len(actions) > timeout:
            raise AnkiConnectionError("timed out") from requests.exceptions.ReadTimeout()
        return [{"result": a["params"]["filename"], "error": None} for a in actions]


@pytest.mark.parametrize(("files", "timeout"), [(1, 32), (10, 50), (50, 130)])
def test_a_by_path_chunk_waits_two_seconds_a_file_on_top_of_thirty(test_config, tmp_path, files, timeout):
    anki = _SlowAnki(0.0)
    with patch.object(anki_media_store, "post_multi", anki):
        stored = AnkiMediaStore(test_config).store_files(_files(tmp_path, files))

    assert len(stored) == files
    assert anki.calls == [("path", files, timeout)]


def test_the_by_path_timeout_is_capped(test_config, tmp_path, monkeypatch):
    monkeypatch.setattr(anki_media_store, "_MEDIA_BATCH_CHUNK", 200)
    anki = _SlowAnki(0.0)
    with patch.object(anki_media_store, "post_multi", anki):
        AnkiMediaStore(test_config).store_files(_files(tmp_path, 200))

    assert anki.calls == [("path", 200, 300)]


def test_a_slow_anki_stores_each_file_once_with_no_inline_pass(test_config, tmp_path, caplog):
    """0.7 s a file: a 50-file chunk takes 35 s, past the old flat 30 s timeout."""
    anki = _SlowAnki(0.7)
    with patch.object(anki_media_store, "post_multi", anki):
        stored = AnkiMediaStore(test_config).store_files(_files(tmp_path, 120))

    assert len(stored) == 120
    assert anki.calls == [("path", 50, 130), ("path", 50, 130), ("path", 20, 70)]
    assert "uploading inline" not in caplog.text


def test_inline_chunks_keep_thirty_seconds_and_a_failed_by_path_chunk_still_goes_inline(test_config, tmp_path):
    """Anki outlives even the scaled timeout (20 s a file): today's inline fallback is unchanged."""
    anki = _SlowAnki(20.0)

    def post_multi(url, actions, timeout=30):
        if all("path" in a["params"] for a in actions):
            return anki(url, actions, timeout)
        anki.calls.append(("data", len(actions), timeout))
        return [{"result": a["params"]["filename"], "error": None} for a in actions]

    with patch.object(anki_media_store, "post_multi", post_multi):
        stored = AnkiMediaStore(test_config).store_files(_files(tmp_path, 2))

    assert anki.calls == [("path", 2, 34), ("data", 2, 30)]
    assert len(stored) == 2


def test_a_sub_result_error_still_goes_inline(test_config, tmp_path):
    calls: list[tuple[str, int]] = []

    def post_multi(url, actions, timeout=30):
        by_path = all("path" in a["params"] for a in actions)
        calls.append(("path" if by_path else "data", timeout))
        if by_path:
            return [{"result": None, "error": "No such file or directory"} for _ in actions]
        return [{"result": a["params"]["filename"], "error": None} for a in actions]

    with patch.object(anki_media_store, "post_multi", post_multi):
        stored = AnkiMediaStore(test_config).store_files(_files(tmp_path, 3))

    assert len(stored) == 3
    assert calls == [("path", 36), ("data", 30)]
