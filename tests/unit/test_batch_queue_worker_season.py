"""Season-mode curation in BatchQueueWorkerThread: one curator per series item."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import AnkiConnectionError
from anki_miner.gui.workers._queue_worker_base import CurationEpisode
from anki_miner.gui.workers.batch_queue_worker import BatchQueueWorkerThread
from anki_miner.models import AnkiWriteState
from anki_miner.models.batch_queue import BatchQueue, QueueItemStatus
from anki_miner.models.processing import ProcessingResult
from anki_miner.models.word import TokenizedWord
from anki_miner.services.anki_service import AnkiService
from anki_miner.services.definition_service import DefinitionService

EP1 = Path("/tmp/ep1.mkv")
EP2 = Path("/tmp/ep2.mkv")
SUB1 = Path("/tmp/ep1.ass")
SUB2 = Path("/tmp/ep2.ass")


@pytest.fixture(autouse=True)
def _usable_offline_dictionary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(AnkiService, "verify_card_target", lambda _self: None)
    monkeypatch.setattr(DefinitionService, "has_usable_offline_provider", lambda _self: True)


def _word(surface: str) -> TokenizedWord:
    return TokenizedWord(
        surface=surface,
        lemma=surface,
        reading="よみ",
        sentence="文",
        start_time=1.0,
        end_time=3.0,
        duration=2.0,
        occurrence_count=1,
    )


def _pairs(secondary1: Path | None = None, secondary2: Path | None = None) -> list[SimpleNamespace]:
    """Stand-ins for ``FilePair``, including its optional translation track."""
    return [
        SimpleNamespace(video=EP1, subtitle=SUB1, secondary=secondary1),
        SimpleNamespace(video=EP2, subtitle=SUB2, secondary=secondary2),
    ]


def _make_processor(words_by_video: dict[Path, list[TokenizedWord]], stats=None):
    """Fake EpisodeProcessor: invokes the curation callback like production
    (pre-pass captures, mine pass consumes its return verbatim) and records
    one difficulty row per successful call."""
    proc = MagicMock()
    proc.stats_service = stats

    def fake_process(video, subtitle, progress_callback=None, curation_callback=None, **kwargs):
        if proc.stats_service is not None:
            proc.stats_service.record_difficulty("Show", video.name, 10, 5)
        curated = list(words_by_video.get(video, []))
        if curation_callback is not None:
            curated = curation_callback(curated)
        if curated is None:
            return ProcessingResult(
                total_words_found=10,
                new_words_found=0,
                cards_created=0,
                errors=["Processing cancelled by user"],
            )
        return ProcessingResult(
            total_words_found=10,
            new_words_found=len(curated),
            cards_created=len(curated),
        )

    proc.process_episode.side_effect = fake_process
    return proc


def _run_worker(proc, curation_cb, pairs=None, tmp_path=None, config: AnkiMinerConfig | None = None):
    queue = BatchQueue()
    queue.add_item(Path("/tmp/video"), Path("/tmp/subs"), "Show")
    item = queue.get_all_items()[0]
    worker = BatchQueueWorkerThread(
        queue, AnkiMinerConfig() if config is None else config, MagicMock(), curation_callback=curation_cb
    )
    progress: list[tuple[int, int]] = []
    worker.item_pairs_progress.connect(lambda _id, done, total: progress.append((done, total)))
    with (
        patch(
            "anki_miner.gui.workers.batch_queue_worker.create_episode_processor",
            return_value=proc,
        ),
        patch(
            "anki_miner.utils.file_pairing.FilePairMatcher.find_pairs_by_episode_number",
            return_value=pairs if pairs is not None else _pairs(),
        ),
    ):
        worker.run()
    return worker, item, progress


class TestSeasonFlow:
    def test_bridge_invoked_once_with_merged_pool(self):
        words = {EP1: [_word("猫"), _word("犬")], EP2: [_word("猫"), _word("鳥")]}
        proc = _make_processor(words)
        bridge = MagicMock(return_value=[])
        _run_worker(proc, bridge)
        assert bridge.call_count == 1
        pool = bridge.call_args.args[0]
        # 猫 deduped across episodes; 犬 and 鳥 unique.
        assert sorted(w.mined_form for w in pool) == ["犬", "猫", "鳥"]
        cat = next(w for w in pool if w.mined_form == "猫")
        assert cat.occurrence_count == 2
        assert cat.video_file == EP1

    def test_prepass_uses_capture_not_bridge(self):
        words = {EP1: [_word("猫")], EP2: [_word("犬")]}
        proc = _make_processor(words)
        bridge = MagicMock(return_value=[])
        _run_worker(proc, bridge)
        prepass_callbacks = [c.kwargs["curation_callback"] for c in proc.process_episode.call_args_list[:2]]
        for cb in prepass_callbacks:
            assert cb is not bridge
            assert getattr(cb, "suppress_curation_messages", False) is True

    def test_media_map_published_during_curator_and_cleared_after(self):
        words = {EP1: [_word("猫")], EP2: [_word("犬")]}
        proc = _make_processor(words)
        seen: dict = {}

        def bridge(pool):
            seen["map"] = dict(worker._curation_media_map)
            seen["video"] = worker._curation_video
            return []

        queue = BatchQueue()
        queue.add_item(Path("/tmp/video"), Path("/tmp/subs"), "Show")
        worker = BatchQueueWorkerThread(queue, AnkiMinerConfig(), MagicMock(), curation_callback=bridge)
        with (
            patch(
                "anki_miner.gui.workers.batch_queue_worker.create_episode_processor",
                return_value=proc,
            ),
            patch(
                "anki_miner.utils.file_pairing.FilePairMatcher.find_pairs_by_episode_number",
                return_value=_pairs(),
            ),
        ):
            worker.run()
        offset = queue.get_all_items()[0].subtitle_offset
        assert seen["map"] == {
            EP1: CurationEpisode(SUB1, offset),
            EP2: CurationEpisode(SUB2, offset),
        }
        assert seen["video"] == EP1
        assert worker._curation_media_map is None

    def test_mine_pass_only_owning_episodes_with_verbatim_objects(self):
        cat, dog = _word("猫"), _word("犬")
        words = {EP1: [cat], EP2: [dog]}
        proc = _make_processor(words)

        def bridge(pool):
            # User keeps only ep2's word.
            return [w for w in pool if w.mined_form == "犬"]

        _worker, item, _progress = _run_worker(proc, bridge)
        # 2 pre-pass calls + 1 mine call (ep1's subset is empty).
        assert proc.process_episode.call_count == 3
        mine_call = proc.process_episode.call_args_list[2]
        assert mine_call.args[0] == EP2
        mined = mine_call.kwargs["curation_callback"](["ignored-input"])
        assert len(mined) == 1
        assert mined[0].mined_form == "犬"
        assert mined[0].video_file == EP2
        # Both pairs committed: ep1 as empty-subset skip, ep2 as mined success.
        assert len(item.committed_pair_keys) == 2
        assert item.status == QueueItemStatus.COMPLETED

    def test_reject_none_leaves_item_pending_nothing_committed(self):
        words = {EP1: [_word("猫")], EP2: [_word("犬")]}
        proc = _make_processor(words)
        bridge = MagicMock(return_value=None)
        _worker, item, _progress = _run_worker(proc, bridge)
        assert item.committed_pair_keys == set()
        assert item.status == QueueItemStatus.PENDING
        assert item.cards_created == 0

    def test_confirm_empty_commits_all_completed_zero_cards(self):
        words = {EP1: [_word("猫")], EP2: [_word("犬")]}
        proc = _make_processor(words)
        bridge = MagicMock(return_value=[])
        _worker, item, progress = _run_worker(proc, bridge)
        assert len(item.committed_pair_keys) == 2
        assert item.status == QueueItemStatus.COMPLETED
        assert item.cards_created == 0
        assert progress[-1] == (2, 2)

    def test_prepass_failure_excluded_from_pool_item_error(self):
        words = {EP1: [_word("猫")], EP2: [_word("犬")]}
        proc = _make_processor(words)
        original = proc.process_episode.side_effect

        def failing_first(video, subtitle, **kwargs):
            if video == EP1:
                raise RuntimeError("boom")
            return original(video, subtitle, **kwargs)

        proc.process_episode.side_effect = failing_first
        bridge = MagicMock(return_value=[])
        _worker, item, _progress = _run_worker(proc, bridge)
        pool = bridge.call_args.args[0]
        assert [w.mined_form for w in pool] == ["犬"]
        assert item.status == QueueItemStatus.ERROR
        assert item.error_message == "1 of 2 episodes failed, starting with ep1.mkv."
        # The failed pair is NOT committed; the confirmed-empty pair is.
        assert len(item.committed_pair_keys) == 1

    def test_mine_pass_raise_and_soft_failure_report_and_continue(self, caplog):
        """The mine pass's own EP1/EP2 failures (not the pre-pass's) exercise
        the paths gui-tabs-02 moved into ``_mine_pair``: a raise on one
        episode logs and records the failure without stopping the loop, and a
        soft failure (``result.errors`` set, no exception) on the next
        episode is still attempted and recorded the same way."""
        words = {EP1: [_word("猫")], EP2: [_word("犬")]}
        proc = _make_processor(words)
        original = proc.process_episode.side_effect

        def mine_pass_failures(video, subtitle, **kwargs):
            curation_callback = kwargs.get("curation_callback")
            in_mine_pass = curation_callback is not None and not getattr(
                curation_callback, "suppress_curation_messages", False
            )
            if in_mine_pass and video == EP1:
                raise RuntimeError("ffmpeg extraction failed")
            if in_mine_pass and video == EP2:
                return ProcessingResult(total_words_found=10, new_words_found=0, cards_created=0, errors=["disk full"])
            return original(video, subtitle, **kwargs)

        proc.process_episode.side_effect = mine_pass_failures
        bridge = MagicMock(side_effect=lambda pool: list(pool))

        with caplog.at_level("ERROR", logger="anki_miner.gui.workers.batch_queue_worker"):
            _worker, item, progress = _run_worker(proc, bridge)

        # Both mine-pass calls concluded (one raised, one soft-failed); EP2
        # still ran after EP1's exception, and each ticked once.
        assert progress == [(0, 2), (1, 2), (2, 2)]
        assert item.status == QueueItemStatus.ERROR
        assert item.error_message == "2 of 2 episodes failed, starting with ep1.mkv."
        assert "BatchQueueWorker season mine pair ep1.mkv failed" in caplog.text
        mine_pass_videos = {
            call.args[0]
            for call in proc.process_episode.call_args_list
            if call.kwargs.get("curation_callback") is not None
            and not getattr(call.kwargs["curation_callback"], "suppress_curation_messages", False)
        }
        assert mine_pass_videos == {EP1, EP2}

    def test_progress_ticks_only_in_mine_pass(self):
        words = {EP1: [_word("猫")], EP2: [_word("犬")]}
        proc = _make_processor(words)

        progress_at_curator: list[tuple[int, int]] = []

        def bridge(pool):
            return list(pool)

        _worker, _item, progress = _run_worker(proc, bridge)
        del progress_at_curator
        # Initial (0, 2), then one tick per mined pair — nothing from pre-pass.
        assert progress == [(0, 2), (1, 2), (2, 2)]

    def test_record_difficulty_once_per_episode(self):
        stats = MagicMock()
        words = {EP1: [_word("猫")], EP2: [_word("犬")]}
        proc = _make_processor(words, stats=stats)
        bridge = MagicMock(side_effect=lambda pool: list(pool))
        _run_worker(proc, bridge)
        # Pre-pass records via the real stats mock; the mine pass swaps in
        # MinePassStats whose record_difficulty is a no-op.
        assert stats.record_difficulty.call_count == 2
        assert stats.record_session.call_count == 0

    def test_cancel_during_mine_pass_keeps_committed_pairs_item_pending(self):
        words = {EP1: [_word("猫")], EP2: [_word("犬")]}
        proc = _make_processor(words)
        original = proc.process_episode.side_effect
        state: dict = {}

        def cancelling_mine(video, subtitle, progress_callback=None, curation_callback=None, **kwargs):
            result = original(
                video,
                subtitle,
                progress_callback=progress_callback,
                curation_callback=curation_callback,
            )
            marked = getattr(curation_callback, "suppress_curation_messages", False)
            if not marked and curation_callback is not None:
                # First mine-pass call: cancel after it concludes.
                state["worker"].cancel()
            return result

        proc.process_episode.side_effect = cancelling_mine

        queue = BatchQueue()
        queue.add_item(Path("/tmp/video"), Path("/tmp/subs"), "Show")
        item = queue.get_all_items()[0]
        worker = BatchQueueWorkerThread(
            queue, AnkiMinerConfig(), MagicMock(), curation_callback=lambda pool: list(pool)
        )
        state["worker"] = worker
        with (
            patch(
                "anki_miner.gui.workers.batch_queue_worker.create_episode_processor",
                return_value=proc,
            ),
            patch(
                "anki_miner.utils.file_pairing.FilePairMatcher.find_pairs_by_episode_number",
                return_value=_pairs(),
            ),
        ):
            worker.run()
        # First mined pair stays committed; second never ran; item PENDING.
        assert len(item.committed_pair_keys) == 1
        assert item.status == QueueItemStatus.PENDING

    def test_no_reviewable_words_skips_curator_and_completes(self):
        proc = _make_processor({EP1: [], EP2: []})
        bridge = MagicMock()
        _worker, item, progress = _run_worker(proc, bridge)
        bridge.assert_not_called()
        assert item.status == QueueItemStatus.COMPLETED
        assert len(item.committed_pair_keys) == 2
        assert progress[-1] == (2, 2)

    def test_both_season_passes_carry_each_episode_s_translation(self):
        """The Translation column is drawn from the pre-pass and the card text
        from the mine pass, so both have to carry the track or the two
        disagree."""
        words = {EP1: [_word("猫")], EP2: [_word("犬")]}
        proc = _make_processor(words)
        trans1 = Path("/tmp/trans/ep1.en.srt")

        queue = BatchQueue()
        queue.add_item(
            Path("/tmp/video"),
            Path("/tmp/subs"),
            "Show",
            secondary_folder=Path("/tmp/trans"),
            secondary_offset=0.5,
        )
        worker = BatchQueueWorkerThread(queue, AnkiMinerConfig(), MagicMock(), curation_callback=lambda pool: pool)
        with (
            patch(
                "anki_miner.gui.workers.batch_queue_worker.create_episode_processor",
                return_value=proc,
            ),
            patch(
                "anki_miner.utils.file_pairing.FilePairMatcher.find_pairs_by_episode_number",
                return_value=_pairs(secondary1=trans1),
            ),
        ):
            worker.run()

        by_video: dict = {}
        for call in proc.process_episode.call_args_list:
            by_video.setdefault(call.args[0], []).append(call.kwargs)
        assert len(by_video[EP1]) == 2  # pre-pass + mine pass
        assert all(k["secondary_subtitle_file"] == trans1 for k in by_video[EP1])
        assert all(k["secondary_subtitle_file"] is None for k in by_video[EP2])
        assert all(k["secondary_subtitle_offset"] == 0.5 for calls in by_video.values() for k in calls)

    def test_the_media_map_carries_each_episode_s_translation(self):
        words = {EP1: [_word("猫")], EP2: [_word("犬")]}
        proc = _make_processor(words)
        trans2 = Path("/tmp/trans/ep2.en.srt")
        seen: dict = {}

        def bridge(pool):
            seen["map"] = dict(worker._curation_media_map)
            seen["secondary"] = worker._curation_secondary
            return []

        queue = BatchQueue()
        queue.add_item(
            Path("/tmp/video"),
            Path("/tmp/subs"),
            "Show",
            secondary_folder=Path("/tmp/trans"),
            secondary_offset=3.0,
        )
        worker = BatchQueueWorkerThread(queue, AnkiMinerConfig(), MagicMock(), curation_callback=bridge)
        with (
            patch(
                "anki_miner.gui.workers.batch_queue_worker.create_episode_processor",
                return_value=proc,
            ),
            patch(
                "anki_miner.utils.file_pairing.FilePairMatcher.find_pairs_by_episode_number",
                return_value=_pairs(secondary2=trans2),
            ),
        ):
            worker.run()

        offset = queue.get_all_items()[0].subtitle_offset
        assert seen["map"] == {
            EP1: CurationEpisode(SUB1, offset, None, 3.0),
            EP2: CurationEpisode(SUB2, offset, trans2, 3.0),
        }
        assert seen["secondary"] is None  # the first pair had no translation


def _run_hook_worker(worker, proc, pairs=None):
    """Like ``_run_worker``, but the caller supplies the (subclassed) worker."""
    progress: list[tuple[int, int]] = []
    worker.item_pairs_progress.connect(lambda _id, done, total: progress.append((done, total)))
    with (
        patch(
            "anki_miner.gui.workers.batch_queue_worker.create_episode_processor",
            return_value=proc,
        ),
        patch(
            "anki_miner.utils.file_pairing.FilePairMatcher.find_pairs_by_episode_number",
            return_value=pairs if pairs is not None else _pairs(),
        ),
    ):
        worker.run()
    return progress


class _SpyHooksWorker(BatchQueueWorkerThread):
    """Records every hook call while delegating to the default behaviour."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.make_capture_calls = 0
        self.prepass_message_calls: list[int] = []
        self.select_calls: list[list[TokenizedWord]] = []

    def _make_capture(self):
        self.make_capture_calls += 1
        return super()._make_capture()

    def _prepass_message(self, pairs_total):
        self.prepass_message_calls.append(pairs_total)
        return super()._prepass_message(pairs_total)

    def _select_season_pool(self, pool, prepass_ok, episode_processor):
        self.select_calls.append(list(pool))
        return super()._select_season_pool(pool, prepass_ok, episode_processor)


class _NoneSelectWorker(BatchQueueWorkerThread):
    def _select_season_pool(self, pool, prepass_ok, episode_processor):
        return None


class _FilterSelectWorker(BatchQueueWorkerThread):
    def _select_season_pool(self, pool, prepass_ok, episode_processor):
        return [w for w in pool if w.mined_form == "犬"]


class _CountingSelectWorker(BatchQueueWorkerThread):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.select_calls = 0

    def _select_season_pool(self, pool, prepass_ok, episode_processor):
        self.select_calls += 1
        return super()._select_season_pool(pool, prepass_ok, episode_processor)


class _CustomPrepassWorker(BatchQueueWorkerThread):
    def _prepass_message(self, pairs_total):
        return f"Custom review message for {pairs_total}"


class TestSeasonHooks:
    def test_default_hooks_leave_season_flow_unchanged(self):
        words = {EP1: [_word("猫"), _word("犬")], EP2: [_word("猫"), _word("鳥")]}
        proc = _make_processor(words)
        bridge = MagicMock(return_value=[])
        queue = BatchQueue()
        queue.add_item(Path("/tmp/video"), Path("/tmp/subs"), "Show")
        item = queue.get_all_items()[0]
        worker = _SpyHooksWorker(queue, AnkiMinerConfig(), MagicMock(), curation_callback=bridge)
        _run_hook_worker(worker, proc)

        assert worker.make_capture_calls == 1
        assert worker.prepass_message_calls == [2]
        assert len(worker.select_calls) == 1
        assert sorted(w.mined_form for w in worker.select_calls[0]) == ["犬", "猫", "鳥"]

        # Existing season assertions (test_bridge_invoked_once_with_merged_pool)
        # still hold with the hooks wired in.
        assert bridge.call_count == 1
        pool = bridge.call_args.args[0]
        assert sorted(w.mined_form for w in pool) == ["犬", "猫", "鳥"]
        cat = next(w for w in pool if w.mined_form == "猫")
        assert cat.occurrence_count == 2
        assert item.status == QueueItemStatus.COMPLETED

    def test_select_hook_none_interrupts_and_commits_nothing(self):
        words = {EP1: [_word("猫")], EP2: [_word("犬")]}
        proc = _make_processor(words)
        bridge = MagicMock(return_value=[])
        queue = BatchQueue()
        queue.add_item(Path("/tmp/video"), Path("/tmp/subs"), "Show")
        item = queue.get_all_items()[0]
        worker = _NoneSelectWorker(queue, AnkiMinerConfig(), MagicMock(), curation_callback=bridge)
        _run_hook_worker(worker, proc)

        bridge.assert_not_called()
        assert item.committed_pair_keys == set()
        assert item.status == QueueItemStatus.PENDING

    def test_select_hook_filters_what_is_mined(self):
        words = {EP1: [_word("猫")], EP2: [_word("犬")]}
        proc = _make_processor(words)
        bridge = MagicMock(side_effect=lambda pool: list(pool))
        queue = BatchQueue()
        queue.add_item(Path("/tmp/video"), Path("/tmp/subs"), "Show")
        item = queue.get_all_items()[0]
        worker = _FilterSelectWorker(queue, AnkiMinerConfig(), MagicMock(), curation_callback=bridge)
        _run_hook_worker(worker, proc)

        pool_seen_by_curator = bridge.call_args.args[0]
        assert [w.mined_form for w in pool_seen_by_curator] == ["犬"]
        # Ep1's subset is empty after the hook filters it out (zero-card
        # skip, still committed); ep2 mines its one word.
        assert item.cards_created == 1
        assert len(item.committed_pair_keys) == 2
        assert item.status == QueueItemStatus.COMPLETED

    def test_select_hook_skipped_when_no_pair_prepassed(self):
        proc = MagicMock()
        proc.stats_service = None
        proc.process_episode.side_effect = RuntimeError("boom")
        bridge = MagicMock()
        queue = BatchQueue()
        queue.add_item(Path("/tmp/video"), Path("/tmp/subs"), "Show")
        item = queue.get_all_items()[0]
        worker = _CountingSelectWorker(queue, AnkiMinerConfig(), MagicMock(), curation_callback=bridge)
        _run_hook_worker(worker, proc)

        assert worker.select_calls == 0
        bridge.assert_not_called()
        assert item.status == QueueItemStatus.ERROR

    def test_prepass_message_hook_is_used(self):
        words = {EP1: [_word("猫")], EP2: [_word("犬")]}
        proc = _make_processor(words)
        bridge = MagicMock(return_value=[])
        presenter = MagicMock()
        queue = BatchQueue()
        queue.add_item(Path("/tmp/video"), Path("/tmp/subs"), "Show")
        worker = _CustomPrepassWorker(queue, AnkiMinerConfig(), presenter, curation_callback=bridge)
        _run_hook_worker(worker, proc)

        presenter.show_info.assert_any_call("Custom review message for 2")


class TestSeasonBestSentence:
    """OWNER-RULINGS C6: F-07's pick compares lines across the season's episodes."""

    @staticmethod
    def _cat(sentence: str, unknown: int) -> TokenizedWord:
        word = _word("猫")
        word.sentence = sentence
        word.line_unknown_count = unknown
        return word

    def _pool(self, config: AnkiMinerConfig) -> list[TokenizedWord]:
        words = {EP1: [self._cat("猫と犬と鳥と魚がいる部屋", 4)], EP2: [self._cat("猫がいる静かな部屋だよ", 1)]}
        bridge = MagicMock(return_value=[])
        _run_worker(_make_processor(words), bridge, config=config)
        return bridge.call_args.args[0]

    def test_a_clearer_line_in_a_later_episode_is_the_pick(self):
        (cat,) = self._pool(AnkiMinerConfig())
        assert (cat.sentence, cat.video_file) == ("猫がいる静かな部屋だよ", EP2)

    def test_the_switch_off_keeps_the_first_episode(self):
        (cat,) = self._pool(replace(AnkiMinerConfig(), pick_best_sentence=False))
        assert cat.video_file == EP1

    def test_a_bypass_run_keeps_the_first_episode(self):
        (cat,) = self._pool(replace(AnkiMinerConfig(), bypass_optional_filters=True))
        assert cat.video_file == EP1


@pytest.mark.parametrize("anki_opens", [True, False])
def test_mine_pass_waits_for_a_closed_anki_and_keeps_the_choices(anki_opens):
    """I1-017: the season's choices outlive a closed Anki; a cancelled wait writes nothing."""
    proc = _make_processor({EP1: [_word("猫")], EP2: [_word("鳥")]})
    proc.anki_service.anki_write_state = AnkiWriteState.NO_NOTE_WRITE
    proc.wait_for_anki.return_value = anki_opens
    mine = proc.process_episode.side_effect
    closed = [True] * 5

    def fake_process(video, subtitle, **kwargs):
        if getattr(kwargs["curation_callback"], "fixed_subset", None) is not None and closed:
            closed.pop()
            exc = AnkiConnectionError("Cannot connect to AnkiConnect. Is Anki running?")
            exc.__cause__ = requests.exceptions.ConnectionError("refused")
            raise exc
        return mine(video, subtitle, **kwargs)

    proc.process_episode.side_effect = fake_process
    review = MagicMock(side_effect=lambda pool: pool)

    _worker, item, _progress = _run_worker(proc, review)

    review.assert_called_once()
    assert item.cards_created == (2 if anki_opens else 0)
    assert item.status == (QueueItemStatus.COMPLETED if anki_opens else QueueItemStatus.PENDING)
