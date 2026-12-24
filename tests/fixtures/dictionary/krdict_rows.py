"""Hand-written term-bank rows in both shapes of the yomitan-ko-dic KRDICT build.

1.0.0 prints the bold headword, homograph number and hanja in every row, keeps
the grade beside the part of speech (column 3) and scores nothing. 2.0.0 marks
its nodes with ``data.class``, prints a headword (``hw``) only for a homograph
or an affix, keeps a hanja row's hangul in the reading column and the grade in
the term tags (column 8), and scores rows by grade, then homograph number.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from anki_miner.languages.registry import get_profile
from anki_miner.services.dictionary.importers.yomitan_importer import import_yomitan_zip
from anki_miner.services.dictionary.providers.indexed_provider import IndexedDictProvider
from tests.fixtures.dictionary.build_yomitan_fixture import build_yomitan_zip

Row = list[Any]


def _v1_entry(term: str, headword: str, tags: str | None, body: dict[str, Any], homograph: int | None) -> Row:
    head: list[dict[str, Any]] = [{"tag": "span", "style": {"fontWeight": "bold"}, "content": headword, "lang": "ko"}]
    if homograph is not None:
        head.append(
            {"tag": "span", "style": {"fontSize": "0.7em", "verticalAlign": "super"}, "content": str(homograph)}
        )
    glossary = [{"type": "structured-content", "content": [{"tag": "span", "content": head, "lang": "ko"}, body]}]
    return [term, "", tags, "", 0, glossary, 1, ""]


def v1_row(term: str, headword: str, tags: str | None, gloss: str, homograph: int | None = None) -> Row:
    body = {
        "tag": "div",
        "content": [{"tag": "div", "content": [{"tag": "span", "content": gloss, "lang": "en"}], "lang": "en"}],
        "lang": "en",
    }
    return _v1_entry(term, headword, tags, body, homograph)


def v1_pointer(term: str, headword: str, text: str) -> Row:
    """A row with no English gloss that only names the entry it points at."""
    return _v1_entry(term, headword, None, {"tag": "div", "content": text}, None)


def _v2_node(css_class: str, content: Any, tag: str = "div", **attrs: Any) -> dict[str, Any]:
    return {"tag": tag, "data": {"class": css_class}, "content": content, **attrs}


def _v2_entry(content: Any) -> list[dict[str, Any]]:
    return [{"type": "structured-content", "content": _v2_node("entry", content, lang="ko")}]


def v2_row(
    term: str,
    pos: str,
    grade: str,
    gloss: str,
    *,
    score: int,
    sequence: int,
    reading: str = "",
    headword: str = "",
    homograph: int | None = None,
    origin: str = "",
) -> Row:
    head: list[Any] = []
    if headword:
        head.append(_v2_node("hw", headword, "span"))
    if homograph is not None:
        head.append(_v2_node("homonym", str(homograph), "span"))
    if origin:
        head += [" ", _v2_node("origin", origin, "span")]
    sense = _v2_node("sense", [_v2_node("lemma", gloss, "span", lang="en")])
    return [term, reading, pos, "", score, _v2_entry([_v2_node("head", head), sense]), sequence, grade]


def v2_pointer(term: str, pos: str, text: str, *, sequence: int) -> Row:
    return [term, "", pos, "", 99, _v2_entry(_v2_node("sense", text)), sequence, ""]


def v2_variant(term: str, target: str) -> Row:
    """A variant spelling: no definition, only a Yomitan deinflection pair naming the entry."""
    return [term, "", "", "n", 0, [[target, ["이형태"]]], 0, ""]


#: Both lists hold the same words, each in its build's own index order.
V1_ROWS: list[Row] = [
    v1_row("먹다", "먹다", "Verb", "be deaf", 1),
    v1_row("먹다", "먹다", "Verb ⭐⭐⭐", "eat; have; consume; take", 2),
    v1_row("먹다", "먹다", "Auxiliary Verb", "meokda", 3),
    v1_row("하다", "-하다", "Affix ⭐⭐⭐", "-hada"),
    v1_row("하다", "하다", "Verb ⭐⭐⭐", "do; perform", 1),
    v1_pointer("팔", "팔-", "(팔고, 팔아, 팔아서, 팔면, 팔았다, 팔아라)→ 팔다"),
    v1_row("팔", "팔", "Noun ⭐⭐⭐", "arm", 1),
    v1_row("의사", "의사", "Noun ⭐⭐", "mind; intention", 1),
    v1_row("의사", "의사", "Noun ⭐⭐⭐", "doctor; physician", 3),
    v1_row("가톨릭", "가톨릭", "Noun", "Catholicism"),
    v1_pointer("카톨릭", "카톨릭", "→ 가톨릭"),
    v1_row("학교", "학교", "Noun ⭐⭐⭐", "school"),
    v1_row("學校", "학교", "Noun ⭐⭐⭐", "school"),
    v1_row("强", "강", "Noun", "strength", 1),
    v1_row("家庭敎師", "가정 교사", None, "private tutor"),
    v1_row("物", "-물", "Affix ⭐⭐", "-mul"),
]
V2_ROWS: list[Row] = [
    v2_row("먹다", "Verb", "★", "be deaf", score=198, sequence=17069, headword="먹다", homograph=1),
    v2_row("먹다", "Verb", "★★★", "eat; have; consume; take", score=397, sequence=17070, headword="먹다", homograph=2),
    v2_row("먹다", "Auxiliary\xa0Verb", "★★", "meokda", score=296, sequence=17076, headword="먹다", homograph=3),
    v2_row("하다", "Affix", "★★★", "-hada", score=399, sequence=51001, headword="-하다"),
    v2_row("하다", "Verb", "★★★", "do; perform", score=398, sequence=51002, headword="하다", homograph=1),
    # 2.0.0 dropped the stem pointers; one is kept here so the same rule is held on its markup.
    v2_pointer("팔", "Verb", "→ 팔다", sequence=49900),
    v2_row("팔", "Noun", "★★★", "arm", score=398, sequence=49944, headword="팔", homograph=1),
    v2_row("의사", "Noun", "★★", "mind; intention", score=298, sequence=33001, headword="의사", homograph=1),
    v2_row("의사", "Noun", "★★★", "doctor; physician", score=396, sequence=33003, headword="의사", homograph=3),
    v2_row("가톨릭", "Noun", "★", "Catholicism", score=199, sequence=400),
    v2_pointer("카톨릭", "Noun", "→ 가톨릭", sequence=47933),
    v2_row("학교", "Noun", "★★★", "school", score=399, sequence=51516, origin="學校"),
    v2_row("學校", "Noun", "★★★", "school", score=399, sequence=51516, reading="학교", origin="學校"),
    v2_row("强", "Noun", "★", "strength", score=198, sequence=900, reading="강", headword="강", homograph=1),
    v2_row("家庭敎師", "Phrase", "★", "private tutor", score=199, sequence=310, reading="가정 교사", origin="家庭敎師"),
    v2_row("物", "Affix", "★★", "-mul", score=299, sequence=18724, reading="물", headword="-물", origin="物"),
    v2_row("케첩", "Noun", "★★", "ketchup", score=299, sequence=48000, origin="ketchup"),
    v2_variant("케찹", "케첩"),
]
ROWS_BY_RELEASE = {"1.0.0": V1_ROWS, "2.0.0": V2_ROWS}


def krdict_provider(release: str, tmp_path: Path) -> IndexedDictProvider:
    """The rows of *release* imported by the real importer, behind the provider that renders a Definition."""
    zip_path = build_yomitan_zip(
        tmp_path / "src" / "krdict.zip",
        title="KRDICT EN",
        term_banks=[ROWS_BY_RELEASE[release]],
        tag_banks=[],
        index_extra={"sequenced": release == "2.0.0"},
    )
    result = import_yomitan_zip(zip_path, tmp_path / "dicts", language="ko")
    provider = IndexedDictProvider(
        result.dict_id,
        tmp_path / "dicts" / result.dict_id / "index.sqlite",
        display_name="KRDICT EN",
        keys=get_profile("ko").dict_keys,
    )
    assert provider.load()
    return provider
