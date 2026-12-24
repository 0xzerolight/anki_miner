"""The Hebrew tokenizer and the POS defaults (spec F.2).

Every line and every expected token comes from ``tests/fixtures/he/tokens.jsonl``: this module
carries no Hebrew character of its own.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anki_miner.languages.he.pos import (
    HE_ALLOWED_POS,
    HE_EXCLUDED_SUBTYPES,
    HE_POS_LABELS,
    HE_TAG_TO_POS,
    pos_from_tags,
)
from anki_miner.languages.he.tokenizer import TOKEN_RE, HebrewTagger, build_tagger, to_duck_tokens
from anki_miner.services.tagger import LockedTagger

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "he"
ROWS = [json.loads(line) for line in (FIXTURES / "tokens.jsonl").read_text(encoding="utf-8").splitlines()]
BY_ID = {row["id"]: row for row in ROWS}


def _as_rows(tokens):
    return [[t.surface, t.feature.pos1, t.feature.pos2, t.feature.lemma] for t in tokens]


@pytest.mark.parametrize("row", ROWS, ids=[row["id"] for row in ROWS])
def test_every_pinned_line_tokenises_exactly(row):
    assert _as_rows(to_duck_tokens(row["sentence"])) == row["tokens"], row["note"]


@pytest.mark.parametrize("row", ROWS, ids=[row["id"] for row in ROWS])
def test_every_surface_is_a_verbatim_slice_of_the_line(row):
    line = row["sentence"]
    for match in TOKEN_RE.finditer(line):
        assert line[match.start() : match.end()] == match.group()


def test_a_vocalised_line_is_four_tokens_and_not_one_per_character():
    """Hebrew points are Mn, which \\w does not match: the spec's own regex made this 21 tokens."""
    tokens = to_duck_tokens(BY_ID["he02"]["sentence"])
    assert len(tokens) == 4
    assert [t.feature.pos1 for t in tokens] == ["WORD", "WORD", "WORD", "PUNCT"]


def test_a_vocalised_maqaf_compound_is_one_token():
    assert len(to_duck_tokens(BY_ID["he03"]["sentence"])) == 1


def test_an_ascii_hyphen_compound_is_one_token():
    assert len(to_duck_tokens(BY_ID["he04"]["sentence"])) == 1


def test_a_sof_pasuq_is_punctuation_and_not_part_of_the_word_before_it():
    """U+05C3 sits inside U+0591-U+05C7 but it is Po, not Mn."""
    tokens = to_duck_tokens(BY_ID["he09"]["sentence"])
    assert len(tokens) == 4
    assert tokens[-1].feature.pos1 == "PUNCT"
    assert len(tokens[-1].surface) == 1


def test_the_abbreviation_subtype_covers_both_quote_shapes():
    row = BY_ID["he05"]
    tokens = to_duck_tokens(row["sentence"])
    marked = [t.surface for t in tokens if t.feature.pos2 == "abbrev"]
    assert marked == [row["tokens"][0][0], row["tokens"][4][0]]


def test_latin_numbers_and_punctuation_are_told_apart():
    tokens = {t.surface: t.feature.pos1 for t in to_duck_tokens(BY_ID["he06"]["sentence"])}
    assert tokens["Netflix"] == "LATIN"
    assert tokens["2024"] == "NUM"
    assert tokens[","] == "PUNCT"
    assert tokens["!"] == "PUNCT"


def test_the_stopword_list_and_the_particle_list_share_one_subtype():
    tokens = to_duck_tokens(BY_ID["he07"]["sentence"])
    subtypes = {t.surface: t.feature.pos2 for t in tokens}
    assert subtypes[BY_ID["he07"]["tokens"][0][0]] == "stopword"  # a stopwords-iso entry
    assert subtypes[BY_ID["he07"]["tokens"][4][0]] == "stopword"  # a first-party particle


def test_a_pointed_surface_carries_its_folded_provisional_lemma():
    tokens = to_duck_tokens(BY_ID["he02"]["sentence"])
    assert all(t.feature.lemma and t.feature.lemma != t.surface for t in tokens[:3])
    assert all(t.feature.kana == "" for t in tokens)


def test_only_a_word_token_can_carry_a_subtype():
    for row in ROWS:
        for token in to_duck_tokens(row["sentence"]):
            if token.feature.pos1 != "WORD":
                assert token.feature.pos2 == ""


# --------------------------------------------------------------------------
# Quotation marks against abbreviation marks
# --------------------------------------------------------------------------

_SHALOM = BY_ID["he06"]["tokens"][4][0]
_YELED = BY_ID["he01"]["tokens"][0][0][1:]  # ha-yeled without its article
_HA = BY_ID["he01"]["tokens"][0][0][0]
_LEVI = BY_ID["he05"]["tokens"][1][0]
_DR = BY_ID["he05"]["tokens"][0][0]
_PROF = BY_ID["he05"]["tokens"][4][0]
_TSAHAL = BY_ID["he06"]["tokens"][0][0]
#: mem-kaf + quote + -im, "squad commanders": proclitic letters before an abbreviation's mark.
_MAKIM = '\N{HEBREW LETTER MEM}"\N{HEBREW LETTER KAF}\N{HEBREW LETTER YOD}\N{HEBREW LETTER FINAL MEM}'


def _words(line):
    return [t.surface for t in to_duck_tokens(line) if t.feature.pos1 == "WORD" and t.feature.pos2 != "stopword"]


@pytest.mark.parametrize("mark", ['"', "\N{HEBREW PUNCTUATION GERSHAYIM}", "'"])
def test_a_quoted_word_or_phrase_behind_a_proclitic_loses_the_quotes(mark):
    assert _words(f"{_HA}{mark}{_YELED}{mark} {_LEVI}") == [_YELED, _LEVI]
    assert _words(f"{_HA}{mark}{_YELED} {_LEVI}{mark}.") == [_YELED, _LEVI]


def test_the_split_proclitic_is_a_stopword_and_every_character_is_kept():
    line = f'{_HA}"{_YELED}"'
    tokens = to_duck_tokens(line)
    assert [t.surface for t in tokens] == [_HA, '"', _YELED, '"']
    assert [t.feature.pos2 for t in tokens] == ["stopword", "", "", ""]


def test_a_word_or_phrase_in_single_quotes_loses_the_closing_quote():
    assert _words(f"'{_SHALOM}'") == [_SHALOM]
    assert _words(f"'{_SHALOM} {_LEVI}', {_YELED}") == [_SHALOM, _LEVI, _YELED]


@pytest.mark.parametrize(
    "line",
    [
        f"{_DR} {_LEVI}",
        f"{_PROF} {_LEVI}",
        f'"{_TSAHAL}" {_LEVI}',
        f'{_HA}{_TSAHAL} "{_LEVI}"',
        f'"{_MAKIM}" {_LEVI}',
        f'"{_LEVI} {_MAKIM}"',
        f'{_MAKIM} {_LEVI} "{_SHALOM}"',
        f'"{_PROF} {_LEVI}"',
    ],
)
def test_an_abbreviation_keeps_its_mark_inside_and_beside_quotes(line):
    expected = [part.strip('"') for part in line.split(" ")]
    assert _words(line) == expected


# --------------------------------------------------------------------------
# The tagger entry point
# --------------------------------------------------------------------------


def test_build_tagger_returns_the_lock_guarded_tokenizer():
    tagger = build_tagger()
    assert isinstance(tagger, LockedTagger)
    assert _as_rows(tagger(BY_ID["he01"]["sentence"])) == BY_ID["he01"]["tokens"]


def test_the_tagger_exposes_the_fugashi_parse_alias():
    assert _as_rows(HebrewTagger().parse(BY_ID["he01"]["sentence"])) == BY_ID["he01"]["tokens"]


def test_the_provider_resolves_hebrew_with_no_per_language_code():
    from anki_miner.languages.tagger_provider import evict, get_tagger

    try:
        assert isinstance(get_tagger("he"), LockedTagger)
    finally:
        evict("he")


# --------------------------------------------------------------------------
# POS defaults
# --------------------------------------------------------------------------


def test_the_allowed_pos_is_the_spec_five_and_abbrev_is_not_excluded():
    assert HE_ALLOWED_POS == ("WORD", "NOUN", "VERB", "ADJ", "ADV")
    assert HE_EXCLUDED_SUBTYPES == ("stopword",)
    assert "abbrev" not in HE_EXCLUDED_SUBTYPES


def test_every_allowed_pos_and_subtype_has_a_label():
    for name in (*HE_ALLOWED_POS, *HE_EXCLUDED_SUBTYPES, "PROPN", "FUNC", "NUM", "PUNCT", "LATIN", "abbrev"):
        assert HE_POS_LABELS[name]


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        ("n masc", "NOUN"),
        ("n fem", "NOUN"),
        ("v", "VERB"),
        ("v masc ptcpl sg", "VERB"),
        ("adj", "ADJ"),
        ("adv", "ADV"),
        ("name masc", "PROPN"),
        ("prep", "FUNC"),
        ("pron fem masc", "FUNC"),
        ("r", "FUNC"),
        ("", "WORD"),
        ("non-lemma", "WORD"),
        ("something-unmapped", "WORD"),
    ],
)
def test_the_tag_map_reads_the_first_token_only(tags, expected):
    assert pos_from_tags(tags) == expected


def test_every_mapped_pos_is_a_labelled_one():
    assert set(HE_TAG_TO_POS.values()) <= set(HE_POS_LABELS)
