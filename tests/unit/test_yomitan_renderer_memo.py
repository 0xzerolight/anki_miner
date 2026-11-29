"""The Yomitan renderer's memoised attribute rendering gives the uncached output.

``_render_attrs`` is memoised on the tag and the node's non-``content`` items,
each value keyed with its type. These tests pin that the memo never hands one
node another node's attributes, whatever was rendered first.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from html import escape
from pathlib import Path
from typing import Any

import pytest

from anki_miner.services.dictionary import yomitan_renderer as yr
from anki_miner.services.dictionary.yomitan_renderer import render_glossary_entry, structured_content_to_html

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.fixture(autouse=True)
def _cold_caches() -> Iterator[None]:
    """Each test starts and ends with empty memo caches."""
    yr._ATTRS_CACHE.clear()
    yr._ATTR_ESCAPE_CACHE.clear()
    yield
    yr._ATTRS_CACHE.clear()
    yr._ATTR_ESCAPE_CACHE.clear()


def _uncached(node: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """``node`` rendered with every attribute string built from scratch."""
    with monkeypatch.context() as patch:
        patch.setattr(yr, "_render_attrs", yr._render_attrs_uncached)
        return structured_content_to_html(node)


def _both_orders(first: Any, second: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Rendering ``first`` then ``second`` (and the reverse) matches each uncached render."""
    expected = (_uncached(first, monkeypatch), _uncached(second, monkeypatch))
    for a, b, want in ((first, second, expected), (second, first, expected[::-1])):
        yr._ATTRS_CACHE.clear()
        assert (structured_content_to_html(a), structured_content_to_html(b)) == want
        # Warm: both keys are now cached.
        assert (structured_content_to_html(a), structured_content_to_html(b)) == want


def test_true_and_one_render_differently(monkeypatch: pytest.MonkeyPatch) -> None:
    as_bool = {"tag": "span", "fontSize": True, "content": "x"}
    as_int = {"tag": "span", "fontSize": 1, "content": "x"}
    # A bool style value is dropped; an int is kept unitless.
    assert _uncached(as_bool, monkeypatch) != _uncached(as_int, monkeypatch)
    _both_orders(as_bool, as_int, monkeypatch)


def test_true_and_one_inside_a_style_block(monkeypatch: pytest.MonkeyPatch) -> None:
    as_bool = {"tag": "span", "style": {"marginTop": True}}
    as_int = {"tag": "span", "style": {"marginTop": 1}}
    assert _uncached(as_bool, monkeypatch) != _uncached(as_int, monkeypatch)
    _both_orders(as_bool, as_int, monkeypatch)


def test_colspan_two_and_two_point_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    as_int = {"tag": "td", "colSpan": 2, "content": "x"}
    as_float = {"tag": "td", "colSpan": 2.0, "content": "x"}
    assert _uncached(as_int, monkeypatch) == '<td class="gloss-sc-td" colspan="2">x</td>'
    _both_orders(as_int, as_float, monkeypatch)
    # The type is part of the key: one entry each.
    assert len(yr._ATTRS_CACHE) == 2


@pytest.mark.parametrize(
    "node",
    [
        {"tag": "span", "fontSize": "{}"},
        {"tag": "span", "marginTop": "{}"},
        {"tag": "span", "style": {"fontSize": "{}"}},
        {"tag": "span", "style": {"marginLeft": "{}"}},
        {"tag": "td", "colSpan": "{}"},
        {"tag": "span", "data": {"value": "{}"}},
        {"tag": "details", "open": "{}"},
    ],
    ids=["shortcut", "shortcut-em", "style", "style-em", "colspan", "data", "bool-attr"],
)
def test_negative_zero_shares_the_entry_of_zero(node: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """``-0.0 == 0.0`` with one hash, so the key gives both one entry; both render alike."""

    def with_value(value: float) -> dict[str, Any]:
        return json.loads(json.dumps(node).replace('"{}"', repr(value)))

    negative, positive = with_value(-0.0), with_value(0.0)
    assert _uncached(negative, monkeypatch) == _uncached(positive, monkeypatch)
    _both_orders(negative, positive, monkeypatch)
    assert len(yr._ATTRS_CACHE) == 1


def test_same_items_in_another_order(monkeypatch: pytest.MonkeyPatch) -> None:
    title_first = {"tag": "td", "title": "t", "colSpan": 2}
    colspan_first = {"tag": "td", "colSpan": 2, "title": "t"}
    assert _uncached(title_first, monkeypatch) != _uncached(colspan_first, monkeypatch)
    _both_orders(title_first, colspan_first, monkeypatch)


def test_same_style_items_in_another_order(monkeypatch: pytest.MonkeyPatch) -> None:
    bold_first = {"tag": "span", "style": {"fontWeight": "bold", "fontStyle": "italic"}}
    italic_first = {"tag": "span", "style": {"fontStyle": "italic", "fontWeight": "bold"}}
    assert _uncached(bold_first, monkeypatch) != _uncached(italic_first, monkeypatch)
    _both_orders(bold_first, italic_first, monkeypatch)


def test_content_is_not_part_of_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    first = {"tag": "span", "data": {"content": "x"}, "content": "one"}
    second = {"tag": "span", "data": {"content": "x"}, "content": ["two", {"tag": "b", "content": "!"}]}
    _both_orders(first, second, monkeypatch)
    assert len(yr._ATTRS_CACHE) == 2  # the span once, the <b> once


def test_tag_is_part_of_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _both_orders({"tag": "td", "title": "t"}, {"tag": "th", "title": "t"}, monkeypatch)


@pytest.mark.parametrize(
    "node",
    [
        {"tag": "span", "style": {"textDecorationLine": ["underline", "overline"]}},
        {"tag": "span", "textDecorationLine": ["underline"]},
        {"tag": "span", "data": {"nested": {"x": "y"}}},
        {"tag": "td", "title": ["t"]},
    ],
)
def test_list_or_nested_values_render_uncached(node: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    expected = _uncached(node, monkeypatch)
    assert structured_content_to_html(node) == expected
    assert structured_content_to_html(node) == expected
    assert yr._ATTRS_CACHE == {}


def test_a_full_cache_still_renders_correctly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(yr, "_ATTRS_CACHE_MAX", 2)
    nodes = [{"tag": "span", "title": f"t{i}", "fontSize": i} for i in range(6)]
    expected = [_uncached({"content": "x", **node}, monkeypatch) for node in nodes]
    for _ in range(2):
        assert [structured_content_to_html({"content": "x", **node}) for node in nodes] == expected
    assert len(yr._ATTRS_CACHE) == 2


def test_attribute_escape_memo_matches_html_escape() -> None:
    for value in ['a"b', "<x>", "a&b", "plain", "'q'", ""]:
        assert yr._escape_attr(value) == escape(value, quote=True)
        assert yr._escape_attr(value) == escape(value, quote=True)  # cached


def test_control_character_search_matches_the_per_character_check() -> None:
    every_char = "".join(map(chr, range(0x110000)))
    assert yr._CONTROL_CHAR_RE.findall(every_char) == [c for c in every_char if ord(c) < 0x20]


@pytest.mark.parametrize(
    ("text", "html"),
    [
        ("", ""),
        ("plain", "plain"),
        ("a\r\nb\rc\nd", "a<br>b<br>c<br>d"),
        ("\r\n\r\n", "<br><br>"),
        ("<a>\n&", "&lt;a&gt;<br>&amp;"),
    ],
)
def test_text_to_html_line_breaks(text: str, html: str) -> None:
    assert yr._text_to_html(text) == html


def test_collect_style_without_style_keys_is_empty_and_keeps_a_seed() -> None:
    assert yr._collect_style({"tag": "span", "title": "t"}) == ""
    assert yr._collect_style({"tag": "span", "style": "not a dict"}) == ""
    assert yr._collect_style({"tag": "img"}, seed={"width": "2em"}) == 'style="width: 2em"'
    assert yr._collect_style({"tag": "span", "style": {}}) == ""


def _fixture_glossaries() -> list[tuple[str, list[Any]]]:
    """Every term row's glossary in the checked-in real-dictionary fixtures."""
    found: list[tuple[str, list[Any]]] = []

    def walk(value: Any, where: str) -> None:
        if isinstance(value, dict):
            for item in value.values():
                walk(item, where)
        elif isinstance(value, list):
            if len(value) >= 6 and isinstance(value[0], str) and isinstance(value[5], list):
                found.append((where, value[5]))
                return
            for item in value:
                walk(item, where)

    for path in sorted(_FIXTURES.glob("*/wty_row*.json")) + sorted(_FIXTURES.glob("dictionary/*.json")):
        walk(json.loads(path.read_text(encoding="utf-8")), path.parent.name)
    return found


def test_memo_matches_uncached_over_real_dictionary_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    glossaries = _fixture_glossaries()
    assert len(glossaries) > 900

    def render_all() -> list[str]:
        return [render_glossary_entry(glossary, dict_id="d", media_collector=set()) for _, glossary in glossaries]

    with monkeypatch.context() as patch:
        patch.setattr(yr, "_render_attrs", yr._render_attrs_uncached)
        expected = render_all()
    assert yr._ATTRS_CACHE == {}
    assert render_all() == expected  # cold
    assert yr._ATTRS_CACHE  # the real rows do hit the memo
    assert render_all() == expected  # warm
