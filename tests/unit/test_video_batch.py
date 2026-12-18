"""Command parity and fallback behavior for video card batches."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from anki_miner.services import media_extractor as media
from anki_miner.services import video_batch as video
from anki_miner.utils.process_supervisor import SupervisedResult, SupervisedState


def test_standalone_commands_keep_independent_times_track_and_bitrate(test_config, tmp_path, monkeypatch):
    service = media.MediaExtractorService(
        replace(test_config, audio_bitrate=192, audio_format="mp3", normalize_audio_loudness=True)
    )
    monkeypatch.setattr(media, "resolve_ffmpeg", lambda _: "ffmpeg")
    monkeypatch.setattr(service, "_check_encoder_available", lambda _: True)
    monkeypatch.setattr(service, "_resolve_audio_track_global_index", lambda path, track: 3 if track == 1 else None)
    src = tmp_path / "日本語 movie.mkv"
    assert service._still_command(src, 1.125, tmp_path / "a.jpg", 2) == [
        "ffmpeg",
        "-y",
        "-ss",
        "1.125",
        "-threads",
        "2",
        "-i",
        str(src),
        "-frames:v",
        "1",
        "-vf",
        "scale=iw*sar:ih,setsar=1,scale=-2:'min(720,ih)'",
        "-q:v",
        "2",
        str(tmp_path / "a.jpg"),
    ]
    assert service._audio_command(src, 0.25, 2.125, tmp_path / "a.mp3", 1) == [
        "ffmpeg",
        "-y",
        "-ss",
        "0.25",
        "-t",
        "2.125",
        "-i",
        str(src),
        "-map",
        "0:3",
        "-vn",
        "-acodec",
        "libmp3lame",
        "-b:a",
        "192k",
        "-ac",
        "1",
        "-af",
        "loudnorm=I=-16:TP=-1.5:LRA=11,afade=t=in:d=0.03,afade=t=out:st=2.095:d=0.03",
        "-ar",
        "48000",
        str(tmp_path / "a.mp3"),
    ]


@pytest.fixture
def eligible(tmp_path, test_config, monkeypatch):
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"source")
    monkeypatch.setenv("ANKI_MINER_VIDEO_BATCH", "pair")
    monkeypatch.setattr(video, "_local", lambda _: True)
    monkeypatch.setattr(video, "_supported", lambda *_: True)
    service = media.MediaExtractorService(
        replace(
            test_config,
            audio_bitrate=192,
            audio_format="mp3",
            screenshot_animated=False,
            max_parallel_workers=1,
            normalize_audio_loudness=True,
        )
    )
    monkeypatch.setattr(service, "_check_encoder_available", lambda _: True)
    monkeypatch.setattr(service, "_resolve_audio_track_global_index", lambda *_: 3)
    registry = media._FfmpegProcRegistry()
    batch = video.create(service, source, 1, registry, None)
    cut = video.Cut(3.125, 0.25, 1.5, tmp_path / "card.jpg", tmp_path / "card.mp3")
    return batch, cut


def test_real_second_track_matches_independent_commands(eligible, monkeypatch, tmp_path):
    import shutil
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg is not on PATH")
    encoders = subprocess.check_output([ffmpeg, "-v", "error", "-encoders"], timeout=10)
    if not all(name in encoders for name in (b"libx264", b"libmp3lame", b"flac")):
        pytest.skip("Needs libx264, FLAC and libmp3lame")
    batch, cut = eligible
    source = tmp_path / "試験 movie.mkv"
    subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=24:duration=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=770:duration=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=415:duration=4",
            "-map",
            "0",
            "-map",
            "1",
            "-map",
            "2",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-c:a",
            "flac",
            str(source),
        ],
        timeout=20,
        check=True,
    )
    batch.source = source
    monkeypatch.setattr(media, "resolve_ffmpeg", lambda _: ffmpeg)
    monkeypatch.setattr(batch.service, "_resolve_audio_track_global_index", lambda *_: 2)
    reference_image = tmp_path / "ref.jpg"
    reference_sound = tmp_path / "ref.mp3"
    for cmd in [
        batch.service._still_command(source, cut.frame, reference_image, 3),
        batch.service._audio_command(source, cut.start, cut.duration, reference_sound, 1),
    ]:
        subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=20)
    assert batch.take(cut) is not None
    assert cut.picture.read_bytes() == reference_image.read_bytes()
    assert cut.clip.read_bytes() == reference_sound.read_bytes()


def test_explicit_animation_bypasses_pairing(eligible, monkeypatch, make_tokenized_word, tmp_path):
    batch, _ = eligible
    create = Mock()
    monkeypatch.setattr(video, "create", create)
    monkeypatch.setattr(batch.service, "extract_media", Mock(return_value=media.MediaData()))
    batch.service.extract_media_batch(
        batch.source, [make_tokenized_word()], temp_folder=tmp_path, animated_format="webp"
    )
    create.assert_not_called()


def test_paired_inputs_keep_seeks_and_bitrate(eligible, monkeypatch):
    batch, cut = eligible

    def run(cmd, op, timeout, proc_registry):
        assert timeout == 30 and proc_registry is batch.registry
        assert [cmd[i + 1] for i, flag in enumerate(cmd) if flag == "-ss"] == ["3.125", "0.25"]
        assert [cmd[i + 1] for i, flag in enumerate(cmd) if flag == "-map"] == ["0:v:0", "1:3"]
        assert cmd[cmd.index("-map_chapters") + 1] == "1"
        assert cmd[cmd.index("-b:a") + 1] == "192k"
        Path(cmd[-1]).write_bytes(b"audio")
        Path(cmd[-1]).with_suffix(".jpg").write_bytes(b"picture")
        return True

    monkeypatch.setattr(batch.service, "_run_ffmpeg", run)
    assert batch.take(cut).audio_path == cut.clip
    assert cut.picture.read_bytes() == b"picture"


@pytest.mark.parametrize("fault", ["partial", "cancel", "changed", "oversized", "failed", "track"])
def test_pair_never_returns_unverified_files(eligible, monkeypatch, fault):
    batch, cut = eligible
    if fault == "track":
        monkeypatch.setattr(batch.service, "_resolve_audio_track_global_index", lambda *_: None)
        monkeypatch.setattr(batch.service, "_warn_no_japanese_audio_once", lambda *_: None)

    def run(cmd, *args, **kwargs):
        assert fault != "track"
        clip = Path(cmd[-1])
        clip.write_bytes(b"audio")
        if fault != "partial":
            clip.with_suffix(".jpg").write_bytes(b"p" * (2097153 if fault == "oversized" else 1))
        if fault == "changed":
            batch.source.write_bytes(b"edited source")
        if fault == "cancel":
            batch.registry.kill_all()
        return fault != "failed"

    monkeypatch.setattr(batch.service, "_run_ffmpeg", run)
    assert batch.take(cut) is None
    assert not cut.clip.exists() and not cut.picture.exists()
    assert batch.source.read_bytes().endswith(b"source")


def test_incomplete_probe_cannot_enable_batching(tmp_path, monkeypatch):
    # A timeout or failed reader can leave parseable output, even with a zero exit code.
    probe = Mock(return_value=SupervisedResult(SupervisedState.TIMED_OUT, 0, "{}", ""))
    monkeypatch.setattr(video, "run_supervised", probe)
    assert not video._supported("ffprobe", tmp_path / "movie.mkv")
    assert probe.call_args.kwargs["timeout_s"] == 1


def test_disabled_and_nonlocal_do_no_probe(eligible, monkeypatch):
    batch, cut = eligible
    probe = Mock()
    monkeypatch.setattr(video, "_supported", probe)
    for mode, local in [("pair", False), ("", True), ("unknown", True)]:
        monkeypatch.setenv("ANKI_MINER_VIDEO_BATCH", mode)
        monkeypatch.setattr(video, "_local", lambda _, fixed=local: fixed)
        assert video.create(batch.service, batch.source, None, batch.registry, None) is None
    probe.assert_not_called()


def test_failed_pair_retries_ordinarily_and_disables_for_batch(eligible, monkeypatch, make_tokenized_word, tmp_path):
    batch, _ = eligible
    pair = Mock(return_value=False)
    monkeypatch.setattr(batch.service, "_run_ffmpeg", pair)
    (tmp_path / "normal.jpg").write_bytes(b"image")
    normal = Mock(return_value=media.MediaData(screenshot_path=tmp_path / "normal.jpg"))
    monkeypatch.setattr(batch.service, "extract_media", normal)
    words = [make_tokenized_word(start_time=t) for t in (1.0, 4.0)]
    result = batch.service.extract_media_batch(batch.source, words, temp_folder=tmp_path)
    assert len(result) == 2 and normal.call_count == 2
    pair.assert_called_once()


@pytest.mark.parametrize(
    "encoder,normalized,bounded", [("libmp3lame", True, True), ("libmp3lame", False, False), ("libopus", True, False)]
)
def test_bound_only_normalized_mp3_after_fades(encoder, normalized, bounded):
    chain = "loudnorm=I=-16,afade=t=in:d=0.03"
    args = ["-acodec", encoder, "-b:a", "192k"]
    if normalized:
        args += ["-af", chain]
    result = video._bounded_audio(args.copy())
    if bounded:
        assert result == [*args[:-1], chain + ",asetnsamples=n=8192:p=0"]
    else:
        assert result == args


def test_real_group_uses_ms_even_on_90khz_filter_link(eligible, tmp_path, monkeypatch):
    import shutil
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("FFmpeg is not on PATH")
    batch, cut = eligible
    monkeypatch.setattr(media, "resolve_ffmpeg", lambda _: ffmpeg)
    source = tmp_path / "moving.mkv"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=25:duration=2",
            "-c:v",
            "ffv1",
            "-threads",
            "1",
            str(source),
        ],
        check=True,
        timeout=15,
    )
    cuts = [replace(cut, frame=t) for t in [0.125, 0.625, 1.165]]
    picture = batch.service._still_command(source, cuts[0].frame, tmp_path / "out.jpg", 1)
    video._select(picture, cuts, tmp_path)
    vf = picture.index("-vf") + 1
    picture[vf] = "settb=1/90000," + picture[vf]
    subprocess.run(picture, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15)
    for j, item in enumerate(cuts, 1):
        ref = tmp_path / f"ref{j}.jpg"
        cmd = batch.service._still_command(source, item.frame, ref, 1)
        subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15)
        assert (tmp_path / f"{j}.jpg").read_bytes() == ref.read_bytes()


def test_group_limits_and_exact_clock(eligible, monkeypatch):
    batch, cut = eligible
    monkeypatch.setattr(video, "seek_starts", lambda src, probe, times: dict.fromkeys(times, 0))
    cuts = [replace(cut, frame=i / 2) for i in range(16)]
    extra = replace(cut, frame=2.345678)
    groups = video._groups(batch.source, "probe", [*cuts, extra])
    assert len(groups) == 16 and extra not in groups
    assert groups[cuts[1]].cuts == cuts[:4]
    assert groups[cuts[-1]].cuts == cuts[-4:]


@pytest.mark.parametrize("missing", [False, True])
def test_group_one_producer_and_complete_outputs(eligible, monkeypatch, missing):
    batch, cut = eligible
    other = replace(
        cut, frame=cut.frame + 0.5, picture=cut.picture.with_name("other.jpg"), clip=cut.clip.with_name("other.mp3")
    )
    batch.prepare([cut, other])
    monkeypatch.setattr(video, "seek_starts", lambda *_: {3125: 3000, 3625: 3000})

    def run(cmd, op, **kw):
        assert op == "Shared media" and cmd.count("-b:a") == 2 and cmd.count("192k") == 2
        assert "gte(pts,500)" in cmd[cmd.index("-vf") + 1]
        folder = Path(cmd[-1]).parent
        for name in ["1.jpg", "1.mp3", "2.mp3"] + ([] if missing else ["2.jpg"]):
            (folder / name).write_bytes(name.encode())
        return True

    called = Mock(side_effect=run)
    monkeypatch.setattr(batch.service, "_run_ffmpeg", called)
    assert (batch.take(other) is None) == missing
    assert (batch.take(cut) is None) == missing
    called.assert_called_once()
    if missing:
        assert not any(p.exists() for p in [cut.clip, cut.picture, other.clip, other.picture])
    else:
        assert other.picture.read_bytes() == b"2.jpg" and cut.clip.read_bytes() == b"1.mp3"


def test_discontinuous_or_incomplete_packet_list_is_not_shared(eligible, monkeypatch):
    import json

    from anki_miner.services import video_seeks

    batch, _ = eligible
    times = list(range(16))
    packets = [{"pts": 0, "pos": "42", "flags": "K"} for _ in times]
    state = SupervisedState.TIMED_OUT

    def probe(command, *, timeout_s, op):
        assert timeout_s == 1
        return SupervisedResult(state, 0, json.dumps({"packets": packets}), "")

    monkeypatch.setattr(video_seeks, "run_supervised", probe)
    assert not video_seeks.seek_starts(batch.source, "probe", times)
    state = SupervisedState.COMPLETED
    assert len(video_seeks.seek_starts(batch.source, "probe", times)) == 16
    packets[-1]["pos"] = "99"
    assert not video_seeks.seek_starts(batch.source, "probe", times)
    packets.pop()
    assert not video_seeks.seek_starts(batch.source, "probe", times)


def test_dxva2_is_explicit_and_retries_in_software(eligible, monkeypatch, make_tokenized_word, tmp_path):
    batch, _ = eligible
    monkeypatch.setenv("ANKI_MINER_VIDEO_BATCH", "dxva2")
    hardware = []

    def run(cmd, *args, **kw):
        hardware.append(cmd)
        return False

    monkeypatch.setattr(batch.service, "_run_ffmpeg", run)
    (tmp_path / "normal.jpg").write_bytes(b"image")
    normal = Mock(return_value=media.MediaData(screenshot_path=tmp_path / "normal.jpg"))
    monkeypatch.setattr(batch.service, "extract_media", normal)
    words = [make_tokenized_word(start_time=t) for t in (1.0, 4.0)]
    batch.service.extract_media_batch(batch.source, words, temp_folder=tmp_path)
    assert normal.call_count == 2 and len(hardware) == 1
    cmd = hardware[0]
    assert cmd[cmd.index("-hwaccel") + 1] == "dxva2"
    assert cmd[cmd.index("-threads") + 1] == "1"
    assert cmd[cmd.index("-vf") + 1].startswith("hwdownload,format=nv12,format=yuv420p,")


def test_cancel_reaps_live_batch_process(eligible, monkeypatch):
    import sys
    import threading
    from concurrent.futures import ThreadPoolExecutor

    batch, cut = eligible
    started = threading.Event()
    live = []
    register = batch.registry.register

    def record(proc):
        registered = register(proc)
        live.append(proc)
        started.set()
        return registered

    monkeypatch.setattr(batch.registry, "register", record)
    monkeypatch.setattr(video, "_command", lambda *_: [sys.executable, "-c", "import time; time.sleep(30)"])
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(batch.take, cut)
        try:
            assert started.wait(5) and live[0].poll() is None
        finally:
            batch.registry.kill_all()
        assert job.result(timeout=5) is None
        assert live[0].poll() is not None
    assert not cut.picture.exists() and not cut.clip.exists()


@pytest.mark.parametrize("supported", [False, True])
def test_dxva2_fallback_uses_original_worker_pool(eligible, monkeypatch, make_tokenized_word, tmp_path, supported):
    import threading

    batch, _ = eligible
    service = media.MediaExtractorService(replace(batch.service.config, max_parallel_workers=2))
    monkeypatch.setenv("ANKI_MINER_VIDEO_BATCH", "dxva2")
    monkeypatch.setattr(video, "_supported", lambda *_: supported)
    hardware = Mock(return_value=False)
    monkeypatch.setattr(video.Batch, "_encode", hardware)
    (tmp_path / "normal.jpg").write_bytes(b"image")
    rendezvous = threading.Barrier(2)
    completed = []

    def normal(*args, **kw):
        rendezvous.wait(timeout=5)
        completed.append(kw["threads"])
        return media.MediaData(screenshot_path=tmp_path / "normal.jpg")

    monkeypatch.setattr(service, "extract_media", normal)
    words = [make_tokenized_word(start_time=t) for t in (1.0, 4.0)]
    service.extract_media_batch(batch.source, words, temp_folder=tmp_path)
    assert hardware.call_count == int(supported)
    assert completed == [service._ffmpeg_threads(2)] * 2
