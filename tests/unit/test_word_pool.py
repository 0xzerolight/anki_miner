"""Tests for services/word_pool.py — season-wide curation pooling helpers."""

from pathlib import Path

from anki_miner.models.stats import MiningSession
from anki_miner.models.word import TokenizedWord
from anki_miner.services.stats_service import StatsService
from anki_miner.services.word_filter import best_sentence_key
from anki_miner.services.word_pool import (
    CaptureCurationCallback,
    MinePassStats,
    merge_pools,
    split_selection,
    stamp_episode,
)

EP1 = Path("/media/show/ep1.mkv")
EP2 = Path("/media/show/ep2.mkv")


def _word(
    surface: str,
    *,
    sentence: str = "文",
    start: float = 1.0,
    occurrence: int = 1,
    candidates: list[TokenizedWord] | None = None,
    video: Path | None = None,
) -> TokenizedWord:
    return TokenizedWord(
        surface=surface,
        lemma=surface,
        reading="よみ",
        sentence=sentence,
        start_time=start,
        end_time=start + 2.0,
        duration=2.0,
        occurrence_count=occurrence,
        sentence_candidates=candidates or [],
        video_file=video,
    )


class TestStampEpisode:
    def test_stamps_word_and_candidates(self):
        cand = _word("犬", sentence="候補")
        word = _word("犬", candidates=[cand, _word("犬", sentence="別")])
        stamp_episode([word], EP1)
        assert word.video_file == EP1
        assert all(c.video_file == EP1 for c in word.sentence_candidates)


class TestMergePools:
    def test_dedup_primary_is_first_seen(self):
        w1 = _word("猫", sentence="ep1の文", video=EP1)
        w2 = _word("猫", sentence="ep2の文", video=EP2)
        merged = merge_pools([[w1], [w2]])
        assert len(merged) == 1
        assert merged[0].sentence == "ep1の文"
        assert merged[0].video_file == EP1

    def test_occurrence_count_is_season_total(self):
        w1 = _word("猫", occurrence=3, video=EP1)
        w2 = _word("猫", occurrence=5, video=EP2)
        merged = merge_pools([[w1], [w2]])
        assert merged[0].occurrence_count == 8

    def test_unique_words_from_both_episodes_kept_in_order(self):
        merged = merge_pools([[_word("猫", video=EP1)], [_word("犬", video=EP2)]])
        assert [w.mined_form for w in merged] == ["猫", "犬"]

    def test_cross_episode_merge_builds_candidates_from_bare_words(self):
        w1 = _word("猫", sentence="ep1の文", video=EP1)
        w2 = _word("猫", sentence="ep2の文", video=EP2)
        merged = merge_pools([[w1], [w2]])
        cands = merged[0].sentence_candidates
        assert [c.sentence for c in cands] == ["ep1の文", "ep2の文"]
        assert [c.video_file for c in cands] == [EP1, EP2]

    def test_bare_word_contribution_is_leaf_copy_not_self(self):
        w1 = _word("猫", video=EP1)
        w2 = _word("猫", video=EP2)
        merged = merge_pools([[w1], [w2]])
        for cand in merged[0].sentence_candidates:
            assert cand is not merged[0]
            assert cand.sentence_candidates == []

    def test_existing_candidates_concatenated_in_episode_order(self):
        c1a = _word("猫", sentence="ep1文A", video=EP1)
        c1b = _word("猫", sentence="ep1文B", video=EP1)
        w1 = _word("猫", sentence="ep1文A", candidates=[c1a, c1b], video=EP1)
        c2a = _word("猫", sentence="ep2文A", video=EP2)
        c2b = _word("猫", sentence="ep2文B", video=EP2)
        w2 = _word("猫", sentence="ep2文A", candidates=[c2a, c2b], video=EP2)
        merged = merge_pools([[w1], [w2]])
        assert [c.sentence for c in merged[0].sentence_candidates] == [
            "ep1文A",
            "ep1文B",
            "ep2文A",
            "ep2文B",
        ]

    def test_merged_candidates_are_uncapped_by_default(self):
        pools = [[_word("猫", sentence=f"ep{i}の文", video=Path(f"/m/ep{i}.mkv"))] for i in range(20)]
        merged = merge_pools(pools)
        assert len(merged[0].sentence_candidates) == 20

    def test_candidate_cap(self):
        pools = [[_word("猫", sentence=f"ep{i}の文", video=Path(f"/m/ep{i}.mkv"))] for i in range(20)]
        merged = merge_pools(pools, max_candidates=12)
        assert len(merged[0].sentence_candidates) == 12

    def test_single_episode_single_line_word_keeps_empty_candidates(self):
        merged = merge_pools([[_word("猫", video=EP1)]])
        assert merged[0].sentence_candidates == []

    def test_fold_twins_share_one_row(self):
        """P4 (audit L3-003): de Essen and essen are one identity under the language's
        comparison fold, as they are to known words and the within-run collapse."""
        merged = merge_pools([[_word("Essen", video=EP1)], [_word("essen", video=EP2)]], dedup_fold=str.casefold)
        assert [w.mined_form for w in merged] == ["Essen"]
        assert [c.video_file for c in merged[0].sentence_candidates] == [EP1, EP2]


class TestSplitSelection:
    def test_splits_by_video_file(self):
        w1 = _word("猫", video=EP1)
        w2 = _word("犬", video=EP2)
        subsets = split_selection([w1, w2])
        assert subsets[EP1] == [w1]
        assert subsets[EP2] == [w2]

    def test_none_video_falls_back_to_first_key(self):
        w1 = _word("猫", video=EP1)
        stray = _word("犬", video=None)
        subsets = split_selection([w1, stray])
        assert stray in subsets[EP1]

    def test_all_none_yields_single_none_group(self):
        stray = _word("犬", video=None)
        subsets = split_selection([stray])
        assert subsets == {None: [stray]}


class TestCaptureCurationCallback:
    def test_returns_empty_and_records(self):
        capture = CaptureCurationCallback()
        capture.set_episode(EP1)
        words = [_word("猫")]
        assert capture(words) == []
        capture.set_episode(EP2)
        words2 = [_word("犬")]
        assert capture(words2) == []
        assert capture.pools == [words, words2]
        assert all(w.video_file == EP1 for w in words)
        assert all(w.video_file == EP2 for w in words2)

    def test_carries_quiet_marker(self):
        assert CaptureCurationCallback.suppress_curation_messages is True

    def test_capture_without_candidates_strips_them(self):
        capture = CaptureCurationCallback(keep_candidates=False)
        capture.set_episode(EP1)
        candidate = _word("犬candidate")
        words = [_word("猫", candidates=[candidate])]
        assert capture(words) == []
        assert words[0].sentence_candidates == []


class TestMinePassStats:
    def test_record_difficulty_is_noop_but_sessions_record(self, tmp_path):
        inner = StatsService(tmp_path / "stats.db")
        assert inner.load()
        proxy = MinePassStats(inner)
        proxy.record_difficulty("Show", "ep1", 100, 40)
        assert inner.get_series_difficulty() == []
        proxy.record_session(MiningSession(series_name="Show", cards_created=2))
        assert inner.get_overall_stats().total_sessions == 1


# --- C6: F-07's best-sentence pick across episodes ----------------------------

_CLEAR = "猫がいる静かな部屋だよ"  # 11 characters
_CROWDED = "猫と犬と鳥と魚がいる部屋"  # 12 characters
_LONG_CLEAR = "猫がいる静かで明るい部屋だよ"  # 14 characters
_KEY = best_sentence_key(spaced=False)


def _placed(sentence: str, unknown: int, video: Path, *, start: float = 1.0) -> TokenizedWord:
    """A pre-pass word on ``sentence`` with its ``line_unknown_count`` stamped."""
    word = _word("猫", sentence=sentence, start=start, video=video)
    word.line_unknown_count = unknown
    return word


class TestMergePoolsBestSentence:
    def test_a_clearer_line_in_a_later_episode_becomes_the_primary(self):
        first = _placed(_CROWDED, 4, EP1)
        later = _placed(_CLEAR, 1, EP2, start=30.0)
        merged = merge_pools([[first], [later]], best_sentence=_KEY)
        assert len(merged) == 1
        primary = merged[0]
        assert (primary.sentence, primary.start_time, primary.video_file) == (_CLEAR, 30.0, EP2)
        assert primary.occurrence_count == 2
        # The curator still lists both lines, and the pick is one of them.
        assert [(c.sentence, c.video_file) for c in primary.sentence_candidates] == [
            (_CROWDED, EP1),
            (_CLEAR, EP2),
        ]
        assert all(not c.sentence_candidates for c in primary.sentence_candidates)
        # The mine pass mines it from episode 2.
        assert list(split_selection(merged)) == [EP2]

    def test_without_the_key_the_first_episode_stays_primary(self):
        first = _placed(_CROWDED, 4, EP1)
        merged = merge_pools([[first], [_placed(_CLEAR, 1, EP2)]])
        assert merged[0] is first
        assert merged[0].video_file == EP1

    def test_a_tie_keeps_the_first_episode_s_word(self):
        first = _placed(_CLEAR, 1, EP1)
        merged = merge_pools([[first], [_placed(_CLEAR, 1, EP2, start=30.0)]], best_sentence=_KEY)
        assert merged[0] is first

    def test_the_pick_reads_every_candidate_of_every_episode(self):
        ep1 = _placed(_CROWDED, 4, EP1)
        ep2 = _placed(_CROWDED, 4, EP2, start=5.0)
        ep2.sentence_candidates = [_placed(_CROWDED, 4, EP2, start=5.0), _placed(_CLEAR, 1, EP2, start=40.0)]
        merged = merge_pools([[ep1], [ep2]], best_sentence=_KEY)
        assert (merged[0].sentence, merged[0].start_time, merged[0].video_file) == (_CLEAR, 40.0, EP2)
        assert len(merged[0].sentence_candidates) == 3

    def test_a_line_over_the_caps_never_wins(self):
        first = _placed(_CROWDED, 4, EP1)
        merged = merge_pools(
            [[first], [_placed(_LONG_CLEAR, 1, EP2)]],
            best_sentence=best_sentence_key(spaced=False, max_chars=12),
        )
        assert merged[0] is first

    def test_a_word_stamped_by_the_cue_merge_keeps_its_line(self):
        first = _placed(_CROWDED, 4, EP1)
        first.line_expansion = (0, 1)
        merged = merge_pools([[first], [_placed(_CLEAR, 1, EP2)]], best_sentence=_KEY)
        assert merged[0] is first

    def test_the_pick_keeps_the_cue_merge_of_the_line_it_lands_on(self):
        """The later episode's own word was stamped; its unstamped variant of that line must not win bare."""
        first = _placed(_CROWDED, 4, EP1)
        later = _placed(_CLEAR, 1, EP2, start=30.0)
        later.line_expansion = (0, 1)
        later.sentence_candidates = [
            _placed(_CROWDED, 4, EP2, start=5.0),
            _placed(_CLEAR, 1, EP2, start=30.0),
            _placed(_CLEAR, 1, EP2, start=60.0),  # the same text on another cue has its own neighbours
        ]
        captured = list(later.sentence_candidates)
        merged = merge_pools([[first], [later]], best_sentence=_KEY)
        primary = merged[0]
        assert (primary.sentence, primary.start_time, primary.video_file) == (_CLEAR, 30.0, EP2)
        assert primary.line_expansion == (0, 1)
        assert [c.line_expansion for c in primary.sentence_candidates] == [(0, 0), (0, 0), (0, 1), (0, 0)]
        # The episode's own variants are never written to.
        assert all(c.line_expansion == (0, 0) for c in captured)

    def test_other_words_keep_their_order(self):
        dog = _word("犬", video=EP1)
        cat = _placed(_CROWDED, 4, EP1)
        bird = _word("鳥", video=EP2)
        merged = merge_pools([[dog, cat], [bird, _placed(_CLEAR, 1, EP2)]], best_sentence=_KEY)
        assert [w.mined_form for w in merged] == ["犬", "猫", "鳥"]
        assert merged[1].video_file == EP2

    def test_one_card_per_sentence_never_moves_a_word_onto_a_line_another_word_holds(self):
        def placed(surface: str, sentence: str, unknown: int, video: Path) -> TokenizedWord:
            word = _word(surface, sentence=sentence, video=video)
            word.line_unknown_count = unknown
            return word

        def pools() -> list[list[TokenizedWord]]:
            ep1_cat = placed("猫", "猫と鳥と魚と虫", 4, EP1)
            ep2_dog = placed("犬", "犬と猫", 2, EP2)
            ep2_cat = placed("猫", "猫と鳥と魚", 3, EP2)
            ep2_cat.sentence_candidates = [placed("猫", "犬と猫", 2, EP2), placed("猫", "猫と鳥と魚", 3, EP2)]
            return [[ep1_cat], [ep2_dog, ep2_cat]]

        merged = merge_pools(pools(), best_sentence=_KEY, one_per_sentence=True)
        cat = next(w for w in merged if w.mined_form == "猫")
        assert (cat.sentence, cat.video_file) == ("猫と鳥と魚", EP2)
        lines = [(w.video_file, w.sentence) for w in merged]
        assert len(lines) == len(set(lines)), lines
        # The taken line stays listed, so the curator can still pick it by hand.
        assert ("犬と猫", EP2) in [(c.sentence, c.video_file) for c in cat.sentence_candidates]

        cat = next(w for w in merge_pools(pools(), best_sentence=_KEY) if w.mined_form == "猫")
        assert cat.sentence == "犬と猫", "without the rule the clearest line still wins"
