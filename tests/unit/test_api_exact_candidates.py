"""The API can narrow the sentence picker without narrowing the episode."""

from dataclasses import replace
from unittest.mock import patch

import pytest

from anki_miner.cli.api.files import WordRequest
from anki_miner.cli.api.lines import WordSelection
from anki_miner.models import LineLemmas, TokenizedWord
from anki_miner.orchestration.episode_processor import _EpisodeContext
from anki_miner.services.word_filter import WordFilterService
from tests.conftest import build_processor

_ENTRIES = [(1.0, 2.0, "今日は約束だ"), (3.0, 4.0, "今日の約束だよ")]


def _word(front, lemma=None):
    return TokenizedWord(front, lemma or front, "", _ENTRIES[0][2], 1.0, 2.0, 1.0, mined_form_override=front)


def test_candidate_filter_includes_each_way_a_request_can_match():
    selection = WordSelection(
        [WordRequest("é"), WordRequest("掛ける"), WordRequest("straße")],
        _ENTRIES,
        _ENTRIES,
        [(0, 0)] * 2,
        30.0,
        fold=str.casefold,
        allow_duplicates=True,
    )
    assert selection.needs_sentence_candidates(_word("e\u0301", "other"))
    assert selection.needs_sentence_candidates(_word("賭ける", "掛ける"))
    assert selection.needs_sentence_candidates(_word("STRASSE"))
    assert not selection.needs_sentence_candidates(_word("今日"))


@pytest.mark.parametrize("bypass", [True, False])
@pytest.mark.parametrize(
    "request_word", [WordRequest("約束", line_start=3.0), WordRequest("約束", line_text="約束だよ")]
)
def test_api_skips_unrelated_alternatives_but_keeps_line_and_counts(test_config, bypass, request_word):
    config = replace(test_config, bypass_optional_filters=bypass)
    word_filter = WordFilterService(config)
    processor = build_processor(config, word_filter=word_filter)
    fronts = frozenset({"今日", "約束"})
    index = [
        LineLemmas(
            text,
            fronts,
            start,
            end,
            end - start,
            sentence_furigana=f"今日[きょう]{text[2]}約束[やくそく]{text[5:]}",
            sentence_reading=f"きょう{text[2]}やくそく{text[5:]}",
            fronts=fronts,
            front_spans=(("今日", "今日", 0, 2, 2), ("約束", "約束", 3, 5, 5)),
        )
        for start, end, text in _ENTRIES
    ]

    def run(narrow):
        selection = WordSelection([request_word], _ENTRIES, _ENTRIES, [(0, 0)] * 2, 30.0)
        # A plain callback gets every alternative, like the interactive Word Curator.
        callback = selection if narrow else lambda words: selection(words)
        ctx = _EpisodeContext(0.0, "episode.mkv", "episode.srt", "episode", "series", "source")
        words = [_word("今日"), _word("約束")]
        with patch.object(word_filter, "_swap_word_to_line", wraps=word_filter._swap_word_to_line) as swap:
            result = processor._run_curation(ctx, words, index, {"今日": 2, "約束": 2}, callback)
        return result, swap.call_count

    full, full_count = run(False)
    selected, selected_count = run(True)
    assert (full_count, selected_count) == (4, 2)
    assert selected == full
    (chosen,) = selected
    assert chosen.sentence == index[1].line_text
    assert chosen.sentence_furigana == index[1].sentence_furigana
    assert chosen.sentence_reading == index[1].sentence_reading
    assert chosen.line_unknown_count == 2
