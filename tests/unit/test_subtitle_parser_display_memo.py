"""The per-parse memo of ``sentence_display_tokens`` and the reading parse that seeds it.

The Word Curator asks for a line's display stream once per (word, line); the memo
must hand back exactly what a fresh build gives. The unmemoised path is the same
parser with ``_DISPLAY_MEMO_CAP`` at 0 (nothing is ever kept).
"""

from __future__ import annotations

import copy
import dataclasses

import pytest

from anki_miner.config import AnkiMinerConfig
from anki_miner.models.reading import ReadingUnit
from anki_miner.services import subtitle_parser
from anki_miner.services.subtitle_parser import SubtitleParserService
from anki_miner.services.word_filter import WordFilterService
from anki_miner.utils.text_utils import generate_furigana_from_tokens, generate_reading_from_tokens

#: お鉢: a unique attested reading corrects the sentence stream (はち); 呪言: two attested
#: readings record an ambiguous one; the rest repeat words across lines for the curator.
LINES = [
    "お鉢を回した",
    "呪言師 狗巻棘",
    "今日は鉢を買った",
    "呪言の力を使う",
    "鉢が割れた",
    "お鉢を回した",
    "明日も鉢を見る",
]


def _reading_lookup(terms):
    found = {"鉢": ["はち"], "呪言": ["じゅごん", "じゅげん"]}
    return {term: found[term] for term in terms if term in found}


def _parser(tmp_path) -> SubtitleParserService:
    config = AnkiMinerConfig(media_temp_folder=tmp_path / "media", bold_target_in_sentence=True)
    return SubtitleParserService(
        config,
        term_lookup=lambda terms: {"呪言"} & set(terms),
        reading_lookup=_reading_lookup,
    )


def _srt(tmp_path, lines):
    path = tmp_path / "memo.srt"
    path.write_text(
        "".join(f"{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},900\n{line}\n\n" for i, line in enumerate(lines, 1)),
        encoding="utf-8",
    )
    return path


def _units(lines):
    return [ReadingUnit(text=line, index=i, location_label="t") for i, line in enumerate(lines)]


def _sig(tokens) -> list[tuple]:
    """What a consumer reads off a display stream: each token's class, surface, kana and pos1."""
    return [
        (type(t).__name__, t.surface, getattr(t.feature, "kana", None), getattr(t.feature, "pos1", None))
        for t in tokens
    ]


def _curate(parser, words, index) -> list[tuple[str, list[str]]]:
    """Each word's repr with its curator candidates' reprs."""
    words = copy.deepcopy(words)
    WordFilterService(
        parser.config, tagger_source=parser._tagger, sentence_tokens=parser.sentence_display_tokens
    ).attach_sentence_candidates(words, index)
    return [(repr(w), [repr(c) for c in w.sentence_candidates or ()]) for w in words]


def test_a_memo_hit_is_an_equal_new_list_and_tags_nothing(tmp_path, monkeypatch):
    parser = _parser(tmp_path)
    built: list[str] = []
    real_build = parser._build_line_state
    monkeypatch.setattr(parser, "_build_line_state", lambda text, *a: built.append(text) or real_build(text, *a))

    first = parser.sentence_display_tokens("お鉢を回した")
    second = parser.sentence_display_tokens("お鉢を回した")

    assert built == ["お鉢を回した"]
    assert second == first and second is not first
    first.append("caller's own edit")
    assert parser.sentence_display_tokens("お鉢を回した") == second


def test_the_memo_equals_a_fresh_build(tmp_path):
    memoised, fresh = _parser(tmp_path), _parser(tmp_path)
    for line in LINES:
        memoised.sentence_display_tokens(line)
    for line in LINES:
        tokens = memoised.sentence_display_tokens(line)
        assert _sig(tokens) == _sig(fresh.sentence_display_tokens(line))
        assert generate_furigana_from_tokens(tokens, text=line) == generate_furigana_from_tokens(
            fresh.sentence_display_tokens(line), text=line
        )


def test_an_empty_line_is_remembered_as_no_tokens(tmp_path):
    parser = _parser(tmp_path)
    assert parser.sentence_display_tokens("") == []
    assert parser.sentence_display_tokens("") == []
    assert parser._display_tokens_memo == {"": []}


def test_every_parse_starts_a_new_memo(tmp_path):
    parser = _parser(tmp_path)
    parser.sentence_display_tokens("鉢が割れた")
    kept = parser._display_tokens_memo
    parser.parse_subtitle_file(_srt(tmp_path, ["今日は晴れ"]))
    assert parser._display_tokens_memo == {}
    assert kept == {"鉢が割れた": kept["鉢が割れた"]}  # replaced, not cleared in place


def test_past_the_cap_a_line_is_built_on_every_call(tmp_path, monkeypatch):
    monkeypatch.setattr(subtitle_parser, "_DISPLAY_MEMO_CAP", 1)
    parser = _parser(tmp_path)
    parser.sentence_display_tokens("鉢が割れた")
    later = parser.sentence_display_tokens("お鉢を回した")
    assert list(parser._display_tokens_memo) == ["鉢が割れた"]
    assert _sig(later) == _sig(_parser(tmp_path).sentence_display_tokens("お鉢を回した"))


def test_the_reading_parse_seeds_what_a_fresh_build_gives(tmp_path):
    parser = _parser(tmp_path)
    units = [*_units(LINES), ReadingUnit(text="", index=len(LINES), location_label="t")]
    parser.parse_text_units(units, True)

    seeded = dict(parser._display_tokens_memo)
    assert set(seeded) == set(LINES)
    fresh = _parser(tmp_path)
    for line, tokens in seeded.items():
        assert _sig(tokens) == _sig(fresh.sentence_display_tokens(line))
        assert generate_reading_from_tokens(tokens) == generate_reading_from_tokens(fresh.sentence_display_tokens(line))


def test_a_line_index_line_with_no_content_word_is_not_seeded(tmp_path):
    parser = _parser(tmp_path)
    parser.parse_text_units(_units(["ああ", "鉢が割れた"]), True)
    assert "ああ" not in parser._display_tokens_memo
    assert "鉢が割れた" in parser._display_tokens_memo


def test_the_subtitle_parse_seeds_nothing(tmp_path):
    """Its line states carry the file-level name pass, which sentence_display_tokens never runs."""
    parser = _parser(tmp_path)
    parser.parse_subtitle_file_with_index(_srt(tmp_path, LINES))
    assert parser._display_tokens_memo == {}


@pytest.mark.parametrize("path", ["subtitle", "reading"])
def test_a_memoised_curation_equals_an_unmemoised_one(tmp_path, monkeypatch, path):
    def run(cap: int):
        monkeypatch.setattr(subtitle_parser, "_DISPLAY_MEMO_CAP", cap)
        parser = _parser(tmp_path)
        if path == "subtitle":
            words, index = parser.parse_subtitle_file_with_index(_srt(tmp_path, LINES))
        else:
            words, index, _counts = parser.parse_text_units(_units(LINES), True)
        assert index
        curated = _curate(parser, words, index)
        assert bool(parser._display_tokens_memo) == bool(cap)
        return curated, set(parser._ambiguous_readings)

    cap = subtitle_parser._DISPLAY_MEMO_CAP
    unmemoised, memoised = run(0), run(cap)
    assert memoised == unmemoised
    assert memoised[1] == {"呪言"}
    assert max(len(candidates) for _word, candidates in memoised[0]) >= 3  # 鉢's lines


def test_a_bold_swap_reads_the_same_stream(tmp_path):
    """The i+1 / candidate swap rebuilds the bold furigana from the memo's stream."""
    parser = _parser(tmp_path)
    words, index, _counts = parser.parse_text_units(_units(LINES), True)
    word = next(w for w in words if w.mined_form == "鉢")
    match = next(m for m in index if m.line_text == "明日も鉢を見る")
    service = WordFilterService(
        dataclasses.replace(parser.config, bold_target_in_sentence=True),
        tagger_source=parser._tagger,
        sentence_tokens=parser.sentence_display_tokens,
    )
    swapped = service._swap_word_to_line(word, match)
    fresh = _parser(tmp_path)
    plain = WordFilterService(
        parser.config, tagger_source=fresh._tagger, sentence_tokens=fresh.sentence_display_tokens
    )._swap_word_to_line(word, match)
    assert swapped == plain
    assert "<b>" in swapped.sentence_furigana_bolded
