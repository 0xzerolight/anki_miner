"""extract_media_batch encodes each subtitle window once and copies it to the line's other words."""

import dataclasses
import logging
import shutil
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from anki_miner.models import MediaData, TokenizedWord
from anki_miner.models.word import SentenceEdit
from anki_miner.services.media_extractor import MediaExtractorService, _media_window_key

MODULE = "anki_miner.services.media_extractor"


class _FakeFfmpeg:
    """Stands in for ``_run_ffmpeg``: records each argv and writes its output file.

    The file's bytes are the argv without its output path, so two runs of the
    same command write the same bytes and any other command writes others.
    """

    def __init__(self, *, fail_when=None, delay_for=None):
        self.calls: list[list[str]] = []
        self._lock = threading.Lock()
        self._fail_when = fail_when
        self._delay_for = delay_for

    def __call__(self, cmd, op_name, timeout, context="", proc_registry=None):
        with self._lock:
            self.calls.append(list(cmd))
        if self._delay_for is not None:
            time.sleep(self._delay_for(cmd))
        if self._fail_when is not None and self._fail_when(cmd):
            raise RuntimeError("ffmpeg exploded")
        Path(cmd[-1]).write_bytes(repr(cmd[:-1]).encode())
        return True


def _service(config, **changes):
    svc = MediaExtractorService(dataclasses.replace(config, **changes))
    svc._animated_encoder_ok.update({"libmp3lame": True, "libopus": True, "libsvtav1": True, "libwebp_anim": True})
    return svc


def _word(mined, start, duration=2.0, **fields):
    return TokenizedWord(
        surface=mined,
        lemma=mined,
        reading="",
        sentence=f"{mined}の文",
        start_time=start,
        end_time=start + duration,
        duration=duration,
        **fields,
    )


def _ss_value(cmd):
    return cmd[cmd.index("-ss") + 1]


@pytest.fixture
def run_folder(tmp_path):
    folder = tmp_path / "run"
    folder.mkdir()
    return folder


def _batch(service, words, run_folder, fake, **kwargs):
    with (
        patch.object(service, "_run_ffmpeg", side_effect=fake),
        patch.object(service, "_get_japanese_audio_stream", return_value=1),
    ):
        return service.extract_media_batch(run_folder.parent / "episode.mkv", words, temp_folder=run_folder, **kwargs)


# Three lines; words of one line interleaved with the others in input order.
LINE_WORDS = [("一", 1.0), ("二", 5.0), ("三", 1.0), ("四", 9.0), ("五", 5.0), ("六", 1.0)]


def test_one_ffmpeg_run_per_window(test_config, run_folder):
    service = _service(test_config, max_parallel_workers=6)
    fake = _FakeFfmpeg()
    words = [_word(m, s) for m, s in LINE_WORDS]

    result = _batch(service, words, run_folder, fake)

    screenshots = [c for c in fake.calls if c[-1].endswith(".jpg")]
    audio = [c for c in fake.calls if c[-1].endswith(f".{service.config.audio_format}")]
    assert len(screenshots) == 3
    assert len(audio) == 3
    assert [w for w, _ in result] == words


def test_every_word_gets_its_own_names_with_seq_in_input_order(test_config, run_folder):
    service = _service(test_config, max_parallel_workers=6)
    words = [_word(m, s) for m, s in LINE_WORDS]

    first = _batch(service, words, run_folder, _FakeFfmpeg())
    second = _batch(service, words[:2], run_folder, _FakeFfmpeg())

    ext = service.config.audio_format
    assert [(m.screenshot_filename, m.audio_filename) for _, m in first] == [
        (f"{w.mined_form}_{int(w.start_time * 1000)}_{i}.jpg", f"{w.mined_form}_{int(w.start_time * 1000)}_{i}.{ext}")
        for i, w in enumerate(words)
    ]
    # The counter carries on across batches of one service.
    assert [m.screenshot_filename for _, m in second] == ["一_1000_6.jpg", "二_5000_7.jpg"]
    for _, media in first:
        assert media.screenshot_path == run_folder / media.screenshot_filename
        assert media.audio_path == run_folder / media.audio_filename


def test_grouped_outputs_are_byte_copies(test_config, run_folder):
    service = _service(test_config, max_parallel_workers=6)
    words = [_word(m, s) for m, s in LINE_WORDS]

    result = _batch(service, words, run_folder, _FakeFfmpeg())

    by_line: dict[float, list[MediaData]] = {}
    for word, media in result:
        by_line.setdefault(word.start_time, []).append(media)
    for medias in by_line.values():
        assert len({m.screenshot_path for m in medias}) == len(medias)
        assert len({m.screenshot_path.read_bytes() for m in medias}) == 1
        assert len({m.audio_path.read_bytes() for m in medias}) == 1
    # Different lines got different encodes.
    assert len({medias[0].screenshot_path.read_bytes() for medias in by_line.values()}) == 3
    # No MediaData is shared between two words.
    assert len({id(m) for _, m in result}) == len(result)


def test_copies_equal_what_each_word_would_encode_alone(test_config, tmp_path):
    """The copy of a line's encode is byte-equal to that word's own encode (argv minus output)."""
    words = [_word(m, s) for m, s in LINE_WORDS]
    deduped = tmp_path / "dedup"
    alone = tmp_path / "alone"
    deduped.mkdir()
    alone.mkdir()

    batch = _batch(_service(test_config, max_parallel_workers=6), words, deduped, _FakeFfmpeg())
    solo_service = _service(test_config)
    with (
        patch.object(solo_service, "_run_ffmpeg", side_effect=_FakeFfmpeg()),
        patch.object(solo_service, "_get_japanese_audio_stream", return_value=1),
    ):
        # The batch runs its 3 windows with 6 workers, so each encode got the 3-encode thread budget.
        threads = MediaExtractorService._ffmpeg_threads(3)
        solo = [
            solo_service.extract_media(tmp_path / "episode.mkv", w, alone, seq=i, threads=threads)
            for i, w in enumerate(words)
        ]

    assert [(m.screenshot_filename, m.audio_filename) for _, m in batch] == [
        (m.screenshot_filename, m.audio_filename) for m in solo
    ]
    for (_, b), s in zip(batch, solo, strict=True):
        assert b.screenshot_path.read_bytes() == s.screenshot_path.read_bytes()
        assert b.audio_path.read_bytes() == s.audio_path.read_bytes()


def test_return_order_is_input_order_when_later_windows_finish_first(test_config, run_folder):
    service = _service(test_config, max_parallel_workers=6)
    words = [_word(m, s) for m, s in LINE_WORDS]
    # The first line's picture (-ss 2.0) is the slowest, the last line's (-ss 10.0) the fastest.
    fake = _FakeFfmpeg(delay_for=lambda cmd: {"2.0": 0.3, "6.0": 0.15}.get(_ss_value(cmd), 0.0))

    result = _batch(service, words, run_folder, fake, include_audio=False)

    assert [w for w, _ in result] == words


def test_failing_representative_fails_each_word_of_its_line_once(test_config, run_folder, recording_progress, caplog):
    service = _service(test_config, max_parallel_workers=6)
    words = [_word(m, s) for m, s in LINE_WORDS]
    # Every command of the 5.0 s line raises (screenshot -ss is 5 + min(1.0, 1.0) = 6).
    fake = _FakeFfmpeg(fail_when=lambda cmd: _ss_value(cmd) in {"6.0", "4.7"})

    with caplog.at_level(logging.INFO, logger=MODULE):
        result = _batch(service, words, run_folder, fake, progress_callback=recording_progress)

    assert [w.mined_form for w, _ in result] == ["一", "三", "四", "六"]
    assert recording_progress.errors == [("", "Audio or picture failed for 2 word(s): ffmpeg exploded")]
    summary = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("Media extraction done:"))
    assert "attempted=6" in summary
    assert "exception_failures=2" in summary
    # The failing line was tried once, not once per word.
    assert sum(1 for c in fake.calls if _ss_value(c) in {"6.0", "4.7"}) == 1
    assert recording_progress.starts == [(6, "Extracting media")]
    assert recording_progress.completes == 1


def test_copy_failure_leaves_that_word_without_the_medium(test_config, run_folder, recording_progress, caplog):
    service = _service(test_config, max_parallel_workers=2)
    words = [_word("一", 1.0), _word("二", 1.0)]
    real_copy = shutil.copyfile

    def copy_but_not_pictures(src, dst):
        if str(dst).endswith(".jpg"):
            raise OSError(28, "No space left on device")
        return real_copy(src, dst)

    with (
        patch(f"{MODULE}.shutil.copyfile", side_effect=copy_but_not_pictures),
        caplog.at_level(logging.INFO, logger=MODULE),
    ):
        result = _batch(service, words, run_folder, _FakeFfmpeg(), progress_callback=recording_progress)

    # The picture copy failed: the second word is dropped like a failed screenshot encode.
    assert [w.mined_form for w, _ in result] == ["一"]
    assert recording_progress.errors == [("", "Audio or picture failed for 1 word(s).")]
    summary = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("Media extraction done:"))
    assert "screenshot_failures=1" in summary
    assert "audio_failures=0" in summary
    assert any(r.getMessage().startswith("Media copy failed for 二_1000_1.jpg") for r in caplog.records)


def test_cancel_between_the_words_of_one_window(test_config, run_folder, recording_progress):
    service = _service(test_config, max_parallel_workers=2)
    words = [_word(m, 1.0) for m in ("一", "二", "三")]

    result = _batch(
        service,
        words,
        run_folder,
        _FakeFfmpeg(),
        progress_callback=recording_progress,
        cancelled_check=lambda: len(recording_progress.progresses) >= 1,
    )

    assert [w.mined_form for w, _ in result] == ["一"]
    assert len(recording_progress.progresses) == 1
    assert recording_progress.completes == 0


def test_empty_batch_runs_nothing(test_config, run_folder, recording_progress):
    service = _service(test_config)
    fake = _FakeFfmpeg()

    assert _batch(service, [], run_folder, fake, progress_callback=recording_progress) == []
    assert fake.calls == []
    assert recording_progress.starts == [(0, "Extracting media")]
    assert recording_progress.completes == 1


def test_audio_only_line_shares_the_cover_and_copies_only_audio(test_config, tmp_path, run_folder):
    """Every word of a line gets the shared cover by name; the cover is never copied per word."""
    service = _service(test_config, max_parallel_workers=6)
    book = tmp_path / "book.m4b"
    book.write_bytes(b"fake-m4b")
    words = [_word(m, 1.0) for m in ("一", "二", "三")]
    fake = _FakeFfmpeg()

    with (
        patch.object(service, "_run_ffmpeg", side_effect=fake),
        patch.object(service, "_get_japanese_audio_stream", return_value=1),
    ):
        result = service.extract_media_batch(book, words, temp_folder=run_folder, audio_only=True)

    cover_path = next(run_folder.glob("audiobook_cover_*.jpg"))
    assert [w for w, _ in result] == words
    for _, media in result:
        assert media.screenshot_path == cover_path
        assert media.screenshot_filename == cover_path.name
    ext = service.config.audio_format
    assert sorted(p.name for p in run_folder.iterdir()) == sorted(
        [cover_path.name, f"一_1000_0.{ext}", f"二_1000_1.{ext}", f"三_1000_2.{ext}"]
    )
    # One cover run and one audio encode for the line.
    assert len(fake.calls) == 2


# ---------------------------------------------------------------------------
# Key guard: words sharing a key must run the same commands except the output.
# ---------------------------------------------------------------------------

# A changed value for every TokenizedWord field whose default is None (its type
# cannot be read off the value). A new None-default field must be added here.
_NONE_FIELD_VALUES = {
    "video_file": Path("other.mkv"),
    "pronunciation": "タベル",
    "frequency_rank": 7,
    "frequency_harmonic_rank": 9,
    "expression_audio_available": True,
    "pos": "動詞",
    "clip_override": (0.4, 3.9),
    "screenshot_override": 2.25,
    "sentence_edit": SentenceEdit(text="別の文", target_start=0, target_end=1),
}


def _changed(word: TokenizedWord, field: dataclasses.Field) -> object:
    value = getattr(word, field.name)
    if value is None:
        assert field.name in _NONE_FIELD_VALUES, f"add a changed value for TokenizedWord.{field.name}"
        return _NONE_FIELD_VALUES[field.name]
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 0.75 if isinstance(value, float) else value + 3
    if isinstance(value, str):
        return value + "変"
    if isinstance(value, tuple):
        return tuple(v + 1 for v in value) if value else (1,)
    if isinstance(value, list):
        return [*value, ("JPDB", 10, None)] if field.name == "frequency_sources" else [*value, _word("他", 3.0)]
    raise AssertionError(f"add a changed value for TokenizedWord.{field.name} ({type(value).__name__})")


@pytest.mark.parametrize(
    "media_config",
    [
        {},
        {"screenshot_animated": True, "screenshot_animated_format": "avif"},
        {"screenshot_animated": True, "screenshot_animated_format": "webp", "screenshot_animated_match_audio": True},
        {"normalize_audio_loudness": False, "audio_format": "opus"},
    ],
    ids=["still", "avif", "webp-match-audio", "opus-plain"],
)
def test_words_sharing_a_key_run_identical_commands(test_config, tmp_path, media_config):
    service = _service(test_config, **media_config)
    base = _word("食べる", 12.5, 1.5, orth_base="食べる")

    def commands(word):
        fake = _FakeFfmpeg()
        with (
            patch.object(service, "_run_ffmpeg", side_effect=fake),
            patch.object(service, "_get_japanese_audio_stream", return_value=1),
        ):
            service.extract_media(tmp_path / "episode.mkv", word, tmp_path, seq=0)
        assert fake.calls
        return [c[:-1] for c in fake.calls]

    base_commands = commands(base)
    shared = changed = 0
    for field in dataclasses.fields(TokenizedWord):
        variant = dataclasses.replace(base, **{field.name: _changed(base, field)})
        if _media_window_key(variant) == _media_window_key(base):
            shared += 1
            assert commands(variant) == base_commands, f"{field.name} changes a command but is not in the key"
        else:
            changed += 1
    assert changed == 4  # start_time, duration, clip_override, screenshot_override
    assert shared == len(dataclasses.fields(TokenizedWord)) - 4
