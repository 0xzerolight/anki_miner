"""Each ffmpeg of a media batch gets a share of the cores, never fewer than two threads."""

import dataclasses
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from anki_miner.models import TokenizedWord
from anki_miner.services.media_extractor import MediaExtractorService

MODULE = "anki_miner.services.media_extractor"
THREAD_FLAGS = {"-threads", "-filter_threads", "-svtav1-params"}


class _RecordingFfmpeg:
    """Stands in for ``_run_ffmpeg``: records each argv and writes its output file."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self._lock = threading.Lock()

    def __call__(self, cmd, op_name, timeout, context="", proc_registry=None):
        with self._lock:
            self.calls.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"x")
        return True


def _service(config, **changes):
    svc = MediaExtractorService(dataclasses.replace(config, **changes))
    svc._animated_encoder_ok.update({"libmp3lame": True, "libopus": True, "libsvtav1": True, "libwebp_anim": True})
    return svc


def _word(start, mined="語"):
    return TokenizedWord(
        surface=mined, lemma=mined, reading="", sentence="文", start_time=start, end_time=start + 2.0, duration=2.0
    )


def _without_thread_flags(cmd):
    """``cmd`` with every thread flag and its value taken out."""
    out, skip = [], False
    for arg in cmd:
        if skip:
            skip = False
        elif arg in THREAD_FLAGS:
            skip = True
        else:
            out.append(arg)
    return out


def _flag_values(cmd, flag):
    return [cmd[i + 1] for i, arg in enumerate(cmd) if arg == flag]


@pytest.mark.parametrize(
    ("cpu", "concurrency", "threads"),
    [
        (32, 6, 5),
        (32, 16, 2),
        (8, 6, 2),
        (4, 16, 2),
        (32, 2, 16),
        (8, 3, 2),
        (8, 1, None),
        (32, 1, None),
        (1, 6, None),
        (32, 0, None),
        (None, 6, None),
    ],
)
def test_thread_budget(cpu, concurrency, threads):
    with patch(f"{MODULE}.os.cpu_count", return_value=cpu):
        assert MediaExtractorService._ffmpeg_threads(concurrency) == threads


class TestArgv:
    def _cut(self, service, tmp_path, threads, **kwargs):
        fake = _RecordingFfmpeg()
        with (
            patch.object(service, "_run_ffmpeg", side_effect=fake),
            patch.object(service, "_get_japanese_audio_stream", return_value=1),
        ):
            service.extract_media(tmp_path / "ep.mkv", _word(10.0), tmp_path, seq=0, threads=threads, **kwargs)
        return fake.calls

    def test_static_puts_threads_right_before_the_input(self, test_config, tmp_path):
        service = _service(test_config)
        still, audio = self._cut(service, tmp_path, 4)
        plain_still, plain_audio = self._cut(service, tmp_path, None)

        assert still[still.index("-i") - 2 : still.index("-i")] == ["-threads", "4"]
        assert _flag_values(still, "-threads") == ["4"]
        assert "-filter_threads" not in still
        assert _without_thread_flags(still) == plain_still
        assert not THREAD_FLAGS & set(plain_still)
        # The audio cut never takes a thread flag.
        assert audio == plain_audio
        assert not THREAD_FLAGS & set(audio)

    def test_avif_threads_filters_decoder_and_svt(self, test_config, tmp_path):
        service = _service(test_config, screenshot_animated=True, screenshot_animated_format="avif")
        clip, audio = self._cut(service, tmp_path, 5)
        plain_clip, plain_audio = self._cut(service, tmp_path, None)

        assert clip[1:3] == ["-filter_threads", "5"]
        assert clip[clip.index("-i") - 2 : clip.index("-i")] == ["-threads", "5"]
        assert clip[-3:-1] == ["-svtav1-params", "lp=5"]
        assert _flag_values(clip, "-threads") == ["5"]
        assert _without_thread_flags(clip) == plain_clip
        assert not THREAD_FLAGS & set(plain_clip)
        assert audio == plain_audio

    def test_webp_gets_no_encoder_flag(self, test_config, tmp_path):
        service = _service(test_config, screenshot_animated=True, screenshot_animated_format="webp")
        clip, _ = self._cut(service, tmp_path, 3)
        plain_clip, _ = self._cut(service, tmp_path, None)

        assert clip[1:3] == ["-filter_threads", "3"]
        assert clip[clip.index("-i") - 2 : clip.index("-i")] == ["-threads", "3"]
        assert "-svtav1-params" not in clip
        assert _without_thread_flags(clip) == plain_clip

    def test_direct_call_keeps_todays_argv(self, test_config, tmp_path):
        """A caller that passes no budget (``--api media`` runs its own pool) emits no thread flag."""
        for changes in ({}, {"screenshot_animated": True, "screenshot_animated_format": "avif"}):
            service = _service(test_config, **changes)
            fake = _RecordingFfmpeg()
            with (
                patch(f"{MODULE}.os.cpu_count", return_value=32),
                patch.object(service, "_run_ffmpeg", side_effect=fake),
                patch.object(service, "_get_japanese_audio_stream", return_value=1),
            ):
                service.extract_media(tmp_path / "ep.mkv", _word(10.0), tmp_path)
            assert len(fake.calls) == 2
            assert not any(THREAD_FLAGS & set(cmd) for cmd in fake.calls)


class TestBatchBudget:
    def _batch(self, service, words, tmp_path, cpu):
        fake = _RecordingFfmpeg()
        with (
            patch(f"{MODULE}.os.cpu_count", return_value=cpu),
            patch.object(service, "_run_ffmpeg", side_effect=fake),
            patch.object(service, "_get_japanese_audio_stream", return_value=1),
        ):
            service.extract_media_batch(tmp_path / "ep.mkv", words, temp_folder=tmp_path)
        pictures = [c for c in fake.calls if c[-1].endswith(".jpg")]
        audio = [c for c in fake.calls if not c[-1].endswith(".jpg")]
        assert len(pictures) == len(audio)
        assert not any(THREAD_FLAGS & set(cmd) for cmd in audio)
        return pictures

    def test_fewer_windows_than_workers_share_the_cores_among_the_windows(self, test_config, tmp_path):
        service = _service(test_config, max_parallel_workers=6)
        pictures = self._batch(service, [_word(float(s)) for s in (1, 5, 9)], tmp_path, cpu=8)

        assert len(pictures) == 3
        assert all(_flag_values(cmd, "-threads") == ["2"] for cmd in pictures)

    def test_budget_counts_windows_not_words(self, test_config, tmp_path):
        """Six words on two lines run two encodes at once: 32 // 2 = 16 threads each."""
        service = _service(test_config, max_parallel_workers=6)
        words = [_word(float(s), mined=f"語{i}") for i, s in enumerate((1, 1, 1, 5, 5, 5))]
        pictures = self._batch(service, words, tmp_path, cpu=32)

        assert len(pictures) == 2
        assert all(_flag_values(cmd, "-threads") == ["16"] for cmd in pictures)

    def test_one_window_keeps_todays_argv(self, test_config, tmp_path):
        service = _service(test_config, max_parallel_workers=6)
        words = [_word(1.0, mined=m) for m in ("一", "二", "三")]
        pictures = self._batch(service, words, tmp_path, cpu=32)

        assert len(pictures) == 1
        assert not THREAD_FLAGS & set(pictures[0])

    def test_one_worker_keeps_todays_argv(self, test_config, tmp_path):
        service = _service(test_config, max_parallel_workers=1)
        pictures = self._batch(service, [_word(float(s)) for s in (1, 5, 9)], tmp_path, cpu=32)

        assert len(pictures) == 3
        assert not any(THREAD_FLAGS & set(cmd) for cmd in pictures)

    def test_full_episode_on_32_cores_with_6_workers(self, test_config, tmp_path):
        service = _service(test_config, max_parallel_workers=6)
        pictures = self._batch(service, [_word(float(s)) for s in range(733)], tmp_path, cpu=32)

        assert len(pictures) == 733
        assert all(_flag_values(cmd, "-threads") == ["5"] for cmd in pictures)

    def test_animated_batch_carries_every_flag(self, test_config, tmp_path):
        service = _service(
            test_config, max_parallel_workers=16, screenshot_animated=True, screenshot_animated_format="avif"
        )
        fake = _RecordingFfmpeg()
        with (
            patch(f"{MODULE}.os.cpu_count", return_value=32),
            patch.object(service, "_run_ffmpeg", side_effect=fake),
            patch.object(service, "_get_japanese_audio_stream", return_value=1),
        ):
            service.extract_media_batch(tmp_path / "ep.mkv", [_word(float(s)) for s in range(18)], temp_folder=tmp_path)
        clips = [c for c in fake.calls if c[-1].endswith(".avif")]

        assert len(clips) == 18
        for cmd in clips:
            assert cmd[1:3] == ["-filter_threads", "2"]
            assert _flag_values(cmd, "-threads") == ["2"]
            assert cmd[-3:-1] == ["-svtav1-params", "lp=2"]
