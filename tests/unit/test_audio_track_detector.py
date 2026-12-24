"""Tests for audio_track_detector utility."""

import json
import logging
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from anki_miner.languages.registry import audio_title_language, get_profile
from anki_miner.utils.audio_track_detector import (
    BITMAP_SUBTITLE_CODECS,
    JAPANESE_LANGUAGE_CODES,
    AudioStream,
    SubtitleStream,
    find_japanese_audio_stream,
    get_media_duration_seconds,
    get_primary_video_codec,
    has_no_audio,
    has_video_stream,
    list_audio_streams,
    list_subtitle_streams,
)

MODULE = "anki_miner.utils.audio_track_detector"


def _ffprobe_json(streams: list[dict]) -> str:
    """Build an ffprobe JSON payload from descriptors.

    Required key: ``index`` (int).
    Optional keys: ``language``, ``title``, ``codec_name``, ``channels``, ``default``.
    Existing tests only use ``index`` and ``language``; new keys are ignored when absent.
    """
    out = []
    for s in streams:
        entry = {"index": s["index"], "codec_type": "audio", "tags": {}}
        if "language" in s:
            entry["tags"]["language"] = s["language"]
        if "title" in s:
            entry["tags"]["title"] = s["title"]
        if "codec_name" in s:
            entry["codec_name"] = s["codec_name"]
        if "channels" in s:
            entry["channels"] = s["channels"]
        if "default" in s:
            entry["disposition"] = {"default": s["default"]}
        out.append(entry)
    return json.dumps({"streams": out})


def _mock_proc(returncode: int = 0, stdout: str = "", stderr: str = "") -> MagicMock:
    proc = MagicMock()
    proc.returncode = returncode
    proc.stdout = stdout
    proc.stderr = stderr
    return proc


@pytest.fixture
def video_file(tmp_path):
    return tmp_path / "episode.mkv"


@pytest.mark.parametrize(
    ("proc", "expected"),
    [
        ({"stdout": '{"streams": []}'}, True),
        ({"stdout": '{"streams": [{"index": 1}]}'}, False),
        ({"stdout": "", "returncode": 1}, False),
    ],
)
def test_has_no_audio_needs_a_probe_that_worked(proc, expected):
    with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(**proc)):
        assert has_no_audio(Path("v.mkv")) is expected


class TestFindJapaneseAudioStream:
    def test_japanese_at_position_zero(self, video_file):
        stdout = _ffprobe_json([{"index": 0, "language": "jpn"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = find_japanese_audio_stream(video_file)
        assert result is not None
        assert result.global_index == 0
        assert result.audio_index == 0
        assert result.language_tag == "jpn"

    def test_japanese_after_english(self, video_file):
        stdout = _ffprobe_json(
            [
                {"index": 1, "language": "eng"},
                {"index": 2, "language": "jpn"},
            ]
        )
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = find_japanese_audio_stream(video_file)
        assert result is not None
        assert result.global_index == 2
        assert result.audio_index == 1
        assert result.language_tag == "jpn"

    def test_no_japanese_returns_none(self, video_file):
        stdout = _ffprobe_json(
            [
                {"index": 0, "language": "eng"},
                {"index": 1, "language": "fre"},
            ]
        )
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            assert find_japanese_audio_stream(video_file) is None

    def test_no_streams_returns_none(self, video_file):
        stdout = json.dumps({"streams": []})
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            assert find_japanese_audio_stream(video_file) is None

    def test_missing_language_tag_returns_none(self, video_file):
        stdout = _ffprobe_json([{"index": 0}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            assert find_japanese_audio_stream(video_file) is None

    def test_ffprobe_nonzero_returncode_returns_none(self, video_file):
        with patch(
            f"{MODULE}.subprocess.run",
            return_value=_mock_proc(returncode=1, stderr="boom"),
        ):
            assert find_japanese_audio_stream(video_file) is None

    def test_ffprobe_subprocess_error_returns_none(self, video_file):
        with patch(
            f"{MODULE}.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="ffprobe", timeout=30),
        ):
            assert find_japanese_audio_stream(video_file) is None

    def test_ffprobe_os_error_returns_none(self, video_file):
        with patch(f"{MODULE}.subprocess.run", side_effect=FileNotFoundError("ffprobe missing")):
            assert find_japanese_audio_stream(video_file) is None

    def test_malformed_json_returns_none(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout="not json{")):
            assert find_japanese_audio_stream(video_file) is None

    @pytest.mark.parametrize("lang_code", sorted(JAPANESE_LANGUAGE_CODES))
    def test_detects_all_japanese_codes_lowercase(self, video_file, lang_code):
        stdout = _ffprobe_json([{"index": 7, "language": lang_code}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = find_japanese_audio_stream(video_file)
        assert result is not None
        assert result.global_index == 7
        assert result.audio_index == 0
        assert result.language_tag == lang_code

    @pytest.mark.parametrize("lang_code", ["JA", "JPN", "Japanese", "Jp"])
    def test_language_tag_matching_is_case_insensitive(self, video_file, lang_code):
        stdout = _ffprobe_json([{"index": 0, "language": lang_code}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = find_japanese_audio_stream(video_file)
        assert result is not None
        assert result.language_tag == lang_code.lower()

    def test_japanese_primary_subtag_is_detected(self, video_file):
        stdout = _ffprobe_json(
            [
                {"index": 1, "language": "eng"},
                {"index": 4, "language": "ja-JP"},
            ]
        )
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = find_japanese_audio_stream(video_file)
        assert result is not None
        assert result.global_index == 4
        assert result.language_tag == "ja-jp"

    def test_default_japanese_stream_beats_earlier_commentary(self, video_file):
        stdout = _ffprobe_json(
            [
                {"index": 2, "language": "jpn", "title": "Commentary", "default": 0},
                {"index": 5, "language": "jpn", "title": "Main", "default": 1},
            ]
        )
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = find_japanese_audio_stream(video_file)
        assert result is not None
        assert result.global_index == 5
        assert result.audio_index == 1
        assert result.is_default is True

    def test_skips_streams_with_no_index(self, video_file):
        payload = {
            "streams": [
                {"codec_type": "audio", "tags": {"language": "jpn"}},
                {"index": 4, "codec_type": "audio", "tags": {"language": "jpn"}},
            ]
        }
        with patch(
            f"{MODULE}.subprocess.run",
            return_value=_mock_proc(stdout=json.dumps(payload)),
        ):
            result = find_japanese_audio_stream(video_file)
        assert result is not None
        assert result.global_index == 4
        assert result.audio_index == 1

    def test_ffprobe_command_uses_select_audio_streams(self, video_file):
        stdout = _ffprobe_json([{"index": 0, "language": "jpn"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)) as mock_run:
            find_japanese_audio_stream(video_file)
        args = mock_run.call_args[0][0]
        assert args[0] == "ffprobe"
        assert "-select_streams" in args
        assert args[args.index("-select_streams") + 1] == "a"
        assert str(video_file) in args

    def test_log_lines_name_the_wanted_codes_not_japanese(self, video_file, caplog):
        """A non-ja run's probe logs the codes it looked for, never "Japanese"."""
        codes = frozenset({"spa", "es"})
        miss = _ffprobe_json([{"index": 0, "language": "eng"}])
        hit = _ffprobe_json([{"index": 0, "language": "spa"}])
        with caplog.at_level(logging.INFO, logger=MODULE):
            with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=miss)):
                assert find_japanese_audio_stream(video_file, codes=codes) is None
            with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=hit)):
                assert find_japanese_audio_stream(video_file, codes=codes) is not None
        messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
        assert f"No audio tagged ['es', 'spa'] found in {video_file}. Available languages: ['eng']" in messages
        assert not any("Japanese" in m for m in messages)


def _find_by_title(video_file, streams: list[dict], code: str = "ja") -> AudioStream | None:
    """find_japanese_audio_stream as the services call it: *code*'s profile codes and title names."""
    with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=_ffprobe_json(streams))):
        return find_japanese_audio_stream(
            video_file, codes=get_profile(code).audio_track_codes, titles=audio_title_language(code)
        )


class TestTitleFallback:
    """No stream's tag matches: an untagged stream whose title names the mining language is taken."""

    def test_untagged_bluray_remux_picks_the_japanese_title(self, video_file, caplog):
        """Memories (1995): English (default) and Japanese, titles only."""
        streams = [{"index": 1, "title": "English", "default": 1}, {"index": 2, "title": "Japanese", "default": 0}]
        with caplog.at_level(logging.INFO, logger=MODULE):
            result = _find_by_title(video_file, streams)
        assert result is not None
        assert (result.global_index, result.audio_index) == (2, 1)
        assert "Found matching audio by title: global stream 2, audio track 1 (title: Japanese)" in caplog.messages

    @pytest.mark.parametrize(
        "title", ["Japanese [Stereo]", "日本語", "JPN 2.0", "Original_Japanese", "Japanese (English signs)"]
    )
    def test_title_spellings_that_name_japanese(self, video_file, title):
        result = _find_by_title(video_file, [{"index": 1, "title": "English"}, {"index": 2, "title": title}])
        assert result is not None and result.global_index == 2

    @pytest.mark.parametrize("title", ["Javanese", "Japanesey", "English (Japanese signs)", "jp", "Commentary"])
    def test_titles_that_do_not_name_japanese(self, video_file, title):
        """Whole words only, the first language named decides, and a two-letter code is not read in a title."""
        assert _find_by_title(video_file, [{"index": 1, "title": title}]) is None

    def test_und_tag_counts_as_untagged(self, video_file):
        result = _find_by_title(
            video_file,
            [{"index": 1, "language": "und", "title": "English"}, {"index": 2, "language": "und", "title": "Japanese"}],
        )
        assert result is not None and result.global_index == 2

    def test_language_tag_beats_title(self, video_file):
        """A tagged match wins even over an earlier untagged stream titled Japanese."""
        streams = [{"index": 1, "title": "Japanese"}, {"index": 2, "language": "jpn", "title": "Main"}]
        result = _find_by_title(video_file, streams)
        assert result is not None and result.global_index == 2

    def test_stream_tagged_another_language_is_not_taken_by_title(self, video_file):
        streams = [
            {"index": 1, "language": "eng", "title": "English"},
            {"index": 2, "language": "eng", "title": "Japanese commentary"},
        ]
        assert _find_by_title(video_file, streams) is None

    def test_several_title_matches_take_the_default(self, video_file):
        streams = [
            {"index": 1, "title": "Japanese Commentary", "default": 0},
            {"index": 2, "title": "Japanese", "default": 1},
        ]
        result = _find_by_title(video_file, streams)
        assert result is not None and result.global_index == 2

    def test_several_title_matches_without_default_take_the_first(self, video_file):
        streams = [{"index": 1, "title": "Japanese 5.1"}, {"index": 2, "title": "Japanese 2.0"}]
        result = _find_by_title(video_file, streams)
        assert result is not None and result.global_index == 1

    def test_no_tag_or_title_match_returns_none(self, video_file, caplog):
        """The caller's first-stream fallback is unchanged, and so is its warning."""
        with caplog.at_level(logging.WARNING, logger=MODULE):
            assert _find_by_title(video_file, [{"index": 1, "title": "English"}, {"index": 2}]) is None
        assert any("No audio tagged" in m for m in caplog.messages)

    def test_without_titles_only_tags_are_read(self, video_file):
        stdout = _ffprobe_json([{"index": 1, "title": "English"}, {"index": 2, "title": "Japanese"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            assert find_japanese_audio_stream(video_file) is None

    @pytest.mark.parametrize("title", ["Español", "Spanish [Stereo]", "SPA"])
    def test_non_japanese_language_reads_its_own_profile(self, video_file, title):
        streams = [{"index": 1, "title": "Japanese"}, {"index": 2, "title": title}]
        result = _find_by_title(video_file, streams, code="es")
        assert result is not None and result.global_index == 2

    @pytest.mark.parametrize(
        ("title", "code"),
        [("日本語音声", "ja"), ("日本語5.1ch", "ja"), ("中文配音", "zh"), ("廣東話配音", "yue"), ("한국어음성", "ko")],
    )
    def test_native_name_glued_to_the_next_word(self, video_file, title, code):
        """Scripts written without spaces glue the name to what follows: no word edge is needed there."""
        result = _find_by_title(video_file, [{"index": 1, "title": "English"}, {"index": 2, "title": title}], code=code)
        assert result is not None and result.global_index == 2

    @pytest.mark.parametrize("title", ["Japanese5.1", "JPN2.0", "5.1Japanese"])
    def test_a_digit_is_a_word_edge(self, video_file, title):
        result = _find_by_title(video_file, [{"index": 1, "title": "English"}, {"index": 2, "title": title}])
        assert result is not None and result.global_index == 2

    def test_multi_word_native_name(self, video_file):
        result = _find_by_title(
            video_file, [{"index": 1, "title": "English"}, {"index": 2, "title": "Norsk Bokmål"}], code="nb"
        )
        assert result is not None and result.global_index == 2


class TestListAudioStreams:
    def test_empty_streams_returns_empty_list(self, video_file):
        stdout = json.dumps({"streams": []})
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_audio_streams(video_file)
        assert result == []

    def test_single_stream_all_fields(self, video_file):
        stdout = _ffprobe_json(
            [
                {
                    "index": 2,
                    "language": "jpn",
                    "title": "Japanese 5.1",
                    "codec_name": "aac",
                    "channels": 6,
                    "default": 1,
                }
            ]
        )
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_audio_streams(video_file)
        assert len(result) == 1
        s = result[0]
        assert isinstance(s, AudioStream)
        assert s.global_index == 2
        assert s.audio_index == 0
        assert s.language_tag == "jpn"
        assert s.title_tag == "Japanese 5.1"
        assert s.codec == "aac"
        assert s.channels == 6
        assert s.is_default is True

    def test_multiple_streams_audio_index_increments(self, video_file):
        stdout = _ffprobe_json(
            [
                {"index": 1, "language": "eng", "codec_name": "ac3", "channels": 2, "default": 1},
                {"index": 2, "language": "jpn", "codec_name": "aac", "channels": 6, "default": 0},
            ]
        )
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_audio_streams(video_file)
        assert len(result) == 2
        assert result[0].audio_index == 0
        assert result[0].global_index == 1
        assert result[0].language_tag == "eng"
        assert result[1].audio_index == 1
        assert result[1].global_index == 2
        assert result[1].language_tag == "jpn"

    def test_missing_index_skipped_but_audio_index_slot_consumed(self, video_file):
        """Stream with no index is omitted from results; next stream gets audio_index=1."""
        payload = {
            "streams": [
                {"codec_type": "audio", "tags": {"language": "eng"}},  # no index — skipped
                {"index": 5, "codec_type": "audio", "tags": {"language": "jpn"}},
            ]
        }
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=json.dumps(payload))):
            result = list_audio_streams(video_file)
        assert len(result) == 1
        assert result[0].global_index == 5
        assert result[0].audio_index == 1  # slot 0 consumed by skipped stream

    def test_ffprobe_nonzero_returncode_returns_empty(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(returncode=1, stderr="boom")):
            assert list_audio_streams(video_file) == []

    def test_ffprobe_timeout_returns_empty(self, video_file):
        with patch(
            f"{MODULE}.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="ffprobe", timeout=30),
        ):
            assert list_audio_streams(video_file) == []

    def test_ffprobe_os_error_returns_empty(self, video_file):
        with patch(f"{MODULE}.subprocess.run", side_effect=FileNotFoundError("ffprobe missing")):
            assert list_audio_streams(video_file) == []

    def test_malformed_json_returns_empty(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout="not json{")):
            assert list_audio_streams(video_file) == []

    def test_disposition_default_one_is_true(self, video_file):
        stdout = _ffprobe_json([{"index": 0, "language": "jpn", "default": 1}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_audio_streams(video_file)
        assert result[0].is_default is True

    def test_disposition_default_zero_is_false(self, video_file):
        stdout = _ffprobe_json([{"index": 0, "language": "jpn", "default": 0}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_audio_streams(video_file)
        assert result[0].is_default is False

    def test_disposition_absent_is_false(self, video_file):
        stdout = _ffprobe_json([{"index": 0, "language": "jpn"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_audio_streams(video_file)
        assert result[0].is_default is False

    def test_channels_as_int_coerced(self, video_file):
        stdout = _ffprobe_json([{"index": 0, "channels": 2}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_audio_streams(video_file)
        assert result[0].channels == 2
        assert isinstance(result[0].channels, int)

    def test_channels_absent_is_none(self, video_file):
        stdout = _ffprobe_json([{"index": 0}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_audio_streams(video_file)
        assert result[0].channels is None

    def test_language_tag_none_when_absent(self, video_file):
        stdout = _ffprobe_json([{"index": 0}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_audio_streams(video_file)
        assert result[0].language_tag is None

    def test_title_tag_none_when_absent(self, video_file):
        stdout = _ffprobe_json([{"index": 0}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_audio_streams(video_file)
        assert result[0].title_tag is None

    def test_codec_none_when_absent(self, video_file):
        stdout = _ffprobe_json([{"index": 0}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_audio_streams(video_file)
        assert result[0].codec is None

    def test_language_tag_lowercased(self, video_file):
        stdout = _ffprobe_json([{"index": 0, "language": "JPN"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_audio_streams(video_file)
        assert result[0].language_tag == "jpn"

    def test_ffprobe_command_uses_select_audio_streams(self, video_file):
        stdout = _ffprobe_json([{"index": 0, "language": "jpn"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)) as mock_run:
            list_audio_streams(video_file)
        args = mock_run.call_args[0][0]
        assert args[0] == "ffprobe"
        assert "-select_streams" in args
        assert args[args.index("-select_streams") + 1] == "a"
        assert str(video_file) in args

    def test_default_ffprobe_cmd_is_bare_literal(self, video_file):
        stdout = _ffprobe_json([{"index": 0, "language": "jpn"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)) as mock_run:
            list_audio_streams(video_file)
        assert mock_run.call_args[0][0][0] == "ffprobe"

    def test_custom_ffprobe_cmd_becomes_cmd0(self, video_file):
        stdout = _ffprobe_json([{"index": 0, "language": "jpn"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)) as mock_run:
            list_audio_streams(video_file, ffprobe_cmd="/custom/ffprobe")
        args = mock_run.call_args[0][0]
        assert args[0] == "/custom/ffprobe"
        # Remaining args unchanged.
        assert "-select_streams" in args
        assert str(video_file) in args


class TestFindJapaneseFfprobeCmd:
    def test_find_japanese_forwards_custom_ffprobe_cmd(self, video_file):
        stdout = _ffprobe_json([{"index": 0, "language": "jpn"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)) as mock_run:
            find_japanese_audio_stream(video_file, ffprobe_cmd="/custom/ffprobe")
        assert mock_run.call_args[0][0][0] == "/custom/ffprobe"


def _video_json(codec_name) -> str:
    """Build an ffprobe JSON payload for a single video stream.

    ``codec_name`` of None omits the field; otherwise it's set verbatim.
    """
    stream: dict = {"index": 0, "codec_type": "video"}
    if codec_name is not None:
        stream["codec_name"] = codec_name
    return json.dumps({"streams": [stream]})


class TestGetPrimaryVideoCodec:
    def test_av1_returned_lowercase(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=_video_json("av1"))):
            assert get_primary_video_codec(video_file) == "av1"

    def test_uppercase_codec_normalized(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=_video_json("AV1"))):
            assert get_primary_video_codec(video_file) == "av1"

    def test_h264_returned(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=_video_json("h264"))):
            assert get_primary_video_codec(video_file) == "h264"

    def test_no_streams_returns_none(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout='{"streams": []}')):
            assert get_primary_video_codec(video_file) is None

    def test_missing_codec_name_returns_none(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=_video_json(None))):
            assert get_primary_video_codec(video_file) is None

    def test_nonzero_returncode_returns_none(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(returncode=1, stderr="boom")):
            assert get_primary_video_codec(video_file) is None

    def test_subprocess_error_returns_none(self, video_file):
        with patch(f"{MODULE}.subprocess.run", side_effect=subprocess.TimeoutExpired("ffprobe", 30)):
            assert get_primary_video_codec(video_file) is None

    def test_os_error_returns_none(self, video_file):
        with patch(f"{MODULE}.subprocess.run", side_effect=FileNotFoundError("ffprobe missing")):
            assert get_primary_video_codec(video_file) is None

    def test_malformed_json_returns_none(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout="not json{")):
            assert get_primary_video_codec(video_file) is None

    def test_forwards_custom_ffprobe_cmd_and_selects_video_stream(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=_video_json("av1"))) as mock_run:
            get_primary_video_codec(video_file, ffprobe_cmd="/custom/ffprobe")
        cmd = mock_run.call_args[0][0]
        assert cmd[0] == "/custom/ffprobe"
        assert "v:0" in cmd  # selects the first video stream


def _unicode_decode_error() -> UnicodeDecodeError:
    """A realistic locale-decode failure: cp1252 choking on a UTF-8 byte.

    ffprobe always emits UTF-8 JSON; on Windows ``text=True`` decodes with the
    locale codec (cp1252/cp932), which raises on non-ASCII stream titles
    (ubiquitous in anime MKVs). ``UnicodeDecodeError`` is a ``ValueError``, so
    the original ``except (SubprocessError, OSError)`` did NOT catch it.
    """
    return UnicodeDecodeError("charmap", b"\x81", 0, 1, "character maps to <undefined>")


class TestUnicodeDecodeFallback:
    """Locale decode of ffprobe's UTF-8 JSON must honor the documented fallback.

    Regression for Windows crashes on non-ASCII stream titles: subprocess.run
    raises UnicodeDecodeError (a ValueError) during decoding, which must be
    caught and yield the empty/None fallback rather than crashing the worker.
    """

    def test_list_audio_streams_unicode_decode_returns_empty(self, video_file):
        with patch(f"{MODULE}.subprocess.run", side_effect=_unicode_decode_error()):
            assert list_audio_streams(video_file) == []

    def test_find_japanese_audio_stream_unicode_decode_returns_none(self, video_file):
        with patch(f"{MODULE}.subprocess.run", side_effect=_unicode_decode_error()):
            assert find_japanese_audio_stream(video_file) is None

    def test_get_primary_video_codec_unicode_decode_returns_none(self, video_file):
        with patch(f"{MODULE}.subprocess.run", side_effect=_unicode_decode_error()):
            assert get_primary_video_codec(video_file) is None

    def test_list_audio_streams_passes_utf8_replace_to_run(self, video_file):
        stdout = _ffprobe_json([{"index": 0, "language": "jpn"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)) as mock_run:
            list_audio_streams(video_file)
        kwargs = mock_run.call_args.kwargs
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"

    def test_get_primary_video_codec_passes_utf8_replace_to_run(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=_video_json("av1"))) as mock_run:
            get_primary_video_codec(video_file)
        kwargs = mock_run.call_args.kwargs
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"

    def test_list_audio_streams_detaches_stdin(self, video_file):
        stdout = _ffprobe_json([{"index": 0, "language": "jpn"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)) as mock_run:
            list_audio_streams(video_file)
        assert mock_run.call_args.kwargs["stdin"] is subprocess.DEVNULL

    def test_get_primary_video_codec_detaches_stdin(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=_video_json("av1"))) as mock_run:
            get_primary_video_codec(video_file)
        assert mock_run.call_args.kwargs["stdin"] is subprocess.DEVNULL


def _subtitle_ffprobe_json(streams: list[dict]) -> str:
    """Build an ffprobe JSON payload of subtitle streams from descriptors.

    Required key: ``index`` (int).
    Optional keys: ``codec_name``, ``language``, ``title``.

    ffprobe with ``-select_streams s`` returns only subtitle streams, so the
    ``index`` values may be non-contiguous (interleaved with audio/video in the
    real container) while the returned list order defines the ``s:N`` ordinal.
    """
    out = []
    for s in streams:
        entry: dict = {"index": s["index"], "codec_type": "subtitle", "tags": {}}
        if "codec_name" in s:
            entry["codec_name"] = s["codec_name"]
        if "language" in s:
            entry["tags"]["language"] = s["language"]
        if "title" in s:
            entry["tags"]["title"] = s["title"]
        if "disposition" in s:
            entry["disposition"] = s["disposition"]
        out.append(entry)
    return json.dumps({"streams": out})


class TestListSubtitleStreams:
    def test_empty_streams_returns_empty_list(self, video_file):
        stdout = json.dumps({"streams": []})
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            assert list_subtitle_streams(video_file) == []

    def test_single_text_stream_all_fields(self, video_file):
        stdout = _subtitle_ffprobe_json([{"index": 2, "codec_name": "subrip", "language": "jpn", "title": "Full"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_subtitle_streams(video_file)
        assert len(result) == 1
        s = result[0]
        assert isinstance(s, SubtitleStream)
        assert s.index == 2
        assert s.sub_index == 0
        assert s.codec_name == "subrip"
        assert s.language_tag == "jpn"
        assert s.title == "Full"
        assert s.is_text is True
        assert s.is_forced is False
        assert s.is_default is False

    def test_disposition_flags_parsed(self, video_file):
        """Retiming reference selection rejects forced tracks off this flag."""
        stdout = _subtitle_ffprobe_json(
            [
                {"index": 0, "codec_name": "subrip", "disposition": {"forced": 1, "default": 0}},
                {"index": 1, "codec_name": "subrip", "disposition": {"forced": 0, "default": 1}},
            ]
        )
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_subtitle_streams(video_file)
        assert (result[0].is_forced, result[0].is_default) == (True, False)
        assert (result[1].is_forced, result[1].is_default) == (False, True)

    @pytest.mark.parametrize("codec", sorted(BITMAP_SUBTITLE_CODECS))
    def test_bitmap_codecs_classified_not_text(self, video_file, codec):
        stdout = _subtitle_ffprobe_json([{"index": 0, "codec_name": codec}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_subtitle_streams(video_file)
        assert result[0].is_text is False
        assert result[0].codec_name == codec

    @pytest.mark.parametrize("codec", ["subrip", "ass", "ssa", "mov_text", "webvtt"])
    def test_text_codecs_classified_text(self, video_file, codec):
        stdout = _subtitle_ffprobe_json([{"index": 0, "codec_name": codec}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_subtitle_streams(video_file)
        assert result[0].is_text is True

    def test_sub_index_is_ordinal_not_global_index(self, video_file):
        """Interleaved container: global indices non-contiguous, sub_index is s:N."""
        stdout = _subtitle_ffprobe_json(
            [
                {"index": 3, "codec_name": "subrip", "language": "eng"},
                {"index": 5, "codec_name": "ass", "language": "jpn"},
                {"index": 8, "codec_name": "hdmv_pgs_subtitle", "language": "jpn"},
            ]
        )
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_subtitle_streams(video_file)
        assert [(s.index, s.sub_index) for s in result] == [(3, 0), (5, 1), (8, 2)]
        assert result[2].is_text is False

    def test_missing_language_tag_is_none(self, video_file):
        stdout = _subtitle_ffprobe_json([{"index": 0, "codec_name": "subrip"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_subtitle_streams(video_file)
        assert result[0].language_tag is None

    def test_missing_title_tag_is_none(self, video_file):
        stdout = _subtitle_ffprobe_json([{"index": 0, "codec_name": "subrip"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_subtitle_streams(video_file)
        assert result[0].title is None

    def test_language_tag_lowercased(self, video_file):
        stdout = _subtitle_ffprobe_json([{"index": 0, "codec_name": "subrip", "language": "JPN"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_subtitle_streams(video_file)
        assert result[0].language_tag == "jpn"

    def test_missing_codec_name_is_none_and_text(self, video_file):
        """Absent codec_name is not a known bitmap codec, so it defaults to text."""
        stdout = _subtitle_ffprobe_json([{"index": 0}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)):
            result = list_subtitle_streams(video_file)
        assert result[0].codec_name is None
        assert result[0].is_text is True

    def test_missing_index_skipped_but_sub_index_slot_consumed(self, video_file):
        payload = {
            "streams": [
                {"codec_type": "subtitle", "codec_name": "subrip", "tags": {}},  # no index
                {"index": 5, "codec_type": "subtitle", "codec_name": "ass", "tags": {}},
            ]
        }
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=json.dumps(payload))):
            result = list_subtitle_streams(video_file)
        assert len(result) == 1
        assert result[0].index == 5
        assert result[0].sub_index == 1  # slot 0 consumed by skipped stream

    def test_ffprobe_nonzero_returncode_returns_empty(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(returncode=1, stderr="boom")):
            assert list_subtitle_streams(video_file) == []

    def test_ffprobe_timeout_returns_empty(self, video_file):
        with patch(
            f"{MODULE}.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="ffprobe", timeout=30),
        ):
            assert list_subtitle_streams(video_file) == []

    def test_ffprobe_os_error_returns_empty(self, video_file):
        with patch(f"{MODULE}.subprocess.run", side_effect=FileNotFoundError("ffprobe missing")):
            assert list_subtitle_streams(video_file) == []

    def test_malformed_json_returns_empty(self, video_file):
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout="not json{")):
            assert list_subtitle_streams(video_file) == []

    def test_unicode_decode_returns_empty(self, video_file):
        with patch(f"{MODULE}.subprocess.run", side_effect=_unicode_decode_error()):
            assert list_subtitle_streams(video_file) == []

    def test_ffprobe_command_uses_select_subtitle_streams(self, video_file):
        stdout = _subtitle_ffprobe_json([{"index": 0, "codec_name": "subrip"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)) as mock_run:
            list_subtitle_streams(video_file)
        args = mock_run.call_args[0][0]
        assert args[0] == "ffprobe"
        assert "-select_streams" in args
        assert args[args.index("-select_streams") + 1] == "s"
        assert str(video_file) in args

    def test_default_ffprobe_cmd_is_bare_literal(self, video_file):
        stdout = _subtitle_ffprobe_json([{"index": 0, "codec_name": "subrip"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)) as mock_run:
            list_subtitle_streams(video_file)
        assert mock_run.call_args[0][0][0] == "ffprobe"

    def test_custom_ffprobe_cmd_becomes_cmd0(self, video_file):
        stdout = _subtitle_ffprobe_json([{"index": 0, "codec_name": "subrip"}])
        with patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)) as mock_run:
            list_subtitle_streams(video_file, ffprobe_cmd="/custom/ffprobe")
        args = mock_run.call_args[0][0]
        assert args[0] == "/custom/ffprobe"
        assert "-select_streams" in args
        assert str(video_file) in args


class TestFfprobeCommandLogging:
    """A failed probe is only diagnosable from its argv and its output tail."""

    def test_nonzero_exit_logs_argv_and_a_bounded_stderr_tail(self, video_file, caplog):
        stderr = "\n".join(f"ffprobe line {n}" for n in range(1, 31))
        with (
            patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(returncode=1, stderr=stderr)),
            caplog.at_level(logging.DEBUG, logger=MODULE),
        ):
            assert list_audio_streams(video_file, ffprobe_cmd="/custom/ffprobe") == []

        detail = next(m for m in (r.getMessage() for r in caplog.records) if "argv=" in m and "rc=1" in m)
        assert "/custom/ffprobe" in detail and str(video_file) in detail
        # Only the last STDERR_TAIL_LINES survive: line 10 is above the window.
        assert "ffprobe line 30" in detail
        assert "ffprobe line 11" in detail
        assert "ffprobe line 10" not in detail

    def test_malformed_json_logs_the_head_of_stdout(self, video_file, caplog):
        stdout = "<!DOCTYPE html>" + "x" * 500
        with (
            patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)),
            caplog.at_level(logging.DEBUG, logger=MODULE),
        ):
            assert list_audio_streams(video_file) == []

        detail = next(m for m in (r.getMessage() for r in caplog.records) if "malformed JSON" in m)
        assert "<!DOCTYPE html>" in detail
        assert stdout not in detail  # truncated, not the whole body

    def test_successful_probe_logs_a_debug_ok_receipt(self, video_file, caplog):
        stdout = _ffprobe_json([{"index": 0, "language": "jpn"}])
        with (
            patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(stdout=stdout)),
            caplog.at_level(logging.DEBUG, logger=MODULE),
        ):
            list_audio_streams(video_file)

        assert any(r.getMessage().startswith("ffprobe ok: rc=0") for r in caplog.records)

    def test_spawn_failure_logs_the_argv_at_warning(self, video_file, caplog):
        with (
            patch(f"{MODULE}.subprocess.run", side_effect=FileNotFoundError("ffprobe missing")),
            caplog.at_level(logging.DEBUG, logger=MODULE),
        ):
            assert list_audio_streams(video_file) == []

        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any("argv=" in m for m in warnings)
        assert any("FileNotFoundError" in m and "ffprobe missing" in m for m in warnings)

    def test_duration_probe_nonzero_exit_logs_argv_and_tail(self, video_file, caplog):
        with (
            patch(f"{MODULE}.subprocess.run", return_value=_mock_proc(returncode=1, stderr="boom")),
            caplog.at_level(logging.DEBUG, logger=MODULE),
        ):
            assert get_media_duration_seconds(video_file) is None

        detail = next(m for m in (r.getMessage() for r in caplog.records) if "argv=" in m and "rc=1" in m)
        assert "format=duration" in detail
        assert "boom" in detail


class TestHasVideoStream:
    @pytest.mark.parametrize(
        ("returncode", "stdout", "expected"),
        [(0, '{"streams": [{"index": 0}]}', True), (0, '{"streams": []}', False), (1, "{}", None)],
    )
    def test_a_probe_that_ran(self, tmp_path, returncode, stdout, expected):
        proc = MagicMock(returncode=returncode, stdout=stdout, stderr="")
        with patch(f"{MODULE}.subprocess.run", return_value=proc):
            assert has_video_stream(tmp_path / "v.mkv") is expected

    @pytest.mark.parametrize("error", [FileNotFoundError("ffprobe"), subprocess.TimeoutExpired("ffprobe", 30)])
    def test_a_probe_that_did_not_run_says_nothing_about_the_file(self, tmp_path, error):
        with patch(f"{MODULE}.subprocess.run", side_effect=error):
            assert has_video_stream(tmp_path / "v.mkv") is True
