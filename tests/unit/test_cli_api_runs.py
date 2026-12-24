"""--api mine over mocked services: run folders, result files, verdicts, refusals."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

from anki_miner.cli import runner
from anki_miner.cli.api import files, render, runfolder, runs, sources
from anki_miner.cli.api.contract import ApiError
from anki_miner.cli.api.jobs import RunFailed
from anki_miner.exceptions import SubtitleParseError
from anki_miner.gui.utils.service_factory import create_line_parser
from anki_miner.languages.registry import get_profile
from anki_miner.languages.switching import switch_language
from anki_miner.models import CANCELLED_ERROR, AnkiWriteState, ProcessingResult
from anki_miner.models.reading import ReadingDocument, ReadingUnit
from anki_miner.services import _ankiconnect, anki_service
from anki_miner.services.anki_service import AnkiService
from anki_miner.services.validation_service import ValidationService
from anki_miner.services.word_pool import MinePassStats
from tests.unit.test_cli_api_lines import ENTRIES, _on_lines, _word

WORDS = [{"word": "約束", "line_start": 30.0}, {"word": "無い"}]


def _result(*, cancelled: bool = False) -> ProcessingResult:
    return ProcessingResult(
        total_words_found=4,
        new_words_found=0,
        cards_created=0,
        errors=[CANCELLED_ERROR] if cancelled else [],
        anki_write_state=AnkiWriteState.NO_NOTE_WRITE,
    )


@pytest.fixture
def video(tmp_path: Path) -> Path:
    (tmp_path / "v.mkv").write_bytes(b"video")
    (tmp_path / "s.srt").write_text("1\n00:00:12,480 --> 00:00:14,900\n約束したでしょう\n", encoding="utf-8")
    return tmp_path / "v.mkv"


def _run_file(tmp_path: Path, video: Path, *, second: bool = False, words=WORDS, **episode) -> files.RunFile:
    first = {"run_id": "ep-01", "video_file": str(video), "subtitle_file": str(tmp_path / "s.srt"), "words": words}
    first.update(episode)
    episodes = [first, {**first, "run_id": "ep-02"}] if second else [first]
    return files.parse_run_file(
        {"schema": 1, "run_dir": str(tmp_path), "language": "ja", "config": {}, "episodes": episodes}
    )


def _result_file(tmp_path: Path, name: str = "result-1.json") -> dict:
    return json.loads((tmp_path / "ep-01" / name).read_text(encoding="utf-8"))


@pytest.fixture
def services(test_config):
    """Every service a run builds, mocked; the processor feeds the callback two words."""
    ns = SimpleNamespace(words=lambda: [_on_lines("約束", 0, 3), _word("今日", 1)], calls=0)
    processor = MagicMock()
    processor.subtitle_parser.parse_raw_entries.return_value = ENTRIES
    anki = processor.anki_service
    anki.last_created_mined_forms, anki.last_created_note_ids = [], []
    anki.last_not_created, anki.last_media_store_failures = {}, 0
    anki.last_refusal_reasons = {}
    processor.last_word_drops, processor.last_definition_rejects, processor.last_media_missing = {}, [], {}
    processor.last_collapsed = []

    def process(*_args, **kwargs):
        kwargs["curation_callback"](ns.words())
        return _result()

    processor.process_episode.side_effect = process
    processor.process_reading.side_effect = process
    with (
        patch.object(runs.settings, "resolve_run_config", return_value=test_config),
        patch.object(runs, "check_environment"),
        patch.object(runs, "check_card_target") as check_card_target,
        patch.object(runs, "create_shared_lookup_services", return_value=MagicMock()),
        patch.object(runs, "AnkiService") as anki_cls,
        patch.object(runs, "ValidationService") as validation,  # Anki answers unless a test says not
        patch.object(runs, "binary_available", return_value=True),
        patch.object(runs, "get_media_duration_seconds", return_value=1.0) as duration,
        patch.object(runs, "get_primary_video_codec", return_value=None),
        patch.object(runs, "has_video_stream", return_value=True) as has_picture,
        patch.object(runs, "create_episode_processor", return_value=processor) as factory,
        patch.object(runs, "check_audio") as check_audio,
    ):
        validation.return_value.check_ankiconnect.return_value = (True, "AnkiConnect is running")
        ns.processor = processor
        ns.factory = factory
        ns.duration = duration
        ns.has_picture = has_picture
        ns.check_card_target = check_card_target
        ns.anki_cls = anki_cls
        ns.check_audio = check_audio
        yield ns


def test_mine_writes_a_result_file_per_run(services, tmp_path, video) -> None:
    anki = services.processor.anki_service
    anki.last_created_mined_forms, anki.last_created_note_ids = ["約束"], [1727000000001]
    services.processor.last_media_missing = {"約束": ["audio"]}
    [verdict] = runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    assert verdict == {
        "run_id": "ep-01",
        "ok": True,
        "error": None,
        "message": None,
        "file": "result-1.json",
        "failure_is_transient": False,
    }
    result = _result_file(tmp_path)
    assert result["outcome"] == "success" and result["error"] is None and result["media_store_failures"] == 0
    assert result["anki_write_state"] == "no_note_write" and result["failure_is_transient"] is False
    made, missing = result["words"]
    assert (made["status"], made["note_id"], made["media_missing"]) == ("created", 1727000000001, ["audio"])
    assert (made["line_start"], made["sentence"]) == (30.0, "約束だよ")
    assert (missing["word"], missing["mined_form"], missing["status"]) == ("無い", None, "not_found")
    assert not (tmp_path / "ep-01" / "media").exists()
    # mining the run again starts over and keeps the earlier result
    assert runs.mine_runs(_run_file(tmp_path, video), threading.Event())[0]["file"] == "result-2.json"
    assert (tmp_path / "ep-01" / "result-1.json").exists()


def test_a_dropped_connection_makes_the_run_verdict_transient(services, tmp_path, video) -> None:
    def drops(*_args, **kwargs):
        kwargs["curation_callback"](services.words())
        return replace(_result(), errors=["Anki stopped answering"], failure_is_transient=True)

    services.processor.process_episode.side_effect = drops
    [verdict] = runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    assert (verdict["error"], verdict["failure_is_transient"]) == ("MINING_FAILED", True)
    assert _result_file(tmp_path)["failure_is_transient"] is True


def test_every_run_verdict_says_whether_its_failure_is_transient(services, tmp_path, video) -> None:
    services.duration.side_effect = [None, 1.0]
    verdicts = runs.mine_runs(_run_file(tmp_path, video, second=True), threading.Event())
    assert [(v["error"], v["failure_is_transient"]) for v in verdicts] == [("VIDEO_UNREADABLE", False), (None, False)]


def test_statuses_come_from_the_processor_and_its_anki_service(services, tmp_path, video) -> None:
    services.words = lambda: [_on_lines("約束", 0, 3), _word("今日", 1), _word("別", 2)]
    services.processor.anki_service.last_not_created = {"今日": "uncertain"}
    services.processor.last_word_drops = {"別": "no_definition"}
    services.processor.last_definition_rejects = [_word("走る", 3)]
    words = [{"word": w} for w in ("約束", "今日", "別", "走る")]
    runs.mine_runs(_run_file(tmp_path, video, words=words), threading.Event())
    statuses = [w["status"] for w in _result_file(tmp_path)["words"]]
    assert statuses == ["not_attempted", "uncertain", "no_definition", "no_definition"]


def test_a_refused_word_carries_ankis_reason(services, tmp_path, video) -> None:
    services.processor.anki_service.last_not_created = {"今日": "refused"}
    services.processor.anki_service.last_refusal_reasons = {"今日": "cannot create note for unknown reason"}
    runs.mine_runs(_run_file(tmp_path, video, words=[{"word": "約束"}, {"word": "今日"}]), threading.Event())
    rows = _result_file(tmp_path)["words"]
    assert [(w["status"], w["reason"]) for w in rows] == [
        ("not_attempted", None),
        ("refused", "cannot create note for unknown reason"),
    ]


def test_a_run_that_finished_before_curation_reports_not_found(services, tmp_path, video) -> None:
    # nothing parsed, or every word filtered out: a success that never opened the curation step
    services.processor.process_episode.side_effect = lambda *_a, **_kw: _result()
    runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    result = _result_file(tmp_path)
    assert result["outcome"] == "success" and {w["status"] for w in result["words"]} == {"not_found"}


def test_line_text_goes_through_the_parsers_own_cleaner(services, tmp_path, video) -> None:
    services.processor.subtitle_parser._clean_line_text.side_effect = lambda text: text.replace("（男性）", "")
    words = [{"word": "約束", "line_text": "（男性）約束だよ"}]
    runs.mine_runs(_run_file(tmp_path, video, words=words), threading.Event())
    assert _result_file(tmp_path)["words"][0]["line_start"] == 30.0


def test_mine_builds_processor_without_known_words_db_and_with_session_stats(
    services, tmp_path, video, test_config
) -> None:
    runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    args, kwargs = services.factory.call_args
    stats = args[2]  # counted in Analytics, with no difficulty row
    assert isinstance(stats, MinePassStats)
    assert stats._db_path == test_config.stats_db_path and stats.language == test_config.language
    assert kwargs["with_known_words_db"] is False
    assert kwargs["run_temp_root"] == tmp_path.resolve() / "ep-01" / "media"
    assert args[0].media_temp_folder == tmp_path.resolve() / "ep-01" / "media"


@pytest.mark.parametrize("kind", [runs.Kind.DRY_RUN, runs.Kind.RENDER])
def test_a_run_that_writes_nothing_to_anki_is_not_counted_in_analytics(services, tmp_path, video, kind) -> None:
    runs.mine_runs(_run_file(tmp_path, video), threading.Event(), kind)
    assert services.factory.call_args.args[2] is None


def test_episode_tags_add_to_the_profile_tags(services, tmp_path, video, test_config) -> None:
    runs.mine_runs(_run_file(tmp_path, video, tags="job::1"), threading.Event())
    assert services.factory.call_args.args[0].anki_tags == f"{test_config.anki_tags} job::1".strip()


def test_subtitle_offset_left_out_is_zero_not_the_profiles(services, tmp_path, video, test_config) -> None:
    with patch.object(runs.settings, "resolve_run_config", return_value=replace(test_config, subtitle_offset=2.5)):
        runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    parse = services.processor.subtitle_parser.parse_raw_entries
    assert [c.args[1] for c in parse.call_args_list] == [0.0, 0.0]
    assert services.processor.process_episode.call_args.kwargs["subtitle_offset"] == 0.0


def test_subtitle_offset_shifts_the_lines_and_a_second_parse_keeps_the_files_times(services, tmp_path, video) -> None:
    runs.mine_runs(_run_file(tmp_path, video, subtitle_offset=-1.5), threading.Event())
    parse = services.processor.subtitle_parser.parse_raw_entries
    assert [c.args[1] for c in parse.call_args_list] == [-1.5, 0.0]


def test_words_sit_on_the_shifted_lines_and_line_start_is_the_files(services, tmp_path, video) -> None:
    # The two parses differ: an entries/raw swap in _mine would lose the word or report the shifted time.
    shifted = [(start + 2.0, end + 2.0, text) for start, end, text in ENTRIES]
    services.processor.subtitle_parser.parse_raw_entries.side_effect = lambda _path, offset, **_kw: (
        shifted if offset else ENTRIES
    )
    services.words = lambda: [_on_lines("約束", 0, 3, entries=shifted)]
    words = [{"word": "約束", "line_start": 30.0}]
    runs.mine_runs(_run_file(tmp_path, video, words=words, subtitle_offset=2.0), threading.Event())
    [row] = _result_file(tmp_path)["words"]
    assert (row["line_start"], row["start"], row["sentence"]) == (30.0, 32.0, "約束だよ")


def test_unreadable_video_fails_that_run_only(services, tmp_path, video) -> None:
    services.duration.side_effect = [None, 1.0]
    verdicts = runs.mine_runs(_run_file(tmp_path, video, second=True), threading.Event())
    assert [v["error"] for v in verdicts] == ["VIDEO_UNREADABLE", None]
    assert verdicts[0]["file"] is None


def test_a_video_without_a_picture_fails_its_run(services, tmp_path, video) -> None:
    services.has_picture.return_value = False
    [verdict] = runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    assert verdict["error"] == "VIDEO_UNREADABLE" and "no picture" in verdict["message"]
    services.processor.process_episode.assert_not_called()


def test_a_video_without_a_picture_mines_when_no_picture_field_is_mapped(
    services, tmp_path, video, test_config
) -> None:
    services.has_picture.return_value = False
    config = replace(test_config, anki_fields={**test_config.anki_fields, "picture": ""})
    with patch.object(runs.settings, "resolve_run_config", return_value=config):
        [verdict] = runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    assert verdict["error"] is None


def test_unreadable_subtitle_fails_that_run_without_a_file(services, tmp_path, video) -> None:
    services.processor.subtitle_parser.parse_raw_entries.side_effect = SubtitleParseError("No suitable formats")
    [verdict] = runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    assert verdict["error"] == "SUBTITLE_UNREADABLE" and verdict["file"] is None


def test_an_unreadable_secondary_subtitle_fails_that_run_without_a_file(services, tmp_path, video) -> None:
    (tmp_path / "en.srt").write_bytes(b"\x00\xff")
    services.processor._load_secondary_entries.side_effect = SubtitleParseError(
        "The translation file en.srt could not be read. Check the file format."
    )
    job = _run_file(tmp_path, video, secondary_subtitle_file=str(tmp_path / "en.srt"))
    [verdict] = runs.mine_runs(job, threading.Event())
    assert verdict["error"] == "SUBTITLE_UNREADABLE" and verdict["file"] is None and "en.srt" in verdict["message"]
    services.processor.process_episode.assert_not_called()
    services.processor._load_secondary_entries.assert_called_once_with(tmp_path.resolve() / "en.srt")


def test_card_target_failure_is_call_level(services, tmp_path, video) -> None:
    services.check_card_target.side_effect = runner.SetupFailure("Deck 'X' is not in Anki")
    with pytest.raises(ApiError) as err:
        runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    assert err.value.code == "SETUP_ERROR"


def test_missing_ffmpeg_is_setup_error(services, tmp_path, video) -> None:
    with patch.object(runs, "binary_available", return_value=False), pytest.raises(ApiError) as err:
        runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    assert err.value.code == "SETUP_ERROR" and "ffmpeg" in err.value.message


def test_cancel_file_stops_one_run(services, tmp_path, video) -> None:
    def cancelled_first(*_a, **kw):
        if services.calls == 0:
            services.calls += 1
            (tmp_path / "ep-01" / "cancel").touch()
            assert kw["cancel_event"].wait(2)
            return _result(cancelled=True)
        kw["curation_callback"](services.words())
        return _result()

    services.processor.process_episode.side_effect = cancelled_first
    first, second = runs.mine_runs(_run_file(tmp_path, video, second=True), threading.Event())
    assert first["error"] == "CANCELLED" and first["file"] == "result-1.json"
    assert second["ok"] is True
    assert not (tmp_path / "ep-01" / "cancel").exists()
    result = _result_file(tmp_path)
    assert result["outcome"] == "cancelled" and {w["status"] for w in result["words"]} == {"not_attempted"}


def _honours_cancel(services):
    """A processor that stops when its run's cancel event is set, as the real checkpoints do."""

    def process(*_a, **kw):
        if kw["cancel_event"].wait(0.5):
            return _result(cancelled=True)
        kw["curation_callback"](services.words())
        return _result()

    return process


def test_a_cancel_file_left_by_an_earlier_call_is_cleared(services, tmp_path, video) -> None:
    (tmp_path / "ep-01").mkdir()
    (tmp_path / "ep-01" / "cancel").touch()
    services.processor.process_episode.side_effect = _honours_cancel(services)
    [verdict] = runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    assert verdict["ok"] is True and not (tmp_path / "ep-01" / "cancel").exists()


def test_a_cancel_file_for_a_queued_run_cancels_it_when_it_starts(services, tmp_path, video) -> None:
    # A Windows caller has no signals: it stops queued episodes by creating their cancel files.
    def first_queues_a_cancel(*_a, **kw):
        if services.calls == 0:
            services.calls += 1
            (tmp_path / "ep-02").mkdir()
            (tmp_path / "ep-02" / "cancel").touch()
            kw["curation_callback"](services.words())
            return _result()
        return _honours_cancel(services)(*_a, **kw)

    services.processor.process_episode.side_effect = first_queues_a_cancel
    first, second = runs.mine_runs(_run_file(tmp_path, video, second=True), threading.Event())
    assert first["ok"] is True and second["error"] == "CANCELLED"
    assert not (tmp_path / "ep-02" / "cancel").exists()


def test_an_earlier_calls_progress_file_is_gone_before_the_run(services, tmp_path, video) -> None:
    (tmp_path / "ep-01").mkdir()
    stale = tmp_path / "ep-01" / "progress.json"
    stale.write_text('{"schema": 1, "run_id": "ep-01", "stage": 5, "stages": 5, "done": 3, "total": 3}', "utf-8")
    seen: list[bool] = []

    def process(*_a, **kw):
        seen.append(stale.exists())
        kw["curation_callback"](services.words())
        return _result()

    services.processor.process_episode.side_effect = process
    runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    assert seen == [False]


def test_a_cancel_after_the_last_step_leaves_the_result_and_says_so(services, tmp_path, video, caplog) -> None:
    def finishes_then_a_cancel_lands(*_a, **kw):
        kw["curation_callback"](services.words())
        (tmp_path / "ep-01" / "cancel").touch()
        assert kw["cancel_event"].wait(2)
        return _result()

    services.processor.process_episode.side_effect = finishes_then_a_cancel_lands
    with caplog.at_level("WARNING", logger=runs.logger.name):
        [verdict] = runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    assert verdict["ok"] is True and _result_file(tmp_path)["outcome"] == "success"
    assert not (tmp_path / "ep-01" / "cancel").exists()
    assert any("ep-01" in r.getMessage() and "after its last step" in r.getMessage() for r in caplog.records)


def test_signal_before_a_run_cancels_it_without_a_file(services, tmp_path, video) -> None:
    everything = threading.Event()
    everything.set()
    [verdict] = runs.mine_runs(_run_file(tmp_path, video), everything)
    assert verdict["error"] == "CANCELLED" and verdict["file"] is None
    services.processor.process_episode.assert_not_called()


def test_relative_paths_are_taken_from_the_callers_folder(services, tmp_path, video, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    episode = {"run_id": "ep-01", "video_file": "v.mkv", "subtitle_file": "s.srt", "words": WORDS}
    job = files.parse_run_file({"schema": 1, "run_dir": ".", "language": "ja", "episodes": [episode]})
    assert runs.mine_runs(job, threading.Event())[0]["ok"] is True
    assert services.processor.process_episode.call_args.args[0] == tmp_path.resolve() / "v.mkv"


def test_a_video_without_a_container_duration_is_readable(tmp_path, test_config) -> None:
    """A live-mode MKV (stream dump, interrupted recording) plays and mines but
    carries no format.duration; "duration unknown" is not "cannot be opened"."""
    import subprocess

    video = tmp_path / "live.mkv"
    video.write_bytes(b"x")
    probe = json.dumps({"format": {}, "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264"}]})
    with patch(
        "anki_miner.utils.audio_track_detector.subprocess.run",
        return_value=subprocess.CompletedProcess([], 0, probe, ""),
    ):
        runs.check_video(test_config, video)  # must not raise VIDEO_UNREADABLE


def test_each_episodes_words_are_its_runs_whitelist(services, tmp_path, video) -> None:
    runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    assert services.factory.call_args.kwargs["extra_whitelist"] == frozenset({"約束", "無い"})


def test_the_collapse_record_reaches_the_result(services, tmp_path, video) -> None:
    services.processor.last_collapsed = [(_word("無い", 2), "ない")]
    runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    row = _result_file(tmp_path)["words"][1]
    assert (row["word"], row["status"], row["mined_form"], row["filter"]) == (
        "無い",
        "not_found",
        "ない",
        "duplicate-expression",
    )


def test_the_languages_fold_reaches_the_selection(services, tmp_path, video) -> None:
    services.words = lambda: [_word("May", 1)]
    with patch.object(runs, "get_profile", return_value=SimpleNamespace(dedup_fold=str.casefold)):
        runs.mine_runs(_run_file(tmp_path, video, words=[{"word": "MAY"}]), threading.Event())
    assert _result_file(tmp_path)["words"][0]["mined_form"] == "May"  # neither front nor lemma is "MAY"


def test_allowed_duplicate_cards_keep_fold_equal_words_apart(services, tmp_path, video, test_config) -> None:
    services.words = lambda: [_word("May", 1), _word("may", 3)]
    allowed = replace(test_config, allow_duplicate_cards=True)
    with (
        patch.object(runs.settings, "resolve_run_config", return_value=allowed),
        patch.object(runs, "get_profile", return_value=SimpleNamespace(dedup_fold=str.casefold)),
    ):
        runs.mine_runs(_run_file(tmp_path, video, words=[{"word": "May"}, {"word": "may"}]), threading.Event())
    assert [w["mined_form"] for w in _result_file(tmp_path)["words"]] == ["May", "may"]
    assert "duplicate" not in [w["status"] for w in _result_file(tmp_path)["words"]]


def test_a_run_binds_its_line_words_to_the_processor(services, tmp_path, video) -> None:
    services.words = lambda: []
    services.processor.word_on_line.side_effect = lambda word, line, span, **_kw: replace(
        word, sentence=line[2], start_time=line[0], end_time=line[1]
    )
    services.processor.parse_sentence_fn.return_value = []
    services.processor.definition_service.offline_term_readings.return_value = {}
    words = [{"word": "約束", "line_start": 30.0}]
    runs.mine_runs(_run_file(tmp_path, video, words=words), threading.Event())
    row = _result_file(tmp_path)["words"][0]
    assert (row["from_line"], row["line_start"], row["sentence"]) == (True, 30.0, "約束だよ")


def test_a_merged_word_is_never_made_from_its_line(services, tmp_path, video) -> None:
    services.words = lambda: []
    services.processor.last_collapsed = [(_word("約束", 0), "約")]
    words = [{"word": "約束", "line_start": 30.0}]  # line 30.0 holds 約束: only the merge record stops it
    runs.mine_runs(_run_file(tmp_path, video, words=words), threading.Event())
    row = _result_file(tmp_path)["words"][0]
    assert (row["status"], row["filter"], row["from_line"]) == ("not_found", "duplicate-expression", False)
    services.processor.word_on_line.assert_not_called()


def _dry(tmp_path, video, **episode) -> files.RunFile:
    return replace(_run_file(tmp_path, video, **episode), dry_run=True)


def test_a_dry_run_needs_no_anki_nor_ffmpeg_and_cuts_nothing(services, tmp_path, video, caplog) -> None:
    """Review Focus 2: Anki closed."""
    services.anki_cls.return_value.duplicate_fronts.side_effect = runs.AnkiConnectionError("down")
    with patch.object(runs, "binary_available", return_value=False):
        [verdict] = runs.mine_runs(_dry(tmp_path, video), threading.Event(), runs.Kind.DRY_RUN)
    assert verdict["ok"] is True
    assert "duplicate check failed" in caplog.text  # the log explains a ready the probe never confirmed
    result = _result_file(tmp_path)
    assert result["dry_run"] is True and result["anki_write_state"] == "no_note_write"
    assert [w["status"] for w in result["words"]] == ["ready", "not_found"]
    anki = services.factory.call_args.kwargs["anki_service"]
    assert isinstance(anki, runs._OfflineAnki)
    assert isinstance(services.check_card_target.call_args.args[1], runs._OfflineAnki)  # no card-target check
    services.duration.assert_not_called()  # no video check


def test_a_dry_run_reports_what_anki_already_has(services, tmp_path, video) -> None:
    services.anki_cls.return_value.duplicate_fronts.return_value = {"約束"}
    runs.mine_runs(_dry(tmp_path, video), threading.Event(), runs.Kind.DRY_RUN)
    assert _result_file(tmp_path)["words"][0]["status"] == "duplicate"
    [cancelled] = services.anki_cls.return_value.set_cancelled_check.call_args.args
    assert cancelled() is False  # the run's cancel event, so a cancel cuts a retry wait short


def test_a_dry_run_cancelled_during_its_duplicate_check_is_cancelled(services, tmp_path, video) -> None:
    anki = services.anki_cls.return_value

    def cancel_mid_check(_payloads):
        (tmp_path / "ep-01" / "cancel").touch()
        [cancelled] = anki.set_cancelled_check.call_args.args
        deadline = time.monotonic() + 2
        while not cancelled() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert cancelled()
        return set()  # the check cut short: nothing confirmed

    anki.duplicate_fronts.side_effect = cancel_mid_check
    [verdict] = runs.mine_runs(_dry(tmp_path, video), threading.Event(), runs.Kind.DRY_RUN)
    assert verdict["error"] == "CANCELLED" and verdict["file"] == "result-1.json", verdict
    assert not (tmp_path / "ep-01" / "cancel").exists()
    result = _result_file(tmp_path)
    assert (result["outcome"], result["error"]) == ("cancelled", "CANCELLED")
    assert [w["status"] for w in result["words"]] == ["not_attempted", "not_found"]


def _dry_made_row(services, tmp_path, video, *, in_anki: set[str]) -> dict:
    """A dry run's row for 約束 made from line 30.0, which no offline dictionary defines."""
    services.words = lambda: []
    services.processor.word_on_line.side_effect = lambda word, line, span, **_kw: replace(
        word, sentence=line[2], start_time=line[0], end_time=line[1]
    )
    services.processor.parse_sentence_fn.return_value = []
    services.processor.definition_service.offline_term_readings.return_value = {}
    services.processor.definition_viable.return_value = [False]
    services.anki_cls.return_value.duplicate_fronts.return_value = in_anki
    words = [{"word": "約束", "line_start": 30.0}]
    runs.mine_runs(_dry(tmp_path, video, words=words), threading.Event(), runs.Kind.DRY_RUN)
    return _result_file(tmp_path)["words"][0]


def test_a_dry_run_checks_a_made_words_definition(services, tmp_path, video) -> None:
    row = _dry_made_row(services, tmp_path, video, in_anki=set())
    assert (row["status"], row["from_line"]) == ("no_definition", True)


def test_in_a_dry_run_no_definition_beats_duplicate(services, tmp_path, video) -> None:
    """mine never reaches Anki's check for a word phase 4 drops."""
    assert _dry_made_row(services, tmp_path, video, in_anki={"約束"})["status"] == "no_definition"


def test_a_dry_run_with_anki_closed_asks_once_and_never_waits(services, tmp_path, video) -> None:
    """Review Focus 2: the probe's retries (3 tries, 8 s apart) would hold every episode ~16 s, past a cancel."""

    def no_wait(_seconds):
        raise AssertionError("the dry run waited to retry a closed Anki")

    with (
        patch.object(runs, "AnkiService", AnkiService),
        patch.object(runs, "ValidationService", ValidationService),
        patch.object(_ankiconnect, "_post", side_effect=requests.exceptions.ConnectionError("refused")) as post,
        patch.object(anki_service.time, "sleep", side_effect=no_wait),
    ):
        [verdict] = runs.mine_runs(_dry(tmp_path, video), threading.Event(), runs.Kind.DRY_RUN)
    assert verdict["ok"] is True, verdict
    assert [w["status"] for w in _result_file(tmp_path)["words"]] == ["ready", "not_found"]
    assert post.call_count == 1  # one refused connection for the episode


def test_a_real_mine_says_dry_run_false(services, tmp_path, video) -> None:
    runs.mine_runs(_run_file(tmp_path, video), threading.Event())
    assert _result_file(tmp_path)["dry_run"] is False


@pytest.mark.parametrize("kind", [runs.Kind.MINE, runs.Kind.DRY_RUN])
def test_sentence_only_cannot_write_notes(services, tmp_path, video, kind):
    with pytest.raises(ApiError, match="sentence_only"):
        runs.mine_runs(replace(_run_file(tmp_path, video), sentence_only=True), threading.Event(), kind)
    services.factory.assert_not_called()


def test_sentence_only_preserves_example_fields_and_the_profile(services, tmp_path, video, test_config):
    fields = dict(
        test_config.anki_fields,
        sentence="例文",
        sentence_translation="Translation",
        sentence_reading="Reading",
        sentence_furigana="Ruby",
        source="元",
        audio="音声",
        picture="絵",
        expression_audio="WordAudio",
        definition="意味",
        frequency="Frequency",
        glossary="Gloss",
    )
    config = replace(test_config, anki_fields=fields, card_type="click")
    runs.settings.resolve_run_config.return_value = config
    job = _run_file(tmp_path, video)
    runs.mine_runs(replace(job, sentence_only=True), threading.Event(), runs.Kind.RENDER)
    actual = services.factory.call_args.args[0].anki_fields
    assert services.factory.call_args.args[0].card_type == ""
    assert not actual["word"]
    for role in (
        "sentence",
        "sentence_reading",
        "sentence_furigana",
        "audio",
        "picture",
        "source",
        "sentence_translation",
    ):
        assert actual[role] == fields[role]
    assert not any(actual[role] for role in ("frequency", "definition", "expression_audio", "glossary"))
    assert config.anki_fields["definition"] == "意味"
    assert services.check_card_target.call_args.args[0].anki_fields == fields
    runs.mine_runs(job, threading.Event(), runs.Kind.RENDER)
    assert services.factory.call_args.args[0].anki_fields == fields
    assert services.factory.call_args.args[0].card_type == "click"


def test_render_writes_render_n_beside_the_results_and_no_result_file(services, tmp_path, video) -> None:
    def process(*_args, **kwargs):
        kwargs["curation_callback"](services.words())
        anki = services.factory.call_args.kwargs["anki_service"]
        anki.rendered = {"約束": render.Rendered(fields={"Word": "約束"}, files=["約束_x.jpg"])}
        return _result()

    services.processor.process_episode.side_effect = process
    [verdict] = runs.mine_runs(_run_file(tmp_path, video), threading.Event(), runs.Kind.RENDER)
    assert verdict["file"] == "render-1.json"
    assert not (tmp_path / "ep-01" / "result-1.json").exists()
    report = json.loads((tmp_path / "ep-01" / "render-1.json").read_text(encoding="utf-8"))
    assert "dry_run" not in report and "anki_write_state" not in report
    made, missing = report["words"]
    assert (made["status"], made["fields"], made["files"]) == ("rendered", {"Word": "約束"}, ["render-1/約束_x.jpg"])
    assert (missing["status"], missing["fields"], missing["files"]) == ("not_found", None, [])
    anki = services.factory.call_args.kwargs["anki_service"]
    assert isinstance(anki, render.RenderService)
    services.check_card_target.assert_called_once()  # the note type is checked as for mine


def test_a_failed_calls_leftover_folder_takes_its_number(tmp_path) -> None:
    """Review Focus 4: a render or media call that died leaves <stem>-<n>/ and no json behind."""
    (tmp_path / "render-1").mkdir()
    (tmp_path / "result-3.json").write_text("{}", encoding="utf-8")
    assert runfolder.next_numbered(tmp_path, "render").name == "render-2.json"
    assert runfolder.next_numbered(tmp_path, "result").name == "result-4.json"
    assert runfolder.next_numbered(tmp_path, "media").name == "media-1.json"


# --- reading and audio episodes ------------------------------------------------------------------

BILINGUAL = (
    "1\n00:00:01,000 --> 00:00:02,000\n나는 고양이다.\nI am a cat.\n\n"
    "2\n00:00:03,000 --> 00:00:04,000\n이름은 아직 없다.\nNo name yet.\n\n"
    "3\n00:00:05,000 --> 00:00:06,000\n이름은 아직 없다.\nStill no name.\n"
)
MANGA = ["えっ", "宿題やった？", "まだ"]


def _reading_run(tmp_path: Path, source: Path | str, words, **episode) -> files.RunFile:
    first = {"run_id": "ep-01", "reading_file": str(source), "words": words, **episode}
    return files.parse_run_file({"schema": 1, "run_dir": str(tmp_path), "language": "ja", "episodes": [first]})


def _volume(tmp_path: Path, texts=MANGA) -> tuple[Path, ReadingDocument, list]:
    """A manga volume's .mokuro, the document it loads as, and its lines (one per unit, p.11 on)."""
    source = tmp_path / "漫画 第1巻.mokuro"
    source.write_text("{}", encoding="utf-8")
    units = [ReadingUnit(text=t, index=i, location_label=f"p.{i + 11}") for i, t in enumerate(texts)]
    document = ReadingDocument(title="漫画", kind="manga", series="漫画", episode="第1巻", units=units)
    return source, document, [(float(u.index), float(u.index), u.text) for u in units]


def _reads(services, entries) -> None:
    """The processor's parser gives *entries* for the document's units, and cleans text as it is."""
    parser = services.processor.subtitle_parser
    parser.reading_entries.return_value = entries
    parser.reading_sentence.side_effect = lambda text, **_kw: text


def _makes_words(services) -> None:
    services.processor.word_on_line.side_effect = lambda word, line, span, **_kw: replace(
        word, sentence=line[2], start_time=line[0], end_time=line[1]
    )
    services.processor.parse_sentence_fn.return_value = []
    services.processor.definition_service.offline_term_readings.return_value = {}


def test_a_bilingual_subtitle_mines_as_a_reading_file(services, tmp_path, test_config) -> None:
    config = switch_language(test_config, "ko")
    srt = tmp_path / "ep.srt"
    srt.write_text(BILINGUAL, encoding="utf-8")
    parser = create_line_parser(config)
    document = sources.open_reading(config, parser, srt, cancel_check=lambda: False)
    entries = parser.reading_entries(document.units, subtitle_cleanup=True)
    services.processor.subtitle_parser = parser
    services.words = lambda: [_on_lines("이름", 1, 2, entries=entries)]
    _makes_words(services)
    words = [{"word": "이름", "unit_index": 2}, {"word": "고양이", "line_text": "나는 고양이다."}]
    with patch.object(runs.settings, "resolve_run_config", return_value=config):
        [verdict] = runs.mine_runs(_reading_run(tmp_path, srt, words), threading.Event())
    assert verdict["ok"] is True, verdict
    mined = services.processor.process_reading.call_args.args[0]
    assert [(u.index, u.text) for u in mined.units] == [(u.index, u.text) for u in document.units]
    assert [u.text for u in document.units] == ["나는 고양이다.", "이름은 아직 없다.", "이름은 아직 없다."]
    name, cat = _result_file(tmp_path)["words"]
    assert (name["unit_index"], name["location"], name["sentence"]) == (
        2,
        document.units[2].location_label,
        "이름은 아직 없다.",
    )
    assert (name["line_start"], name["start"], name["end"]) == (None, None, None)
    assert (cat["from_line"], cat["unit_index"], cat["sentence"]) == (True, 0, document.units[0].text)


def test_a_manga_word_merges_its_neighbours_and_keeps_its_unit(services, tmp_path) -> None:
    source, document, entries = _volume(tmp_path)
    _reads(services, entries)
    services.words = lambda: [_word("宿題", 1, entries=entries)]
    words = [{"word": "宿題", "line_text": "宿題やった？", "line_expansion": [1, 1]}]
    with patch.object(runs, "open_reading", return_value=document) as opened:
        runs.mine_runs(_reading_run(tmp_path, source, words), threading.Event())
    assert opened.call_args.args[2] == source.resolve()
    services.processor.subtitle_parser.reading_entries.assert_called_once_with(document.units, subtitle_cleanup=False)
    selection = services.processor.process_reading.call_args.kwargs["curation_callback"]
    [(handed, _from_line)] = selection.picked()
    assert (handed.start_time, handed.line_expansion) == (1.0, (1, 1))  # merged by process_reading, on unit 1
    [row] = _result_file(tmp_path)["words"]
    assert (row["sentence"], row["unit_index"], row["location"]) == ("えっ 宿題やった？ まだ", 1, "p.12")


def test_a_reading_episode_passes_its_own_names(services, tmp_path) -> None:
    source, document, entries = _volume(tmp_path)
    _reads(services, entries)
    names = {"source_label_override": "Label", "series_name_override": "S", "episode_name_override": "E"}
    with patch.object(runs, "open_reading", return_value=document):
        runs.mine_runs(_reading_run(tmp_path, source, [{"word": "宿題"}], **names), threading.Event())
    kwargs = services.processor.process_reading.call_args.kwargs
    assert {key: kwargs[key] for key in names} == names


def test_a_unit_index_past_the_end_is_not_found(services, tmp_path) -> None:
    source, document, entries = _volume(tmp_path)
    _reads(services, entries)
    _makes_words(services)
    services.words = lambda: [_word("宿題", 1, entries=entries)]
    with patch.object(runs, "open_reading", return_value=document):
        runs.mine_runs(_reading_run(tmp_path, source, [{"word": "宿題", "unit_index": 3}]), threading.Event())
    [row] = _result_file(tmp_path)["words"]
    assert (row["status"], row["unit_index"]) == ("not_found", None)
    services.processor.word_on_line.assert_not_called()


def test_a_reading_word_phase_2_left_out_is_made_from_its_unit(services, tmp_path) -> None:
    source, document, entries = _volume(tmp_path)
    _reads(services, entries)
    _makes_words(services)
    services.words = lambda: []  # nothing parsed, or phase 2 left nothing: the callback still runs
    with patch.object(runs, "open_reading", return_value=document):
        runs.mine_runs(_reading_run(tmp_path, source, [{"word": "まだ", "unit_index": 2}]), threading.Event())
    [row] = _result_file(tmp_path)["words"]
    assert (row["from_line"], row["unit_index"], row["location"], row["sentence"]) == (True, 2, "p.13", "まだ")


def test_a_dry_run_on_a_reading_episode(services, tmp_path) -> None:
    source, document, entries = _volume(tmp_path)
    _reads(services, entries)
    services.words = lambda: [_word("宿題", 1, entries=entries)]
    job = replace(_reading_run(tmp_path, source, [{"word": "宿題"}, {"word": "まだ"}]), dry_run=True)
    with (
        patch.object(runs, "open_reading", return_value=document),
        patch.object(runs, "binary_available", return_value=False),
    ):
        [verdict] = runs.mine_runs(job, threading.Event(), runs.Kind.DRY_RUN)
    assert verdict["ok"] is True
    result = _result_file(tmp_path)
    assert result["dry_run"] is True
    assert [(w["status"], w["unit_index"]) for w in result["words"]] == [("ready", 1), ("not_found", None)]
    services.processor.process_episode.assert_not_called()


def test_a_render_on_a_reading_episode(services, tmp_path) -> None:
    source, document, entries = _volume(tmp_path)
    _reads(services, entries)

    def process(*_args, **kwargs):
        kwargs["curation_callback"]([_word("宿題", 1, entries=entries)])
        anki = services.factory.call_args.kwargs["anki_service"]
        anki.rendered = {"宿題": render.Rendered(fields={"Word": "宿題"}, files=["宿題_x.jpg"])}
        return _result()

    services.processor.process_reading.side_effect = process
    with patch.object(runs, "open_reading", return_value=document):
        [verdict] = runs.mine_runs(
            _reading_run(tmp_path, source, [{"word": "宿題"}]), threading.Event(), runs.Kind.RENDER
        )
    assert verdict["file"] == "render-1.json"
    [row] = json.loads((tmp_path / "ep-01" / "render-1.json").read_text(encoding="utf-8"))["words"]
    assert (row["status"], row["files"], row["location"]) == ("rendered", ["render-1/宿題_x.jpg"], "p.12")


def test_a_reading_only_call_needs_no_ffmpeg(services, tmp_path) -> None:
    source, document, entries = _volume(tmp_path)
    _reads(services, entries)
    with (
        patch.object(runs, "open_reading", return_value=document),
        patch.object(runs, "binary_available", return_value=False),
    ):
        [verdict] = runs.mine_runs(_reading_run(tmp_path, source, [{"word": "宿題"}]), threading.Event())
    assert verdict["ok"] is True


@pytest.mark.parametrize(
    ("error", "transient"),
    [
        (ApiError("SOURCE_UNREADABLE", "not an EPUB"), False),
        (RunFailed("SOURCE_UNREADABLE", "timed out", transient=True), True),
    ],
)
def test_a_source_that_does_not_load_fails_its_run(services, tmp_path, error, transient) -> None:
    source, _document, _entries = _volume(tmp_path)
    with patch.object(runs, "open_reading", side_effect=error):
        [verdict] = runs.mine_runs(_reading_run(tmp_path, source, [{"word": "宿題"}]), threading.Event())
    assert (verdict["error"], verdict["file"], verdict["failure_is_transient"]) == (
        "SOURCE_UNREADABLE",
        None,
        transient,
    )
    services.processor.process_reading.assert_not_called()


def test_a_missing_reading_folder_is_unreadable_not_a_bad_file(services, tmp_path) -> None:
    [verdict] = runs.mine_runs(
        _reading_run(tmp_path, tmp_path / "no such volume", [{"word": "宿題"}]), threading.Event()
    )
    assert verdict["error"] == "SOURCE_UNREADABLE" and "not found" in verdict["message"]


def test_a_cancel_during_the_load_lists_every_word_not_attempted(services, tmp_path) -> None:
    source, _document, _entries = _volume(tmp_path)
    with patch.object(runs, "open_reading", side_effect=ApiError("CANCELLED", "The run was cancelled.")):
        [verdict] = runs.mine_runs(_reading_run(tmp_path, source, [{"word": "宿題"}]), threading.Event())
    assert (verdict["error"], verdict["file"]) == ("CANCELLED", "result-1.json")
    result = _result_file(tmp_path)
    assert (result["outcome"], [w["status"] for w in result["words"]]) == ("cancelled", ["not_attempted"])


def _audio_run(tmp_path: Path, **episode) -> files.RunFile:
    audio = tmp_path / "吾輩は猫である.m4b"
    audio.write_bytes(b"audio")
    first = {"run_id": "ep-01", "audio_file": str(audio), "subtitle_file": str(tmp_path / "s.srt"), "words": WORDS}
    return files.parse_run_file(
        {"schema": 1, "run_dir": str(tmp_path), "language": "ja", "episodes": [{**first, **episode}]}
    )


def test_an_audio_episode_mines_audio_only_as_the_audiobooks_tab(services, tmp_path, video) -> None:
    [verdict] = runs.mine_runs(_audio_run(tmp_path), threading.Event())
    assert verdict["ok"] is True
    args, kwargs = services.processor.process_episode.call_args
    assert args[:2] == (tmp_path.resolve() / "吾輩は猫である.m4b", tmp_path.resolve() / "s.srt")
    assert (kwargs["audio_only"], kwargs["series_name_override"], kwargs["episode_name_override"]) == (
        True,
        "Audio",
        "吾輩は猫である",
    )
    services.check_audio.assert_called_once()
    services.duration.assert_not_called()  # no video check
    row = _result_file(tmp_path)["words"][0]
    assert (row["line_start"], row["unit_index"], row["location"]) == (30.0, None, None)


def test_an_audio_episode_keeps_its_own_names(services, tmp_path, video) -> None:
    runs.mine_runs(_audio_run(tmp_path, series_name_override="Books", episode_name_override=""), threading.Event())
    kwargs = services.processor.process_episode.call_args.kwargs
    assert (kwargs["series_name_override"], kwargs["episode_name_override"]) == ("Books", "")


def test_an_audio_file_that_does_not_open_fails_its_run(services, tmp_path, video) -> None:
    services.check_audio.side_effect = ApiError("AUDIO_UNREADABLE", "The audio file cannot be opened")
    [verdict] = runs.mine_runs(_audio_run(tmp_path), threading.Event())
    assert (verdict["error"], verdict["file"]) == ("AUDIO_UNREADABLE", None)


# --- a named sentence of a long quoted unit is the card's sentence (field report: 241 characters) ---------------
_QUOTE = (
    "「ホームステイとは、たんなる魂の修行ではなく、テスト期間のことなのです。言うなれば魂の仮運転ですね。"
    "となると、ステイ先は当然、あなたがたご自身の家庭ということになる。でも最初からそれを教えてしまうと、"
    "ぜんぜんおもしろくないので、隠してました」"
)
_NAMED = "となると、ステイ先は当然、あなたがたご自身の家庭ということになる。"
_JA = get_profile("ja").sentence_rules


def _book(*texts):
    return ReadingDocument(
        title="カラフル",
        kind="book",
        series="カラフル",
        episode="32",
        units=[ReadingUnit(text=t, index=i, location_label=f"p.{i}") for i, t in enumerate(texts)],
    )


def test_a_unit_holding_a_named_line_among_more_text_is_cut_around_it():
    from anki_miner.cli.api.files import WordRequest

    doc, sources = runs.cut_at_named_lines(
        _book("前の文。", _QUOTE, "後の文。"), [WordRequest("となると", line_text=_NAMED)], _JA
    )
    texts = [u.text for u in doc.units]
    assert _NAMED in texts, texts
    assert "".join(texts) == "前の文。" + _QUOTE + "後の文。", "nothing lost, nothing added"
    assert [u.index for u in doc.units] == list(range(len(doc.units))), "renumbered in document order"
    assert {u.location_label for u in doc.units if u.text != "前の文。" and u.text != "後の文。"} == {"p.1"}
    assert sources == {0: 0, 1: 1, 2: 1, 3: 1, 4: 2}, "each piece keeps its source unit"


def test_nothing_is_cut_for_a_whole_unit_no_match_or_a_unit_index():
    from anki_miner.cli.api.files import WordRequest

    book = _book("前の文。", _QUOTE)
    kept = (book, {0: 0, 1: 1})
    assert runs.cut_at_named_lines(book, [WordRequest("前", line_text="前の文。")], _JA) == kept
    assert runs.cut_at_named_lines(book, [WordRequest("x", line_text="どこにもない文。")], _JA) == kept
    named = [WordRequest("となると", line_text=_NAMED), WordRequest("前", unit_index=0)]
    assert runs.cut_at_named_lines(book, named, _JA) == kept, "a unit_index counts the source's own units"
    assert runs.cut_at_named_lines(book, [WordRequest("前")], _JA) == kept


def test_a_row_after_a_cut_reports_the_sources_unit(services, tmp_path) -> None:
    source = tmp_path / "カラフル.txt"
    source.write_text("", encoding="utf-8")
    parser = services.processor.subtitle_parser
    parser.reading_entries.side_effect = lambda units, **_kw: [(float(u.index), float(u.index), u.text) for u in units]
    parser.reading_sentence.side_effect = lambda text, **_kw: text
    _makes_words(services)
    services.words = lambda: []
    words = [{"word": "となると", "line_text": _NAMED}, {"word": "後", "line_text": "後の文。"}]
    with patch.object(runs, "open_reading", return_value=_book("前の文。", _QUOTE, "後の文。")):
        runs.mine_runs(_reading_run(tmp_path, source, words), threading.Event())
    assert len(services.processor.process_reading.call_args.args[0].units) == 5, "the quote was cut"
    named, after = _result_file(tmp_path)["words"]
    assert (named["unit_index"], named["location"], named["sentence"]) == (1, "p.1", _NAMED)
    assert (after["unit_index"], after["location"], after["sentence"]) == (2, "p.2", "後の文。")


@pytest.mark.parametrize(
    "named",
    [
        [_NAMED, _QUOTE],  # a sentence inside a unit another word names whole
        [_NAMED, "言うなれば魂の仮運転ですね。" + _NAMED],  # nested
        ["言うなれば魂の仮運転ですね。" + _NAMED, _NAMED + "でも最初から"],  # overlapping
    ],
)
def test_a_cut_never_splits_another_named_line(named):
    from anki_miner.cli.api.files import WordRequest

    doc, _sources = runs.cut_at_named_lines(
        _book("前の文。", _QUOTE), [WordRequest("w", line_text=t) for t in named], _JA
    )
    texts = [u.text for u in doc.units]
    assert all(any(t in text for text in texts) for t in named), texts
    assert "".join(texts) == "前の文。" + _QUOTE, "nothing lost, nothing added"


def test_two_adjacent_named_sentences_leave_no_blank_unit_between_them():
    from anki_miner.cli.api.files import WordRequest

    unit = "「え！　本当に約束した？　今日は学校で勉強する。」と彼は言った。"
    named = ["本当に約束した？", "今日は学校で勉強する。"]
    doc, _sources = runs.cut_at_named_lines(_book(unit), [WordRequest("w", line_text=t) for t in named], _JA)
    texts = [u.text for u in doc.units]
    assert all(text.strip() for text in texts), texts
    assert all(any(t in text for text in texts) for t in named), texts
    assert "".join(texts) == unit, "nothing lost, nothing added"


def test_only_whole_sentences_are_cut_out():
    from anki_miner.cli.api.files import WordRequest

    def texts(unit, line_text):
        doc, _sources = runs.cut_at_named_lines(_book(unit), [WordRequest("w", line_text=line_text)], _JA)
        return [u.text for u in doc.units]

    assert texts(_QUOTE, "ステイ先") == [_QUOTE], "a fragment would be the card's whole sentence"
    assert texts("今日は雨が降っている。", "雨が降って") == ["今日は雨が降っている。"]
    first = "ホームステイとは、たんなる魂の修行ではなく、テスト期間のことなのです。"
    assert texts(_QUOTE, first)[:2] == ["「", first], "the quote's opener is not the sentence's"
    two = "言うなれば魂の仮運転ですね。" + _NAMED
    assert two in texts(_QUOTE, two), "a run of whole sentences is cut out whole"
