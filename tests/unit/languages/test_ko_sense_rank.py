"""KRDICT rows lead with the basic sense (KO-01), in both shapes of the build.

Without a row rank the import order decides on 1.0.0 (every row has score 0 and
sequence 1), and that is the homograph number: 먹다 1 "be deaf" opens the card
before 먹다 2 "eat", the -하다 suffix before the verb 하다, and 팔's stem pointer
(팔- → 팔다) before "arm". 2.0.0 scores its rows, and still puts -하다 first. The
rows (``krdict_rows``) go through the real importer and are read back through
the provider that renders the card's Definition.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from anki_miner.languages.registry import get_profile
from anki_miner.services.dictionary.yomitan_renderer import render_glossary_entry
from tests.fixtures.dictionary.krdict_rows import ROWS_BY_RELEASE, Row, krdict_provider

KEYS = get_profile("ko").dict_keys
_GLOSSES = re.compile(r'<span class="gloss-sc-span"[^>]* lang="en">([^<]+)</span>')


def _rank(row: Row, pos: str | None = None) -> int:
    """The rank of one row as the importer stores it: both tag columns, rendered content."""
    tags = " ".join(filter(None, (row[2], row[7])))
    return KEYS.sense_rank(render_glossary_entry(row[5], definition_tags=str(row[2] or "").split(" ")), tags, pos)


@pytest.mark.parametrize("release", sorted(ROWS_BY_RELEASE))
class TestSenseRank:
    def test_each_row_kind_has_its_rank(self, release: str) -> None:
        ranks: dict[str, list[int]] = {}
        for row in ROWS_BY_RELEASE[release]:
            ranks.setdefault(row[0], []).append(_rank(row))
        assert ranks["먹다"] == [1, 0, 1]  # only the beginner grade leads
        assert ranks["의사"] == [1, 0]  # two stars are not enough
        assert ranks["하다"] == [2, 0]  # an affix trails every sense, whatever its grade
        assert ranks["팔"] == [3, 0]  # a pointer row comes last

    def test_the_token_part_of_speech_changes_nothing(self, release: str) -> None:
        for row in ROWS_BY_RELEASE[release]:
            assert _rank(row, "VV") == _rank(row)


@pytest.fixture(params=sorted(ROWS_BY_RELEASE))
def krdict(request: pytest.FixtureRequest, tmp_path: Path):
    provider = krdict_provider(request.param, tmp_path)
    yield provider
    provider.close()


@pytest.mark.parametrize(
    ("word", "first"),
    [
        ("먹다", "eat; have; consume; take"),
        ("하다", "do; perform"),
        ("팔", "arm"),
        ("의사", "doctor; physician"),
        # One row and no beginner grade: nothing to reorder.
        ("가톨릭", "Catholicism"),
    ],
)
def test_the_card_opens_on_the_basic_sense(krdict, word: str, first: str) -> None:
    rendered = krdict.lookup_many([(word, None)])[word]
    assert rendered is not None
    # Several senses are numbered gloss-items; a lone sense is the envelope's bare body.
    first_row = rendered.split('<li class="gloss-item"')[1] if '<li class="gloss-item"' in rendered else rendered
    assert _GLOSSES.findall(first_row) == [first]


def test_a_variant_spelling_opens_on_the_entry_it_names(tmp_path: Path) -> None:
    """2.0.0 files 케찹 as a bare pointer to 케첩; the card needs its meaning, not the other spelling."""
    provider = krdict_provider("2.0.0", tmp_path)
    try:
        rendered = provider.lookup("케찹")
        assert rendered is not None and _GLOSSES.findall(rendered) == ["ketchup"]
        assert rendered == provider.lookup("케첩")
    finally:
        provider.close()
