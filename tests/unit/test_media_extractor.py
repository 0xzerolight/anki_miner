"""Tests for media_extractor module."""

import dataclasses
import json
import logging
import shutil
import subprocess
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from anki_miner.config import AnkiMinerConfig
from anki_miner.models import MediaData
from anki_miner.services.media_extractor import (
    MIN_CLIP_SECONDS,
    MediaExtractorService,
    _ffmpeg_reason,
    resolve_audio_window,
    resolve_screenshot_time,
)
from anki_miner.utils.audio_track_detector import AudioStream

MODULE = "anki_miner.services.media_extractor"
DETECTOR_MODULE = "anki_miner.utils.audio_track_detector"


def _popen_mock(returncode=0, stderr=""):
    """A MagicMock shaped like a finished ffmpeg Popen (communicate-style)."""
    proc = MagicMock()
    proc.returncode = returncode
    proc.communicate.return_value = ("", stderr)
    return proc


@pytest.fixture
def service(test_config):
    """Create a MediaExtractorService with ensure_directory patched out."""
    with patch(f"{MODULE}.ensure_directory"):
        svc = MediaExtractorService(test_config)
    # Skip audio encoder probe; encode tests mock subprocess.Popen.
    svc._animated_encoder_ok["libmp3lame"] = True
    svc._animated_encoder_ok["libopus"] = True
    return svc


@pytest.fixture
def animated_avif_service(test_config):
    """Create a MediaExtractorService with animated AVIF screenshots enabled."""
    cfg = dataclasses.replace(
        test_config,
        screenshot_animated=True,
        screenshot_animated_format="avif",
    )
    with patch(f"{MODULE}.ensure_directory"):
        svc = MediaExtractorService(cfg)
    # Skip encoder probe for unit tests.
    svc._animated_encoder_ok["libsvtav1"] = True
    svc._animated_encoder_ok["libwebp_anim"] = True
    return svc


@pytest.fixture
def animated_webp_service(test_config):
    """Create a MediaExtractorService with animated WebP screenshots enabled."""
    cfg = dataclasses.replace(
        test_config,
        screenshot_animated=True,
        screenshot_animated_format="webp",
    )
    with patch(f"{MODULE}.ensure_directory"):
        svc = MediaExtractorService(cfg)
    svc._animated_encoder_ok["libsvtav1"] = True
    svc._animated_encoder_ok["libwebp_anim"] = True
    return svc


@pytest.fixture
def video_file(tmp_path):
    """Provide a fake video file path."""
    return tmp_path / "episode_01.mkv"


class TestExtractMedia:
    """Tests for extract_media method."""

    def test_success_both_screenshot_and_audio(self, service, video_file, make_tokenized_word, test_config):
        """Should return MediaData with both paths when both extractions succeed."""
        word = make_tokenized_word(lemma="食べる", start_time=1.0, duration=2.0)

        with (
            patch.object(service, "_extract_screenshot", return_value=True),
            patch.object(service, "_extract_audio", return_value=True),
        ):
            result = service.extract_media(video_file, word)

        assert result.screenshot_path is not None
        assert result.audio_path is not None
        assert result.screenshot_filename is not None
        assert result.audio_filename is not None

    def test_filenames_use_mined_form_not_unidic_lemma(self, service, video_file, make_tokenized_word):
        word = make_tokenized_word(
            surface="呪言",
            lemma="言祝ぎ",
            reading="コトホギ",
            expression_reading="じゅごん",
            pos="名詞",
        )

        with (
            patch.object(service, "_extract_screenshot", return_value=True),
            patch.object(service, "_extract_audio", return_value=True),
        ):
            result = service.extract_media(video_file, word)

        assert result.screenshot_filename is not None
        assert result.audio_filename is not None
        assert result.screenshot_filename.startswith("呪言_")
        assert result.audio_filename.startswith("呪言_")

    def test_screenshot_only_when_audio_fails(self, service, video_file, make_tokenized_word):
        """Should return screenshot path only when audio extraction fails."""
        word = make_tokenized_word()

        with (
            patch.object(service, "_extract_screenshot", return_value=True),
            patch.object(service, "_extract_audio", return_value=False),
        ):
            result = service.extract_media(video_file, word)

        assert result.screenshot_path is not None
        assert result.screenshot_filename is not None
        assert result.audio_path is None
        assert result.audio_filename is None

    def test_audio_only_when_screenshot_fails(self, service, video_file, make_tokenized_word):
        """Should return audio path only when screenshot extraction fails."""
        word = make_tokenized_word()

        with (
            patch.object(service, "_extract_screenshot", return_value=False),
            patch.object(service, "_extract_audio", return_value=True),
        ):
            result = service.extract_media(video_file, word)

        assert result.screenshot_path is None
        assert result.screenshot_filename is None
        assert result.audio_path is not None
        assert result.audio_filename is not None

    def test_unmapped_picture_skips_screenshot_generation(self, service, video_file, make_tokenized_word):
        word = make_tokenized_word()

        with (
            patch.object(service, "_extract_screenshot") as mock_screenshot,
            patch.object(service, "_extract_audio", return_value=True),
        ):
            result = service.extract_media(video_file, word, include_screenshot=False)

        mock_screenshot.assert_not_called()
        assert result.screenshot_path is None
        assert result.audio_path is not None

    def test_unmapped_audio_skips_audio_generation(self, service, video_file, make_tokenized_word):
        word = make_tokenized_word()

        with (
            patch.object(service, "_extract_screenshot", return_value=True),
            patch.object(service, "_extract_audio") as mock_audio,
        ):
            result = service.extract_media(video_file, word, include_audio=False)

        mock_audio.assert_not_called()
        assert result.screenshot_path is not None
        assert result.audio_path is None

    def test_threads_the_edited_window_into_the_audio_encode(self, service, video_file, make_tokenized_word):
        """A curator edit must reach ffmpeg, not just the model."""
        word = make_tokenized_word(start_time=5.0, end_time=7.0, duration=2.0)
        word.clip_override = (4.0, 9.5)

        with (
            patch.object(service, "_extract_screenshot", return_value=True),
            patch.object(service, "_extract_audio", return_value=True) as mock_audio,
        ):
            service.extract_media(video_file, word)

        assert mock_audio.call_args[0][1:3] == (4.0, 5.5)

    def test_threads_the_chosen_frame_into_the_screenshot(self, service, video_file, make_tokenized_word):
        """A curator frame pick must reach ffmpeg, not just the model."""
        word = make_tokenized_word(start_time=5.0, end_time=7.0, duration=2.0)
        word.screenshot_override = 6.25

        with (
            patch.object(service, "_extract_screenshot", return_value=True) as mock_screenshot,
            patch.object(service, "_extract_audio", return_value=True),
        ):
            service.extract_media(video_file, word)

        assert mock_screenshot.call_args.kwargs["screenshot_time"] == 6.25

    def test_untouched_word_keeps_the_computed_frame(self, service, video_file, make_tokenized_word):
        word = make_tokenized_word(start_time=5.0, end_time=7.0, duration=2.0)

        with (
            patch.object(service, "_extract_screenshot", return_value=True) as mock_screenshot,
            patch.object(service, "_extract_audio", return_value=True),
        ):
            service.extract_media(video_file, word)

        assert mock_screenshot.call_args.kwargs["screenshot_time"] == 6.0  # 5.0 + offset 1.0

    def test_correct_filename_generation(self, service, video_file, make_tokenized_word):
        """Should generate filenames as {safe_lemma}_{timestamp_ms}_{seq}.ext."""
        word = make_tokenized_word(lemma="食べる", start_time=1.5, duration=2.0)

        with (
            patch.object(service, "_extract_screenshot", return_value=True),
            patch.object(service, "_extract_audio", return_value=True),
        ):
            result = service.extract_media(video_file, word)

        # 1.5 * 1000 = 1500; a per-extraction seq (0 on a fresh service) keeps
        # parallel siblings sharing lemma+timestamp from colliding.
        assert result.screenshot_filename == "食べる_1500_0.jpg"
        assert result.audio_filename == "食べる_1500_0.mp3"

    def test_handles_unsafe_characters_in_mined_form(self, service, video_file, make_tokenized_word):
        """Should sanitize filenames by replacing unsafe characters."""
        word = make_tokenized_word(
            surface='te<st>:wo"rd',
            lemma='te<st>:wo"rd',
            start_time=2.0,
            duration=1.0,
        )

        with (
            patch.object(service, "_extract_screenshot", return_value=True),
            patch.object(service, "_extract_audio", return_value=True),
        ):
            result = service.extract_media(video_file, word)

        # safe_filename replaces <, >, :, " with underscores
        assert result.screenshot_filename == "te_st__wo_rd_2000_0.jpg"
        assert result.audio_filename == "te_st__wo_rd_2000_0.mp3"

    def test_identical_lemma_and_start_produce_distinct_temp_paths(self, service, video_file, make_tokenized_word):
        """Two words sharing lemma+start_time (kanji-variant collapse / dedup
        bypass) must map to DISTINCT temp paths so parallel ``ffmpeg -y`` writes
        never race the same file."""
        word = make_tokenized_word(lemma="食べる", start_time=1.0, duration=2.0)

        with (
            patch.object(service, "_extract_screenshot", return_value=True),
            patch.object(service, "_extract_audio", return_value=True),
        ):
            first = service.extract_media(video_file, word)
            second = service.extract_media(video_file, word)

        assert first.audio_path != second.audio_path
        assert first.screenshot_path != second.screenshot_path


class TestExtractScreenshot:
    """Tests for _extract_screenshot method."""

    def test_correct_ffmpeg_args(self, service, video_file, tmp_path):
        """Should pass correct arguments to ffmpeg."""
        output_path = tmp_path / "output.jpg"
        start_time = 5.0
        duration = 4.0
        # screenshot_time = 5.0 + min(1.0, 4.0/2) = 5.0 + 1.0 = 6.0
        expected_time = 6.0

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            service._extract_screenshot(video_file, start_time, duration, output_path)

        mock_popen.assert_called_once()
        cmd = mock_popen.call_args[0][0]
        assert cmd[0] == "ffmpeg"
        assert "-y" in cmd
        assert cmd[cmd.index("-ss") + 1] == str(expected_time)
        assert cmd[cmd.index("-i") + 1] == str(video_file)
        assert "-frames:v" in cmd
        assert cmd[cmd.index("-frames:v") + 1] == "1"
        assert "-q:v" in cmd
        assert cmd[cmd.index("-q:v") + 1] == "2"
        assert cmd[-1] == str(output_path)

    def test_ss_precedes_the_input_for_an_exact_input_seek(self, service, video_file, tmp_path):
        """The whole argv, in order, because the ORDER decides which frame lands.

        ``-ss`` before ``-i`` is an input seek: ffmpeg seeks, then decodes and
        drops frames until the target, so the emitted frame is the first whose
        pts is at or after it -- the same frame mpv's exact seek displays, which
        is what makes the curator's pick land on the card. After ``-i`` it is an
        output seek, a different contract. And the timestamp goes in via plain
        ``str()``: formatting it to fewer decimals would round onto a different
        frame on a high-frame-rate source.
        """
        output_path = tmp_path / "output.jpg"
        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            service._extract_screenshot(video_file, 2.0, 2.0, output_path, screenshot_time=31 / 15)

        cmd = mock_popen.call_args[0][0]
        assert cmd[1:] == [
            "-y",
            "-ss",
            str(31 / 15),  # 15 fps frame 31, unrounded
            "-i",
            str(video_file),
            "-frames:v",
            "1",
            "-vf",
            "scale=iw*sar:ih,setsar=1,scale=-2:'min(720,ih)'",
            "-q:v",
            "2",
            str(output_path),
        ]
        assert cmd.index("-ss") < cmd.index("-i"), "-ss after -i is an output seek"
        assert cmd.count("-ss") == 1

    def test_resolved_time_reaches_the_ss_flag(self, service, video_file, tmp_path):
        """A time resolved by the caller replaces the computed offset."""
        output_path = tmp_path / "output.jpg"
        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            service._extract_screenshot(video_file, 5.0, 4.0, output_path, screenshot_time=6.25)

        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("-ss") + 1] == str(6.25)

    def test_screenshot_time_uses_half_duration_when_offset_larger(self, service, video_file, tmp_path):
        """When screenshot_offset > duration/2, should use duration/2."""
        output_path = tmp_path / "output.jpg"
        # config.screenshot_offset = 1.0, duration/2 = 0.5
        # screenshot_time = 3.0 + min(1.0, 0.5) = 3.5
        start_time = 3.0
        duration = 1.0

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            service._extract_screenshot(video_file, start_time, duration, output_path)

        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("-ss") + 1] == str(3.5)

    def test_returns_true_on_success(self, service, video_file, tmp_path):
        """Should return True when ffmpeg exits 0 and output file exists."""
        output_path = tmp_path / "output.jpg"
        output_path.write_bytes(b"\xff\xd8fake-jpeg")

        mock_proc = _popen_mock()

        with patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc):
            result = service._extract_screenshot(video_file, 1.0, 2.0, output_path)

        assert result is True

    def test_returns_false_on_nonzero_exit(self, service, video_file, tmp_path):
        """Should return False when ffmpeg exits with non-zero code."""
        output_path = tmp_path / "output.jpg"

        mock_proc = _popen_mock(returncode=1, stderr="error output")

        with patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc):
            result = service._extract_screenshot(video_file, 1.0, 2.0, output_path)

        assert result is False

    def test_returns_false_on_subprocess_error(self, service, video_file, tmp_path):
        """Should return False when subprocess raises SubprocessError."""
        output_path = tmp_path / "output.jpg"

        with patch(
            f"{MODULE}.subprocess.Popen",
            side_effect=subprocess.SubprocessError("process failed"),
        ):
            result = service._extract_screenshot(video_file, 1.0, 2.0, output_path)

        assert result is False

    def test_returns_false_on_timeout(self, service, video_file, tmp_path):
        """Timeout must kill + reap the process and return False (old subprocess.run semantics)."""
        output_path = tmp_path / "output.jpg"

        mock_proc = MagicMock()
        # First communicate times out; the post-kill reaping communicate succeeds.
        mock_proc.communicate.side_effect = [subprocess.TimeoutExpired("ffmpeg", 30), ("", "")]

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc),
            patch(f"{MODULE}.subprocess.run") as mock_run,
        ):
            # Zero length: the picture is at the line's start, so there is one attempt.
            result = service._extract_screenshot(video_file, 1.0, 0.0, output_path)

        assert result is False
        mock_proc.kill.assert_called_once()
        # Reaped after the kill — no zombie left behind.
        assert mock_proc.communicate.call_count == 2
        mock_run.assert_not_called()

    def test_returns_false_when_output_missing_despite_success(self, service, video_file, tmp_path):
        """Should return False when ffmpeg exits 0 but output file does not exist."""
        output_path = tmp_path / "nonexistent.jpg"

        mock_proc = _popen_mock()

        with patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc):
            result = service._extract_screenshot(video_file, 1.0, 2.0, output_path)

        # output_path does not exist on disk, so result should be False
        assert result is False


class TestAnimatedScreenshot:
    """Tests for animated screenshot extraction (AVIF / WebP)."""

    def test_filename_uses_avif_when_animated(self, animated_avif_service, video_file, make_tokenized_word):
        """Filename extension should be .avif when animated+avif is configured."""
        word = make_tokenized_word(lemma="食べる", start_time=1.5, duration=2.0)
        with (
            patch.object(animated_avif_service, "_extract_screenshot", return_value=True),
            patch.object(animated_avif_service, "_extract_audio", return_value=True),
        ):
            result = animated_avif_service.extract_media(video_file, word)

        assert result.screenshot_filename == "食べる_1500_0.avif"
        assert result.audio_filename == "食べる_1500_0.mp3"

    def test_filename_uses_webp_when_format_webp(self, animated_webp_service, video_file, make_tokenized_word):
        """Filename extension should be .webp when animated+webp is configured."""
        word = make_tokenized_word(surface="飲む", lemma="飲む", start_time=2.0, duration=1.5)
        with (
            patch.object(animated_webp_service, "_extract_screenshot", return_value=True),
            patch.object(animated_webp_service, "_extract_audio", return_value=True),
        ):
            result = animated_webp_service.extract_media(video_file, word)

        assert result.screenshot_filename == "飲む_2000_0.webp"

    def test_animated_fmt_dispatches_to_animated_path(self, animated_avif_service, video_file, tmp_path):
        """_extract_screenshot dispatches to the animated impl when given a format."""
        output_path = tmp_path / "clip.avif"
        with (
            patch.object(animated_avif_service, "_extract_animated_screenshot", return_value=True) as animated,
            patch.object(animated_avif_service, "_extract_static_screenshot", return_value=True) as static,
        ):
            animated_avif_service._extract_screenshot(video_file, 1.0, 2.0, output_path, "avif")

        animated.assert_called_once()
        # The resolved format must reach the animated impl as the fmt kwarg.
        assert animated.call_args.kwargs["fmt"] == "avif"
        static.assert_not_called()

    def test_none_fmt_dispatches_to_static_path(self, service, video_file, tmp_path):
        """_extract_screenshot dispatches to the static impl when fmt is None (default)."""
        output_path = tmp_path / "frame.jpg"
        with (
            patch.object(service, "_extract_animated_screenshot", return_value=True) as animated,
            patch.object(service, "_extract_static_screenshot", return_value=True) as static,
        ):
            service._extract_screenshot(video_file, 1.0, 2.0, output_path)

        static.assert_called_once()
        animated.assert_not_called()

    @pytest.mark.parametrize(
        "quality,expected_crf",
        [(0, 63), (100, 0), (30, 44), (50, 32), (75, 16)],
    )
    def test_quality_to_avif_crf_mapping(self, quality, expected_crf):
        """0-100 user quality (higher better) should map to AVIF CRF 0-63 (lower better)."""
        assert MediaExtractorService._quality_to_avif_crf(quality) == expected_crf

    def test_clip_duration_capped_by_word_duration(self, animated_avif_service, video_file, tmp_path):
        """When configured clip duration exceeds word duration, ffmpeg -t should be word duration."""
        output_path = tmp_path / "clip.avif"
        mock_proc = _popen_mock()
        # config clip = 2.0s, word duration = 1.0s → expect -t 1.0
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            animated_avif_service._extract_animated_screenshot(
                video_file, start_time=5.0, duration=1.0, output_path=output_path
            )

        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("-t") + 1] == str(1.0)

    def test_clip_duration_floor_for_very_short_subtitles(self, animated_avif_service, video_file, tmp_path):
        """Floor very-short subtitles to 0.5s to avoid 0-frame clips."""
        output_path = tmp_path / "clip.avif"
        mock_proc = _popen_mock()
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            animated_avif_service._extract_animated_screenshot(
                video_file, start_time=5.0, duration=0.1, output_path=output_path
            )

        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("-t") + 1] == str(0.5)

    def test_match_audio_uses_padded_range_when_enabled(self, animated_avif_service, video_file, tmp_path):
        """match_audio=True shifts -ss back by padding and extends -t by 2*padding."""
        cfg = dataclasses.replace(
            animated_avif_service.config,
            screenshot_animated_match_audio=True,
            audio_padding=0.3,
        )
        animated_avif_service.config = cfg
        output_path = tmp_path / "clip.avif"
        mock_proc = _popen_mock()
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            animated_avif_service._extract_animated_screenshot(
                video_file, start_time=5.0, duration=1.0, output_path=output_path
            )

        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("-ss") + 1] == str(4.7)
        assert float(cmd[cmd.index("-t") + 1]) == pytest.approx(1.6)

    def test_match_audio_clamps_start_to_zero(self, animated_avif_service, video_file, tmp_path):
        """match_audio=True must not produce a negative -ss when padding exceeds start_time."""
        cfg = dataclasses.replace(
            animated_avif_service.config,
            screenshot_animated_match_audio=True,
            audio_padding=0.3,
        )
        animated_avif_service.config = cfg
        output_path = tmp_path / "clip.avif"
        mock_proc = _popen_mock()
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            animated_avif_service._extract_animated_screenshot(
                video_file, start_time=0.1, duration=1.0, output_path=output_path
            )

        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("-ss") + 1] == str(0.0)
        assert float(cmd[cmd.index("-t") + 1]) == pytest.approx(1.4)

    def test_match_audio_overrides_configured_duration(self, animated_avif_service, video_file, tmp_path):
        """match_audio=True bypasses the configured clip_duration cap."""
        cfg = dataclasses.replace(
            animated_avif_service.config,
            screenshot_animated_match_audio=True,
            audio_padding=0.3,
            screenshot_animated_clip_duration=2.0,
        )
        animated_avif_service.config = cfg
        output_path = tmp_path / "clip.avif"
        mock_proc = _popen_mock()
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            animated_avif_service._extract_animated_screenshot(
                video_file, start_time=5.0, duration=5.0, output_path=output_path
            )

        cmd = mock_popen.call_args[0][0]
        assert float(cmd[cmd.index("-t") + 1]) == pytest.approx(5.6)

    def test_match_audio_follows_an_edited_window(self, animated_avif_service, video_file, tmp_path):
        """ "Match audio" means match it — including a per-word curator edit."""
        cfg = dataclasses.replace(
            animated_avif_service.config,
            screenshot_animated_match_audio=True,
            audio_padding=0.3,
        )
        animated_avif_service.config = cfg
        output_path = tmp_path / "clip.avif"
        mock_proc = _popen_mock()
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            animated_avif_service._extract_animated_screenshot(
                video_file,
                start_time=5.0,
                duration=2.0,
                output_path=output_path,
                audio_window=(4.0, 5.5),
            )

        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("-ss") + 1] == str(4.0)
        assert cmd[cmd.index("-t") + 1] == str(5.5)

    def test_edited_window_ignored_when_not_matching_audio(self, animated_avif_service, video_file, tmp_path):
        """With match_audio off the clip keeps its own configured length."""
        cfg = dataclasses.replace(
            animated_avif_service.config,
            screenshot_animated_match_audio=False,
            screenshot_animated_clip_duration=2.0,
        )
        animated_avif_service.config = cfg
        output_path = tmp_path / "clip.avif"
        mock_proc = _popen_mock()
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            animated_avif_service._extract_animated_screenshot(
                video_file,
                start_time=5.0,
                duration=5.0,
                output_path=output_path,
                audio_window=(4.0, 5.5),
            )

        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("-ss") + 1] == str(5.0)
        assert cmd[cmd.index("-t") + 1] == str(2.0)

    def test_avif_command_shape(self, animated_avif_service, video_file, tmp_path):
        """AVIF ffmpeg command must include libsvtav1, CRF, loop, scale filter."""
        output_path = tmp_path / "clip.avif"
        mock_proc = _popen_mock()
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            animated_avif_service._extract_animated_screenshot(
                video_file, start_time=2.0, duration=3.0, output_path=output_path
            )

        cmd = mock_popen.call_args[0][0]
        assert cmd[0] == "ffmpeg"
        assert "-an" in cmd
        assert "-sn" in cmd
        assert cmd[cmd.index("-c:v") + 1] == "libsvtav1"
        assert "-crf" in cmd
        # default quality 30 → CRF 44
        assert cmd[cmd.index("-crf") + 1] == "44"
        assert cmd[cmd.index("-loop") + 1] == "0"
        # default fps 20, height 720
        vf = cmd[cmd.index("-vf") + 1]
        assert "fps=20" in vf
        assert vf.endswith(",scale=iw*sar:ih,setsar=1,scale=-2:720")
        assert cmd[-1] == str(output_path)

    def test_webp_command_shape(self, animated_webp_service, video_file, tmp_path):
        """WebP ffmpeg command must include libwebp_anim and -quality."""
        output_path = tmp_path / "clip.webp"
        mock_proc = _popen_mock()
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            animated_webp_service._extract_animated_screenshot(
                video_file, start_time=2.0, duration=3.0, output_path=output_path
            )

        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("-c:v") + 1] == "libwebp_anim"
        assert "-quality" in cmd
        # default quality 30 maps through as-is for webp
        assert cmd[cmd.index("-quality") + 1] == "30"
        assert cmd[cmd.index("-loop") + 1] == "0"

    def test_returns_false_when_encoder_missing(self, animated_avif_service, video_file, tmp_path):
        """Probe miss for required encoder → return False without calling ffmpeg."""
        output_path = tmp_path / "clip.avif"
        # Clear the test fixture priming so the probe runs.
        animated_avif_service._animated_encoder_ok.clear()

        encoder_probe = MagicMock()
        encoder_probe.returncode = 0
        encoder_probe.stdout = "V..... librav1e Some other encoder\n"  # no libsvtav1

        with patch(f"{MODULE}.subprocess.run", return_value=encoder_probe) as mock_run:
            result = animated_avif_service._extract_animated_screenshot(
                video_file, start_time=1.0, duration=2.0, output_path=output_path
            )

        assert result is False
        # subprocess.run called only for the probe, not for an encode pass
        assert mock_run.call_count == 1
        probe_cmd = mock_run.call_args_list[0][0][0]
        assert probe_cmd[:2] == ["ffmpeg", "-hide_banner"]
        assert "-encoders" in probe_cmd

    def test_encoder_probe_result_cached(self, animated_avif_service, video_file, tmp_path):
        """Encoder probe must run at most once across multiple calls."""
        output_path = tmp_path / "clip.avif"
        animated_avif_service._animated_encoder_ok.clear()

        # First call sees probe stdout; subsequent encode calls use cached miss.
        probe_result = MagicMock()
        probe_result.returncode = 0
        probe_result.stdout = "no relevant encoders here\n"

        with patch(f"{MODULE}.subprocess.run", return_value=probe_result) as mock_run:
            animated_avif_service._extract_animated_screenshot(video_file, 1.0, 2.0, output_path)
            animated_avif_service._extract_animated_screenshot(video_file, 1.0, 2.0, output_path)
            animated_avif_service._extract_animated_screenshot(video_file, 1.0, 2.0, output_path)

        # Exactly one probe call across all three extract attempts.
        assert mock_run.call_count == 1

    def test_animated_returns_false_on_ffmpeg_failure(self, animated_avif_service, video_file, tmp_path):
        """Non-zero ffmpeg exit on encode → return False."""
        output_path = tmp_path / "clip.avif"
        mock_proc = _popen_mock(returncode=1, stderr="encode failed")

        with patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc):
            result = animated_avif_service._extract_animated_screenshot(video_file, 1.0, 2.0, output_path)

        assert result is False

    def test_unrecognized_animated_format_skips_word_without_spawn(
        self, test_config, video_file, make_tokenized_word, recording_progress
    ):
        """screenshot_animated_format='gif' (unsupported) → word skipped, no ffmpeg spawn, no raise."""
        cfg = dataclasses.replace(test_config, screenshot_animated=True, screenshot_animated_format="gif")
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)
        words = [make_tokenized_word(lemma="食べる", start_time=1.0)]

        with (
            patch.object(svc, "_extract_audio", return_value=False),
            patch(f"{MODULE}.subprocess.Popen") as mock_popen,
            patch(f"{MODULE}.subprocess.run") as mock_run,
        ):
            result = svc.extract_media_batch(video_file, words, recording_progress)

        # The word is skipped (no screenshot), nothing is spawned, nothing raises.
        # OVH-043: a dropped word is counted in on_error's summary (non-fatal; run completes normally).
        assert result == []
        mock_popen.assert_not_called()
        mock_run.assert_not_called()
        assert recording_progress.errors == [("", "Audio or picture failed for 1 word(s).")]
        assert recording_progress.completes == 1


class TestResolveAnimatedFormat:
    """Tests for resolve_animated_format (the AVIF -> WebP fallback decision)."""

    def _svc(self, test_config, fmt, **encoders):
        cfg = dataclasses.replace(test_config, screenshot_animated=True, screenshot_animated_format=fmt)
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)
        for name, available in encoders.items():
            svc._animated_encoder_ok[name] = available
        return svc

    def test_configured_present_returns_configured_without_probing_webp(self, test_config):
        """AVIF configured + libsvtav1 present → 'avif'; libwebp_anim never probed."""
        svc = self._svc(test_config, "avif", libsvtav1=True)
        with patch(f"{MODULE}.subprocess.run") as mock_run:
            assert svc.resolve_animated_format() == "avif"
        mock_run.assert_not_called()
        assert "libwebp_anim" not in svc._animated_encoder_ok

    def test_avif_missing_falls_back_to_webp(self, test_config):
        svc = self._svc(test_config, "avif", libsvtav1=False, libwebp_anim=True)
        assert svc.resolve_animated_format() == "webp"

    def test_avif_and_webp_both_missing_returns_none(self, test_config):
        svc = self._svc(test_config, "avif", libsvtav1=False, libwebp_anim=False)
        assert svc.resolve_animated_format() is None

    def test_webp_configured_missing_returns_none(self, test_config):
        """A WebP-primary config has no further fallback — missing encoder → None."""
        svc = self._svc(test_config, "webp", libwebp_anim=False)
        assert svc.resolve_animated_format() is None

    def test_webp_configured_present_returns_webp(self, test_config):
        svc = self._svc(test_config, "webp", libwebp_anim=True)
        assert svc.resolve_animated_format() == "webp"

    def test_unknown_format_returned_unchanged_without_probe(self, test_config):
        """An unsupported format is a config error: returned as-is, no probe."""
        svc = self._svc(test_config, "gif")
        with patch(f"{MODULE}.subprocess.run") as mock_run:
            assert svc.resolve_animated_format() == "gif"
        mock_run.assert_not_called()


class TestAnimatedFormatFallbackWiring:
    """End-to-end wiring of the resolved animated format through extract_media."""

    def _avif_svc_missing_svtav1(self, test_config):
        cfg = dataclasses.replace(test_config, screenshot_animated=True, screenshot_animated_format="avif")
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)
        svc._animated_encoder_ok["libsvtav1"] = False
        svc._animated_encoder_ok["libwebp_anim"] = True
        return svc

    def test_extension_matches_webp_encoder(self, test_config, video_file, make_tokenized_word):
        """AVIF config + no libsvtav1 → the clip is libwebp_anim into a .webp filename."""
        svc = self._avif_svc_missing_svtav1(test_config)
        word = make_tokenized_word(lemma="食べる", start_time=1.5, duration=2.0)
        mock_proc = _popen_mock()
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
            patch.object(svc, "_extract_audio", return_value=False),
        ):
            result = svc.extract_media(video_file, word)

        cmd = mock_popen.call_args[0][0]
        assert "libwebp_anim" in cmd
        assert "libsvtav1" not in cmd
        assert cmd[-1].endswith(".webp")
        assert result.screenshot_filename == "食べる_1500_0.webp"

    def test_none_threaded_disables_screenshot_without_spawn(self, test_config, video_file, make_tokenized_word):
        """animated_format=None (animated unavailable) → no screenshot, no spawn."""
        cfg = dataclasses.replace(test_config, screenshot_animated=True, screenshot_animated_format="avif")
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)
        word = make_tokenized_word(lemma="食べる", start_time=1.0)
        with (
            patch.object(svc, "_extract_screenshot") as spy_screenshot,
            patch.object(svc, "_extract_audio", return_value=False),
        ):
            result = svc.extract_media(video_file, word, animated_format=None)

        spy_screenshot.assert_not_called()
        assert result.screenshot_path is None
        assert result.screenshot_filename is None

    def test_webp_primary_missing_encoder_drops_without_spawn(self, test_config, video_file, make_tokenized_word):
        """WebP-primary config + missing libwebp_anim → screenshot skipped, no spawn."""
        cfg = dataclasses.replace(test_config, screenshot_animated=True, screenshot_animated_format="webp")
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)
        svc._animated_encoder_ok["libwebp_anim"] = False
        word = make_tokenized_word(lemma="飲む", start_time=2.0)
        with (
            patch(f"{MODULE}.subprocess.Popen") as mock_popen,
            patch.object(svc, "_extract_audio", return_value=False),
        ):
            result = svc.extract_media(video_file, word)

        mock_popen.assert_not_called()
        assert result.screenshot_filename is None

    def test_batch_non_empty_via_webp_fallback(self, test_config, video_file, make_tokenized_word, recording_progress):
        """Regression for the reported bug: AVIF config + no libsvtav1 → words still mined via WebP."""
        svc = self._avif_svc_missing_svtav1(test_config)
        words = [make_tokenized_word(lemma="食べる", start_time=1.0)]
        mock_proc = _popen_mock()
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc),
            patch.object(Path, "exists", return_value=True),
            patch.object(svc, "_extract_audio", return_value=True),
        ):
            result = svc.extract_media_batch(video_file, words, recording_progress)

        assert len(result) == 1
        assert result[0][1].screenshot_filename.endswith(".webp")

    def test_not_animated_skips_resolve_and_uses_jpg(self, service, video_file, make_tokenized_word):
        """screenshot_animated=False → resolver never called, extension stays .jpg."""
        word = make_tokenized_word(lemma="食べる", start_time=1.0)
        with (
            patch.object(service, "resolve_animated_format") as spy_resolve,
            patch.object(service, "_extract_screenshot", return_value=True),
            patch.object(service, "_extract_audio", return_value=True),
        ):
            result = service.extract_media(video_file, word)

        spy_resolve.assert_not_called()
        assert result.screenshot_filename.endswith(".jpg")


class TestRunFfmpeg:
    """Tests for the shared _run_ffmpeg spawner."""

    def test_detaches_stdin_from_tty(self, service):
        """Popen must pass stdin=DEVNULL so a backgrounded ffmpeg can't read the
        controlling TTY (SIGTTIN stop → the extraction times out)."""
        with patch(f"{MODULE}.subprocess.Popen", return_value=_popen_mock()) as mock_popen:
            service._run_ffmpeg(["ffmpeg", "-i", "x", "out.mp3"], "Test op", timeout=5)

        assert mock_popen.call_args.kwargs["stdin"] == subprocess.DEVNULL

    def test_failure_logs_argv_and_more_than_the_last_stderr_line(self, service, caplog):
        """ffmpeg's cause sits 3-10 lines above the last line, so the tail ships too."""
        stderr = "\n".join(f"ffmpeg line {n}" for n in range(1, 9))
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=_popen_mock(returncode=1, stderr=stderr)),
            caplog.at_level(logging.DEBUG, logger=MODULE),
        ):
            assert service._run_ffmpeg(["ffmpeg", "-i", "x", "out.mp3"], "Test op", timeout=5) is False

        messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        # The pre-existing one-line summary keeps its wording.
        assert any("Test op failed: ffmpeg exit code 1: ffmpeg line 8" in m for m in messages)
        detail = next(m for m in messages if "argv=" in m)
        assert "ffmpeg -i x out.mp3" in detail
        assert "ffmpeg line 1" in detail and "ffmpeg line 8" in detail

    def test_success_logs_a_debug_ok_receipt(self, service, caplog):
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=_popen_mock()),
            caplog.at_level(logging.DEBUG, logger=MODULE),
        ):
            assert service._run_ffmpeg(["ffmpeg", "-i", "x", "out.mp3"], "Test op", timeout=5) is True

        assert any(r.getMessage().startswith("Test op ok: rc=0") for r in caplog.records)

    def test_spawn_failure_logs_the_argv_at_warning(self, service, caplog):
        """A binary that never executed is only diagnosable from its argv."""
        with (
            patch(f"{MODULE}.subprocess.Popen", side_effect=OSError("no such file")),
            caplog.at_level(logging.DEBUG, logger=MODULE),
        ):
            assert service._run_ffmpeg(["ffmpeg", "-i", "x", "out.mp3"], "Test op", timeout=5) is False

        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("argv=" in m and "ffmpeg -i x out.mp3" in m for m in warnings)
        assert any("no such file" in m for m in warnings)

    def test_timeout_logs_the_argv_at_warning(self, service, caplog):
        proc = _popen_mock()
        proc.communicate.side_effect = [subprocess.TimeoutExpired(cmd="ffmpeg", timeout=5), ("", "")]
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=proc),
            caplog.at_level(logging.DEBUG, logger=MODULE),
        ):
            assert service._run_ffmpeg(["ffmpeg", "-i", "x", "out.mp3"], "Test op", timeout=5) is False

        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("argv=" in m and "ffmpeg -i x out.mp3" in m for m in warnings)
        assert any("timed out" in m for m in warnings)


class TestResolveAudioWindow:
    """Tests for resolve_audio_window — the one place the clip window is decided."""

    def test_pads_both_sides_without_an_override(self, make_tokenized_word):
        """start = start - 0.3, duration = dur + 0.6 (pre-override behaviour)."""
        word = make_tokenized_word(start_time=5.0, end_time=7.0, duration=2.0)

        assert resolve_audio_window(word, 0.3) == (4.7, 2.6)

    def test_start_clamped_to_zero(self, make_tokenized_word):
        """A line that starts inside the padding cannot seek before the file."""
        word = make_tokenized_word(start_time=0.1, end_time=2.1, duration=2.0)

        start, _ = resolve_audio_window(word, 0.3)

        assert start == 0

    def test_clamped_start_keeps_the_padded_end(self, make_tokenized_word):
        word = make_tokenized_word(start_time=0.1, end_time=1.1, duration=1.0)

        start, duration = resolve_audio_window(word, 0.3)

        assert (start, start + duration) == pytest.approx((0.0, 1.4))

    def test_override_is_used_verbatim(self, make_tokenized_word):
        """The user typed the window they want; no padding is added on top."""
        word = make_tokenized_word(start_time=5.0, end_time=7.0, duration=2.0)
        word.clip_override = (4.0, 9.5)

        assert resolve_audio_window(word, 0.3) == (4.0, 5.5)

    def test_override_start_clamped_to_zero(self, make_tokenized_word):
        word = make_tokenized_word(start_time=1.0, end_time=3.0, duration=2.0)
        word.clip_override = (-2.0, 1.0)

        start, _ = resolve_audio_window(word, 0.3)

        assert start == 0

    def test_inverted_override_floors_at_min_clip(self, make_tokenized_word):
        """A window whose out precedes its in must not reach ffmpeg as -t <= 0."""
        word = make_tokenized_word(start_time=1.0, end_time=3.0, duration=2.0)
        word.clip_override = (5.0, 4.0)

        _, duration = resolve_audio_window(word, 0.3)

        assert duration == MIN_CLIP_SECONDS


class TestResolveScreenshotTime:
    """Tests for resolve_screenshot_time — the one place the frame is decided."""

    def test_default_is_the_offset_from_the_line_start(self, test_config, make_tokenized_word):
        word = make_tokenized_word(start_time=10.0, end_time=14.0, duration=4.0)

        assert resolve_screenshot_time(word, 10.0, 4.0, test_config.screenshot_offset) == 11.0

    def test_offset_is_capped_by_a_short_line(self, make_tokenized_word):
        """A 0.4s cue cannot take a frame 1.0s in — half the line is the ceiling."""
        word = make_tokenized_word(start_time=10.0, end_time=10.4, duration=0.4)

        assert resolve_screenshot_time(word, 10.0, 0.4, 1.0) == 10.2

    def test_override_wins(self, make_tokenized_word):
        word = make_tokenized_word(start_time=10.0, end_time=14.0, duration=4.0)
        word.screenshot_override = 12.5

        assert resolve_screenshot_time(word, 10.0, 4.0, 1.0) == 12.5

    def test_override_is_clamped_to_zero(self, make_tokenized_word):
        word = make_tokenized_word(start_time=0.5, end_time=2.0, duration=1.5)
        word.screenshot_override = -3.0

        assert resolve_screenshot_time(word, 0.5, 1.5, 1.0) == 0.0

    def test_no_word_gets_the_computed_default(self):
        """A caller holding no word asks for the default rather than restating it."""
        assert resolve_screenshot_time(None, 10.0, 4.0, 1.0) == 11.0


class TestExtractAudio:
    """Tests for _extract_audio method."""

    def test_encodes_the_window_it_is_given(self, service, video_file, tmp_path):
        """Should pass its window straight to ffmpeg, doing no timing math.

        Padding (and any per-word edit) is resolved by ``resolve_audio_window``
        in the caller; see TestResolveAudioWindow.
        """
        output_path = tmp_path / "output.mp3"
        output_path.write_bytes(b"\xff\xfbfake-mp3")

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
        ):
            service._extract_audio(video_file, 4.7, 2.6, output_path)

        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("-ss") + 1] == str(4.7)
        assert cmd[cmd.index("-t") + 1] == str(2.6)

    def test_maps_japanese_audio_stream(self, service, video_file, tmp_path):
        """Should use -map 0:{stream_index} when Japanese audio detected."""
        output_path = tmp_path / "output.mp3"
        output_path.write_bytes(b"\xff\xfbfake-mp3")

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(service, "_get_japanese_audio_stream", return_value=2),
        ):
            service._extract_audio(video_file, 1.0, 2.0, output_path)

        cmd = mock_popen.call_args[0][0]
        map_index = cmd.index("-map")
        assert cmd[map_index + 1] == "0:2"

    def test_falls_back_to_first_audio_stream(self, service, video_file, tmp_path):
        """Should use -map 0:a:0 when no Japanese audio stream detected."""
        output_path = tmp_path / "output.mp3"
        output_path.write_bytes(b"\xff\xfbfake-mp3")

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
        ):
            service._extract_audio(video_file, 1.0, 2.0, output_path)

        cmd = mock_popen.call_args[0][0]
        map_index = cmd.index("-map")
        assert cmd[map_index + 1] == "0:a:0"

    def test_first_stream_fallback_warns_once_per_file(self, service, video_file, tmp_path, caplog):
        """The fallback warning fires once per file, not once per clip (Issue #100)."""
        output_path = tmp_path / "output.mp3"
        output_path.write_bytes(b"\xff\xfbfake-mp3")

        with (
            patch(f"{MODULE}.subprocess.Popen", side_effect=lambda *a, **k: _popen_mock()),
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
            caplog.at_level("WARNING", logger="anki_miner.services.media_extractor"),
        ):
            service._extract_audio(video_file, 1.0, 2.0, output_path)
            service._extract_audio(video_file, 3.0, 4.0, output_path)
            service._extract_audio(video_file, 5.0, 6.0, output_path)

        warnings = [r for r in caplog.records if "using first audio stream" in r.message]
        assert len(warnings) == 1

        # Cache invalidation (start of the next episode run) re-arms the warning.
        service.invalidate_audio_stream_cache(video_file)
        with (
            patch(f"{MODULE}.subprocess.Popen", side_effect=lambda *a, **k: _popen_mock()),
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
            caplog.at_level("WARNING", logger="anki_miner.services.media_extractor"),
        ):
            service._extract_audio(video_file, 1.0, 2.0, output_path)

        warnings = [r for r in caplog.records if "using first audio stream" in r.message]
        assert len(warnings) == 2

    @pytest.mark.parametrize(("language", "name"), [("ja", "Japanese"), ("es", "Spanish")])
    def test_first_stream_fallback_warning_names_the_mining_language(
        self, test_config, video_file, caplog, language, name
    ):
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(dataclasses.replace(test_config, language=language))
        with caplog.at_level("WARNING", logger=MODULE):
            svc._warn_no_japanese_audio_once(video_file)
        assert [r.getMessage() for r in caplog.records] == [
            f"No {name} audio found in {video_file}, using first audio stream"
        ]

    def test_returns_false_on_nonzero_exit(self, service, video_file, tmp_path):
        """Should return False when ffmpeg exits with non-zero code."""
        output_path = tmp_path / "output.mp3"

        mock_proc = _popen_mock(returncode=1, stderr="error output")

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc),
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
        ):
            result = service._extract_audio(video_file, 1.0, 2.0, output_path)

        assert result is False

    def test_returns_false_on_exception(self, service, video_file, tmp_path):
        """Should return False when subprocess raises an exception."""
        output_path = tmp_path / "output.mp3"

        with (
            patch(
                f"{MODULE}.subprocess.Popen",
                side_effect=OSError("ffmpeg not found"),
            ),
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
        ):
            result = service._extract_audio(video_file, 1.0, 2.0, output_path)

        assert result is False

    def test_uses_libmp3lame_when_format_mp3(self, service, video_file, tmp_path):
        """Should pass -acodec libmp3lame when audio_format='mp3' (Issue #18)."""
        output_path = tmp_path / "out.mp3"
        output_path.write_bytes(b"\xff\xfbfake-mp3")

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
        ):
            service._extract_audio(video_file, 1.0, 2.0, output_path)

        cmd = mock_popen.call_args[0][0]
        codec_index = cmd.index("-acodec")
        assert cmd[codec_index + 1] == "libmp3lame"

    def test_uses_libopus_when_format_opus(self, test_config, video_file, tmp_path):
        """Should pass -acodec libopus when audio_format='opus' (Issue #18)."""
        cfg = dataclasses.replace(test_config, audio_format="opus", audio_bitrate=64)
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)
        svc._animated_encoder_ok["libopus"] = True

        output_path = tmp_path / "out.opus"
        output_path.write_bytes(b"OggS")

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(svc, "_get_japanese_audio_stream", return_value=None),
        ):
            svc._extract_audio(video_file, 1.0, 2.0, output_path)

        cmd = mock_popen.call_args[0][0]
        codec_index = cmd.index("-acodec")
        assert cmd[codec_index + 1] == "libopus"

    def test_passes_configured_bitrate(self, test_config, video_file, tmp_path):
        """Should pass -b:a {bitrate}k from config (Issue #18)."""
        cfg = dataclasses.replace(test_config, audio_bitrate=64)
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)
        svc._animated_encoder_ok["libmp3lame"] = True

        output_path = tmp_path / "out.mp3"
        output_path.write_bytes(b"\xff\xfbfake")

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(svc, "_get_japanese_audio_stream", return_value=None),
        ):
            svc._extract_audio(video_file, 1.0, 2.0, output_path)

        cmd = mock_popen.call_args[0][0]
        bitrate_index = cmd.index("-b:a")
        assert cmd[bitrate_index + 1] == "64k"

    def test_returns_false_when_encoder_unavailable(self, service, video_file, tmp_path):
        """Should hard-fail (return False) when the configured encoder is missing (Issue #18)."""
        output_path = tmp_path / "out.mp3"

        with (
            patch.object(service, "_check_encoder_available", return_value=False),
            patch(f"{MODULE}.subprocess.Popen") as mock_popen,
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
        ):
            result = service._extract_audio(video_file, 1.0, 2.0, output_path)

        assert result is False
        # No ffmpeg encode call should have been made.
        mock_popen.assert_not_called()

    def test_opus_is_mono(self, test_config, video_file, tmp_path):
        """-ac 1 for opus: mono speech, and it also avoids libopus's 5.1 channel-mapping error (Issue #18)."""
        cfg = dataclasses.replace(test_config, audio_format="opus", audio_bitrate=64)
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)
        svc._animated_encoder_ok["libopus"] = True

        output_path = tmp_path / "out.opus"
        output_path.write_bytes(b"OggS")

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(svc, "_get_japanese_audio_stream", return_value=None),
        ):
            svc._extract_audio(video_file, 1.0, 2.0, output_path)

        cmd = mock_popen.call_args[0][0]
        ac_index = cmd.index("-ac")
        assert cmd[ac_index + 1] == "1"

    def test_default_bitrate_is_96(self):
        assert AnkiMinerConfig().audio_bitrate == 96

    @pytest.mark.parametrize(
        ("audio_format", "bitrate", "expected"), [("opus", 320, "256k"), ("opus", 96, "96k"), ("mp3", 320, "320k")]
    )
    def test_opus_bitrate_capped_at_the_mono_ceiling(
        self, test_config, video_file, tmp_path, audio_format, bitrate, expected
    ):
        """libopus refuses more than 256 kbps for one channel; a saved 320 kbps opus setting must still cut audio."""
        cfg = dataclasses.replace(test_config, audio_format=audio_format, audio_bitrate=bitrate)
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)
        svc._animated_encoder_ok.update(libopus=True, libmp3lame=True)
        output_path = tmp_path / f"out.{audio_format}"
        output_path.write_bytes(b"x")

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=_popen_mock()) as mock_popen,
            patch.object(svc, "_get_japanese_audio_stream", return_value=None),
        ):
            svc._extract_audio(video_file, 1.0, 2.0, output_path)

        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("-b:a") + 1] == expected

    def test_mp3_is_mono(self, service, video_file, tmp_path):
        """A dialogue clip gains nothing from stereo, so MP3 is downmixed to mono too."""
        output_path = tmp_path / "out.mp3"
        output_path.write_bytes(b"\xff\xfbfake")

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
        ):
            service._extract_audio(video_file, 1.0, 2.0, output_path)

        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("-ac") + 1] == "1"

    def test_filename_extension_matches_format(self, test_config, video_file, make_tokenized_word, tmp_path):
        """extract_media should produce .opus filename when audio_format='opus' (Issue #18)."""
        cfg = dataclasses.replace(test_config, audio_format="opus", media_temp_folder=tmp_path)
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)

        word = make_tokenized_word(lemma="食べる", start_time=1.0, duration=2.0)

        with (
            patch.object(svc, "_extract_screenshot", return_value=True),
            patch.object(svc, "_extract_audio", return_value=True),
        ):
            result = svc.extract_media(video_file, word)

        assert result.audio_filename is not None
        assert result.audio_filename.endswith(".opus")


class TestGetJapaneseAudioStream:
    """Tests for _get_japanese_audio_stream method."""

    def _make_ffprobe_output(self, streams):
        """Helper to build ffprobe JSON output with the given stream descriptors.

        Each stream should be a dict with at least 'index' and 'language' keys.
        """
        stream_list = []
        for s in streams:
            entry = {"index": s["index"], "codec_type": "audio", "tags": {}}
            if "language" in s:
                entry["tags"]["language"] = s["language"]
            if "title" in s:
                entry["tags"]["title"] = s["title"]
            stream_list.append(entry)
        return json.dumps({"streams": stream_list})

    def test_untagged_stream_titled_in_the_mining_language(self, service, video_file):
        """A Blu-ray remux with titles and no tags maps the Japanese stream, not the first."""
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = self._make_ffprobe_output(
            [{"index": 1, "title": "English [Stereo]"}, {"index": 2, "title": "Japanese [Stereo]"}]
        )

        with patch(f"{DETECTOR_MODULE}.subprocess.run", return_value=mock_proc):
            assert service._get_japanese_audio_stream(video_file) == 2

    def test_returns_stream_index_when_japanese_found(self, service, video_file):
        """Should return the index of the Japanese audio stream."""
        ffprobe_json = self._make_ffprobe_output(
            [
                {"index": 0, "language": "eng"},
                {"index": 1, "language": "jpn"},
            ]
        )

        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = ffprobe_json

        with patch(f"{DETECTOR_MODULE}.subprocess.run", return_value=mock_proc):
            result = service._get_japanese_audio_stream(video_file)

        assert result == 1

    def test_returns_none_when_no_japanese_stream(self, service, video_file):
        """Should return None when no Japanese audio stream exists."""
        ffprobe_json = self._make_ffprobe_output(
            [
                {"index": 0, "language": "eng"},
                {"index": 1, "language": "fre"},
            ]
        )

        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = ffprobe_json

        with patch(f"{DETECTOR_MODULE}.subprocess.run", return_value=mock_proc):
            result = service._get_japanese_audio_stream(video_file)

        assert result is None

    def test_caches_result_for_same_video_file(self, service, video_file):
        """Should cache the result and not call ffprobe again for same file."""
        ffprobe_json = self._make_ffprobe_output(
            [
                {"index": 0, "language": "jpn"},
            ]
        )

        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = ffprobe_json

        with patch(f"{DETECTOR_MODULE}.subprocess.run", return_value=mock_proc) as mock_run:
            first = service._get_japanese_audio_stream(video_file)
            second = service._get_japanese_audio_stream(video_file)

        assert first == 0
        assert second == 0
        mock_run.assert_called_once()

    def test_handles_ffprobe_failure(self, service, video_file):
        """Should return None and cache when ffprobe returns non-zero."""
        mock_proc = MagicMock()
        mock_proc.returncode = 1
        mock_proc.stderr = "error"

        with patch(f"{DETECTOR_MODULE}.subprocess.run", return_value=mock_proc):
            result = service._get_japanese_audio_stream(video_file)

        assert result is None
        assert video_file in service._audio_stream_cache

    @pytest.mark.parametrize("lang_code", ["jpn", "ja", "japanese", "jp"])
    def test_detects_all_japanese_language_codes(self, service, tmp_path, lang_code):
        """Should detect Japanese audio for all recognized language codes."""
        # Use a unique video file per parametrize invocation to avoid cache
        vid = tmp_path / f"video_{lang_code}.mkv"
        ffprobe_json = self._make_ffprobe_output(
            [
                {"index": 3, "language": lang_code},
            ]
        )

        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = ffprobe_json

        with patch(f"{DETECTOR_MODULE}.subprocess.run", return_value=mock_proc):
            result = service._get_japanese_audio_stream(vid)

        assert result == 3


class TestExtractMediaBatch:
    """Tests for extract_media_batch method."""

    def test_returns_list_of_tuples(self, service, video_file, make_tokenized_word, tmp_path):
        """Should return a list of (word, media_data) tuples."""
        words = [
            make_tokenized_word(lemma="食べる", start_time=1.0),
            make_tokenized_word(lemma="飲む", start_time=3.0),
        ]

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            # Create real files so has_screenshot returns True
            ss = tmp_path / f"{word.lemma}.jpg"
            ss.write_bytes(b"\xff\xd8fake")
            from anki_miner.models import MediaData

            return MediaData(
                screenshot_path=ss,
                screenshot_filename=ss.name,
            )

        with patch.object(service, "extract_media", side_effect=fake_extract):
            result = service.extract_media_batch(video_file, words)

        assert len(result) == 2
        assert all(isinstance(pair, tuple) and len(pair) == 2 for pair in result)

    def test_filters_words_with_no_media(self, service, video_file, make_tokenized_word):
        """Should exclude words where extraction produced no media."""
        words = [
            make_tokenized_word(lemma="成功", start_time=1.0),
            make_tokenized_word(lemma="失敗", start_time=3.0),
        ]

        call_count = 0

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            nonlocal call_count
            call_count += 1
            from anki_miner.models import MediaData

            if word.lemma == "成功":
                # Create a real file so has_screenshot returns True
                p = service.config.media_temp_folder / "success.jpg"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"\xff\xd8fake")
                return MediaData(screenshot_path=p, screenshot_filename="success.jpg")
            else:
                # No media
                return MediaData()

        with patch.object(service, "extract_media", side_effect=fake_extract):
            result = service.extract_media_batch(video_file, words)

        # Only the successful word should be in results
        assert call_count == 2
        assert len(result) == 1
        assert result[0][0].lemma == "成功"

    def test_excludes_audio_only_results(self, service, video_file, make_tokenized_word):
        """Should exclude words that have audio but no screenshot."""
        words = [
            make_tokenized_word(lemma="音声のみ", start_time=1.0),
        ]

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            from anki_miner.models import MediaData

            audio = service.config.media_temp_folder / "audio.mp3"
            audio.parent.mkdir(parents=True, exist_ok=True)
            audio.write_bytes(b"\xff\xfbfake-mp3")
            return MediaData(audio_path=audio, audio_filename="audio.mp3")

        with patch.object(service, "extract_media", side_effect=fake_extract):
            result = service.extract_media_batch(video_file, words)

        assert len(result) == 0

    def test_audio_mapped_without_picture_keeps_audio_results(self, service, video_file, make_tokenized_word, tmp_path):
        word = make_tokenized_word(lemma="音声のみ", start_time=1.0)
        audio = tmp_path / "audio.mp3"
        audio.write_bytes(b"audio")

        with patch.object(
            service,
            "extract_media",
            return_value=MediaData(audio_path=audio, audio_filename=audio.name),
        ):
            result = service.extract_media_batch(
                video_file,
                [word],
                include_screenshot=False,
                include_audio=True,
            )

        assert result == [(word, MediaData(audio_path=audio, audio_filename=audio.name))]

    def test_reports_progress_via_callback(
        self, service, video_file, make_tokenized_word, recording_progress, tmp_path
    ):
        """Should call progress callbacks: on_start, on_progress, on_complete."""
        words = [
            make_tokenized_word(lemma="食べる", start_time=1.0),
            make_tokenized_word(lemma="飲む", start_time=3.0),
        ]

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            from anki_miner.models import MediaData

            ss = tmp_path / f"{word.lemma}_prog.jpg"
            ss.write_bytes(b"\xff\xd8fake")
            return MediaData(screenshot_path=ss, screenshot_filename=ss.name)

        with patch.object(service, "extract_media", side_effect=fake_extract):
            service.extract_media_batch(video_file, words, recording_progress)

        assert len(recording_progress.starts) == 1
        assert recording_progress.starts[0] == (2, "Extracting media")
        assert len(recording_progress.progresses) == 2
        assert recording_progress.completes == 1

    def test_handles_exception_from_individual_extraction(
        self, service, video_file, make_tokenized_word, recording_progress, tmp_path
    ):
        """Should catch per-word exceptions and report via on_error."""
        words = [
            make_tokenized_word(surface="良い", lemma="良い", start_time=1.0),
            make_tokenized_word(surface="悪い", lemma="悪い", start_time=3.0),
        ]

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            if word.lemma == "悪い":
                raise RuntimeError("ffmpeg exploded")
            from anki_miner.models import MediaData

            ss = tmp_path / "good.jpg"
            ss.write_bytes(b"\xff\xd8fake")
            audio = tmp_path / "good.mp3"
            audio.write_bytes(b"\xff\xfbfake")
            return MediaData(
                screenshot_path=ss,
                screenshot_filename="good.jpg",
                audio_path=audio,
                audio_filename="good.mp3",
            )

        with patch.object(service, "extract_media", side_effect=fake_extract):
            result = service.extract_media_batch(video_file, words, recording_progress)

        # Only the successful word should be in results
        assert len(result) == 1
        assert result[0][0].lemma == "良い"
        # The error should be reported for the exception case only
        assert recording_progress.errors == [("", "Audio or picture failed for 1 word(s): ffmpeg exploded")]


class TestExtractCoverArt:
    """Tests for extract_cover_art (audiobook attached_pic extraction)."""

    @pytest.fixture
    def audiobook_file(self, tmp_path):
        """A fake audiobook file that exists on disk (stat must succeed)."""
        f = tmp_path / "book.m4b"
        f.write_bytes(b"fake-m4b-content")
        return f

    @staticmethod
    def _expected_cover_name(media_file: Path) -> str:
        import hashlib

        digest = hashlib.sha1(f"{media_file}:{media_file.stat().st_size}".encode(), usedforsecurity=False).hexdigest()[
            :12
        ]
        return f"audiobook_cover_{digest}.jpg"

    def test_correct_ffmpeg_args_and_deterministic_filename(self, service, audiobook_file, tmp_path):
        """Should map the attached_pic stream to a single jpg with a content-keyed name."""
        mock_proc = _popen_mock()
        expected_name = self._expected_cover_name(audiobook_file)

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            result = service.extract_cover_art(audiobook_file, tmp_path)

        assert result == tmp_path / expected_name
        cmd = mock_popen.call_args[0][0]
        assert cmd[0] == "ffmpeg"
        assert "-y" in cmd
        assert cmd[cmd.index("-i") + 1] == str(audiobook_file)
        assert cmd[cmd.index("-map") + 1] == "0:v:0"
        assert cmd[cmd.index("-frames:v") + 1] == "1"
        assert cmd[-1] == str(tmp_path / expected_name)

    def test_same_file_yields_same_filename_across_calls(self, service, audiobook_file, tmp_path):
        """Deterministic name lets AnkiConnect dedup the cover across cards and runs."""
        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc),
            patch.object(Path, "exists", return_value=True),
        ):
            first = service.extract_cover_art(audiobook_file, tmp_path)
            second = service.extract_cover_art(audiobook_file, tmp_path)

        assert first is not None
        assert first == second

    def test_returns_none_on_ffmpeg_failure(self, service, audiobook_file, tmp_path):
        """No attached_pic stream → ffmpeg exits non-zero → None."""
        mock_proc = _popen_mock(returncode=1, stderr="Stream map '0:v' matches no streams")

        with patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc):
            result = service.extract_cover_art(audiobook_file, tmp_path)

        assert result is None

    def test_returns_none_when_output_missing_despite_success(self, service, audiobook_file, tmp_path):
        """ffmpeg exit 0 but no file on disk → None."""
        mock_proc = _popen_mock()

        with patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc):
            result = service.extract_cover_art(audiobook_file, tmp_path)

        assert result is None

    def test_returns_none_when_media_file_missing(self, service, tmp_path):
        """Unstatable input file → None without spawning ffmpeg."""
        ghost = tmp_path / "missing.m4b"

        with patch(f"{MODULE}.subprocess.Popen") as mock_popen:
            result = service.extract_cover_art(ghost, tmp_path)

        assert result is None
        mock_popen.assert_not_called()


class TestAudioOnlyMode:
    """Tests for audio_only mode (audiobook mining, Issue #71)."""

    @pytest.fixture
    def audiobook_file(self, tmp_path):
        """A fake audiobook file that exists on disk."""
        f = tmp_path / "book.m4b"
        f.write_bytes(b"fake-m4b-content")
        return f

    def _fake_audio_extract(self, tmp_path):
        """Build an extract_media side_effect producing audio-only MediaData."""

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            from anki_miner.models import MediaData

            audio = tmp_path / f"{word.lemma}_audio.mp3"
            audio.write_bytes(b"\xff\xfbfake-mp3")
            return MediaData(audio_path=audio, audio_filename=audio.name)

        return fake_extract

    def test_extract_media_audio_only_skips_screenshot_ffmpeg(self, service, audiobook_file, make_tokenized_word):
        """audio_only=True must never spawn a screenshot ffmpeg process."""
        word = make_tokenized_word(lemma="食べる", start_time=1.0, duration=2.0)

        with (
            patch(f"{MODULE}.subprocess.Popen") as mock_popen,
            patch.object(service, "_extract_audio", return_value=True),
        ):
            result = service.extract_media(audiobook_file, word, audio_only=True)

        # No ffmpeg spawned at all: screenshot skipped, audio mocked out.
        mock_popen.assert_not_called()
        assert result.screenshot_path is None
        assert result.screenshot_filename is None
        assert result.audio_path is not None

    def test_default_audio_only_false_still_extracts_screenshot(self, service, audiobook_file, make_tokenized_word):
        """Regression: without audio_only, the screenshot path runs as before."""
        word = make_tokenized_word(lemma="食べる", start_time=1.0, duration=2.0)

        with (
            patch.object(service, "_extract_screenshot", return_value=True) as mock_ss,
            patch.object(service, "_extract_audio", return_value=True),
        ):
            result = service.extract_media(audiobook_file, word)

        mock_ss.assert_called_once()
        assert result.screenshot_path is not None

    def test_batch_extracts_cover_art_exactly_once(self, service, audiobook_file, make_tokenized_word, tmp_path):
        """Cover art is per-book, not per-word: one extraction per batch."""
        words = [
            make_tokenized_word(lemma="食べる", start_time=1.0),
            make_tokenized_word(lemma="飲む", start_time=3.0),
            make_tokenized_word(lemma="読む", start_time=5.0),
        ]
        cover = tmp_path / "audiobook_cover_abc123def456.jpg"
        cover.write_bytes(b"\xff\xd8fake-jpeg")

        with (
            patch.object(service, "extract_cover_art", return_value=cover) as mock_cover,
            patch.object(service, "extract_media", side_effect=self._fake_audio_extract(tmp_path)),
        ):
            result = service.extract_media_batch(audiobook_file, words, audio_only=True)

        mock_cover.assert_called_once()
        assert len(result) == 3

    def test_batch_assigns_shared_cover_to_every_word(self, service, audiobook_file, make_tokenized_word, tmp_path):
        """Every word's MediaData carries the same cover path/filename."""
        words = [
            make_tokenized_word(lemma="食べる", start_time=1.0),
            make_tokenized_word(lemma="飲む", start_time=3.0),
        ]
        cover = tmp_path / "audiobook_cover_abc123def456.jpg"
        cover.write_bytes(b"\xff\xd8fake-jpeg")

        with (
            patch.object(service, "extract_cover_art", return_value=cover),
            patch.object(service, "extract_media", side_effect=self._fake_audio_extract(tmp_path)),
        ):
            result = service.extract_media_batch(audiobook_file, words, audio_only=True)

        assert len(result) == 2
        for _, media in result:
            assert media.screenshot_path == cover
            assert media.screenshot_filename == cover.name

    def test_picture_only_batch_keeps_words_without_cover(self, service, audiobook_file, make_tokenized_word):
        words = [
            make_tokenized_word(lemma="食べる", start_time=1.0),
            make_tokenized_word(lemma="飲む", start_time=3.0),
        ]

        def fake_extract(_video_file, word, temp_folder=None, **kwargs):
            return MediaData(audio_filename=f"{word.lemma}.mp3")

        with (
            patch.object(service, "extract_cover_art", return_value=None),
            patch.object(service, "extract_media", side_effect=fake_extract),
        ):
            result = service.extract_media_batch(
                audiobook_file,
                words,
                audio_only=True,
                include_screenshot=True,
                include_audio=False,
            )

        media_by_lemma = {word.lemma: media for word, media in result}
        assert {lemma: media.audio_filename for lemma, media in media_by_lemma.items()} == {
            word.lemma: f"{word.lemma}.mp3" for word in words
        }
        assert all(media.screenshot_path is None for media in media_by_lemma.values())

    def test_picture_only_batch_shares_cover_with_every_word(
        self, service, audiobook_file, make_tokenized_word, tmp_path
    ):
        words = [
            make_tokenized_word(lemma="食べる", start_time=1.0),
            make_tokenized_word(lemma="飲む", start_time=3.0),
        ]
        cover = tmp_path / "audiobook_cover_abc123def456.jpg"
        cover.write_bytes(b"\xff\xd8fake-jpeg")

        def fake_extract(_video_file, word, temp_folder=None, **kwargs):
            return MediaData(audio_filename=f"{word.lemma}.mp3")

        with (
            patch.object(service, "extract_cover_art", return_value=cover),
            patch.object(service, "extract_media", side_effect=fake_extract),
        ):
            result = service.extract_media_batch(
                audiobook_file,
                words,
                audio_only=True,
                include_screenshot=True,
                include_audio=False,
            )

        media_by_lemma = {word.lemma: media for word, media in result}
        assert {lemma: media.audio_filename for lemma, media in media_by_lemma.items()} == {
            word.lemma: f"{word.lemma}.mp3" for word in words
        }
        assert all(media.screenshot_path == cover for media in media_by_lemma.values())
        assert all(media.screenshot_filename == cover.name for media in media_by_lemma.values())

    def test_batch_filter_keeps_has_audio_drops_audio_failed(
        self, service, audiobook_file, make_tokenized_word, tmp_path
    ):
        """audio_only filter keys on has_audio: audio-failed words are dropped."""
        words = [
            make_tokenized_word(lemma="成功", start_time=1.0),
            make_tokenized_word(lemma="失敗", start_time=3.0),
        ]

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            from anki_miner.models import MediaData

            if word.lemma == "成功":
                audio = tmp_path / "ok.mp3"
                audio.write_bytes(b"\xff\xfbfake-mp3")
                return MediaData(audio_path=audio, audio_filename="ok.mp3")
            return MediaData()  # audio extraction failed

        with (
            patch.object(service, "extract_cover_art", return_value=None),
            patch.object(service, "extract_media", side_effect=fake_extract),
        ):
            result = service.extract_media_batch(audiobook_file, words, audio_only=True)

        assert len(result) == 1
        assert result[0][0].lemma == "成功"

    def test_missing_cover_art_never_excludes_words(self, service, audiobook_file, make_tokenized_word, tmp_path):
        """No embedded cover → screenshot fields stay None, words still kept."""
        words = [make_tokenized_word(lemma="食べる", start_time=1.0)]

        with (
            patch.object(service, "extract_cover_art", return_value=None),
            patch.object(service, "extract_media", side_effect=self._fake_audio_extract(tmp_path)),
        ):
            result = service.extract_media_batch(audiobook_file, words, audio_only=True)

        assert len(result) == 1
        _, media = result[0]
        assert media.screenshot_path is None
        assert media.screenshot_filename is None
        assert media.has_audio

    def test_batch_forwards_audio_only_to_extract_media(self, service, audiobook_file, make_tokenized_word, tmp_path):
        """extract_media_batch must pass audio_only=True to every extract_media call."""
        words = [make_tokenized_word(lemma="食べる", start_time=1.0)]

        with (
            patch.object(service, "extract_cover_art", return_value=None),
            patch.object(service, "extract_media", side_effect=self._fake_audio_extract(tmp_path)) as mock_em,
        ):
            service.extract_media_batch(audiobook_file, words, audio_only=True)

        mock_em.assert_called_once()
        _, kwargs = mock_em.call_args
        assert kwargs.get("audio_only") is True

    def test_batch_forwards_proc_registry_to_extract_cover_art(
        self, service, audiobook_file, make_tokenized_word, tmp_path
    ):
        """Cover extraction must join the batch's cancel registry so kill_all reaches it."""
        from anki_miner.services.media_extractor import _FfmpegProcRegistry

        words = [make_tokenized_word(lemma="食べる", start_time=1.0)]

        with (
            patch.object(service, "extract_cover_art", return_value=None) as mock_cover,
            patch.object(service, "extract_media", side_effect=self._fake_audio_extract(tmp_path)),
        ):
            service.extract_media_batch(audiobook_file, words, audio_only=True)

        mock_cover.assert_called_once()
        _, kwargs = mock_cover.call_args
        assert isinstance(kwargs.get("proc_registry"), _FfmpegProcRegistry)

    def test_precancelled_batch_skips_cover_art_and_returns_empty(
        self, service, audiobook_file, make_tokenized_word, tmp_path
    ):
        """Cancellation set before the batch starts must not run cover extraction."""
        words = [make_tokenized_word(lemma="食べる", start_time=1.0)]

        with (
            patch.object(service, "extract_cover_art") as mock_cover,
            patch.object(service, "extract_media", side_effect=self._fake_audio_extract(tmp_path)),
        ):
            result = service.extract_media_batch(audiobook_file, words, cancelled_check=lambda: True, audio_only=True)

        mock_cover.assert_not_called()
        assert result == []

    def test_default_batch_does_not_extract_cover_art(self, service, video_file, make_tokenized_word, tmp_path):
        """Regression: audio_only=False keeps the screenshot filter and skips cover art."""
        words = [make_tokenized_word(lemma="食べる", start_time=1.0)]

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            from anki_miner.models import MediaData

            ss = tmp_path / "shot.jpg"
            ss.write_bytes(b"\xff\xd8fake")
            return MediaData(screenshot_path=ss, screenshot_filename="shot.jpg")

        with (
            patch.object(service, "extract_cover_art") as mock_cover,
            patch.object(service, "extract_media", side_effect=fake_extract),
        ):
            result = service.extract_media_batch(video_file, words)

        mock_cover.assert_not_called()
        assert len(result) == 1


def _make_audio_stream(audio_index: int, global_index: int) -> AudioStream:
    return AudioStream(
        global_index=global_index,
        audio_index=audio_index,
        language_tag=None,
        title_tag=None,
        codec="aac",
        channels=2,
        is_default=(audio_index == 0),
    )


class TestAudioTrackOverride:
    """Tests for the audio_track_override feature in MediaExtractorService."""

    def test_auto_selection_maps_later_default_japanese_global_index(self, service, video_file, tmp_path):
        output_path = tmp_path / "out.mp3"
        output_path.write_bytes(b"\xff\xfbfake")
        probe_output = json.dumps(
            {
                "streams": [
                    {
                        "index": 2,
                        "codec_type": "audio",
                        "tags": {"language": "jpn", "title": "Commentary"},
                        "disposition": {"default": 0},
                    },
                    {
                        "index": 5,
                        "codec_type": "audio",
                        "tags": {"language": "ja-JP", "title": "Main"},
                        "disposition": {"default": 1},
                    },
                ]
            }
        )

        with (
            patch(
                f"{DETECTOR_MODULE}.subprocess.run",
                return_value=MagicMock(returncode=0, stdout=probe_output),
            ),
            patch(f"{MODULE}.subprocess.Popen", return_value=_popen_mock()) as mock_popen,
        ):
            result = service._extract_audio(video_file, 1.0, 2.0, output_path)

        assert result is True
        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("-map") + 1] == "0:5"

    # ------------------------------------------------------------------
    # 1. Override produces the correct -map arg
    # ------------------------------------------------------------------
    def test_override_produces_correct_map_arg(self, service, video_file, tmp_path):
        """audio_track_override=1 should map to the global_index of audio_index=1."""
        output_path = tmp_path / "out.mp3"
        output_path.write_bytes(b"\xff\xfbfake")

        streams = [
            _make_audio_stream(audio_index=0, global_index=1),
            _make_audio_stream(audio_index=1, global_index=2),
            _make_audio_stream(audio_index=2, global_index=3),
        ]

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.list_audio_streams", return_value=streams) as mock_list,
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
        ):
            result = service._extract_audio(video_file, 1.0, 2.0, output_path, audio_track_override=1)

        assert result is True
        cmd = mock_popen.call_args[0][0]
        map_idx = cmd.index("-map")
        assert cmd[map_idx + 1] == "0:2"
        mock_list.assert_called_once_with(video_file, ffprobe_cmd="ffprobe")

    # ------------------------------------------------------------------
    # 2. Override=None preserves JP auto path; list_audio_streams NOT called
    # ------------------------------------------------------------------
    def test_override_none_uses_jp_auto_path(self, service, video_file, tmp_path):
        """When override is None, JP auto-detect is used and list_audio_streams is not called."""
        output_path = tmp_path / "out.mp3"
        output_path.write_bytes(b"\xff\xfbfake")

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.find_japanese_audio_stream") as mock_find_jp,
            patch(f"{MODULE}.list_audio_streams") as mock_list,
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
        ):
            from anki_miner.utils.audio_track_detector import AudioStream

            mock_find_jp.return_value = AudioStream(
                global_index=2,
                audio_index=0,
                language_tag="jpn",
                title_tag=None,
                codec=None,
                channels=None,
                is_default=False,
            )

            result = service._extract_audio(video_file, 1.0, 2.0, output_path, audio_track_override=None)

        assert result is True
        cmd = mock_popen.call_args[0][0]
        map_idx = cmd.index("-map")
        assert cmd[map_idx + 1] == "0:2"
        mock_list.assert_not_called()

    # ------------------------------------------------------------------
    # 3. Override beats auto-detection; find_japanese_audio_stream NOT called
    # ------------------------------------------------------------------
    def test_override_beats_auto_detection(self, service, video_file, tmp_path):
        """Override wins over JP auto-detect; find_japanese_audio_stream must not be called."""
        output_path = tmp_path / "out.mp3"
        output_path.write_bytes(b"\xff\xfbfake")

        streams = [
            _make_audio_stream(audio_index=0, global_index=1),
            _make_audio_stream(audio_index=1, global_index=5),
        ]

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.find_japanese_audio_stream") as mock_find_jp,
            patch(f"{MODULE}.list_audio_streams", return_value=streams),
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
        ):
            result = service._extract_audio(video_file, 1.0, 2.0, output_path, audio_track_override=1)

        assert result is True
        cmd = mock_popen.call_args[0][0]
        map_idx = cmd.index("-map")
        assert cmd[map_idx + 1] == "0:5"
        mock_find_jp.assert_not_called()

    # ------------------------------------------------------------------
    # 4. Override out of range falls back to JP auto; warning logged
    # ------------------------------------------------------------------
    def test_override_out_of_range_falls_back(self, service, video_file, tmp_path, caplog):
        """When override audio_index doesn't exist, fall back to JP inline filter and log a warning.

        find_japanese_audio_stream must NOT be called; the fallback applies the same tag-then-title
        pick to the already-cached stream list.
        """
        import logging

        output_path = tmp_path / "out.mp3"
        output_path.write_bytes(b"\xff\xfbfake")

        # Stream has a Japanese language tag so the inline JP filter can pick it up.
        from anki_miner.utils import AudioStream

        jp_stream = AudioStream(
            global_index=2,
            audio_index=0,
            language_tag="jpn",
            title_tag=None,
            codec="aac",
            channels=2,
            is_default=True,
        )
        streams = [jp_stream]

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.list_audio_streams", return_value=streams),
            patch(f"{MODULE}.find_japanese_audio_stream") as mock_find_jp,
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            caplog.at_level(logging.WARNING, logger="anki_miner.services.media_extractor"),
        ):
            result = service._extract_audio(video_file, 1.0, 2.0, output_path, audio_track_override=99)

        assert result is True
        cmd = mock_popen.call_args[0][0]
        map_idx = cmd.index("-map")
        assert cmd[map_idx + 1] == "0:2"
        assert any("audio_track_override=99" in r.message for r in caplog.records)
        # Fallback uses cached stream list inline — find_japanese_audio_stream must not be called.
        mock_find_jp.assert_not_called()

    def test_override_out_of_range_falls_back_to_title_match(self, service, video_file):
        """The out-of-range fallback reads untagged titles like auto-detect does."""
        streams = [
            dataclasses.replace(_make_audio_stream(audio_index=0, global_index=1), title_tag="English"),
            dataclasses.replace(_make_audio_stream(audio_index=1, global_index=2), title_tag="Japanese"),
        ]
        with patch(f"{MODULE}.list_audio_streams", return_value=streams):
            assert service._resolve_audio_track_global_index(video_file, 99) == 2

    # ------------------------------------------------------------------
    # 5. Override=0 is a valid first-track index, not a falsy sentinel
    # ------------------------------------------------------------------
    def test_override_zero_is_valid_first_audio_track(self, service, video_file, tmp_path):
        """audio_track_override=0 is a valid index (first audio track), not a falsy 'no override' value.

        Guards against regressions where someone writes `if not audio_track_override:`
        instead of `if audio_track_override is None:`.
        """
        output_path = tmp_path / "out.mp3"
        output_path.write_bytes(b"\xff\xfbfake")

        # One stream: audio_index=0 maps to global_index=3 (e.g. video + sub tracks before it).
        streams = [_make_audio_stream(audio_index=0, global_index=3)]

        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.list_audio_streams", return_value=streams),
            patch(f"{MODULE}.find_japanese_audio_stream") as mock_find_jp,
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
        ):
            result = service._extract_audio(video_file, 1.0, 2.0, output_path, audio_track_override=0)

        assert result is True
        cmd = mock_popen.call_args[0][0]
        map_idx = cmd.index("-map")
        assert cmd[map_idx + 1] == "0:3"
        # Override is set (even though it's 0) — JP auto-detect must not be triggered.
        mock_find_jp.assert_not_called()

    # ------------------------------------------------------------------
    # 7. Both absent → 0:a:0 (existing behavior preserved)
    # ------------------------------------------------------------------
    def test_both_absent_uses_first_stream(self, service, video_file, tmp_path):
        """When override is None and JP auto-detect returns None, use 0:a:0."""
        output_path = tmp_path / "out.mp3"
        output_path.write_bytes(b"\xff\xfbfake")

        mock_proc = _popen_mock()

        with (
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
        ):
            result = service._extract_audio(video_file, 1.0, 2.0, output_path, audio_track_override=None)

        assert result is True
        cmd = mock_popen.call_args[0][0]
        map_idx = cmd.index("-map")
        assert cmd[map_idx + 1] == "0:a:0"

    # ------------------------------------------------------------------
    # 8. Cache hit: list_audio_streams called only once per file
    # ------------------------------------------------------------------
    def test_stream_list_cached_across_calls(self, service, video_file):
        """_list_audio_streams_cached must call list_audio_streams only once per video file."""
        streams = [_make_audio_stream(audio_index=0, global_index=1)]

        with patch(f"{MODULE}.list_audio_streams", return_value=streams) as mock_list:
            first = service._list_audio_streams_cached(video_file)
            second = service._list_audio_streams_cached(video_file)

        assert first == streams
        assert second == streams
        mock_list.assert_called_once_with(video_file, ffprobe_cmd="ffprobe")

    # ------------------------------------------------------------------
    # 8b. invalidate_audio_stream_cache forces re-probe on next call
    # ------------------------------------------------------------------
    def test_invalidate_audio_stream_cache_forces_reprobe(self, service, video_file):
        """After invalidation, the next _list_audio_streams_cached must re-probe.

        Guards against cross-run staleness: the cache is populated within a
        process_episode run (perf win) but the orchestrator calls
        invalidate_audio_stream_cache at the start of each run so a file
        replaced on disk between runs cannot leave the resolver matching
        against stale ffprobe output.
        """
        streams = [_make_audio_stream(audio_index=0, global_index=1)]

        with patch(f"{MODULE}.list_audio_streams", return_value=streams) as mock_list:
            service._list_audio_streams_cached(video_file)
            service._list_audio_streams_cached(video_file)
            assert mock_list.call_count == 1

            service.invalidate_audio_stream_cache(video_file)

            service._list_audio_streams_cached(video_file)
            assert mock_list.call_count == 2

    def test_invalidate_audio_stream_cache_clears_all_when_path_none(self, service, video_file, tmp_path):
        """Passing None clears every cached entry across all files."""
        other_file = tmp_path / "other.mkv"
        other_file.write_bytes(b"fake")
        streams = [_make_audio_stream(audio_index=0, global_index=1)]

        with patch(f"{MODULE}.list_audio_streams", return_value=streams) as mock_list:
            service._list_audio_streams_cached(video_file)
            service._list_audio_streams_cached(other_file)
            assert mock_list.call_count == 2

            service.invalidate_audio_stream_cache(None)

            service._list_audio_streams_cached(video_file)
            service._list_audio_streams_cached(other_file)
            assert mock_list.call_count == 4

    def test_invalidate_audio_stream_cache_unknown_path_is_noop(self, service, tmp_path):
        """Invalidating a file never cached should not raise."""
        ghost = tmp_path / "ghost.mkv"
        # Must not raise.
        service.invalidate_audio_stream_cache(ghost)

    # ------------------------------------------------------------------
    # 9. extract_media_batch forwards override to extract_media
    # ------------------------------------------------------------------
    def test_extract_media_batch_forwards_override(self, service, video_file, make_tokenized_word, tmp_path):
        """extract_media_batch must pass audio_track_override to every extract_media call."""
        words = [make_tokenized_word(lemma="食べる", start_time=1.0)]

        ss = tmp_path / "食べる_1000.jpg"
        ss.write_bytes(b"\xff\xd8fake")
        from anki_miner.models import MediaData

        fake_media = MediaData(screenshot_path=ss, screenshot_filename=ss.name)

        with patch.object(service, "extract_media", return_value=fake_media) as mock_em:
            service.extract_media_batch(video_file, words, audio_track_override=2)

        mock_em.assert_called_once()
        _, kwargs = mock_em.call_args
        assert kwargs.get("audio_track_override") == 2


class TestFfmpegResolverWiring:
    """The media extractor routes ffmpeg/ffprobe through the resolver.

    In dev/tests (non-frozen, no override) the resolver returns the bare
    literal, so the default-config cases below assert ``cmd[0] == "ffmpeg"``.
    A config override pointing at a real file must surface at ``cmd[0]``.
    """

    def test_static_screenshot_uses_config_override(self, test_config, video_file, tmp_path):
        """When config.ffmpeg_location is a real file, it becomes cmd[0]."""
        fake_ffmpeg = tmp_path / "my_ffmpeg"
        fake_ffmpeg.write_text("#!/bin/sh\n")
        fake_ffmpeg.chmod(0o755)
        cfg = dataclasses.replace(test_config, ffmpeg_location=str(fake_ffmpeg))
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)

        output_path = tmp_path / "shot.jpg"
        mock_proc = _popen_mock()
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(Path, "exists", return_value=True),
        ):
            svc._extract_screenshot(video_file, 1.0, 2.0, output_path)

        cmd = mock_popen.call_args[0][0]
        assert cmd[0] == str(fake_ffmpeg)

    def test_audio_uses_config_override(self, test_config, video_file, tmp_path):
        """Audio extraction command cmd[0] honours config.ffmpeg_location."""
        fake_ffmpeg = tmp_path / "my_ffmpeg"
        fake_ffmpeg.write_text("#!/bin/sh\n")
        fake_ffmpeg.chmod(0o755)
        cfg = dataclasses.replace(test_config, ffmpeg_location=str(fake_ffmpeg))
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)
        svc._animated_encoder_ok["libmp3lame"] = True
        svc._animated_encoder_ok["libopus"] = True

        output_path = tmp_path / "clip.mp3"
        output_path.write_bytes(b"\xff\xfbfake-mp3")
        mock_proc = _popen_mock()
        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(svc, "_get_japanese_audio_stream", return_value=None),
        ):
            svc._extract_audio(video_file, 1.0, 2.0, output_path)

        cmd = mock_popen.call_args[0][0]
        assert cmd[0] == str(fake_ffmpeg)

    def test_encoder_probe_uses_config_override(self, test_config, tmp_path):
        """_check_encoder_available probe cmd[0] honours config.ffmpeg_location."""
        fake_ffmpeg = tmp_path / "my_ffmpeg"
        fake_ffmpeg.write_text("#!/bin/sh\n")
        fake_ffmpeg.chmod(0o755)
        cfg = dataclasses.replace(test_config, ffmpeg_location=str(fake_ffmpeg))
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)

        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = "libmp3lame"
        with patch(f"{MODULE}.subprocess.run", return_value=mock_proc) as mock_run:
            assert svc._check_encoder_available("libmp3lame") is True

        cmd = mock_run.call_args[0][0]
        assert cmd[0] == str(fake_ffmpeg)
        assert mock_run.call_args.kwargs["stdin"] is subprocess.DEVNULL

    def test_list_audio_streams_cached_passes_resolved_ffprobe(self, test_config, video_file, tmp_path):
        """_list_audio_streams_cached forwards ffprobe_cmd=resolve_ffprobe(config)."""
        fake_ffprobe = tmp_path / "my_ffprobe"
        fake_ffprobe.write_text("#!/bin/sh\n")
        fake_ffprobe.chmod(0o755)
        cfg = dataclasses.replace(test_config, ffprobe_location=str(fake_ffprobe))
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)

        with patch(f"{MODULE}.list_audio_streams", return_value=[]) as mock_list:
            svc._list_audio_streams_cached(video_file)

        _, kwargs = mock_list.call_args
        assert kwargs.get("ffprobe_cmd") == str(fake_ffprobe)

    def test_get_japanese_audio_stream_passes_resolved_ffprobe(self, test_config, video_file, tmp_path):
        """_get_japanese_audio_stream forwards ffprobe_cmd=resolve_ffprobe(config)."""
        fake_ffprobe = tmp_path / "my_ffprobe"
        fake_ffprobe.write_text("#!/bin/sh\n")
        fake_ffprobe.chmod(0o755)
        cfg = dataclasses.replace(test_config, ffprobe_location=str(fake_ffprobe))
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)

        with patch(f"{MODULE}.find_japanese_audio_stream", return_value=None) as mock_find:
            svc._get_japanese_audio_stream(video_file)

        _, kwargs = mock_find.call_args
        assert kwargs.get("ffprobe_cmd") == str(fake_ffprobe)


def _audio_track(index, tag, title=None):
    return AudioStream(index + 1, index, tag, title, "aac", 2, index == 0)


@pytest.mark.parametrize(
    ("tracks", "override", "expected"),
    [
        ([_audio_track(0, "eng"), _audio_track(1, "jpn")], None, None),
        ([_audio_track(0, "eng")], None, 0),
        ([_audio_track(0, None), _audio_track(1, None)], None, 0),
        ([_audio_track(0, "und")], None, None),
        ([_audio_track(0, "eng"), _audio_track(1, "spa")], 1, None),
        ([], None, None),
    ],
)
def test_unmatched_audio_track(service, video_file, tracks, override, expected):
    with (
        patch(f"{MODULE}.list_audio_streams", return_value=tracks),
        patch(f"{DETECTOR_MODULE}.list_audio_streams", return_value=tracks),
    ):
        track = service.unmatched_audio_track(video_file, override)
    assert (track.audio_index if track else None) == expected


@pytest.mark.parametrize(
    ("stderr", "reason"),
    [
        (
            "[out#0/mp3 @ 0x55d] Error writing trailer: No space left on device\n"
            "[out#0/mp3 @ 0x55d] Task finished with error code: -28 (No space left on device)\n"
            "[out#0/mp3 @ 0x55d] video:0KiB audio:1KiB\nsize=       1KiB time=00:00:01.00\nConversion failed!\n",
            "No space left on device",
        ),
        ("/media/話 01.mkv: No such file or directory\n", "No such file or directory"),
        ("Conversion failed!\n", ""),
        ("", ""),
    ],
)
def test_ffmpeg_reason_is_the_cause_without_tags_or_paths(stderr, reason):
    assert _ffmpeg_reason(stderr) == reason


def test_failed_cuts_are_reported_once_with_the_most_common_reason(
    service, video_file, make_tokenized_word, recording_progress
):
    words = [make_tokenized_word(lemma=lemma, start_time=float(i)) for i, lemma in enumerate("一二三")]
    proc = _popen_mock(returncode=1, stderr="/x/話.mkv: No space left on device\nConversion failed!\n")

    with patch(f"{MODULE}.subprocess.Popen", return_value=proc), patch(f"{MODULE}.list_audio_streams", return_value=[]):
        assert service.extract_media_batch(video_file, words, recording_progress) == []

    assert recording_progress.errors == [("", "Audio or picture failed for 3 word(s): No space left on device")]


class TestOVH043DroppedWordOnError:
    """OVH-043: words dropped by extract_media_batch surface via on_error (non-fatal)."""

    def test_dropped_word_triggers_on_error(self, service, video_file, make_tokenized_word, recording_progress):
        """A word with no screenshot (keep=False) must be counted in the on_error summary."""
        words = [make_tokenized_word(surface="失敗", lemma="失敗", start_time=1.0)]

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            from anki_miner.models import MediaData

            # No screenshot, no audio → keep=False in default mode
            return MediaData()

        with patch.object(service, "extract_media", side_effect=fake_extract):
            result = service.extract_media_batch(video_file, words, recording_progress)

        assert result == []
        assert recording_progress.errors == [("", "Audio or picture failed for 1 word(s).")]

    def test_successful_word_does_not_trigger_on_error(
        self, service, video_file, make_tokenized_word, recording_progress, tmp_path
    ):
        """A word whose screenshot succeeds must NOT call on_error."""
        words = [make_tokenized_word(lemma="成功", start_time=1.0)]

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            from anki_miner.models import MediaData

            ss = tmp_path / "shot.jpg"
            ss.write_bytes(b"\xff\xd8fake")
            # Screenshot succeeded, audio also succeeded
            audio = tmp_path / "audio.mp3"
            audio.write_bytes(b"\xff\xfbfake")
            return MediaData(
                screenshot_path=ss,
                screenshot_filename=ss.name,
                audio_path=audio,
                audio_filename=audio.name,
            )

        with patch.object(service, "extract_media", side_effect=fake_extract):
            result = service.extract_media_batch(video_file, words, recording_progress)

        assert len(result) == 1
        assert recording_progress.errors == []

    def test_on_error_is_non_fatal_run_continues(
        self, service, video_file, make_tokenized_word, recording_progress, tmp_path
    ):
        """on_error for a dropped word must not abort the batch; subsequent words are processed."""
        words = [
            make_tokenized_word(surface="失敗", lemma="失敗", start_time=1.0),
            make_tokenized_word(surface="成功", lemma="成功", start_time=2.0),
        ]

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            from anki_miner.models import MediaData

            if word.lemma == "失敗":
                return MediaData()
            ss = tmp_path / "shot.jpg"
            ss.write_bytes(b"\xff\xd8fake")
            audio = tmp_path / "audio.mp3"
            audio.write_bytes(b"\xff\xfbfake")
            return MediaData(
                screenshot_path=ss,
                screenshot_filename=ss.name,
                audio_path=audio,
                audio_filename=audio.name,
            )

        with patch.object(service, "extract_media", side_effect=fake_extract):
            result = service.extract_media_batch(video_file, words, recording_progress)

        # One word kept, one dropped
        assert len(result) == 1
        assert result[0][0].lemma == "成功"
        # Dropped word emitted an error but run continued
        assert recording_progress.errors == [("", "Audio or picture failed for 1 word(s).")]
        assert recording_progress.completes == 1

    def test_audio_only_dropped_word_triggers_on_error(
        self, service, video_file, make_tokenized_word, recording_progress
    ):
        """In audio_only mode a dropped word (no audio) still emits on_error."""
        words = [make_tokenized_word(surface="失敗音声", lemma="失敗音声", start_time=1.0)]

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            from anki_miner.models import MediaData

            return MediaData()  # no audio → keep=False in audio_only mode

        with (
            patch.object(service, "extract_cover_art", return_value=None),
            patch.object(service, "extract_media", side_effect=fake_extract),
        ):
            result = service.extract_media_batch(video_file, words, recording_progress, audio_only=True)

        assert result == []
        assert recording_progress.errors == [("", "Audio or picture failed for 1 word(s).")]


class TestOVH044AudioFailedOnError:
    """OVH-044: screenshot OK but audio failed in default mode → on_error emitted, card kept."""

    def test_screenshot_ok_audio_failed_emits_on_error(
        self, service, video_file, make_tokenized_word, recording_progress, tmp_path
    ):
        """Default mode: screenshot succeeded, audio failed → the card is named as without audio."""
        words = [make_tokenized_word(surface="音声なし", lemma="音声なし", start_time=1.0)]

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            from anki_miner.models import MediaData

            ss = tmp_path / "shot.jpg"
            ss.write_bytes(b"\xff\xd8fake")
            # Screenshot succeeded, audio failed (no audio_path/audio_filename)
            return MediaData(screenshot_path=ss, screenshot_filename=ss.name)

        with patch.object(service, "extract_media", side_effect=fake_extract):
            result = service.extract_media_batch(video_file, words, recording_progress)

        # Card is KEPT (screenshot-based keep decision unchanged)
        assert len(result) == 1
        assert result[0][0].lemma == "音声なし"
        # Error is surfaced to the GUI
        assert recording_progress.errors == [
            ("", "Audio or picture failed for 1 word(s)."),
            ("", "Cards without audio: 音声なし"),
        ]

    def test_screenshot_and_audio_ok_no_error(
        self, service, video_file, make_tokenized_word, recording_progress, tmp_path
    ):
        """Default mode: both screenshot and audio succeeded → no on_error call."""
        words = [make_tokenized_word(lemma="両方成功", start_time=1.0)]

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            from anki_miner.models import MediaData

            ss = tmp_path / "shot.jpg"
            ss.write_bytes(b"\xff\xd8fake")
            audio = tmp_path / "audio.mp3"
            audio.write_bytes(b"\xff\xfbfake")
            return MediaData(
                screenshot_path=ss,
                screenshot_filename=ss.name,
                audio_path=audio,
                audio_filename=audio.name,
            )

        with patch.object(service, "extract_media", side_effect=fake_extract):
            result = service.extract_media_batch(video_file, words, recording_progress)

        assert len(result) == 1
        assert recording_progress.errors == []

    def test_audio_only_mode_unaffected_by_ovh044(
        self, service, video_file, make_tokenized_word, recording_progress, tmp_path
    ):
        """audio_only mode: a kept word (audio present, no screenshot) must NOT emit OVH-044 error.

        In audio_only mode the keep decision keys on has_audio, and there is no
        per-word screenshot at all, so the 'has screenshot but not audio' condition
        cannot apply.  This guards against the OVH-044 branch accidentally firing
        in audio_only mode.
        """
        words = [make_tokenized_word(lemma="音声のみ", start_time=1.0)]
        cover = tmp_path / "cover.jpg"
        cover.write_bytes(b"\xff\xd8fake-cover")

        def fake_extract(vf, word, temp_folder=None, **kwargs):
            from anki_miner.models import MediaData

            audio = tmp_path / "audio.mp3"
            audio.write_bytes(b"\xff\xfbfake")
            # audio_only=True: audio present, screenshot absent — this is normal
            return MediaData(audio_path=audio, audio_filename=audio.name)

        with (
            patch.object(service, "extract_cover_art", return_value=cover),
            patch.object(service, "extract_media", side_effect=fake_extract),
        ):
            result = service.extract_media_batch(video_file, words, recording_progress, audio_only=True)

        assert len(result) == 1
        # No spurious error for missing screenshot in audio_only mode
        assert recording_progress.errors == []


# ---------------------------------------------------------------------------
# Helper: write a minimal valid 16-bit PCM WAV to a path
# ---------------------------------------------------------------------------
def _write_s16_wav(path: Path, num_samples: int, sample_rate: int = 16000) -> None:
    """Write a mono 16-bit PCM WAV file with *num_samples* samples of silence.

    Matches the ``pcm_s16le`` (WAVE format tag 1) layout that
    extract_full_audio actually writes — the only family stdlib ``wave`` reads.
    """
    import struct

    # Write silence as raw s16le bytes — no numpy required for the helper itself.
    raw = struct.pack(f"<{num_samples}h", *([0] * num_samples))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)  # 2 bytes = 16-bit int
        wf.setframerate(sample_rate)
        wf.writeframes(raw)


def _write_min_wav(path) -> None:
    """Write a 1-frame 16 kHz mono WAV so the zero-frame guard accepts it.

    extract_full_audio rejects a frameless WAV (no decodable audio); arg/flow
    tests that mock ffmpeg must therefore leave a non-empty file on disk.
    """
    import struct
    import wave as _wave

    with _wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)  # pcm_s16le is 2 bytes/sample
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<h", 0))


class TestExtractFullAudio:
    """Tests for MediaExtractorService.extract_full_audio."""

    def test_correct_ffmpeg_args_jp_track(self, service, video_file, tmp_path):
        """When JP track detected, command must use -map 0:N and pcm_s16le, -ar 16000, -ac 1."""
        out_wav = tmp_path / "full.wav"
        _write_min_wav(out_wav)
        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(service, "_get_japanese_audio_stream", return_value=3),
            patch.object(Path, "exists", return_value=True),
        ):
            result = service.extract_full_audio(video_file, out_wav)

        assert result is True
        cmd = mock_popen.call_args[0][0]
        assert cmd[0] == "ffmpeg"
        assert "-y" in cmd
        assert cmd[cmd.index("-i") + 1] == str(video_file)
        assert "-map" in cmd
        assert cmd[cmd.index("-map") + 1] == "0:3"
        assert "-vn" in cmd
        assert "-ar" in cmd
        assert cmd[cmd.index("-ar") + 1] == "16000"
        assert "-ac" in cmd
        assert cmd[cmd.index("-ac") + 1] == "1"
        assert "-c:a" in cmd
        assert cmd[cmd.index("-c:a") + 1] == "pcm_s16le"
        assert cmd[-1] == str(out_wav)

    def test_falls_back_to_0a0_when_no_jp_track(self, service, video_file, tmp_path):
        """When no JP track detected and no override, command must use -map 0:a:0."""
        out_wav = tmp_path / "full.wav"
        _write_min_wav(out_wav)
        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
            patch.object(Path, "exists", return_value=True),
        ):
            result = service.extract_full_audio(video_file, out_wav)

        assert result is True
        cmd = mock_popen.call_args[0][0]
        assert cmd[cmd.index("-map") + 1] == "0:a:0"

    def test_logs_a_completion_receipt(self, service, video_file, tmp_path, caplog):
        """Success leaves one INFO line naming the file and the elapsed time.

        It is the only success-path line this stage writes. Subtitle generation
        goes straight from here into a WAV load and model construction, so this
        receipt is what separates an ffmpeg hang from a model-load hang in the
        log.
        """
        out_wav = tmp_path / "full.wav"
        _write_min_wav(out_wav)
        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc),
            patch.object(service, "_get_japanese_audio_stream", return_value=3),
            patch.object(Path, "exists", return_value=True),
            caplog.at_level(logging.INFO, logger=MODULE),
        ):
            assert service.extract_full_audio(video_file, out_wav) is True

        receipts = [r for r in caplog.records if r.getMessage().startswith("Full audio extraction done:")]
        assert len(receipts) == 1
        assert receipts[0].levelno == logging.INFO
        assert f"file={video_file}" in receipts[0].getMessage()
        assert "seconds=" in receipts[0].getMessage()

    def test_track_override_respected(self, service, video_file, tmp_path):
        """track_override is an audio-index resolved via _resolve_audio_track_global_index.

        Mirrors _extract_audio semantics: the integer is an audio-stream index,
        not a raw ffprobe global stream index.  Resolution must happen through the
        shared helper so callers get identical behaviour from both methods.
        The resolved global index (5 in this stub) is what ends up in -map.
        """
        out_wav = tmp_path / "full.wav"
        _write_min_wav(out_wav)
        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(service, "_resolve_audio_track_global_index", return_value=5) as mock_resolve,
            patch.object(service, "_get_japanese_audio_stream") as mock_jp,
            patch.object(Path, "exists", return_value=True),
        ):
            result = service.extract_full_audio(video_file, out_wav, track_override=2)

        assert result is True
        # Resolution must go through the shared helper, not directly to global index.
        mock_resolve.assert_called_once_with(video_file, 2)
        # _get_japanese_audio_stream must not be called directly (the helper handles it).
        mock_jp.assert_not_called()
        cmd = mock_popen.call_args[0][0]
        # The resolved global index (5) must appear in -map, not the raw audio index (2).
        assert cmd[cmd.index("-map") + 1] == "0:5"

    def test_no_encoder_probe(self, service, video_file, tmp_path):
        """extract_full_audio must NOT call _check_encoder_available (pcm_s16le is built-in)."""
        out_wav = tmp_path / "full.wav"
        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc),
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
            patch.object(service, "_check_encoder_available") as mock_probe,
            patch.object(Path, "exists", return_value=True),
        ):
            service.extract_full_audio(video_file, out_wav)

        mock_probe.assert_not_called()

    def test_returns_false_on_ffmpeg_failure(self, service, video_file, tmp_path):
        """Non-zero ffmpeg exit must return False."""
        out_wav = tmp_path / "full.wav"
        mock_proc = _popen_mock(returncode=1, stderr="no audio stream")

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc),
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
        ):
            result = service.extract_full_audio(video_file, out_wav)

        assert result is False

    def test_returns_false_when_output_missing_despite_success(self, service, video_file, tmp_path):
        """ffmpeg exit 0 but output file absent → False."""
        out_wav = tmp_path / "full.wav"
        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc),
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
        ):
            result = service.extract_full_audio(video_file, out_wav)

        assert result is False

    def test_returns_false_on_zero_frame_wav(self, service, video_file, tmp_path):
        """ffmpeg exit 0 but a frameless WAV (no decodable audio) → False (C5)."""
        import wave as _wave

        out_wav = tmp_path / "full.wav"
        with _wave.open(str(out_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            # no writeframes → 0 frames
        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc),
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
            patch.object(Path, "exists", return_value=True),
        ):
            result = service.extract_full_audio(video_file, out_wav)

        assert result is False

    def test_cancel_event_aborts_before_ffmpeg(self, service, video_file, tmp_path):
        """A pre-set cancel_event must abort without spawning ffmpeg."""
        import threading

        out_wav = tmp_path / "full.wav"
        cancel = threading.Event()
        cancel.set()

        with (
            patch(f"{MODULE}.subprocess.Popen") as mock_popen,
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
        ):
            result = service.extract_full_audio(video_file, out_wav, cancel_event=cancel)

        assert result is False
        mock_popen.assert_not_called()

    def test_kill_all_not_called_on_success(self, service, video_file, tmp_path):
        """On the normal success path kill_all must NOT be called.

        The cancel-watcher thread wakes on done_event and checks that cancel
        was not set — it must not kill the registry when ffmpeg already finished
        cleanly.  This guards against the original thread-leak where the watcher
        blocked forever on cancel_event.wait(), and against a regression where
        done_event is set but the watcher unconditionally calls kill_all.
        """
        import threading

        out_wav = tmp_path / "full.wav"
        _write_min_wav(out_wav)
        cancel = threading.Event()  # never set — normal run
        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc),
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
            patch.object(Path, "exists", return_value=True),
            patch(f"{MODULE}._FfmpegProcRegistry.kill_all") as mock_kill,
        ):
            result = service.extract_full_audio(video_file, out_wav, cancel_event=cancel)
            # Give the watcher thread a moment to finish so we capture any
            # spurious kill_all that fires after _run_ffmpeg returns.
            import time

            time.sleep(0.2)

        assert result is True
        mock_kill.assert_not_called()

    def test_uses_duration_scaled_timeout(self, service, video_file, tmp_path):
        """Duration-scaled timeout must be used (not the 30-60s word-clip timeout)."""
        out_wav = tmp_path / "full.wav"

        with (
            patch.object(service, "_run_ffmpeg", return_value=True) as mock_run,
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
            patch.object(Path, "exists", return_value=True),
        ):
            service.extract_full_audio(video_file, out_wav)

        assert mock_run.called
        call_args = mock_run.call_args
        # _run_ffmpeg signature: (cmd, op_name, timeout, context="", proc_registry=None)
        # timeout is the 3rd positional arg (index 2)
        positional = call_args[0]
        kw = call_args[1]
        timeout = kw.get("timeout") if "timeout" in kw else (positional[2] if len(positional) > 2 else None)
        assert timeout is not None
        # must be substantially larger than the 30-60s word-clip timeouts
        assert timeout > 60


@pytest.mark.asr
class TestWavToFloat32:
    """Tests for wav_to_float32 helper.

    numpy is an [asr] optional extra — tests are skipped when it is not installed.
    """

    def test_returns_correct_shape_sr_duration(self, tmp_path):
        """wav_to_float32 on a generated s16 WAV returns correct shape, sr, and duration."""
        np = pytest.importorskip("numpy")

        from anki_miner.services.media_extractor import wav_to_float32

        sample_rate = 16000
        num_samples = 32000  # 2 seconds
        wav_path = tmp_path / "test.wav"
        _write_s16_wav(wav_path, num_samples, sample_rate)

        samples, sr, duration = wav_to_float32(wav_path)

        assert isinstance(samples, np.ndarray)
        assert samples.dtype == np.float32
        assert samples.shape == (num_samples,)
        assert sr == sample_rate
        assert abs(duration - 2.0) < 1e-6
        # Must be a writable, owned array — astype yields one (np.frombuffer
        # alone returns a read-only view faster-whisper/ctranslate2 can reject).
        assert samples.flags.writeable

    def test_samples_in_valid_range(self, tmp_path):
        """Samples from a silent WAV must be zero (or in [-1, 1])."""
        np = pytest.importorskip("numpy")

        from anki_miner.services.media_extractor import wav_to_float32

        wav_path = tmp_path / "silent.wav"
        _write_s16_wav(wav_path, 16000, 16000)

        samples, sr, duration = wav_to_float32(wav_path)

        assert np.all(samples == 0.0)

    def test_non_silent_samples_preserved(self, tmp_path):
        """int16 PCM samples must survive the round-trip as int16/32768 floats."""
        import struct

        np = pytest.importorskip("numpy")

        from anki_miner.services.media_extractor import wav_to_float32

        sample_rate = 16000
        num_samples = 160
        # Generate a linear ramp across the full int16 range as raw s16le bytes.
        step = 65535 // (num_samples - 1)
        original_int16 = [(-32768 + i * step) for i in range(num_samples)]
        raw = struct.pack(f"<{num_samples}h", *original_int16)
        expected = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0

        with wave.open(str(tmp_path / "tone.wav"), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(raw)

        samples, sr, duration = wav_to_float32(tmp_path / "tone.wav")

        np.testing.assert_array_equal(samples, expected)
        assert sr == sample_rate
        assert abs(duration - num_samples / sample_rate) < 1e-6


class TestWavToFloat32DurationCeiling:
    """The 20h-audiobook OOM-kill: refuse a WAV whose HEADER duration exceeds
    ``_MAX_ASR_DURATION_S`` before any frame data is read. Deliberately not
    ``asr``-marked (default suite) — this is a crash-prevention guard, not an
    ASR-engine behavior, and it must run on every CI leg.
    """

    def test_ceiling_check_precedes_any_frame_read(self, monkeypatch, tmp_path, caplog):
        """A stub wave file whose ``readframes`` fails the test if called proves
        the check runs off the header (nframes/framerate) alone."""
        from anki_miner.services import media_extractor
        from anki_miner.services.media_extractor import _MAX_ASR_DURATION_S, wav_to_float32

        framerate = 16000
        over_cap_s = _MAX_ASR_DURATION_S + 3600  # 1h past the cap
        over_cap_frames = framerate * over_cap_s

        class _ExplodingWave:
            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                return False

            def getnchannels(self):
                return 1

            def getsampwidth(self):
                return 2

            def getcomptype(self):
                return "NONE"

            def getframerate(self):
                return framerate

            def getnframes(self):
                return over_cap_frames

            def readframes(self, n):
                pytest.fail("readframes called before the duration ceiling check")

        monkeypatch.setattr(media_extractor.wave, "open", lambda *a, **k: _ExplodingWave())

        with (
            caplog.at_level(logging.WARNING, logger="anki_miner.services.media_extractor"),
            pytest.raises(ValueError) as exc_info,
        ):
            wav_to_float32(tmp_path / "huge.wav")

        # The seconds are diagnostics and stay in the log; the message states
        # the ceiling in hours, which is what the user can act on.
        assert str(exc_info.value) == f"This audio is too long to transcribe (over {_MAX_ASR_DURATION_S // 3600} h)."
        assert f"duration={over_cap_s}s" in caplog.text
        assert f"ceiling={_MAX_ASR_DURATION_S}" in caplog.text

    def test_duration_at_cap_is_accepted(self, monkeypatch, tmp_path):
        """The cap itself is inclusive — only durations strictly past it refuse.

        Shrinks ``_MAX_ASR_DURATION_S`` to a couple of seconds so the boundary
        is exercised with a tiny allocation — the real cap (6h @ 16kHz) would
        mean a ~1.3 GiB ``np.empty`` plus ~346 chunked ``readframes`` calls on
        every default-suite CI leg under xdist.
        """
        from anki_miner.services import media_extractor

        framerate = 16000
        small_cap_s = 2
        monkeypatch.setattr(media_extractor, "_MAX_ASR_DURATION_S", small_cap_s)
        at_cap_frames = framerate * small_cap_s

        class _AtCapWave:
            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                return False

            def getnchannels(self):
                return 1

            def getsampwidth(self):
                return 2

            def getcomptype(self):
                return "NONE"

            def getframerate(self):
                return framerate

            def getnframes(self):
                return at_cap_frames

            def readframes(self, n):
                if n <= 0:
                    return b""
                take = min(n, at_cap_frames - self._read)
                self._read += take
                return b"\x00\x00" * take

            _read = 0

        monkeypatch.setattr(media_extractor.wave, "open", lambda *a, **k: _AtCapWave())

        samples, sr, duration = media_extractor.wav_to_float32(tmp_path / "at_cap.wav")

        assert sr == framerate
        assert duration == pytest.approx(small_cap_s)
        assert samples.shape[0] == at_cap_frames


class TestWavToFloat32ChunkedFill:
    """Peak-memory fix: fill a preallocated float32 array from chunked
    ``readframes`` reads instead of materializing the whole int16 byte buffer
    at once. Correctness only — not asr-marked, no engine involved.
    """

    def test_chunked_read_matches_whole_file_conversion(self, monkeypatch, tmp_path):
        """A tiny WAV read through a deliberately small chunk size must produce
        the exact same samples as a plain whole-buffer int16->float32 conversion.

        Deliberately avoids importing numpy in this file's own source (via
        ``.tolist()``/``str(dtype)`` on the array the SUT returns) — this test
        must stay in the default suite per ``test_asr_marker_gating.py``,
        which treats any direct ``numpy`` import or ``importorskip`` in an
        unmarked test as a latent ``ModuleNotFoundError`` in the ``[dev]``-only
        CI lane. int16 values here divide by 32768 (a power of two), which
        int16->float32 division represents exactly, so plain-float comparison
        needs no tolerance.
        """
        import struct

        from anki_miner.services import media_extractor
        from anki_miner.services.media_extractor import wav_to_float32

        sample_rate = 16000
        num_samples = 37  # not a multiple of the shrunk chunk size below
        step = 65535 // (num_samples - 1)
        original_int16 = [(-32768 + i * step) for i in range(num_samples)]
        raw = struct.pack(f"<{num_samples}h", *original_int16)
        expected = [value / 32768.0 for value in original_int16]

        wav_path = tmp_path / "chunked.wav"
        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(raw)

        # Force several readframes calls over this tiny file so the chunked
        # fill path — not a single whole-file read — is what's under test.
        monkeypatch.setattr(media_extractor, "_WAV_READ_CHUNK_FRAMES", 4)

        samples, sr, duration = wav_to_float32(wav_path)

        assert samples.tolist() == expected
        assert str(samples.dtype) == "float32"
        assert len(samples) == len(expected)
        assert samples.flags.writeable
        assert sr == sample_rate
        assert abs(duration - num_samples / sample_rate) < 1e-6


# Codecs Python's stdlib ``wave`` module can actually read (WAVE format tag 1 /
# integer PCM). pcm_f32le (tag 3, IEEE float) is NOT here — it raises
# "unknown format: 3" at wave.open() time and silently broke every extraction.
_WAVE_READABLE_CODECS = {"pcm_u8", "pcm_s16le", "pcm_s24le", "pcm_s32le"}


class TestExtractFullAudioWaveReadable:
    """Pin the invariant that broke the Subtitle → Generate tab: extract_full_audio
    must write a WAV that Python's stdlib ``wave`` can read.

    The original code wrote ``pcm_f32le`` (WAVE tag 3), which both the zero-frame
    guard and ``wav_to_float32`` open with ``wave`` — and ``wave`` only reads
    integer PCM, so every extraction failed with "unknown format: 3". Unit tests
    missed it because they built their own WAVs via Python's ``wave`` writer
    (always tag 1), never real ffmpeg float output. These tests close that gap.
    """

    def test_command_requests_wave_readable_codec(self, service, video_file, tmp_path):
        """Cheap guard (no ffmpeg): the ``-c:a`` codec must be one ``wave`` can read."""
        out_wav = tmp_path / "full.wav"
        _write_min_wav(out_wav)
        mock_proc = _popen_mock()

        with (
            patch(f"{MODULE}.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch.object(service, "_get_japanese_audio_stream", return_value=None),
            patch.object(Path, "exists", return_value=True),
        ):
            service.extract_full_audio(video_file, out_wav)

        cmd = mock_popen.call_args[0][0]
        codec = cmd[cmd.index("-c:a") + 1]
        assert codec != "pcm_f32le", "pcm_f32le (tag 3) is unreadable by stdlib wave"
        assert codec in _WAVE_READABLE_CODECS

    @pytest.mark.skipif(
        shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
        reason="needs real ffmpeg + ffprobe on PATH",
    )
    @pytest.mark.asr
    def test_real_ffmpeg_output_roundtrips_through_wave(self, service, tmp_path):
        """End-to-end: real ffmpeg FLAC-in-MKV source → extract_full_audio → wav_to_float32.

        Mirrors the user's report ([...] FLAC .mkv). Exercises the real output
        format with NO mocks; the tag-3 bug fails this at wav_to_float32 with
        "unknown format: 3". Would have caught the regression before shipping.
        """
        np = pytest.importorskip("numpy")

        from anki_miner.services.media_extractor import wav_to_float32

        # Build a 1-second mono FLAC-in-MKV source, like a [Beatrice-Raws] rip.
        src = tmp_path / "src.mkv"
        gen = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=1",
                "-ac",
                "1",
                "-c:a",
                "flac",
                str(src),
            ],
            capture_output=True,
            text=True,
        )
        assert gen.returncode == 0, f"ffmpeg source-gen failed: {gen.stderr}"

        out_wav = tmp_path / "out.wav"
        ok = service.extract_full_audio(src, out_wav)

        assert ok is True, "extract_full_audio rejected real ffmpeg output"
        assert out_wav.exists()

        # The real assertion: stdlib wave (inside wav_to_float32) can read what
        # ffmpeg wrote. This is exactly the path that raised "unknown format: 3".
        samples, sr, duration = wav_to_float32(out_wav)
        assert sr == 16000
        assert samples.dtype == np.float32
        assert samples.shape[0] > 0
        assert duration == pytest.approx(1.0, abs=0.2)
        # A 440 Hz tone is not silence — confirms real audio survived the pipeline.
        assert float(np.max(np.abs(samples))) > 0.01


class TestAudioFilterFileFlagProbe:
    """``_audio_filter_file_flag``: which option reads a filter graph from a file.

    ``-filter_script`` was removed in ffmpeg 9.0 and ``-/opt <path>`` only exists
    from 7.0, so the spelling has to be probed.
    """

    @pytest.fixture(autouse=True)
    def _media_temp_folder(self, test_config):
        """The probe writes its graph there; the ``service`` fixture patches out the
        ``ensure_directory`` call that ``__init__`` makes in production."""
        Path(test_config.media_temp_folder).mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _probe(returncode: int = 0) -> MagicMock:
        proc = MagicMock()
        proc.returncode = returncode
        return proc

    def test_modern_flag_when_probe_succeeds(self, service):
        with patch(f"{MODULE}.subprocess.run", return_value=self._probe()) as mock_run:
            assert service._audio_filter_file_flag() == "-/filter:a"

        assert mock_run.call_count == 1
        cmd = mock_run.call_args[0][0]
        assert cmd[0] == "ffmpeg"
        assert "-/filter:a" in cmd
        assert cmd[cmd.index("-i") + 1].startswith("anullsrc=")
        # anullsrc is otherwise infinite; d= lets the probe terminate.
        assert ":d=" in cmd[cmd.index("-i") + 1]
        assert cmd[-3:] == ["-f", "null", "-"]

    def test_probe_graph_file_is_a_pass_through_and_removed(self, service):
        seen: dict = {}

        def _capture(cmd, **kwargs):
            graph_path = Path(cmd[cmd.index("-/filter:a") + 1])
            seen["path"] = graph_path
            seen["graph"] = graph_path.read_text(encoding="utf-8")
            return self._probe()

        with patch(f"{MODULE}.subprocess.run", side_effect=_capture):
            service._audio_filter_file_flag()

        assert seen["graph"] == "anull"
        assert not seen["path"].exists()

    def test_legacy_flag_when_modern_spelling_is_rejected(self, service):
        """ffmpeg <= 6.x rejects -/filter:a with exit 8; fall back to -filter_script:a."""
        results = [self._probe(returncode=8), self._probe()]
        with patch(f"{MODULE}.subprocess.run", side_effect=results) as mock_run:
            assert service._audio_filter_file_flag() == "-filter_script:a"

        assert mock_run.call_count == 2
        assert "-filter_script:a" in mock_run.call_args_list[1][0][0]

    def test_result_is_cached(self, service):
        with patch(f"{MODULE}.subprocess.run", return_value=self._probe()) as mock_run:
            for _ in range(3):
                assert service._audio_filter_file_flag() == "-/filter:a"

        assert mock_run.call_count == 1

    @pytest.mark.parametrize(
        "boom",
        [subprocess.TimeoutExpired(cmd="ffmpeg", timeout=15), OSError("no such binary")],
    )
    def test_unrunnable_probe_falls_back_to_pre_probe_behaviour(self, service, caplog, boom):
        """An inconclusive probe must not regress a setup that works today."""
        with patch(f"{MODULE}.subprocess.run", side_effect=boom):
            assert service._audio_filter_file_flag() == "-filter_script:a"

        assert "probe failed" in caplog.text

    def test_probe_leaves_no_graph_file_behind_when_it_cannot_run(self, service, test_config):
        with patch(f"{MODULE}.subprocess.run", side_effect=OSError("boom")):
            service._audio_filter_file_flag()

        assert list(Path(test_config.media_temp_folder).glob("filter_probe_*.txt")) == []

    def test_probe_uses_config_override(self, test_config, tmp_path):
        """Probe cmd[0] honours config.ffmpeg_location, like the encoder probe."""
        fake_ffmpeg = tmp_path / "my_ffmpeg"
        fake_ffmpeg.write_text("#!/bin/sh\n")
        fake_ffmpeg.chmod(0o755)
        cfg = dataclasses.replace(test_config, ffmpeg_location=str(fake_ffmpeg))
        with patch(f"{MODULE}.ensure_directory"):
            svc = MediaExtractorService(cfg)

        with patch(f"{MODULE}.subprocess.run", return_value=self._probe()) as mock_run:
            svc._audio_filter_file_flag()

        assert mock_run.call_args[0][0][0] == str(fake_ffmpeg)


class TestProgressLinesNameTheCardForm:
    """The per-word lines name the mined form, which is the card front.

    ``mined_form`` is POS-aware (a noun mines as its surface), so a lemma in
    these lines names a spelling that appears on no card. Every other surface
    - the definition lookup, the reading image line, the Anki note - keys on
    ``mined_form``.
    """

    def test_progress_line_names_the_mined_form(
        self, service, video_file, make_tokenized_word, recording_progress, tmp_path
    ):
        word = make_tokenized_word(surface="猫", lemma="ねこ", pos="名詞", start_time=1.0)
        assert word.mined_form != word.lemma

        def fake_extract(vf, w, temp_folder=None, **kwargs):
            from anki_miner.models import MediaData

            ss = tmp_path / "shot.jpg"
            ss.write_bytes(b"\xff\xd8fake")
            audio = tmp_path / "a.mp3"
            audio.write_bytes(b"ID3fake")
            return MediaData(
                screenshot_path=ss,
                screenshot_filename=ss.name,
                audio_path=audio,
                audio_filename=audio.name,
            )

        with patch.object(service, "extract_media", side_effect=fake_extract):
            result = service.extract_media_batch(video_file, [word], recording_progress)

        assert len(result) == 1
        labels = [label for _current, label in recording_progress.progresses]
        assert any(word.mined_form in label for label in labels), labels
        assert not any(word.lemma in label for label in labels), labels

    def test_skip_line_names_the_mined_form(self, service, video_file, make_tokenized_word, recording_progress):
        word = make_tokenized_word(surface="猫", lemma="ねこ", pos="名詞", start_time=1.0)

        def fake_extract(vf, w, temp_folder=None, **kwargs):
            from anki_miner.models import MediaData

            return MediaData()

        with patch.object(service, "extract_media", side_effect=fake_extract):
            result = service.extract_media_batch(video_file, [word], recording_progress)

        assert result == []
        labels = [label for _current, label in recording_progress.progresses]
        assert any(word.mined_form in label for label in labels), labels


class TestExtractAudioWindow:
    """extract_audio_window seeks before -i and bounds with -t; everything else mirrors extract_full_audio."""

    def test_window_argv_has_input_seek_and_duration(self, service, tmp_path):
        out_wav = tmp_path / "win.wav"
        captured: list[list[str]] = []

        def fake_run(cmd, op_name, timeout, context="", proc_registry=None):
            captured.append(list(cmd))
            _write_min_wav(out_wav)
            return True

        with (
            patch.object(service, "_run_ffmpeg", side_effect=fake_run),
            patch.object(service, "_resolve_audio_track_global_index", return_value=None),
        ):
            ok = service.extract_audio_window(tmp_path / "book.m4b", out_wav, start_s=1800.0, duration_s=1820.0)

        assert ok is True
        cmd = captured[0]
        i_index = cmd.index("-i")
        assert cmd[i_index - 2 : i_index] == ["-ss", "1800.000"]
        assert cmd[cmd.index("-t") + 1] == "1820.000"
        assert cmd.index("-t") > cmd.index("-map")
        assert cmd[-1] == str(out_wav)
        assert "pcm_s16le" in cmd and "16000" in cmd

    def test_full_audio_argv_has_no_seek(self, service, tmp_path):
        out_wav = tmp_path / "full.wav"
        captured: list[list[str]] = []

        def fake_run(cmd, op_name, timeout, context="", proc_registry=None):
            captured.append(list(cmd))
            _write_min_wav(out_wav)
            return True

        with (
            patch.object(service, "_run_ffmpeg", side_effect=fake_run),
            patch.object(service, "_resolve_audio_track_global_index", return_value=None),
        ):
            assert service.extract_full_audio(tmp_path / "book.m4b", out_wav) is True

        assert "-ss" not in captured[0] and "-t" not in captured[0]

    def test_window_zero_frames_is_failure(self, service, tmp_path):
        out_wav = tmp_path / "empty.wav"

        def fake_run(cmd, op_name, timeout, context="", proc_registry=None):
            _write_s16_wav(out_wav, 0)
            return True

        with (
            patch.object(service, "_run_ffmpeg", side_effect=fake_run),
            patch.object(service, "_resolve_audio_track_global_index", return_value=None),
        ):
            assert service.extract_audio_window(tmp_path / "book.m4b", out_wav, start_s=0.0, duration_s=5.0) is False

    def test_window_respects_cancel_before_spawn(self, service, tmp_path):
        import threading

        event = threading.Event()
        event.set()
        with patch.object(service, "_run_ffmpeg") as run:
            assert (
                service.extract_audio_window(
                    tmp_path / "book.m4b", tmp_path / "x.wav", start_s=0.0, duration_s=5.0, cancel_event=event
                )
                is False
            )
        run.assert_not_called()


def test_a_still_height_scales_the_still(test_config, tmp_path, monkeypatch) -> None:
    service = MediaExtractorService(test_config, still_height=480)
    seen = {}
    monkeypatch.setattr(service, "_run_ffmpeg", lambda cmd, *a, **k: seen.setdefault("cmd", cmd) and False)
    service._extract_static_screenshot(tmp_path / "v.mkv", 1.0, 2.0, tmp_path / "out.jpg")
    assert seen["cmd"][seen["cmd"].index("-vf") + 1] == "scale=iw*sar:ih,setsar=1,scale=-2:480"


def test_default_still_is_capped_at_720_without_enlarging(test_config, tmp_path, monkeypatch) -> None:
    service = MediaExtractorService(test_config)
    seen = {}
    monkeypatch.setattr(service, "_run_ffmpeg", lambda cmd, *a, **k: seen.setdefault("cmd", cmd) and False)
    service._extract_static_screenshot(tmp_path / "v.mkv", 1.0, 2.0, tmp_path / "out.jpg")
    assert seen["cmd"][seen["cmd"].index("-vf") + 1] == "scale=iw*sar:ih,setsar=1,scale=-2:'min(720,ih)'"


@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="needs ffmpeg")
@pytest.mark.parametrize(("size", "height"), [("1920x1080", 720), ("640x480", 480)])
def test_default_still_filter_shrinks_tall_frames_and_keeps_short_ones(tmp_path, size, height) -> None:
    """The real filter: a 1080p frame comes out 720 high, a 480p one is not enlarged."""
    out = tmp_path / "out.jpg"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size={size}:duration=1"]
        + ["-frames:v", "1", "-vf", "scale=iw*sar:ih,setsar=1,scale=-2:'min(720,ih)'", str(out)],
        check=True,
    )
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=height",
            "-of",
            "csv=p=0",
            str(out),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert int(probe.stdout.strip()) == height


_needs_real_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="needs real ffmpeg + ffprobe"
)


def _make_real_clip(path: Path, *, size: str = "320x240", sar: str | None = None, seconds: int = 4) -> Path:
    """A tiny real video with a 440 Hz tone, built by the real ffmpeg."""
    vf = ["-vf", f"setsar={sar}"] if sar else []
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=15:duration={seconds}"]
        + ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", *vf]
        + ["-c:v", "mpeg4", "-q:v", "5", "-c:a", "aac", "-shortest", str(path)],
        check=True,
    )
    return path


def _probe_stream(path: Path, entries: str) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "0", "-show_entries", entries, "-of", "json", str(path)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    data = json.loads(out)
    return data["streams"][0] if "stream=" in entries else data["format"]


def _webp_canvas_size(path: Path) -> tuple[int, int]:
    """Canvas width/height from an animated WebP's VP8X header (ffprobe cannot decode those)."""
    head = path.read_bytes()[:30]
    assert head[12:16] == b"VP8X", head
    return int.from_bytes(head[24:27], "little") + 1, int.from_bytes(head[27:30], "little") + 1


def _real_service(test_config, tmp_path, **changes) -> MediaExtractorService:
    cfg = dataclasses.replace(
        test_config, media_temp_folder=tmp_path / "media", normalize_audio_loudness=False, **changes
    )
    return MediaExtractorService(cfg)


@_needs_real_ffmpeg
class TestNonSquarePixelPictures:
    """A DVD remux keeps 720x480 storage pixels with SAR 32:27 (16:9 on screen).

    A web view ignores a JPEG's pixel-ratio tag, so the card picture has to be
    stored in square pixels or it shows 16:9 as 3:2.
    """

    def test_still_and_animated_have_the_display_shape(self, test_config, tmp_path, make_tokenized_word):
        video = _make_real_clip(tmp_path / "dvd.mkv", size="720x480", sar="32/27", seconds=2)
        word = make_tokenized_word(start_time=0.5, end_time=1.5, duration=1.0)

        still = _real_service(test_config, tmp_path).extract_media(video, word, tmp_path, include_audio=False)
        s = _probe_stream(still.screenshot_path, "stream=width,height")
        assert s["height"] == 480 and s["width"] in (852, 854), s

        animated = _real_service(
            test_config,
            tmp_path,
            screenshot_animated=True,
            screenshot_animated_format="webp",
            screenshot_animated_height=240,
        ).extract_media(video, word, tmp_path, include_audio=False)
        width, height = _webp_canvas_size(animated.screenshot_path)
        assert height == 240 and width in (426, 428), (width, height)

    @pytest.mark.parametrize(("size", "expected"), [("1280x720", (1280, 720)), ("640x480", (640, 480))])
    def test_square_pixel_still_is_unchanged(self, test_config, tmp_path, make_tokenized_word, size, expected):
        video = _make_real_clip(tmp_path / "sq.mkv", size=size, seconds=2)
        word = make_tokenized_word(start_time=0.5, end_time=1.5, duration=1.0)

        still = _real_service(test_config, tmp_path).extract_media(video, word, tmp_path, include_audio=False)
        s = _probe_stream(still.screenshot_path, "stream=width,height")
        assert (s["width"], s["height"]) == expected


@_needs_real_ffmpeg
class TestClipTimesNeverReachFfmpegInExponentForm:
    """offset -1.0, padding 0.3, cue at 1.30 s: the padded start is 5.55e-17, not 0."""

    def test_audio_and_matched_animated_clip_are_cut(self, test_config, tmp_path, make_tokenized_word):
        video = _make_real_clip(tmp_path / "ep.mkv")
        start = max(0.0, 1.3 - 1.0)
        word = make_tokenized_word(start_time=start, end_time=start + 1.7, duration=1.7)
        assert resolve_audio_window(word, 0.3)[0] != 0.0  # the float hair this test is about

        svc = _real_service(
            test_config,
            tmp_path,
            audio_padding=0.3,
            screenshot_animated=True,
            screenshot_animated_format="webp",
            screenshot_animated_match_audio=True,
        )
        media = svc.extract_media(video, word, tmp_path)

        assert media.audio_path is not None and media.audio_path.exists()
        assert media.screenshot_path is not None and media.screenshot_path.suffix == ".webp"


@_needs_real_ffmpeg
class TestZeroLengthWindowIsBounded:
    """Padding 0 and a line clamped to 0.0-0.0 must not cut to the end of the file."""

    def test_window_has_a_floor(self, make_tokenized_word):
        word = make_tokenized_word(start_time=0.0, end_time=0.0, duration=0.0)

        assert resolve_audio_window(word, 0.0)[1] >= MIN_CLIP_SECONDS

    def test_real_clip_is_short(self, test_config, tmp_path, make_tokenized_word):
        video = _make_real_clip(tmp_path / "ep.mkv", seconds=6)
        word = make_tokenized_word(start_time=0.0, end_time=0.0, duration=0.0)

        media = _real_service(test_config, tmp_path, audio_padding=0.0).extract_media(
            video, word, tmp_path, include_screenshot=False
        )

        assert media.audio_path is not None
        assert float(_probe_stream(media.audio_path, "format=duration")["duration"]) < 1.0


@_needs_real_ffmpeg
def test_a_line_running_past_the_end_of_the_video_still_gets_a_picture(service, tmp_path, make_tokenized_word) -> None:
    """The last auto-caption cue ends after the video, so its start plus the offset can too."""
    clip = _make_real_clip(tmp_path / "clip.mkv", seconds=4)
    word = make_tokenized_word(start_time=3.5, duration=3.0)
    assert resolve_screenshot_time(word, 3.5, 3.0, service.config.screenshot_offset) > 4.0

    kept = service.extract_media_batch(clip, [word], temp_folder=tmp_path, include_audio=False)

    assert [w for w, _media in kept] == [word]
    assert kept[0][1].screenshot_path.stat().st_size > 0
