"""Tests for CondenseWorker — signal sequence, skip/overwrite, per-file error
isolation, cancel, subtitle-source priority, zero-period paths, encoder-missing
queue abort, embedded-sub temp cleanup, and condensed-sidecar writing.

The pure interval-math + subtitle-I/O pipeline (load/shift/filter/build/map) is
exercised for real through tiny on-disk ``.srt``/``.ass`` fixtures; only
``AudioCondenserService`` and the ffprobe/discovery helpers
(``list_subtitle_streams`` / ``find_sibling_subtitle`` / ``resolve_ffprobe``) are
faked. No real ffmpeg or ffprobe is invoked.
"""

from __future__ import annotations

import re
import threading
import unicodedata
from pathlib import Path
from unittest.mock import MagicMock

import pysubs2
import pytest

pytest.importorskip("PyQt6.QtCore")

import anki_miner.services.audio_condenser as ac
from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.workers.condense_worker import (
    CondenseItem,
    CondenseOutputCollisionError,
    CondenseWorker,
    plan_merge_part_paths,
)
from anki_miner.services.audio_condenser import (
    EncoderUnavailableError,
    FfmpegStepFailure,
    FilterUnavailableError,
)
from anki_miner.services.audio_tagger import TrackMetadata
from anki_miner.utils.audio_track_detector import SubtitleStream

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _make_config(tmp_path: Path) -> AnkiMinerConfig:
    return AnkiMinerConfig(media_temp_folder=tmp_path / "temp")


def _write_srt(path: Path, cues: list[tuple[int, int, str]]) -> Path:
    """Write a real .srt file with the given (start_ms, end_ms, text) cues."""
    subs = pysubs2.SSAFile()
    for start, end, text in cues:
        subs.append(pysubs2.SSAEvent(start=start, end=end, text=text))
    subs.save(str(path), format_="srt")
    return path


def _write_all_comment_ass(path: Path) -> Path:
    """Write an .ass file whose every event is a Comment (no dialogue)."""
    subs = pysubs2.SSAFile()
    for i in range(3):
        ev = pysubs2.SSAEvent(start=i * 1000, end=i * 1000 + 500, text=f"c{i}")
        ev.type = "Comment"
        subs.append(ev)
    subs.save(str(path), format_="ass")
    return path


def _sub_stream(*, sub_index: int, codec: str, lang: str | None = "jpn", is_text: bool = True) -> SubtitleStream:
    return SubtitleStream(
        index=sub_index + 1,
        sub_index=sub_index,
        codec_name=codec,
        language_tag=lang,
        title=None,
        is_text=is_text,
    )


class _FakeService:
    """Injected AudioCondenserService stand-in — records calls, writes real files."""

    def __init__(
        self,
        *,
        condense_result: bool = True,
        encoder_error: bool = False,
        filter_error: bool = False,
        cancel_on_condense: bool = False,
        extract_returns: bool = True,
        condense_failure: FfmpegStepFailure | None = None,
        concat_result: bool = True,
        concat_failure: FfmpegStepFailure | None = None,
        missing_encoder_suffix: str | None = None,
    ) -> None:
        self._condense_result = condense_result
        self._missing_encoder_suffix = missing_encoder_suffix
        self.require_encoder_calls: list[Path] = []
        self._condense_failure = condense_failure
        self._concat_result = concat_result
        self._concat_failure = concat_failure
        self._encoder_error = encoder_error
        self._filter_error = filter_error
        self._cancel_on_condense = cancel_on_condense
        self._extract_returns = extract_returns
        self.condense_calls: list[dict] = []
        self.extract_calls: list[dict] = []
        self.concat_calls: list[dict] = []

    def require_encoder(self, out_audio):
        self.require_encoder_calls.append(out_audio)
        if Path(out_audio).suffix == self._missing_encoder_suffix:
            raise EncoderUnavailableError("ffmpeg encoder 'libmp3lame' is unavailable")

    def extract_embedded_subtitle(self, video, stream, out_dir, cancel_event=None):
        self.extract_calls.append({"video": video, "stream": stream, "out_dir": out_dir})
        if not self._extract_returns:
            return None
        out = Path(out_dir) / f"{video.stem}.s{stream.sub_index}.srt"
        _write_srt(out, [(1000, 2000, "embedded line")])
        return out

    def condense(
        self,
        media,
        periods,
        out_audio,
        *,
        audio_track_override=None,
        bitrate_kbps=96,
        uniform_layout=False,
        progress_cb=None,
        cancel_event=None,
    ):
        self.condense_calls.append(
            {
                "media": media,
                "periods": list(periods),
                "out_audio": out_audio,
                "audio_track_override": audio_track_override,
                "bitrate_kbps": bitrate_kbps,
                "uniform_layout": uniform_layout,
            }
        )
        if self._encoder_error:
            raise EncoderUnavailableError("ffmpeg encoder 'libmp3lame' is unavailable")
        if self._filter_error:
            raise FilterUnavailableError("This ffmpeg build's 'aselect' filter does not filter")
        if self._cancel_on_condense and cancel_event is not None:
            cancel_event.set()
            return False, None
        if progress_cb is not None:
            progress_cb(50)
        if self._condense_result:
            Path(out_audio).write_bytes(b"AUDIO")
            return True, None
        return False, self._condense_failure

    def concat(self, parts, out_audio, *, total_ms, bitrate_kbps=96, progress_cb=None, cancel_event=None):
        self.concat_calls.append(
            {"parts": list(parts), "out_audio": out_audio, "total_ms": total_ms, "bitrate_kbps": bitrate_kbps}
        )
        if progress_cb is not None:
            progress_cb(50)
        if self._concat_result:
            Path(out_audio).write_bytes(b"MERGED")
            return True, None
        return False, self._concat_failure


def _make_worker(items, config, *, service=None, **kwargs) -> CondenseWorker:
    return CondenseWorker(config, items, service=service, **kwargs)


def _capture(worker: CondenseWorker) -> dict:
    cap: dict = {
        "started": [],
        "progress": [],
        "finished": [],
        "notes": [],
        "skipped": [],
        "queue_finished": [],
    }
    worker.file_started.connect(lambda idx: cap["started"].append(idx))
    worker.file_progress.connect(lambda idx, pct, msg: cap["progress"].append((idx, pct, msg)))
    worker.file_finished.connect(lambda idx, out, err: cap["finished"].append((idx, out, err)))
    worker.file_note.connect(lambda idx, note: cap["notes"].append((idx, note)))
    worker.file_skipped.connect(lambda idx, out, reason: cap["skipped"].append((idx, out, reason)))
    worker.queue_finished.connect(lambda _outcome: cap["queue_finished"].append(True))
    return cap


@pytest.fixture()
def one_at_a_time(monkeypatch):
    """Pin the one-file-at-a-time loop, for a test about what happens to the *next* file.

    The parallel run's own rules (cancel and fatal stop with files in flight)
    are pinned in ``test_file_queue_worker_parallel.py``.
    """
    monkeypatch.setattr(CondenseWorker, "_MAX_PARALLEL_ITEMS", 1)


def _no_streams(monkeypatch) -> None:
    """Stub embedded-stream discovery so no ffprobe runs and no streams exist."""
    monkeypatch.setattr(ac, "resolve_ffprobe", lambda config: "ffprobe")
    monkeypatch.setattr(ac, "list_subtitle_streams", lambda media, ffprobe: [])


# ---------------------------------------------------------------------------
# Happy path: external sub, success signal sequence
# ---------------------------------------------------------------------------


def test_happy_path_external_sub_signal_sequence(qapp, tmp_path):
    """External sub → started, progress, finished(out_audio, None), queue_finished once."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01_dialogue.srt", [(1000, 2000, "hello"), (5000, 6000, "world")])

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, sub)], config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert cap["started"] == [0]
    assert cap["queue_finished"] == [True]
    idx, out, err = cap["finished"][0]
    assert idx == 0
    assert out == tmp_path / "ep01_condensed.mp3"
    assert err is None
    # Final progress is 100 "Done".
    file_progress = [p for p in cap["progress"] if p[0] == 0]
    assert file_progress[-1][1] == 100
    # Service was called with the built periods (padded 500 default).
    assert len(service.condense_calls) == 1
    assert service.condense_calls[0]["periods"] == [(500, 2500), (4500, 6500)]
    assert service.condense_calls[0]["out_audio"] == tmp_path / "ep01_condensed.mp3"


def test_output_format_and_bitrate_and_track_forwarded(qapp, tmp_path):
    """output_format shapes the filename; bitrate + audio_track_override reach condense."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi")])

    service = _FakeService()
    worker = _make_worker(
        [CondenseItem(media, sub)],
        config,
        service=service,
        output_format="opus",
        bitrate_kbps=128,
        audio_track_override=2,
    )
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert cap["finished"][0][1] == tmp_path / "ep01_condensed.opus"
    call = service.condense_calls[0]
    assert call["bitrate_kbps"] == 128
    assert call["audio_track_override"] == 2


def test_output_dir_used_and_created(qapp, tmp_path):
    """output_dir set: audio written there; the directory is created."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi")])
    out_dir = tmp_path / "out" / "nested"

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, sub)], config, service=service, output_dir=out_dir)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert out_dir.exists()
    assert cap["finished"][0][1] == out_dir / "ep01_condensed.mp3"


def test_near_limit_media_stem_uses_bounded_output_name(qapp, tmp_path):
    config = _make_config(tmp_path)
    media = tmp_path / ("v" * 245 + ".mkv")
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "dialogue.srt", [(1000, 2000, "hi")])

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, sub)], config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    _idx, out, err = cap["finished"][0]
    assert err is None
    assert out is not None
    assert len(out.name.encode("utf-8")) <= 255
    assert out.name.endswith("_condensed.mp3")
    assert out.exists()


@pytest.mark.parametrize("supply_output_paths", [False, True], ids=["worker-planned", "caller-supplied"])
def test_duplicate_output_plan_is_rejected_before_condense_work(qapp, tmp_path, supply_output_paths):
    config = _make_config(tmp_path)
    media_mkv = tmp_path / "episode.mkv"
    media_mp4 = tmp_path / "episode.mp4"
    media_mkv.write_bytes(b"")
    media_mp4.write_bytes(b"")
    sub = _write_srt(tmp_path / "episode.srt", [(1000, 2000, "hi")])
    output = tmp_path / "episode_condensed.mp3"
    kwargs = {"output_paths": [output, output]} if supply_output_paths else {}

    service = _FakeService()
    try:
        worker = _make_worker(
            [CondenseItem(media_mkv, sub), CondenseItem(media_mp4, sub)],
            config,
            service=service,
            **kwargs,
        )
    except ValueError as exc:
        assert type(exc).__name__ == "CondenseOutputCollisionError"
    else:
        worker.run()
        worker.wait(2000)

    assert service.condense_calls == []
    assert not output.exists()


@pytest.mark.parametrize("alias_kind", ["dotdot", "symlink"])
def test_worker_planner_rejects_output_directory_aliases_and_scans_once(qapp, tmp_path, monkeypatch, alias_kind):
    real = tmp_path / "real"
    real.mkdir()
    alias = real / ".." / "real"
    if alias_kind == "symlink":
        alias = tmp_path / "alias"
        try:
            alias.symlink_to(real, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"directory symlinks unavailable: {exc}")

    media_mkv = real / "episode.mkv"
    media_mp4 = real / "episode.mp4"
    media_mkv.write_bytes(b"")
    media_mp4.write_bytes(b"")
    items = [CondenseItem(media_mkv), CondenseItem(alias / media_mp4.name)]
    scans: list[Path] = []
    real_iterdir = Path.iterdir

    def counted_iterdir(path: Path):
        scans.append(path)
        return real_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", counted_iterdir)
    service = _FakeService()

    with pytest.raises(CondenseOutputCollisionError):
        _make_worker(items, _make_config(tmp_path), service=service)

    assert scans == [real.resolve()]
    assert service.condense_calls == []


@pytest.mark.parametrize("alias_kind", ["dotdot", "symlink"])
def test_worker_rejects_caller_supplied_output_directory_aliases(qapp, tmp_path, alias_kind):
    real = tmp_path / "real"
    real.mkdir()
    alias = real / ".." / "real"
    if alias_kind == "symlink":
        alias = tmp_path / "alias"
        try:
            alias.symlink_to(real, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"directory symlinks unavailable: {exc}")

    items = [CondenseItem(tmp_path / "one.mkv"), CondenseItem(tmp_path / "two.mkv")]
    output_paths = [real / "episode_condensed.mp3", alias / "episode_condensed.mp3"]
    service = _FakeService()

    with pytest.raises(CondenseOutputCollisionError):
        _make_worker(
            items,
            _make_config(tmp_path),
            service=service,
            output_paths=output_paths,
        )

    assert service.condense_calls == []


@pytest.mark.parametrize("supply_output_paths", [False, True], ids=["worker-planned", "caller-supplied"])
def test_worker_rejects_clean_nfc_nfd_output_plan(qapp, tmp_path, supply_output_paths):
    decomposing_stem = "が01"
    nfc_stem = unicodedata.normalize("NFC", decomposing_stem)
    nfd_stem = unicodedata.normalize("NFD", decomposing_stem)
    assert nfc_stem.encode("utf-8") != nfd_stem.encode("utf-8")

    items = [
        CondenseItem(tmp_path / f"{nfc_stem}.mkv"),
        CondenseItem(tmp_path / f"{nfd_stem}.mp4"),
    ]
    kwargs = (
        {
            "output_paths": [
                tmp_path / f"{nfc_stem}_condensed.mp3",
                tmp_path / f"{nfd_stem}_condensed.mp3",
            ]
        }
        if supply_output_paths
        else {}
    )
    service = _FakeService()

    with pytest.raises(CondenseOutputCollisionError):
        _make_worker(items, _make_config(tmp_path), service=service, **kwargs)

    assert service.condense_calls == []


@pytest.mark.parametrize("supply_output_paths", [False, True], ids=["worker-planned", "caller-supplied"])
def test_worker_keeps_existing_exact_nfc_nfd_output_twins(qapp, tmp_path, supply_output_paths):
    decomposing_stem = "が01"
    nfc_stem = unicodedata.normalize("NFC", decomposing_stem)
    nfd_stem = unicodedata.normalize("NFD", decomposing_stem)
    assert nfc_stem.encode("utf-8") != nfd_stem.encode("utf-8")
    items = [
        CondenseItem(tmp_path / f"{nfc_stem}.mkv"),
        CondenseItem(tmp_path / f"{nfd_stem}.mp4"),
    ]
    output_paths = [
        tmp_path / f"{nfc_stem}_condensed.mp3",
        tmp_path / f"{nfd_stem}_condensed.mp3",
    ]
    output_paths[0].write_bytes(b"nfc")
    output_paths[1].write_bytes(b"nfd")
    kwargs = {"output_paths": output_paths} if supply_output_paths else {}
    service = _FakeService()

    worker = _make_worker(items, _make_config(tmp_path), service=service, **kwargs)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert sorted(cap["skipped"]) == [
        (0, output_paths[0], "Skipped, exists"),
        (1, output_paths[1], "Skipped, exists"),
    ]
    assert cap["finished"] == []
    assert service.condense_calls == []


# ---------------------------------------------------------------------------
# Skip-if-exists vs overwrite
# ---------------------------------------------------------------------------


def test_skip_if_exists_no_overwrite(qapp, tmp_path):
    """Existing condensed audio → file_skipped, no file_finished, service untouched."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi")])
    existing = tmp_path / "ep01_condensed.mp3"
    existing.write_bytes(b"OLD")

    service = _FakeService()
    worker = _make_worker([CondenseItem(media)], config, service=service, overwrite=False)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert cap["skipped"] == [(0, existing, "Skipped, exists")]
    assert cap["finished"] == []
    assert cap["queue_finished"] == [True]
    assert service.condense_calls == []
    assert any("Skipped" in p[2] for p in cap["progress"] if p[0] == 0 and p[1] == 100)


def test_overwrite_condenses_existing(qapp, tmp_path):
    """overwrite=True → condense runs even when the output already exists."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi")])
    (tmp_path / "ep01_condensed.mp3").write_bytes(b"OLD")

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, sub)], config, service=service, overwrite=True)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert len(service.condense_calls) == 1
    assert cap["finished"][0][2] is None


# ---------------------------------------------------------------------------
# Per-file error isolation
# ---------------------------------------------------------------------------


def test_per_file_error_isolation(qapp, tmp_path):
    """File 1 raises inside condense → error forwarded; file 2 still succeeds."""
    config = _make_config(tmp_path)
    m1 = tmp_path / "ep01.mkv"
    m2 = tmp_path / "ep02.mkv"
    m1.write_bytes(b"")
    m2.write_bytes(b"")
    s1 = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "a")])
    s2 = _write_srt(tmp_path / "ep02.srt", [(1000, 2000, "b")])

    class _SelectiveService(_FakeService):
        def condense(self, media, *args, **kwargs):
            # By file, not by call count: the two files run at once.
            if media == m1:
                raise RuntimeError("condense boom")
            return super().condense(media, *args, **kwargs)

    service = _SelectiveService()
    worker = _make_worker([CondenseItem(m1, s1), CondenseItem(m2, s2)], config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert sorted(cap["started"]) == [0, 1]
    finished = {item[0]: item for item in cap["finished"]}
    assert finished[0][1] is None and "condense boom" in finished[0][2]
    assert finished[1][1] is not None and finished[1][2] is None
    assert cap["queue_finished"] == [True]


def test_condense_false_reports_failure(qapp, tmp_path):
    """condense returns False (not cancelled) → file_finished(None, error)."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "a")])

    service = _FakeService(condense_result=False)
    worker = _make_worker([CondenseItem(media, sub)], config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    idx, out, err = cap["finished"][0]
    assert out is None
    assert err is not None and media.name in err
    assert cap["queue_finished"] == [True]


def test_condense_failure_message_names_the_ffmpeg_reason(qapp, tmp_path):
    """The user's only surface is this string — a bare filename is not actionable.

    CONDENSE_FAILED covers a launch failure, a nonzero exit and a timeout alike,
    so the reason has to ride along with the filename.
    """
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "a")])

    failure = FfmpegStepFailure(1, False, "Error opening output files: Cannot allocate memory")
    service = _FakeService(condense_result=False, condense_failure=failure)
    worker = _make_worker([CondenseItem(media, sub)], config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    _idx, out, err = cap["finished"][0]
    assert out is None
    assert err is not None
    assert media.name in err
    assert "ffmpeg exited 1" in err
    assert "Cannot allocate memory" in err


def test_condense_failure_message_without_a_reason_is_unchanged(qapp, tmp_path):
    """No detail available → the old bare message, no dangling separator."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "a")])

    service = _FakeService(condense_result=False, condense_failure=None)
    worker = _make_worker([CondenseItem(media, sub)], config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    _idx, _out, err = cap["finished"][0]
    assert err == f"Condensing failed for {media.name}"


# ---------------------------------------------------------------------------
# Cancel
# ---------------------------------------------------------------------------


def test_cancel_between_files_still_emits_queue_finished(qapp, tmp_path, one_at_a_time):
    """Cancel landing during file 0's condense → file 1 skipped, queue_finished fires."""
    config = _make_config(tmp_path)
    m1 = tmp_path / "ep01.mkv"
    m2 = tmp_path / "ep02.mkv"
    m1.write_bytes(b"")
    m2.write_bytes(b"")
    s1 = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "a")])
    s2 = _write_srt(tmp_path / "ep02.srt", [(1000, 2000, "b")])

    service = _FakeService(cancel_on_condense=True)
    worker = _make_worker([CondenseItem(m1, s1), CondenseItem(m2, s2)], config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert 0 in cap["started"]
    assert 1 not in cap["started"]
    # No per-item outcome on cancel: an error string logged an ERROR
    # ("Cancelled"), which raises "Some files could not be condensed." while
    # the same run's status said "Cancelled", and counted the file as failed.
    assert cap["finished"] == []
    assert worker._failed_count == 0
    assert cap["queue_finished"] == [True]
    assert worker.is_cancelled is True


def test_cancel_before_run_processes_nothing(qapp, tmp_path):
    """cancel() before run() → no file processed, queue_finished still fires."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "a")])

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, sub)], config, service=service)
    cap = _capture(worker)
    worker.cancel()
    worker.run()
    worker.wait(2000)

    assert cap["started"] == []
    assert service.condense_calls == []
    assert cap["queue_finished"] == [True]


# ---------------------------------------------------------------------------
# Subtitle source resolution: no source, bitmap-only, priority order
# ---------------------------------------------------------------------------


def test_no_source_continues_queue(qapp, tmp_path, monkeypatch):
    """A file with no usable subtitle source → finished(None, msg); queue continues."""
    config = _make_config(tmp_path)
    m1 = tmp_path / "ep01.mkv"
    m2 = tmp_path / "ep02.mkv"
    m1.write_bytes(b"")
    m2.write_bytes(b"")
    s2 = _write_srt(tmp_path / "ep02.srt", [(1000, 2000, "b")])
    _no_streams(monkeypatch)  # ep01 has no sibling and no embedded streams

    service = _FakeService()
    worker = _make_worker([CondenseItem(m1), CondenseItem(m2, s2)], config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    finished = {item[0]: item for item in cap["finished"]}
    assert finished[0][1] is None and finished[0][2] is not None  # no-source reason
    assert finished[1][1] is not None and finished[1][2] is None  # ep02 succeeded
    assert cap["queue_finished"] == [True]


def test_bitmap_only_embedded_reports_clear_message(qapp, tmp_path, monkeypatch):
    """Only image-based embedded streams → clear message, service never runs."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    monkeypatch.setattr(ac, "resolve_ffprobe", lambda config: "ffprobe")
    monkeypatch.setattr(
        ac,
        "list_subtitle_streams",
        lambda m, ffprobe: [_sub_stream(sub_index=0, codec="hdmv_pgs_subtitle", is_text=False)],
    )

    service = _FakeService()
    worker = _make_worker([CondenseItem(media)], config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    idx, out, err = cap["finished"][0]
    assert out is None
    assert "image-based" in err.lower()
    assert "hdmv_pgs_subtitle" in err
    assert service.condense_calls == []
    assert service.extract_calls == []


def test_external_beats_sibling_beats_embedded(qapp, tmp_path, monkeypatch):
    """Priority: explicit external_sub wins over an on-disk sibling and embedded."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    # Sibling on disk (would be picked if no explicit sub).
    _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "sibling")])
    external = _write_srt(tmp_path / "explicit.srt", [(9000, 10000, "explicit")])

    captured: list[Path] = []
    monkeypatch.setattr(ac, "find_sibling_subtitle", lambda *a, **k: captured.append("sibling") or None)

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, external)], config, service=service)
    worker.run()
    worker.wait(2000)

    # find_sibling_subtitle must never be consulted when an explicit sub is given.
    assert captured == []
    # Periods came from the EXPLICIT sub (9000-10000 padded → 8500-10500).
    assert service.condense_calls[0]["periods"] == [(8500, 10500)]


def test_sibling_beats_embedded(qapp, tmp_path, monkeypatch):
    """No explicit sub → sibling is used and embedded discovery is not consulted."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "sibling")])

    list_calls: list = []
    monkeypatch.setattr(ac, "resolve_ffprobe", lambda config: "ffprobe")
    monkeypatch.setattr(ac, "list_subtitle_streams", lambda m, ffprobe: list_calls.append(1) or [])

    service = _FakeService()
    worker = _make_worker([CondenseItem(media)], config, service=service)
    worker.run()
    worker.wait(2000)

    assert list_calls == []  # embedded probing skipped when a sibling exists
    assert service.condense_calls[0]["periods"] == [(500, 2500)]


def test_embedded_used_when_no_external_or_sibling(qapp, tmp_path, monkeypatch):
    """No explicit/sibling sub → embedded text track is extracted and condensed."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    monkeypatch.setattr(ac, "find_sibling_subtitle", lambda *a, **k: None)
    monkeypatch.setattr(ac, "resolve_ffprobe", lambda config: "ffprobe")
    monkeypatch.setattr(ac, "list_subtitle_streams", lambda m, ffprobe: [_sub_stream(sub_index=0, codec="subrip")])

    service = _FakeService()
    worker = _make_worker([CondenseItem(media)], config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert len(service.extract_calls) == 1
    assert cap["finished"][0][2] is None  # success via embedded sub
    # Embedded fake wrote a 1000-2000 cue → periods 500-2500.
    assert service.condense_calls[0]["periods"] == [(500, 2500)]


# ---------------------------------------------------------------------------
# Zero-period paths: condense NOT called
# ---------------------------------------------------------------------------


def test_empty_sub_file_zero_periods_no_condense(qapp, tmp_path):
    """All-comment sub → zero periods → finished(None, msg), condense NOT called."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_all_comment_ass(tmp_path / "ep01.ass")

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, sub)], config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    idx, out, err = cap["finished"][0]
    assert out is None
    assert err is not None and "dialogue" in err.lower()
    assert service.condense_calls == []


def test_all_lines_filtered_zero_periods_no_condense(qapp, tmp_path):
    """Every line is SFX/music (filtered_chars empties them) → zero periods, no condense."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "♪♪"), (3000, 4000, "♫")])

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, sub)], config, service=service, filtered_chars="♪♫♬")
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    idx, out, err = cap["finished"][0]
    assert out is None
    assert err is not None and "dialogue" in err.lower()
    assert service.condense_calls == []


# ---------------------------------------------------------------------------
# EncoderUnavailableError → stop the whole queue
# ---------------------------------------------------------------------------


def test_encoder_unavailable_stops_queue(qapp, tmp_path, one_at_a_time):
    """File 0 hits a missing encoder → file 1 not processed, queue_finished fires."""
    config = _make_config(tmp_path)
    m1 = tmp_path / "ep01.mkv"
    m2 = tmp_path / "ep02.mkv"
    m1.write_bytes(b"")
    m2.write_bytes(b"")
    s1 = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "a")])
    s2 = _write_srt(tmp_path / "ep02.srt", [(1000, 2000, "b")])

    service = _FakeService(encoder_error=True)
    worker = _make_worker([CondenseItem(m1, s1), CondenseItem(m2, s2)], config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert len(cap["finished"]) == 1
    idx, out, err = cap["finished"][0]
    assert idx == 0 and out is None
    assert "libmp3lame" in err
    assert 1 not in cap["started"]
    assert cap["queue_finished"] == [True]
    # Encoder-missing is a tool error, not a user cancel.
    assert worker.is_cancelled is False
    # condense attempted once (file 0), never for file 1.
    assert len(service.condense_calls) == 1


def test_inert_aselect_stops_queue(qapp, tmp_path, one_at_a_time):
    """An ffmpeg whose aselect does not filter dooms every file — stop the queue.

    Otherwise each file "succeeds" and writes the whole source track, so the user
    gets a queue of full-length files named like condensed ones.
    """
    config = _make_config(tmp_path)
    m1 = tmp_path / "ep01.mkv"
    m2 = tmp_path / "ep02.mkv"
    m1.write_bytes(b"")
    m2.write_bytes(b"")
    s1 = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "a")])
    s2 = _write_srt(tmp_path / "ep02.srt", [(1000, 2000, "b")])

    service = _FakeService(filter_error=True)
    worker = _make_worker([CondenseItem(m1, s1), CondenseItem(m2, s2)], config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert len(cap["finished"]) == 1
    idx, out, err = cap["finished"][0]
    assert idx == 0 and out is None
    assert "aselect" in err
    assert 1 not in cap["started"]
    assert cap["queue_finished"] == [True]
    # A broken ffmpeg is a tool error, not a user cancel.
    assert worker.is_cancelled is False
    assert len(service.condense_calls) == 1


# ---------------------------------------------------------------------------
# Embedded-sub temp deleted in per-file finally (success + failure)
# ---------------------------------------------------------------------------


def _embedded_worker(config, media, service, monkeypatch):
    monkeypatch.setattr(ac, "find_sibling_subtitle", lambda *a, **k: None)
    monkeypatch.setattr(ac, "resolve_ffprobe", lambda config: "ffprobe")
    monkeypatch.setattr(ac, "list_subtitle_streams", lambda m, ffprobe: [_sub_stream(sub_index=0, codec="subrip")])
    return CondenseWorker(config, [CondenseItem(media)], service=service)


def test_embedded_temp_deleted_on_success(qapp, tmp_path, monkeypatch):
    """The extracted embedded-sub temp file is deleted after a successful condense."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")

    service = _FakeService()
    worker = _embedded_worker(config, media, service, monkeypatch)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert cap["finished"][0][2] is None
    assert service.extract_calls
    temp = service.extract_calls[0]["out_dir"] / f"{media.stem}.s0.srt"
    assert not temp.exists()


def test_embedded_temp_deleted_on_failure(qapp, tmp_path, monkeypatch):
    """The extracted embedded-sub temp file is deleted even when condense fails."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")

    service = _FakeService(condense_result=False)
    worker = _embedded_worker(config, media, service, monkeypatch)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert cap["finished"][0][1] is None  # failed
    temp = service.extract_calls[0]["out_dir"] / f"{media.stem}.s0.srt"
    assert not temp.exists()


# ---------------------------------------------------------------------------
# Condensed subtitle sidecars
# ---------------------------------------------------------------------------


def test_write_subs_writes_srt_and_lrc(qapp, tmp_path):
    """write_subs=True → both SRT and LRC sidecars written beside the audio."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hello"), (5000, 6000, "world")])

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, sub)], config, service=service, write_subs=True)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert cap["finished"][0][2] is None
    srt = tmp_path / "ep01_condensed.srt"
    lrc = tmp_path / "ep01_condensed.lrc"
    assert srt.exists() and lrc.exists()
    # Sidecars carry the filtered/shifted dialogue only.
    reloaded = pysubs2.load(str(srt), format_="srt")
    texts = [e.text for e in reloaded]
    assert "hello" in texts and "world" in texts


def test_write_subs_uses_filtered_shifted_events(qapp, tmp_path):
    """Sidecars exclude filtered SFX lines and reflect the offset (D4)."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "dialogue"), (3000, 4000, "♪")])

    service = _FakeService()
    worker = _make_worker(
        [CondenseItem(media, sub)],
        config,
        service=service,
        write_subs=True,
        filtered_chars="♪",
    )
    worker.run()
    worker.wait(2000)

    reloaded = pysubs2.load(str(tmp_path / "ep01_condensed.srt"), format_="srt")
    texts = [e.text for e in reloaded]
    assert texts == ["dialogue"]  # SFX line dropped, only dialogue survives


def test_no_write_subs_when_disabled(qapp, tmp_path):
    """write_subs=False → no sidecars produced."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi")])

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, sub)], config, service=service, write_subs=False)
    worker.run()
    worker.wait(2000)

    assert not (tmp_path / "ep01_condensed.srt").exists()
    assert not (tmp_path / "ep01_condensed.lrc").exists()


def test_sub_write_failure_does_not_fail_audio(qapp, tmp_path, monkeypatch):
    """A sidecar write error is non-fatal: audio succeeds, warning surfaced in progress."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi")])

    def _boom(events, path):
        raise OSError("disk full")

    monkeypatch.setattr(ac, "write_condensed_srt", _boom)

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, sub)], config, service=service, write_subs=True)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    idx, out, err = cap["finished"][0]
    assert out == tmp_path / "ep01_condensed.mp3"  # audio still succeeded
    assert err is None
    # Warning surfaced through the durable note channel.
    assert cap["notes"] == [(0, "Subtitle write failed: disk full")]


def test_sub_write_non_oserror_does_not_fail_audio(qapp, tmp_path, monkeypatch):
    """A non-OSError sidecar failure (e.g. ValueError) is also non-fatal: the
    already-written audio must stay a success, with the error surfaced as a warning."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi")])

    def _boom(events, path):
        raise ValueError("bad cue")

    monkeypatch.setattr(ac, "write_condensed_srt", _boom)

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, sub)], config, service=service, write_subs=True)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    idx, out, err = cap["finished"][0]
    assert out == tmp_path / "ep01_condensed.mp3"  # audio still succeeded
    assert err is None
    assert cap["notes"] == [(0, "Subtitle write failed: bad cue")]


# ---------------------------------------------------------------------------
# Miscellaneous contract checks
# ---------------------------------------------------------------------------


def test_queue_finished_on_empty_list(qapp, tmp_path):
    """queue_finished emitted even for an empty item list."""
    config = _make_config(tmp_path)
    worker = _make_worker([], config, service=_FakeService())
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert cap["queue_finished"] == [True]
    assert cap["started"] == []
    assert cap["finished"] == []


def test_file_skipped_signal_exists(qapp, tmp_path):
    """CondenseWorker exposes a file_skipped(int, object, str) signal."""
    worker = _make_worker([], _make_config(tmp_path), service=_FakeService())
    assert hasattr(worker, "file_skipped")


def test_offset_shifts_periods(qapp, tmp_path):
    """offset_ms shifts every cue once before building periods."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi")])

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, sub)], config, service=service, offset_ms=1000, padding_ms=0)
    worker.run()
    worker.wait(2000)

    # 1000-2000 shifted +1000 → 2000-3000, no padding.
    assert service.condense_calls[0]["periods"] == [(2000, 3000)]


# ---------------------------------------------------------------------------
# Metadata tagging (Issue #113)
# ---------------------------------------------------------------------------


def test_metadata_forwarded_to_condense_one(qapp, tmp_path, monkeypatch):
    """CondenseItem.metadata reaches condense_one as the metadata kwarg."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi")])
    meta = TrackMetadata(title="T", track=1)

    captured: dict = {}

    def fake_condense_one(service, cfg, m, external_sub, out_audio, **kwargs):
        captured.update(kwargs)
        return ac.CondenseResult(ac.CondenseStatus.SUCCESS, out_audio=out_audio)

    monkeypatch.setattr("anki_miner.gui.workers.condense_worker.condense_one", fake_condense_one)

    worker = _make_worker([CondenseItem(media, sub, metadata=meta)], config, service=_FakeService())
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert captured["metadata"] is meta
    assert cap["finished"][0][2] is None


def test_default_item_has_no_metadata(qapp, tmp_path, monkeypatch):
    """Items built without metadata forward None (byte-identical legacy behavior)."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi")])

    captured: dict = {}

    def fake_condense_one(service, cfg, m, external_sub, out_audio, **kwargs):
        captured.update(kwargs)
        return ac.CondenseResult(ac.CondenseStatus.SUCCESS, out_audio=out_audio)

    monkeypatch.setattr("anki_miner.gui.workers.condense_worker.condense_one", fake_condense_one)

    worker = _make_worker([CondenseItem(media, sub)], config, service=_FakeService())
    _capture(worker)
    worker.run()
    worker.wait(2000)

    assert captured["metadata"] is None


def test_tag_error_surfaces_as_a_durable_note(qapp, tmp_path, monkeypatch):
    """A tag failure is non-fatal, and its record outlives the status label.

    It used to ride file_progress, which the next file overwrites, so the one
    thing that partly failed left no trace after the run. file_note is the
    durable channel (the same one retiming uses).
    """
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi")])

    monkeypatch.setattr(ac, "tag_audio_file", MagicMock(side_effect=ac.TaggingError("no header")))

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, sub, metadata=TrackMetadata(title="T"))], config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    idx, out, err = cap["finished"][0]
    assert out == tmp_path / "ep01_condensed.mp3"  # audio still succeeded
    assert err is None
    assert cap["notes"] == [(0, "Tagging failed: no header")]
    # The transient status label stays a plain completion (A8-25).
    assert [p for p in cap["progress"] if p[0] == 0][-1] == (0, 100, "Done")


def test_sidecar_and_tag_errors_both_surfaced(qapp, tmp_path, monkeypatch):
    """Both best-effort failures land in one durable note."""
    config = _make_config(tmp_path)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    sub = _write_srt(tmp_path / "ep01.srt", [(1000, 2000, "hi")])

    def _boom(events, path):
        raise OSError("disk full")

    monkeypatch.setattr(ac, "write_condensed_srt", _boom)
    monkeypatch.setattr(ac, "tag_audio_file", MagicMock(side_effect=ac.TaggingError("no header")))

    worker = _make_worker(
        [CondenseItem(media, sub, metadata=TrackMetadata(title="T"))],
        config,
        service=_FakeService(),
        write_subs=True,
    )
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    idx, out, err = cap["finished"][0]
    assert err is None
    assert cap["notes"] == [(0, "Subtitle write failed: disk full; tagging failed: no header")]
    assert [p for p in cap["progress"] if p[0] == 0][-1] == (0, 100, "Done")


# ---------------------------------------------------------------------------
# Merge mode: one output for the whole folder (F5)
# ---------------------------------------------------------------------------


def _merge_items(tmp_path: Path, count: int = 2) -> list[CondenseItem]:
    items = []
    for n in range(1, count + 1):
        media = tmp_path / f"ep{n:02d}.mkv"
        media.write_bytes(b"")
        sub = _write_srt(tmp_path / f"ep{n:02d}.srt", [(1000, 2000, f"line {n}")])
        items.append(CondenseItem(media, sub))
    return items


def test_plan_merge_part_paths_are_index_keyed_lossless(tmp_path):
    assert plan_merge_part_paths(2, tmp_path) == [
        tmp_path / "0000_condensed.flac",
        tmp_path / "0001_condensed.flac",
    ]


def test_merge_mode_stages_parts_and_merges_them(qapp, tmp_path):
    config = _make_config(tmp_path)
    items = _merge_items(tmp_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    final = out_dir / "season.mp3"

    service = _FakeService()
    worker = _make_worker(items, config, service=service, merge_into=final, bitrate_kbps=128)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    # Parts were condensed into a staging folder, never the output folder.
    # Sorted: the files run at once, and the staged names carry the queue index.
    staged = sorted(call["out_audio"] for call in service.condense_calls)
    assert len(staged) == 2
    assert all(part.parent != out_dir for part in staged), staged
    assert all(call["uniform_layout"] is True for call in service.condense_calls)
    # One concat, over both parts, in queue order.
    assert len(service.concat_calls) == 1
    assert service.concat_calls[0]["parts"] == staged
    assert service.concat_calls[0]["out_audio"] == final
    assert service.concat_calls[0]["bitrate_kbps"] == 128
    # The merge is emitted as one more queue item, after every file.
    assert sorted(cap["started"][:2]) == [0, 1] and cap["started"][2:] == [2]
    assert cap["finished"][-1] == (2, final, None)
    # Per-file rows name the source file, not the staging path.
    assert [row[1] for row in sorted(cap["finished"][:2])] == [items[0].media, items[1].media]
    # Staging folder is gone.
    assert not staged[0].parent.exists()
    assert list(config.media_temp_folder.glob("condense_merge_*")) == []


def test_merge_mode_stops_on_the_first_file_when_the_final_encoder_is_missing(qapp, tmp_path, one_at_a_time):
    """The parts are FLAC, so the merge's own encoder is checked before the first part is made."""
    config = _make_config(tmp_path)
    items = _merge_items(tmp_path)
    final = tmp_path / "season.mp3"

    service = _FakeService(missing_encoder_suffix=".mp3")
    worker = _make_worker(items, config, service=service, merge_into=final)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert service.require_encoder_calls == [final]
    assert service.condense_calls == []
    assert service.concat_calls == []
    assert len(cap["finished"]) == 1
    idx, out, err = cap["finished"][0]
    assert idx == 0 and out is None and "libmp3lame" in err
    assert cap["started"] == [0]
    assert isinstance(worker.fatal_exception, EncoderUnavailableError)
    assert worker.is_cancelled is False


def test_merge_mode_reports_progress_for_the_merge_step(qapp, tmp_path):
    config = _make_config(tmp_path)
    items = _merge_items(tmp_path, count=1)
    final = tmp_path / "season.mp3"

    worker = _make_worker(items, config, service=_FakeService(), merge_into=final)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    merge_progress = [row for row in cap["progress"] if row[0] == 1]
    assert merge_progress, cap["progress"]
    assert merge_progress[-1][1] == 100


def test_merge_mode_merges_what_succeeded(qapp, tmp_path, monkeypatch):
    """One episode without a subtitle must not cost the user the season."""
    config = _make_config(tmp_path)
    _no_streams(monkeypatch)  # the subtitle-less item resolves to NO_SOURCE
    items = _merge_items(tmp_path, count=1)
    bad = tmp_path / "ep02.mkv"
    bad.write_bytes(b"")
    items.append(CondenseItem(bad, None))
    final = tmp_path / "season.mp3"

    service = _FakeService()
    worker = _make_worker(items, config, service=service, merge_into=final)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert len(service.concat_calls[0]["parts"]) == 1
    assert {row[0]: row[2] for row in cap["finished"]}[1], "the failed episode still reports its own error"
    assert cap["finished"][-1] == (2, final, None)


def test_merge_mode_with_every_item_failed_does_not_run_ffmpeg(qapp, tmp_path, monkeypatch):
    config = _make_config(tmp_path)
    _no_streams(monkeypatch)
    media = tmp_path / "ep01.mkv"
    media.write_bytes(b"")
    final = tmp_path / "season.mp3"

    service = _FakeService()
    worker = _make_worker([CondenseItem(media, None)], config, service=service, merge_into=final)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert service.concat_calls == []
    idx, out, err = cap["finished"][-1]
    assert (idx, out) == (1, None)
    assert err  # a translated "nothing to merge" line
    assert list(config.media_temp_folder.glob("condense_merge_*")) == []


def test_merge_mode_cancel_skips_the_merge_and_cleans_up(qapp, tmp_path):
    config = _make_config(tmp_path)
    items = _merge_items(tmp_path, count=1)
    final = tmp_path / "season.mp3"

    service = _FakeService()
    worker = _make_worker(items, config, service=service, merge_into=final)
    worker.cancel()
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert service.concat_calls == []
    assert cap["started"] == []
    assert not final.exists()
    assert list(config.media_temp_folder.glob("condense_merge_*")) == []


def test_merge_mode_stops_after_a_fatal_encoder_error(qapp, tmp_path, one_at_a_time):
    config = _make_config(tmp_path)
    items = _merge_items(tmp_path)
    final = tmp_path / "season.mp3"

    service = _FakeService(encoder_error=True)
    worker = _make_worker(items, config, service=service, merge_into=final)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert service.concat_calls == []
    assert cap["started"] == [0]  # queue stopped, and no merge step
    assert list(config.media_temp_folder.glob("condense_merge_*")) == []


def test_merge_mode_failure_reports_the_ffmpeg_reason(qapp, tmp_path):
    config = _make_config(tmp_path)
    items = _merge_items(tmp_path, count=1)
    final = tmp_path / "season.mp3"

    service = _FakeService(concat_result=False, concat_failure=FfmpegStepFailure(1, False, "boom"))
    worker = _make_worker(items, config, service=service, merge_into=final)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    idx, out, err = cap["finished"][-1]
    assert (idx, out) == (1, None)
    assert "boom" in err


def test_merge_mode_forwards_write_subs_and_metadata(qapp, tmp_path, monkeypatch):
    config = _make_config(tmp_path)
    items = _merge_items(tmp_path, count=1)
    final = tmp_path / "season.mp3"
    meta = TrackMetadata(title="Season 1")
    seen: dict = {}

    real_merge = ac.merge_condensed

    def _spy(service, cfg, parts, out_audio, **kwargs):
        seen["parts"] = list(parts)
        seen["kwargs"] = kwargs
        return real_merge(service, cfg, parts, out_audio, **kwargs)

    monkeypatch.setattr("anki_miner.gui.workers.condense_worker.merge_condensed", _spy)
    worker = _make_worker(items, config, service=_FakeService(), merge_into=final, merge_metadata=meta, write_subs=True)
    worker.run()
    worker.wait(2000)

    assert seen["kwargs"]["write_subs"] is True
    assert seen["kwargs"]["metadata"] == meta
    assert seen["parts"][0].duration_ms == 2000  # (500, 2500) after padding


def test_non_merge_run_is_unaffected(qapp, tmp_path):
    """The default path must not stage, pin the layout, or concat."""
    config = _make_config(tmp_path)
    items = _merge_items(tmp_path, count=1)

    service = _FakeService()
    worker = _make_worker(items, config, service=service)
    cap = _capture(worker)
    worker.run()
    worker.wait(2000)

    assert service.concat_calls == []
    assert service.condense_calls[0]["uniform_layout"] is False
    assert cap["finished"] == [(0, tmp_path / "ep01_condensed.mp3", None)]


class _ReverseFinishService(_FakeService):
    """Each file's condense waits until the next file's finished: the files finish last to first."""

    def __init__(self, count: int) -> None:
        super().__init__()
        self._done = [threading.Event() for _ in range(count)]

    def condense(self, media, periods, out_audio, **kwargs):
        n = int(media.stem[2:]) - 1  # ep01 -> 0
        if n + 1 < len(self._done):
            assert self._done[n + 1].wait(10), f"file {n + 1} never finished"
        try:
            return super().condense(media, periods, out_audio, **kwargs)
        finally:
            self._done[n].set()


def test_merge_mode_joins_parts_in_queue_order_whatever_order_they_finish(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr("os.cpu_count", lambda: 8)
    config = _make_config(tmp_path)
    items = _merge_items(tmp_path, count=3)
    final = tmp_path / "season.mp3"
    seen: dict = {}
    real_merge = ac.merge_condensed

    def _spy(service, cfg, parts, out_audio, **kwargs):
        seen["parts"] = list(parts)
        return real_merge(service, cfg, parts, out_audio, **kwargs)

    monkeypatch.setattr("anki_miner.gui.workers.condense_worker.merge_condensed", _spy)
    service = _ReverseFinishService(3)
    worker = _make_worker(items, config, service=service, merge_into=final)
    cap = _capture(worker)
    worker.run()

    # The files really finished last to first...
    assert [row[0] for row in cap["finished"][:3]] == [2, 1, 0]
    assert list(worker._parts) == [2, 1, 0]
    # ...and the merge still joins them in queue order.
    assert [part.audio.name for part in seen["parts"]] == [
        "0000_condensed.flac",
        "0001_condensed.flac",
        "0002_condensed.flac",
    ]
    assert service.concat_calls[0]["parts"] == [part.audio for part in seen["parts"]]
    assert cap["finished"][-1] == (3, final, None)


@pytest.mark.parametrize("module", ["condense_worker", "subtitle_retime_worker", "track_extract_worker"])
def test_parallel_tools_emit_only_through_the_queue(module):
    """A direct emit from a pool thread would reach the counters and slots on the wrong thread."""
    source = (Path(__file__).parents[2] / "anki_miner" / "gui" / "workers" / f"{module}.py").read_text(encoding="utf-8")
    assert re.findall(r"self\.\w+\.emit\(", source) == []
