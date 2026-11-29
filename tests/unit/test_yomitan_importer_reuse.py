"""A term bank's row reuses the encoded bytes of an identical glossary only when exact.

``_render_bank`` remembers the last few distinct glossaries of a run of rows
sharing column 7 and reuses one's encoded row when ``==`` and the ``marshal``
bytes agree. Every test compares the whole bank result with a render of every
row from scratch.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from anki_miner.services.dictionary.importers import yomitan_importer as yi
from anki_miner.services.dictionary.storage import ContentCodec, build_content_dict
from anki_miner.services.dictionary.yomitan_renderer import render_glossary_entry

_BANK = Path("term_bank_1.json")
_CONTENT_DICT = build_content_dict(['<li class="gloss-item"><div class="gloss-content">a sample row</div></li>'])


def _sc(node: Any) -> dict[str, Any]:
    return {"type": "structured-content", "content": node}


def _row(term: str, glossary: Any, *, sequence: Any = 1, tags: str = "") -> list[Any]:
    return [term, "", tags, "", 0, glossary, sequence, ""]


def _bank(entries: list[Any], monkeypatch: pytest.MonkeyPatch, *, window: int | None = None) -> yi._BankResult:
    with monkeypatch.context() as patch:
        patch.setattr(yi, "_read_bank", lambda _path: entries)
        if window is not None:
            patch.setattr(yi, "_REUSE_WINDOW", window)
        return yi._render_bank(_BANK, sequenced=True, dict_id="d", content_dict=_CONTENT_DICT)


def _counted_renders(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []

    def counting(*args: Any, **kwargs: Any) -> str:
        calls.append(1)
        return render_glossary_entry(*args, **kwargs)

    monkeypatch.setattr(yi, "render_glossary_entry", counting)
    return calls


def _assert_same_as_no_reuse(entries: list[Any], monkeypatch: pytest.MonkeyPatch) -> yi._BankResult:
    """The bank with reuse equals the bank with no window and a per-row reference render."""
    reused = _bank(entries, monkeypatch)
    fresh = _bank(entries, monkeypatch, window=0)
    assert reused == fresh
    codec = ContentCodec(_CONTENT_DICT)
    reference = []
    for entry in entries:
        if not yi.is_valid_term_bank_entry(entry):
            continue
        glossary = entry[5] if isinstance(entry[5], list) else [entry[5]]
        content = render_glossary_entry(glossary, definition_tags=yi._definition_tags(entry), dict_id="d")
        if yi._has_rendered_glossary_content(content):
            reference.append(codec.encode(content))
    assert [row.content for row in reused.rows] == reference
    return reused


def test_repeated_glossary_renders_once(monkeypatch: pytest.MonkeyPatch) -> None:
    glossary = [_sc({"tag": "span", "content": "to eat"})]
    entries = [_row("食べる", glossary), _row("喰べる", json.loads(json.dumps(glossary))), _row("たべる", glossary)]
    calls = _counted_renders(monkeypatch)
    result = _bank(entries, monkeypatch)
    assert len(calls) == 1
    assert len({row.content for row in result.rows}) == 1
    _assert_same_as_no_reuse(entries, monkeypatch)


def test_true_and_one_are_not_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    as_bool = [_sc({"tag": "span", "fontSize": True, "content": "x"})]
    as_int = [_sc({"tag": "span", "fontSize": 1, "content": "x"})]
    assert as_bool == as_int  # what ``==`` alone would have reused
    result = _assert_same_as_no_reuse([_row("a", as_bool), _row("b", as_int)], monkeypatch)
    assert result.rows[0].content != result.rows[1].content


def test_one_point_zero_and_one_are_not_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    as_float = [_sc({"tag": "td", "colSpan": 1.0, "style": {"marginTop": 1.0}, "content": "x"})]
    as_int = [_sc({"tag": "td", "colSpan": 1, "style": {"marginTop": 1}, "content": "x"})]
    calls = _counted_renders(monkeypatch)
    _bank([_row("a", as_float), _row("b", as_int)], monkeypatch)
    assert len(calls) == 2
    _assert_same_as_no_reuse([_row("a", as_float), _row("b", as_int)], monkeypatch)


def test_reordered_dict_is_not_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    bold_first = [_sc({"tag": "span", "style": {"fontWeight": "bold", "fontStyle": "italic"}, "content": "x"})]
    italic_first = [_sc({"tag": "span", "style": {"fontStyle": "italic", "fontWeight": "bold"}, "content": "x"})]
    assert bold_first == italic_first
    result = _assert_same_as_no_reuse([_row("a", bold_first), _row("b", italic_first)], monkeypatch)
    assert result.rows[0].content != result.rows[1].content


def test_forms_tag_difference_is_not_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    glossary = ["食べる", "喰べる"]
    entries = [_row("a", glossary, tags="forms"), _row("b", glossary), _row("c", glossary, tags="n forms")]
    calls = _counted_renders(monkeypatch)
    result = _bank(entries, monkeypatch)
    assert len(calls) == 2  # "c" reuses "a": same glossary, both carry "forms"
    assert result.rows[0].content == result.rows[2].content != result.rows[1].content
    _assert_same_as_no_reuse(entries, monkeypatch)


def test_lone_surrogates(monkeypatch: pytest.MonkeyPatch) -> None:
    glossary = json.loads('["broken \\ud800 text", {"type": "text", "text": "\\udfff"}]')
    entries = [_row("a", glossary), _row("b", json.loads(json.dumps(glossary))), _row("c", ["\ud800"])]
    _assert_same_as_no_reuse(entries, monkeypatch)


def test_the_same_list_object_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    glossary = [_sc({"tag": "b", "content": "same object"})]
    entries = [_row("a", glossary), _row("b", glossary)]
    calls = _counted_renders(monkeypatch)
    _bank(entries, monkeypatch)
    assert len(calls) == 1
    _assert_same_as_no_reuse(entries, monkeypatch)


def test_a_run_longer_than_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    distinct = [[f"sense {i}"] for i in range(yi._REUSE_WINDOW + 3)]
    # The first glossary comes back after it left the window, the last while still in it.
    entries = [_row(f"t{i}", glossary) for i, glossary in enumerate(distinct)]
    entries += [_row("again-first", list(distinct[0])), _row("again-last", list(distinct[-1]))]
    calls = _counted_renders(monkeypatch)
    _bank(entries, monkeypatch)
    assert len(calls) == len(distinct) + 1
    _assert_same_as_no_reuse(entries, monkeypatch)


def test_a_new_sequence_starts_a_new_run(monkeypatch: pytest.MonkeyPatch) -> None:
    glossary = ["shared"]
    entries = [_row("a", glossary, sequence=1), _row("b", glossary, sequence=2), _row("c", glossary, sequence=2)]
    calls = _counted_renders(monkeypatch)
    _bank(entries, monkeypatch)
    assert len(calls) == 2
    _assert_same_as_no_reuse(entries, monkeypatch)


def test_rows_without_a_sequence_column_group_together(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = [["a", "", "", "", 0, ["same"]], ["b", "", "", "", 0, ["same"]]]
    calls = _counted_renders(monkeypatch)
    _bank(entries, monkeypatch)
    assert len(calls) == 1
    _assert_same_as_no_reuse(entries, monkeypatch)


def test_empty_glossary_verdict_is_reused_per_row(monkeypatch: pytest.MonkeyPatch) -> None:
    empty = [_sc({"tag": "span", "content": ""})]
    entries = [_row("a", empty), ["bad"], _row("b", json.loads(json.dumps(empty))), _row("c", ["kept"])]
    result = _assert_same_as_no_reuse(entries, monkeypatch)
    assert result.skipped["empty_glossary"] == 2
    assert result.skip_examples == ["term_bank_1.json#0", "term_bank_1.json#1", "term_bank_1.json#2"]
    assert len(result.rows) == 1


def test_reused_rows_keep_their_media(monkeypatch: pytest.MonkeyPatch) -> None:
    glossary = [_sc({"tag": "img", "path": "img/a.png"})]
    entries = [_row("a", glossary), _row("b", json.loads(json.dumps(glossary)))]
    result = _assert_same_as_no_reuse(entries, monkeypatch)
    assert result.media_paths == {"img/a.png"}
    assert len(result.rows) == 2


def test_nesting_past_marshal_depth_renders_each_row(monkeypatch: pytest.MonkeyPatch) -> None:
    def deep() -> list[Any]:
        node: Any = "leaf"
        for _ in range(2100):
            node = [node]
        return [_sc({"tag": "span", "content": ["text", node]})]

    entries = [_row("a", deep()), _row("b", deep())]
    calls = _counted_renders(monkeypatch)
    _bank(entries, monkeypatch)
    assert len(calls) == 2
    _assert_same_as_no_reuse(entries, monkeypatch)


def test_empty_bank(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _assert_same_as_no_reuse([], monkeypatch)
    assert result.rows == [] and result.entry_count == 0
