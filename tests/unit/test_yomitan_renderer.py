"""Tests for Yomitan structured-content HTML renderer."""

import re

import pytest

from anki_miner.services.dictionary.yomitan_renderer import (
    DICT_MEDIA_CLASS,
    dict_media_filename,
    dict_media_safe_basename,
    render_glossary_entry,
    structured_content_to_html,
)


class TestStructuredContentToHtml:
    def test_plain_string(self):
        assert structured_content_to_html("hello") == "hello"

    def test_html_escapes_plain_string(self):
        assert structured_content_to_html("<script>") == "&lt;script&gt;"

    def test_list_of_strings(self):
        assert structured_content_to_html(["a", "b"]) == "ab"

    def test_simple_element(self):
        node = {"tag": "div", "content": "x"}
        assert structured_content_to_html(node) == '<div class="gloss-sc-div">x</div>'

    def test_nested_element(self):
        node = {
            "tag": "ul",
            "content": [
                {"tag": "li", "content": "first"},
                {"tag": "li", "content": "second"},
            ],
        }
        assert structured_content_to_html(node) == (
            '<ul class="gloss-sc-ul"><li class="gloss-sc-li">first</li><li class="gloss-sc-li">second</li></ul>'
        )

    def test_unknown_tag_falls_back_to_span(self):
        node = {"tag": "marquee", "content": "x"}
        assert structured_content_to_html(node) == '<span class="gloss-sc-span">x</span>'

    def test_self_closing_br(self):
        node = {"tag": "br"}
        assert structured_content_to_html(node) == '<br class="gloss-sc-br">'

    def test_anchor_uses_href(self):
        node = {"tag": "a", "href": "https://example.com", "content": "link"}
        assert structured_content_to_html(node) == ('<a class="gloss-sc-a" href="https://example.com">link</a>')

    def test_structured_content_wrapper_unwraps(self):
        node = {"type": "structured-content", "content": {"tag": "div", "content": "x"}}
        assert structured_content_to_html(node) == '<div class="gloss-sc-div">x</div>'


class TestGlossScClassOnEveryElement:
    """Every emitted element must carry a `gloss-sc-<tag>` hook so card
    templates can target Yomitan markup without runtime walks. Unknown tags
    fold to <span> and pick up `gloss-sc-span` from the fallback path."""

    @pytest.mark.parametrize(
        "tag",
        ["ul", "ol", "li", "table", "tbody", "tr", "td", "div", "span", "details", "summary"],
    )
    def test_class_present_on_block_and_table_tags(self, tag: str):
        # `td` needs a `tr`/`tbody`/`table` ancestor in real markup, but the
        # renderer doesn't enforce structural rules — we just check the class.
        node = {"tag": tag, "content": "x"}
        assert f'class="gloss-sc-{tag}"' in structured_content_to_html(node)

    def test_class_present_on_br_void(self):
        # `<br>` is void so no closing tag — but the class still rides along.
        node = {"tag": "br"}
        assert structured_content_to_html(node) == '<br class="gloss-sc-br">'

    def test_unknown_tag_class_is_gloss_sc_span(self):
        node = {"tag": "blink", "content": "x"}
        out = structured_content_to_html(node)
        assert out.startswith('<span class="gloss-sc-span"')


class TestAllowedTagsExpanded:
    """Regression: missing tags previously collapsed to <span>, breaking
    furigana, definition lists, and headings."""

    def test_ruby_preserved(self):
        node = {
            "tag": "ruby",
            "content": [
                "子",
                {"tag": "rt", "content": "こ"},
                "供",
                {"tag": "rt", "content": "ども"},
            ],
        }
        out = structured_content_to_html(node)
        assert out.startswith('<ruby class="gloss-sc-ruby">')
        assert '<rt class="gloss-sc-rt">こ</rt>' in out
        assert '<rt class="gloss-sc-rt">ども</rt>' in out
        assert out.endswith("</ruby>")

    def test_rp_and_rb_preserved(self):
        node = {
            "tag": "ruby",
            "content": [
                {"tag": "rb", "content": "子"},
                {"tag": "rp", "content": "("},
                {"tag": "rt", "content": "こ"},
                {"tag": "rp", "content": ")"},
            ],
        }
        out = structured_content_to_html(node)
        assert '<rb class="gloss-sc-rb">子</rb>' in out
        assert '<rp class="gloss-sc-rp">(</rp>' in out
        assert '<rt class="gloss-sc-rt">こ</rt>' in out

    def test_dl_dt_dd_preserved(self):
        node = {
            "tag": "dl",
            "content": [
                {"tag": "dt", "content": "forms"},
                {"tag": "dd", "content": "子たち"},
                {"tag": "dd", "content": "子達"},
            ],
        }
        out = structured_content_to_html(node)
        assert '<dl class="gloss-sc-dl">' in out
        assert '<dt class="gloss-sc-dt">forms</dt>' in out
        assert '<dd class="gloss-sc-dd">子たち</dd>' in out

    def test_table_sections_preserved(self):
        node = {
            "tag": "table",
            "content": [
                {
                    "tag": "thead",
                    "content": {"tag": "tr", "content": {"tag": "th", "content": "h"}},
                },
                {
                    "tag": "tbody",
                    "content": {"tag": "tr", "content": {"tag": "td", "content": "b"}},
                },
            ],
        }
        out = structured_content_to_html(node)
        assert '<thead class="gloss-sc-thead">' in out
        assert '<tbody class="gloss-sc-tbody">' in out

    def test_details_summary_preserved(self):
        node = {
            "tag": "details",
            "content": [
                {"tag": "summary", "content": "more"},
                "body",
            ],
        }
        assert structured_content_to_html(node) == (
            '<details class="gloss-sc-details"><summary class="gloss-sc-summary">more</summary>body</details>'
        )

    def test_headings_preserved(self):
        for level in range(1, 7):
            tag = f"h{level}"
            node = {"tag": tag, "content": "x"}
            assert structured_content_to_html(node) == f'<{tag} class="gloss-sc-{tag}">x</{tag}>'

    def test_paragraph_preserved(self):
        assert structured_content_to_html({"tag": "p", "content": "x"}) == '<p class="gloss-sc-p">x</p>'


class TestStylePassthrough:
    """Regression: Yomitan inline style was dropped entirely. Monolingual JP
    dicts depend on style for sense markers, tag superscripts, colored heads."""

    def test_nested_style_emitted(self):
        node = {"tag": "span", "style": {"fontSize": "1.2em", "color": "#0a0"}, "content": "x"}
        out = structured_content_to_html(node)
        assert "font-size: 1.2em" in out
        assert "color: #0a0" in out
        assert out.startswith("<span ")

    def test_top_level_shortcut_emitted(self):
        node = {"tag": "span", "fontSize": "0.8em", "verticalAlign": "super", "content": "noun"}
        out = structured_content_to_html(node)
        assert "font-size: 0.8em" in out
        assert "vertical-align: super" in out

    def test_disallowed_style_prop_dropped(self):
        node = {"tag": "span", "style": {"position": "absolute"}, "content": "x"}
        assert "position" not in structured_content_to_html(node)

    def test_style_value_url_blocked(self):
        node = {"tag": "div", "style": {"background": "url(http://evil/x.png)"}, "content": "x"}
        out = structured_content_to_html(node)
        assert "url" not in out.lower()
        assert "evil" not in out

    def test_style_value_expression_blocked(self):
        node = {"tag": "div", "style": {"color": "expression(alert(1))"}, "content": "x"}
        out = structured_content_to_html(node)
        assert "expression" not in out.lower()

    def test_style_value_quote_blocked(self):
        node = {"tag": "div", "style": {"color": 'red"; background:url(x);"'}, "content": "x"}
        out = structured_content_to_html(node)
        assert "background:url" not in out.replace(" ", "")

    def test_style_value_javascript_blocked(self):
        node = {"tag": "div", "style": {"color": "javascript:alert(1)"}, "content": "x"}
        out = structured_content_to_html(node)
        assert "javascript:" not in out.lower()

    def test_style_numeric_value_accepted(self):
        node = {"tag": "div", "style": {"fontWeight": 700}, "content": "x"}
        out = structured_content_to_html(node)
        assert "font-weight: 700" in out

    # OVH-063 regression: CSS image-load functions bypass the url() guard.
    @pytest.mark.parametrize(
        "value",
        [
            "image-set(https://evil/beacon.png 1x)",
            "-webkit-image-set(https://evil/x.png 1x)",
            "image(https://evil/x.png)",
            "cross-fade(https://evil/a.png, https://evil/b.png, 50%)",
            "src(https://evil/x.css)",
            # With whitespace before the paren — the tolerance the spec requires.
            "image-set  (https://evil/x.png 1x)",
            # F9: vendor/Houdini image + paint sources also blocked.
            "-moz-image-rect(url(https://evil/x.png), 0, 0, 0, 0)",
            "element(#evil)",
            "-moz-element(#evil)",
            "paint(evilWorklet)",
        ],
    )
    def test_style_image_load_functions_blocked(self, value):
        node = {"tag": "div", "style": {"background": value}, "content": "x"}
        out = structured_content_to_html(node)
        assert "evil" not in out
        assert "style=" not in out

    @pytest.mark.parametrize(
        "prop,value",
        [
            # Plain keyword/color values must not be blocked.
            ("background", "#fff"),
            ("color", "rgb(10, 20, 30)"),
            ("color", "rgba(10, 20, 30, 0.5)"),
            ("color", "hsl(120, 50%, 50%)"),
            ("color", "hsla(120, 50%, 50%, 0.8)"),
            # calc() on an allowed property (fontSize is in the whitelist).
            ("fontSize", "calc(1em + 2px)"),
            # var() is a CSS custom-property reference — must not be blocked.
            ("color", "var(--accent)"),
            # % on an allowed property (borderRadius supports it).
            ("borderRadius", "50%"),
        ],
    )
    def test_style_benign_color_and_function_values_pass(self, prop, value):
        node = {"tag": "div", "style": {prop: value}, "content": "x"}
        out = structured_content_to_html(node)
        # The value should survive into the style attribute.
        assert "style=" in out

    def test_style_block_non_dict_ignored(self):
        node = {"tag": "div", "style": "color: red", "content": "x"}
        # We only accept dict styles to keep the value scrubber simple.
        out = structured_content_to_html(node)
        assert "style=" not in out


class TestDataAttributes:
    """Yomitan SC `data: {k: v}` must emit HTML `data-sc-*` attrs (not class
    fragments) so dictionary-supplied CSS hooks work as documented. The `sc-`
    prefix matches Yomitan's own DOM, so published snippets like
    `[data-sc-content|="example-sentence"]` apply verbatim."""

    def test_data_emits_data_attr(self):
        node = {"tag": "span", "content": "x", "data": {"content": "definition"}}
        out = structured_content_to_html(node)
        assert 'data-sc-content="definition"' in out

    def test_data_camel_key_kebabed(self):
        node = {"tag": "span", "content": "x", "data": {"sectionName": "pos"}}
        out = structured_content_to_html(node)
        assert 'data-sc-section-name="pos"' in out

    def test_data_value_with_whitespace_preserved(self):
        node = {"tag": "span", "content": "x", "data": {"key": "two words"}}
        out = structured_content_to_html(node)
        assert 'data-sc-key="two words"' in out

    def test_data_non_string_value_skipped(self):
        node = {"tag": "span", "content": "x", "data": {"key": ["list"]}}
        out = structured_content_to_html(node)
        assert "data-sc-" not in out
        assert out == '<span class="gloss-sc-span">x</span>'

    def test_data_value_quote_escaped(self):
        node = {"tag": "span", "content": "x", "data": {"k": 'a"b'}}
        out = structured_content_to_html(node)
        assert 'data-sc-k="a&quot;b"' in out

    def test_data_invalid_key_dropped(self):
        node = {"tag": "span", "content": "x", "data": {"-bad": "v", "good": "v"}}
        out = structured_content_to_html(node)
        assert "data-sc--bad" not in out
        assert 'data-sc-good="v"' in out

    @pytest.mark.parametrize(
        ("key", "attribute"),
        [
            ("使い分け", "data-sc使い分け"),
            ("補足ロゴ", "data-sc補足ロゴ"),
            # Yomitan sets dataset["sc" + key]; only an ASCII capital gets a hyphen.
            ("用例囲みG", "data-sc用例囲み-g"),
        ],
    )
    def test_data_japanese_key_named_as_in_yomitan(self, key, attribute):
        node = {"tag": "span", "content": "x", "data": {key: "v"}}
        assert structured_content_to_html(node) == f'<span class="gloss-sc-span" {attribute}="v">x</span>'

    @pytest.mark.parametrize("key", ["分 け", "分\u3000け", "分=け", "分>け", '分"け', "分/け"])
    def test_data_japanese_key_with_unsafe_character_dropped(self, key):
        node = {"tag": "span", "content": "x", "data": {key: "v"}}
        assert structured_content_to_html(node) == '<span class="gloss-sc-span">x</span>'

    def test_jitendex_example_sentence_hook_verbatim(self):
        # The exact attribute the Jitendex "custom styles" wiki CSS targets.
        node = {"tag": "div", "content": "例文", "data": {"content": "example-sentence"}}
        out = structured_content_to_html(node)
        assert 'data-sc-content="example-sentence"' in out


class TestLangAttribute:
    def test_lang_emitted(self):
        node = {"tag": "span", "content": "x", "lang": "ja"}
        assert structured_content_to_html(node) == '<span class="gloss-sc-span" lang="ja">x</span>'

    def test_lang_with_region(self):
        node = {"tag": "span", "content": "x", "lang": "ja-JP"}
        assert 'lang="ja-JP"' in structured_content_to_html(node)

    def test_lang_invalid_dropped(self):
        node = {"tag": "span", "content": "x", "lang": "ja; injected"}
        assert "lang=" not in structured_content_to_html(node)


class TestRenderGlossaryEntry:
    """One term-bank row renders as one outer glossary item."""

    def test_plain_string_glossary_nests_members_in_one_outer_item(self):
        html = render_glossary_entry(["to eat", "to consume"])
        assert html == (
            '<li class="gloss-item"><div class="gloss-content">'
            '<ul class="gloss-sc-ul" style="list-style-type: circle">'
            '<li class="gloss-sc-li">to eat</li>'
            '<li class="gloss-sc-li">to consume</li></ul></div></li>'
        )

    def test_nested_members_match_structured_content_list_style(self):
        """Synthesized members list looks like a source-authored one on the card.

        The structured-content path emits `style="list-style-type: circle"` from
        the dictionary's own node; a members list we build ourselves has to match,
        or one card shows circle bullets for its senses and disc for its forms.
        """
        html = render_glossary_entry(["捩れる", "捻れる"], definition_tags=["forms"])
        assert 'style="list-style-type: circle"' in html

    def test_plain_string_html_escaped_inside_li(self):
        html = render_glossary_entry(["<x>"])
        assert html == ('<li class="gloss-item"><div class="gloss-content">&lt;x&gt;</div></li>')

    def test_no_outer_wrapper(self):
        html = render_glossary_entry(["x", "y"])
        # No dictionary-level <ul>/<ol> or tag-list. The only list is the nested
        # member list inside one row-level gloss-item.
        assert not html.startswith("<ul")
        assert not html.startswith("<ol")
        assert "tag-list" not in html
        assert html.count('<li class="gloss-item"') == 1
        assert html.count('<li class="gloss-sc-li">') == 2

    def test_no_inline_style_on_items(self):
        html = render_glossary_entry(["x"])
        assert "style=" not in html

    def test_empty_glossary_returns_empty(self):
        assert render_glossary_entry([]) == ""

    def test_structured_content_wrapped_in_li(self):
        html = render_glossary_entry(
            [
                {"tag": "div", "content": [{"tag": "b", "content": "bold"}, " then plain"]},
            ]
        )
        assert html.startswith('<li class="gloss-item"><div class="gloss-content">')
        assert html.endswith("</div></li>")
        assert '<div class="gloss-sc-div">' in html
        assert '<b class="gloss-sc-b">bold</b>' in html

    def test_mixed_string_and_structured(self):
        html = render_glossary_entry(
            [
                "plain text",
                {"tag": "div", "content": "x"},
            ]
        )
        assert html.count('<li class="gloss-item"') == 1
        assert html.count('<li class="gloss-sc-li">') == 2
        assert '<li class="gloss-sc-li">plain text</li>' in html
        assert '<li class="gloss-sc-li"><div class="gloss-sc-div">x</div></li>' in html

    def test_flat_forms_row_marks_outer_item_and_nests_members(self):
        html = render_glossary_entry(
            ["捩れる", "捻れる", "拗れる", "捻じれる", "捩じれる"],
            definition_tags=["forms"],
        )

        assert html.startswith('<li class="gloss-item" data-sc-content="forms">')
        assert html.count('<li class="gloss-item"') == 1
        assert html.count('<li class="gloss-sc-li">') == 5

    def test_forms_table_marks_outer_item_and_preserves_source_marker(self):
        forms_table = {
            "type": "structured-content",
            "content": {
                "tag": "table",
                "data": {"content": "formsTable"},
                "content": {"tag": "tbody", "content": []},
            },
        }

        html = render_glossary_entry([forms_table], definition_tags=["forms"])

        assert html.startswith('<li class="gloss-item" data-sc-content="forms">')
        assert html.count('<li class="gloss-item"') == 1
        assert '<table class="gloss-sc-table" data-sc-content="formsTable">' in html

    def test_plain_string_newlines_become_br(self):
        # Issue #28: plain-text monolingual dicts use \n between sub-senses.
        # Anki collapses literal newlines; <br> is needed for visual line breaks.
        html = render_glossary_entry(["① a\n② b\n③ c"])
        assert html == ('<li class="gloss-item"><div class="gloss-content">① a<br>② b<br>③ c</div></li>')

    def test_plain_string_crlf_normalized(self):
        # Windows-authored dictionaries may use CRLF or bare CR; render same as LF.
        html = render_glossary_entry(["a\r\nb\rc"])
        assert html == ('<li class="gloss-item"><div class="gloss-content">a<br>b<br>c</div></li>')


class TestSecurityHardening:
    def test_javascript_href_dropped(self):
        node = {"tag": "a", "href": "javascript:alert(1)", "content": "x"}
        result = structured_content_to_html(node)
        assert "javascript:" not in result.lower()
        assert "alert" not in result.lower()
        assert result == '<a class="gloss-sc-a">x</a>'

    def test_data_uri_href_dropped(self):
        node = {"tag": "a", "href": "data:text/html,<script>alert(1)</script>", "content": "x"}
        result = structured_content_to_html(node)
        assert "data:" not in result.lower()
        assert "<script" not in result

    def test_data_uri_img_path_dropped(self):
        node = {"tag": "img", "path": "data:image/png,abc"}
        result = structured_content_to_html(node)
        assert "data:" not in result.lower()
        # No envelope when src can't resolve — bare <img> only.
        assert result == "<img>"

    def test_protocol_relative_url_dropped(self):
        node = {"tag": "a", "href": "//evil.example.com/x", "content": "x"}
        result = structured_content_to_html(node)
        assert "evil.example.com" not in result

    def test_relative_url_preserved(self):
        node = {"tag": "a", "href": "page.html#section", "content": "x"}
        assert structured_content_to_html(node) == ('<a class="gloss-sc-a" href="page.html#section">x</a>')

    def test_https_url_preserved(self):
        node = {"tag": "a", "href": "https://example.com/x", "content": "x"}
        assert structured_content_to_html(node) == ('<a class="gloss-sc-a" href="https://example.com/x">x</a>')

    def test_attribute_break_in_href_escaped(self):
        node = {"tag": "a", "href": 'https://example.com/" onclick="alert(1)', "content": "x"}
        result = structured_content_to_html(node)
        assert 'onclick="alert(1)"' not in result
        assert "&quot;" in result

    def test_non_dict_node_returns_empty(self):
        assert structured_content_to_html(None) == ""
        assert structured_content_to_html(42) == ""
        assert structured_content_to_html(b"bytes") == ""

    def test_script_tag_falls_back_to_span(self):
        node = {"tag": "script", "content": "alert(1)"}
        assert structured_content_to_html(node) == '<span class="gloss-sc-span">alert(1)</span>'

    def test_vbscript_in_style_blocked(self):
        node = {"tag": "div", "style": {"color": "vbscript:msgbox(1)"}, "content": "x"}
        out = structured_content_to_html(node)
        assert "vbscript:" not in out.lower()
        assert "msgbox" not in out.lower()

    def test_data_uri_in_style_blocked(self):
        node = {"tag": "div", "style": {"background": "data:text/css,body{x:y}"}, "content": "x"}
        out = structured_content_to_html(node)
        assert "data:" not in out.lower()

    def test_style_value_length_cap(self):
        node = {"tag": "div", "style": {"color": "red" + "a" * 300}, "content": "x"}
        out = structured_content_to_html(node)
        assert "style=" not in out

    def test_href_dropped_on_non_anchor_tag(self):
        # _render_attrs only emits href when tag == "a"; verify span/div ignored.
        node = {"tag": "span", "href": "https://example.com", "content": "x"}
        assert structured_content_to_html(node) == '<span class="gloss-sc-span">x</span>'

    def test_src_dropped_on_non_img_tag(self):
        node = {"tag": "div", "path": "img/x.png", "content": "x"}
        assert structured_content_to_html(node) == '<div class="gloss-sc-div">x</div>'


class TestPerTagAttributes:
    """Yomitan spec allows colspan/rowspan/open/title/alt/width/height; these
    were silently dropped before and broke conjugation-table layout."""

    def test_colspan_rowspan_on_td(self):
        node = {"tag": "td", "colSpan": 2, "rowSpan": 3, "content": "x"}
        out = structured_content_to_html(node)
        assert 'colspan="2"' in out
        assert 'rowspan="3"' in out

    def test_colspan_rowspan_on_th(self):
        node = {"tag": "th", "colSpan": 2, "content": "h"}
        assert 'colspan="2"' in structured_content_to_html(node)

    def test_colspan_rejected_on_non_table_cell(self):
        node = {"tag": "div", "colSpan": 2, "content": "x"}
        assert "colspan" not in structured_content_to_html(node).lower()

    def test_colspan_string_int_accepted(self):
        node = {"tag": "td", "colSpan": "4", "content": "x"}
        assert 'colspan="4"' in structured_content_to_html(node)

    def test_colspan_rejects_zero_and_negative(self):
        for bad in (0, -1, "abc"):
            node = {"tag": "td", "colSpan": bad, "content": "x"}
            assert "colspan" not in structured_content_to_html(node).lower()

    def test_colspan_caps_huge_value(self):
        node = {"tag": "td", "colSpan": 99999, "content": "x"}
        assert "colspan" not in structured_content_to_html(node).lower()

    def test_open_on_details(self):
        node = {"tag": "details", "open": True, "content": [{"tag": "summary", "content": "s"}]}
        out = structured_content_to_html(node)
        assert " open>" in out

    def test_open_falsy_dropped(self):
        node = {"tag": "details", "open": False, "content": "x"}
        assert " open" not in structured_content_to_html(node)

    def test_img_alt_width_height(self):
        node = {
            "tag": "img",
            "path": "https://example.com/x.png",
            "alt": "diagram",
            "width": 100,
            "height": 50,
        }
        out = structured_content_to_html(node)
        assert 'alt="diagram"' in out
        # Size is emitted as unit-carrying inline CSS (default unit px), not as
        # bare presentational attrs the card stylesheet would override (#68).
        assert "width: 100px" in out
        assert "height: 50px" in out
        assert 'width="100"' not in out
        assert 'height="50"' not in out

    def test_img_alt_quote_escaped(self):
        node = {"tag": "img", "path": "https://example.com/x.png", "alt": 'a"b'}
        out = structured_content_to_html(node)
        assert 'alt="a&quot;b"' in out

    def test_title_on_common_tags(self):
        for tag in ("div", "span", "a", "details"):
            node = {"tag": tag, "title": "hint", "content": "x"}
            assert 'title="hint"' in structured_content_to_html(node)

    def test_title_on_img(self):
        node = {"tag": "img", "path": "https://example.com/x.png", "title": "hint"}
        assert 'title="hint"' in structured_content_to_html(node)

    def test_title_control_chars_dropped(self):
        node = {"tag": "div", "title": "a\x00b", "content": "x"}
        assert "title=" not in structured_content_to_html(node)


class TestImgEnvelope:
    """`<img>` SC nodes are rendered into a
    `<a class="gloss-image-link" data-path="…"><span class="gloss-image-container">
    <img class="gloss-image …" src="…"></span></a>` envelope so card templates
    can layer captions/lightbox affordances over the bitmap. The
    `anki-miner-dict-media` marker still rides on the inner `<img>` so
    AnkiService._DICT_MEDIA_IMG_RE picks dict-internal assets up for upload."""

    def test_dict_internal_img_wrapped_in_envelope(self):
        node = {"tag": "img", "path": "svg/accent.svg"}
        out = structured_content_to_html(node, dict_id="d1")
        assert out == (
            '<a class="gloss-image-link" data-path="svg/accent.svg" '
            'data-appearance="auto" data-image-rendering="auto" data-background="true">'
            '<span class="gloss-image-container">'
            '<img class="gloss-image anki-miner-dict-media" src="d1__svg_accent.svg">'
            '<span class="gloss-image-background" style="--image: url(&quot;d1__svg_accent.svg&quot;)"></span>'
            "</span></a>"
        )

    def test_http_img_wrapped_in_envelope_without_dict_media_class(self):
        node = {"tag": "img", "path": "https://example.com/x.png"}
        out = structured_content_to_html(node)
        assert out == (
            '<a class="gloss-image-link" data-path="https://example.com/x.png" '
            'data-appearance="auto" data-image-rendering="auto" data-background="true">'
            '<span class="gloss-image-container">'
            '<img class="gloss-image" src="https://example.com/x.png">'
            '<span class="gloss-image-background" '
            'style="--image: url(&quot;https://example.com/x.png&quot;)"></span>'
            "</span></a>"
        )
        assert DICT_MEDIA_CLASS not in out

    def test_dict_internal_img_class_merges_dict_media_marker(self):
        """When the inner <img> needs both `gloss-image` and `anki-miner-dict-media`,
        they must appear space-joined in a single class attribute (not two
        separate `class=` attrs)."""
        node = {"tag": "img", "path": "svg/x.svg"}
        out = structured_content_to_html(node, dict_id="d")
        # Exactly one class= on the inner img; both names present, space-joined.
        # The envelope has two other class= attrs (link + container) — we want
        # to find the img's class specifically.
        assert 'class="gloss-image anki-miner-dict-media"' in out
        assert 'class="anki-miner-dict-media gloss-image"' not in out

    def test_img_envelope_keeps_passthrough_attrs_on_inner_img(self):
        node = {
            "tag": "img",
            "path": "https://example.com/x.png",
            "alt": "diagram",
            "title": "hint",
            "width": 100,
            "height": 50,
        }
        out = structured_content_to_html(node)
        assert 'alt="diagram"' in out
        assert 'title="hint"' in out
        assert "width: 100px" in out
        assert "height: 50px" in out
        # These belong on the inner <img>, not the outer envelope.
        link_open, _, rest = out.partition(">")
        assert "alt=" not in link_open
        assert "title=" not in link_open
        assert "style=" not in link_open

    def test_img_data_path_is_html_escaped(self):
        node = {"tag": "img", "path": 'a"b/c.png'}
        # `"` makes the safe-basename validator reject (no traversal but the
        # quote is fine for safe_basename) — actually quotes are allowed by
        # `dict_media_safe_basename` since it only blocks empty/dot/dotdot.
        # The escaping check matters: data-path must escape the quote.
        out = structured_content_to_html(node, dict_id="d")
        assert 'data-path="a&quot;b/c.png"' in out

    def test_img_without_resolvable_src_emits_bare_img(self):
        # No dict_id + relative path = no src → no envelope.
        node = {"tag": "img", "path": "svg/x.svg"}
        out = structured_content_to_html(node)
        assert out == "<img>"

    def test_img_without_resolvable_src_keeps_passthrough_attrs(self):
        # Without a resolvable src we still pass alt/title/width/height to keep
        # accessibility info even on the broken-image fallback.
        node = {"tag": "img", "path": "data:malicious", "alt": "alt text"}
        out = structured_content_to_html(node)
        assert out == '<img alt="alt text">'


class TestImgSizing:
    """Issue #68: bundled SVG art (pitch-accent marks, inline symbols) rendered
    huge because the renderer emitted bare presentational `height="1"` attrs
    that lost Yomitan's `sizeUnits` and were overridden by the card stylesheet's
    `.gloss-image { height: auto }`. Size is now inline CSS in the right unit."""

    def test_height_em_emits_inline_css_not_attr(self):
        # The exact shape that broke in #68: height 1 with sizeUnits "em".
        node = {"tag": "img", "path": "svg/accent.svg", "height": 1, "sizeUnits": "em"}
        out = structured_content_to_html(node, dict_id="d")
        assert "height: 1em" in out
        assert 'height="1"' not in out

    def test_fractional_em_height_preserved(self):
        # int(0.8) == 0 used to fail the `1 <= ival` guard and drop the size
        # entirely → image blew up. Floats now survive with their unit.
        node = {"tag": "img", "path": "svg/x.svg", "height": 0.8, "sizeUnits": "em"}
        out = structured_content_to_html(node, dict_id="d")
        assert "height: 0.8em" in out

    def test_width_and_height_default_unit_is_px(self):
        node = {"tag": "img", "path": "https://example.com/x.png", "width": 40, "height": 55}
        out = structured_content_to_html(node)
        assert "width: 40px" in out
        assert "height: 55px" in out

    def test_size_merges_with_other_inline_style(self):
        # verticalAlign was silently dropped on images before (no _collect_style
        # call); it now lands in the same style attr as the size.
        node = {
            "tag": "img",
            "path": "svg/x.svg",
            "height": 1,
            "sizeUnits": "em",
            "verticalAlign": "middle",
        }
        out = structured_content_to_html(node, dict_id="d")
        # Size + verticalAlign merge into a single style attr on the <img> (the
        # gloss-image-background span carries its own separate --image style).
        assert 'style="height: 1em; vertical-align: middle"' in out

    def test_non_positive_and_nonfinite_dimensions_dropped(self):
        for bad in (0, -3, float("inf"), float("nan")):
            node = {"tag": "img", "path": "svg/x.svg", "height": bad, "sizeUnits": "em"}
            out = structured_content_to_html(node, dict_id="d")
            assert "height:" not in out
            # The <img> carries no style attr; only the background span's --image
            # style remains in the envelope.
            assert '<img class="gloss-image anki-miner-dict-media" src="d__svg_x.svg">' in out

    def test_em_dimension_capped(self):
        node = {"tag": "img", "path": "svg/x.svg", "height": 9999, "sizeUnits": "em"}
        out = structured_content_to_html(node, dict_id="d")
        assert "height: 100em" in out

    def test_bool_dimension_rejected(self):
        # bool is an int subclass; True must not become height: 1.
        node = {"tag": "img", "path": "svg/x.svg", "height": True, "sizeUnits": "em"}
        out = structured_content_to_html(node, dict_id="d")
        assert "height:" not in out

    def test_size_decls_lead_the_img_style_attr(self):
        # Issue #143: glossary.css spares dictionary-sized images its 6em cap by
        # matching `[style^="width:"]` / `[style^="height:"]`, so the size must open
        # the attr whatever style keys come first in the node.
        sizes = ({"height": 15, "sizeUnits": "em"}, {"width": 40}, {"width": 40, "height": 55})
        for size in sizes:
            for extra in ({"verticalAlign": "middle"}, {"style": {"verticalAlign": "top", "borderWidth": "1px"}}):
                node = {**extra, "tag": "img", "path": "svg/x.svg", **size}
                out = structured_content_to_html(node, dict_id="d")
                style = re.search(r'<img [^>]*style="([^"]*)"', out)
                assert style, out
                assert style.group(1).startswith(("width:", "height:")), style.group(1)

    def test_unsized_img_style_opens_with_neither_size_prop(self):
        node = {"tag": "img", "path": "svg/x.svg", "style": {"borderWidth": "1px"}, "verticalAlign": "middle"}
        out = structured_content_to_html(node, dict_id="d")
        assert '<img class="gloss-image anki-miner-dict-media" src="d__svg_x.svg" style="border-width: 1px;' in out


class TestDictMediaImgRewrite:
    """Yomitan monolingual dictionaries reference accent SVGs and other bundled
    images with paths relative to the dictionary zip (e.g.
    ``sankoku8/svg-accent/X.svg``). Without rewriting, those paths leak into
    Anki where they resolve to nothing — the user sees a broken-image icon
    mid-reading. With dict_id set, the renderer rewrites src to a flat
    namespaced filename and the inner <img> carries both the gloss-image and
    dict-media marker classes."""

    def test_relative_img_with_dict_id_rewrites_src(self):
        node = {"tag": "img", "path": "sankoku8/svg-accent/X.svg"}
        out = structured_content_to_html(node, dict_id="sankoku8-2023-07-19")
        assert 'src="sankoku8-2023-07-19__sankoku8_svg-accent_X.svg"' in out
        assert "gloss-image anki-miner-dict-media" in out

    def test_relative_img_populates_media_collector(self):
        node = {"tag": "img", "path": "svg-accent/accent.svg"}
        collected: set[str] = set()
        structured_content_to_html(node, dict_id="sankoku8", media_collector=collected)
        assert collected == {"svg-accent/accent.svg"}

    def test_relative_img_without_dict_id_is_dropped(self):
        # No dict_id means the importer was called in legacy mode; emitting the
        # raw relative path would just produce a broken icon in Anki.
        node = {"tag": "img", "path": "svg-accent/x.svg"}
        out = structured_content_to_html(node)
        assert out == "<img>"

    def test_http_url_passes_through(self):
        node = {"tag": "img", "path": "https://example.com/x.png"}
        out = structured_content_to_html(node, dict_id="dict-1")
        assert 'src="https://example.com/x.png"' in out
        assert DICT_MEDIA_CLASS not in out

    def test_traversal_path_dropped(self):
        node = {"tag": "img", "path": "../etc/passwd"}
        out = structured_content_to_html(node, dict_id="dict-1")
        assert "src=" not in out

    def test_absolute_path_dropped(self):
        node = {"tag": "img", "path": "/etc/passwd"}
        out = structured_content_to_html(node, dict_id="dict-1")
        assert "src=" not in out

    def test_protocol_relative_dropped(self):
        node = {"tag": "img", "path": "//evil.example.com/x.png"}
        out = structured_content_to_html(node, dict_id="dict-1")
        assert "src=" not in out

    def test_nested_render_propagates_dict_id_and_collector(self):
        node = {
            "tag": "span",
            "content": [
                {"tag": "img", "path": "a/x.svg"},
                {"tag": "img", "path": "b/y.svg"},
            ],
        }
        collected: set[str] = set()
        out = structured_content_to_html(node, dict_id="d", media_collector=collected)
        assert 'src="d__a_x.svg"' in out
        assert 'src="d__b_y.svg"' in out
        assert collected == {"a/x.svg", "b/y.svg"}

    def test_render_glossary_entry_threads_media(self):
        glossary = [{"tag": "img", "path": "x.svg"}]
        collected: set[str] = set()
        out = render_glossary_entry(glossary, dict_id="d", media_collector=collected)
        assert 'src="d__x.svg"' in out
        assert collected == {"x.svg"}
        # Image lands inside the gloss-item / gloss-content envelope.
        assert out.startswith('<li class="gloss-item"><div class="gloss-content">')


class TestDictMediaHelpers:
    def test_dict_media_filename_namespaces_and_flattens(self):
        assert dict_media_filename("dict-1", "svg/x.svg") == "dict-1__svg_x.svg"

    def test_dict_media_safe_basename_preserves_cjk(self):
        assert dict_media_safe_basename("sankoku8/svg-accent/アクセント.svg") == "sankoku8_svg-accent_アクセント.svg"

    def test_dict_media_safe_basename_rejects_traversal(self):
        assert dict_media_safe_basename("../x.svg") is None
        assert dict_media_safe_basename("a/../b.svg") is None
        assert dict_media_safe_basename("/abs.svg") is None
        assert dict_media_safe_basename("") is None
        assert dict_media_safe_basename("  ") is None

    def test_dict_media_safe_basename_rejects_scheme(self):
        assert dict_media_safe_basename("http://example.com/x.svg") is None


class TestStyleCollisionDedup:
    """Nested style block and top-level shortcut for the same prop: nested wins,
    no duplicate segment emitted."""

    def test_nested_wins_over_top_level(self):
        node = {
            "tag": "span",
            "fontSize": "0.8em",
            "style": {"fontSize": "2em"},
            "content": "x",
        }
        out = structured_content_to_html(node)
        # Exactly one font-size segment, and it's the nested-block value.
        assert out.count("font-size") == 1
        assert "font-size: 2em" in out

    def test_top_level_used_when_nested_absent(self):
        node = {"tag": "span", "fontSize": "0.8em", "style": {"color": "red"}, "content": "x"}
        out = structured_content_to_html(node)
        assert "font-size: 0.8em" in out
        assert "color: red" in out


class TestTypedGlossaryObjects:
    """Term-bank v3 glossary items may be typed objects: {type:'text'}, an
    {type:'image'} object, or {type:'structured-content'}. Before this fix only
    'structured-content' was dispatched — text/image objects fell through to the
    empty-<span> path and were silently destroyed at import. Mirrors Yomitan's
    _formatDictionaryTermGlossaryObject / _formatGlossary."""

    def test_text_object_escaped(self):
        node = {"type": "text", "text": "to eat"}
        assert structured_content_to_html(node) == "to eat"

    def test_text_object_html_escaped(self):
        node = {"type": "text", "text": "<b>x</b>"}
        assert structured_content_to_html(node) == "&lt;b&gt;x&lt;/b&gt;"

    def test_text_object_newlines_become_br(self):
        node = {"type": "text", "text": "① a\n② b"}
        assert structured_content_to_html(node) == "① a<br>② b"

    def test_text_object_crlf_normalized(self):
        node = {"type": "text", "text": "a\r\nb\rc"}
        assert structured_content_to_html(node) == "a<br>b<br>c"

    def test_text_object_non_string_text_empty(self):
        node = {"type": "text", "text": 42}
        assert structured_content_to_html(node) == ""

    def test_text_object_missing_text_empty(self):
        node = {"type": "text"}
        assert structured_content_to_html(node) == ""

    def test_image_object_http_wrapped_in_envelope(self):
        # Mirrors valid-dictionary1 term_bank_1.json entry 10 shape (px width/height).
        node = {"type": "image", "path": "https://example.com/x.png", "width": 350, "height": 350}
        out = structured_content_to_html(node)
        assert out == (
            '<a class="gloss-image-link" data-path="https://example.com/x.png" '
            'data-appearance="auto" data-image-rendering="auto" data-background="true">'
            '<span class="gloss-image-container">'
            '<img class="gloss-image" src="https://example.com/x.png" '
            'style="width: 350px; height: 350px">'
            '<span class="gloss-image-background" '
            'style="--image: url(&quot;https://example.com/x.png&quot;)"></span>'
            "</span></a>"
        )
        assert DICT_MEDIA_CLASS not in out

    def test_image_object_dict_internal_rewrites_src(self):
        node = {"type": "image", "path": "image.gif"}
        collected: set[str] = set()
        out = structured_content_to_html(node, dict_id="d1", media_collector=collected)
        assert 'src="d1__image.gif"' in out
        assert "gloss-image anki-miner-dict-media" in out
        assert collected == {"image.gif"}

    def test_image_object_keeps_alt_and_title(self):
        node = {"type": "image", "path": "https://example.com/x.png", "alt": "diagram", "title": "hint"}
        out = structured_content_to_html(node)
        assert 'alt="diagram"' in out
        assert 'title="hint"' in out

    def test_image_object_no_type_key_still_dispatches_by_tag(self):
        # An SC img node (tag='img', no type) must still take the img path.
        node = {"tag": "img", "path": "https://example.com/x.png"}
        out = structured_content_to_html(node)
        assert out.startswith('<a class="gloss-image-link"')

    def test_unknown_type_renders_empty_not_span(self):
        # A typed glossary object with an unrecognized `type` must be dropped
        # outright, NOT fall through to the tag path and emit an empty <span>.
        node = {"type": "foo"}
        assert structured_content_to_html(node) == ""


class TestImgPresentation:
    """Image presentation attrs + monochrome recolor layer (Yomitan
    createDefinitionImage dataset stamping). Black-stroke accent SVGs
    (sankoku8-class) are invisible on dark note types without the monochrome
    hook: the CSS masks currentColor through the image alpha via the
    `--image` custom property stamped on the sibling background span."""

    def test_default_presentation_attrs_stamped(self):
        node = {"tag": "img", "path": "https://example.com/x.png"}
        out = structured_content_to_html(node)
        assert 'data-appearance="auto"' in out
        assert 'data-image-rendering="auto"' in out
        assert 'data-background="true"' in out
        # No sizeUnits on the node → no data-size-units attr.
        assert "data-size-units" not in out

    def test_appearance_monochrome_stamped(self):
        node = {"tag": "img", "path": "svg/accent.svg", "appearance": "monochrome"}
        out = structured_content_to_html(node, dict_id="d1")
        assert 'data-appearance="monochrome"' in out

    def test_pixelated_bool_maps_to_image_rendering(self):
        node = {"tag": "img", "path": "https://example.com/x.png", "pixelated": True}
        out = structured_content_to_html(node)
        assert 'data-image-rendering="pixelated"' in out

    def test_explicit_image_rendering_wins_over_pixelated(self):
        node = {
            "tag": "img",
            "path": "https://example.com/x.png",
            "imageRendering": "crisp-edges",
            "pixelated": True,
        }
        out = structured_content_to_html(node)
        assert 'data-image-rendering="crisp-edges"' in out

    def test_background_false_stamped(self):
        node = {"tag": "img", "path": "https://example.com/x.png", "background": False}
        out = structured_content_to_html(node)
        assert 'data-background="false"' in out

    def test_size_units_stamped_when_present(self):
        node = {"tag": "img", "path": "svg/x.svg", "height": 1, "sizeUnits": "em"}
        out = structured_content_to_html(node, dict_id="d1")
        assert 'data-size-units="em"' in out

    def test_background_span_carries_image_custom_property(self):
        node = {"tag": "img", "path": "svg/accent.svg", "appearance": "monochrome"}
        out = structured_content_to_html(node, dict_id="d1")
        assert (
            '<span class="gloss-image-background" style="--image: url(&quot;d1__svg_accent.svg&quot;)"></span>'
        ) in out

    def test_background_span_uses_same_src_as_img(self):
        # The mask references the same uploaded media filename as the <img>, so
        # no extra AnkiConnect upload is required.
        node = {"tag": "img", "path": "svg/accent.svg"}
        out = structured_content_to_html(node, dict_id="d1")
        assert out.count("d1__svg_accent.svg") == 2  # once in <img src>, once in --image

    def test_hostile_enum_value_falls_back_to_default(self):
        # A crafted appearance value that could break out of the attribute must
        # not survive verbatim.
        node = {"tag": "img", "path": "https://example.com/x.png", "appearance": 'x" onload="evil'}
        out = structured_content_to_html(node)
        assert "onload" not in out
        assert 'data-appearance="auto"' in out

    def test_unsafe_src_suppresses_background_span(self):
        # A path whose resolved src contains a `"`/`)`/`;` would let the url("…")
        # inside the style attr inject sibling CSS declarations — drop the
        # background span but still emit the (attribute-escaped) <img>.
        node = {"tag": "img", "path": 'a";b.svg'}  # no colon (would flag as scheme)
        out = structured_content_to_html(node, dict_id="d1")
        assert "gloss-image-background" not in out
        assert "--image" not in out
        # The <img> itself is still present with the quote attribute-escaped.
        assert 'src="d1__a&quot;;b.svg"' in out

    def test_monochrome_unsafe_src_downgrades_appearance_to_auto(self):
        # A monochrome image whose resolved src is CSS-unsafe suppresses the
        # recolor mask span. If data-appearance stayed "monochrome" the CSS
        # would set the real <img> to opacity:0 with no mask behind it — fully
        # invisible. So the two must be computed together: no bg span ⇒
        # appearance downgraded to "auto" and the image stays visible.
        node = {"tag": "img", "path": 'a";b.svg', "appearance": "monochrome"}
        out = structured_content_to_html(node, dict_id="d1")
        assert "gloss-image-background" not in out
        assert "--image" not in out
        assert 'data-appearance="monochrome"' not in out
        assert 'data-appearance="auto"' in out
        # The <img> itself is still present (visible, no opacity:0 trap).
        assert 'src="d1__a&quot;;b.svg"' in out

    def test_monochrome_safe_src_keeps_appearance_and_bg_span(self):
        # The safe-src counterpart: monochrome survives and the mask span is
        # emitted, so the recolor path stays intact when the src is clean.
        node = {"tag": "img", "path": "svg/accent.svg", "appearance": "monochrome"}
        out = structured_content_to_html(node, dict_id="d1")
        assert 'data-appearance="monochrome"' in out
        assert (
            '<span class="gloss-image-background" style="--image: url(&quot;d1__svg_accent.svg&quot;)"></span>'
        ) in out

    def test_no_background_span_without_resolvable_src(self):
        node = {"tag": "img", "path": "svg/x.svg"}  # relative, no dict_id → dropped
        out = structured_content_to_html(node)
        assert out == "<img>"

    def test_unknown_type_with_text_payload_dropped(self):
        # The payload of an unknown-type object is not salvaged as text and does
        # not leak into an empty span either.
        node = {"type": "bar", "text": "lost"}
        out = structured_content_to_html(node)
        assert out == ""
        assert "lost" not in out
        assert "span" not in out

    def test_no_type_tag_node_unchanged(self):
        # A node WITHOUT a `type` key keeps the existing tag-path behavior.
        node = {"tag": "span", "content": "x"}
        assert structured_content_to_html(node) == '<span class="gloss-sc-span">x</span>'


class TestDeinflectionGlossaryItem:
    """Term-bank v3 permits a glossary item to be a deinflection pair
    [uninflected_term, rule_chain]. Yomitan consumes these to build its
    deinflection DB, never as prose. Rendering the whole list as SC concatenated
    the term and rule strings into garbage; we render just the base form. The rule
    chain rides along as an attribute: the text shows the base form only, and a
    form resolver reads the chain (he: a past-tense form fronts its target's verb row)."""

    def test_deinflection_pair_renders_uninflected_term_only(self):
        html = render_glossary_entry([["のたまう", ["past"]]])
        assert html == (
            '<li class="gloss-item"><div class="gloss-content">'
            '<span data-inflection="past">のたまう</span></div></li>'
        )

    def test_deinflection_pair_escapes_term(self):
        html = render_glossary_entry([["<x>", ["past"]]])
        assert html == (
            '<li class="gloss-item"><div class="gloss-content">'
            '<span data-inflection="past">&lt;x&gt;</span></div></li>'
        )

    def test_deinflection_pair_keeps_rule_strings_out_of_the_text(self):
        html = render_glossary_entry([["oppidum", ["genitive plural"]]])
        assert re.sub(r"<[^>]+>", "", html) == "oppidum"
        assert 'data-inflection="genitive plural"' in html

    def test_deinflection_rule_chain_is_joined_and_escaped(self):
        html = render_glossary_entry([["x", ['a "b"', "<c> & d"]]])
        assert 'data-inflection="a &quot;b&quot;; &lt;c&gt; &amp; d"' in html

    def test_deinflection_pair_without_rules_renders_the_bare_term(self):
        for pair in (["x", []], ["x"], ["x", "past"]):
            html = render_glossary_entry([pair])
            assert html == '<li class="gloss-item"><div class="gloss-content">x</div></li>', pair

    def test_deinflection_non_string_term_empty(self):
        html = render_glossary_entry([[123, ["past"]]])
        assert html == ('<li class="gloss-item"><div class="gloss-content"></div></li>')


class TestInternalQueryLinks:
    """Yomitan-internal cross-reference links (`href="?query=…"`) are dead
    inside an Anki webview — there is no Yomitan search page to navigate to.
    Yomitan's own Anki render path neuters them (prepareLink: internal → '#').
    Jitendex emits these constantly."""

    def test_internal_query_link_neutered_to_hash(self):
        node = {"tag": "a", "href": "?query=犬", "content": "犬"}
        out = structured_content_to_html(node)
        assert 'href="#"' in out
        assert "?query" not in out
        assert out == '<a class="gloss-sc-a" href="#">犬</a>'

    def test_bare_question_mark_neutered(self):
        node = {"tag": "a", "href": "?", "content": "x"}
        out = structured_content_to_html(node)
        assert 'href="#"' in out

    def test_internal_link_with_leading_whitespace_neutered(self):
        node = {"tag": "a", "href": "  ?query=x", "content": "x"}
        out = structured_content_to_html(node)
        assert 'href="#"' in out
        assert "query=x" not in out

    def test_external_https_link_preserved(self):
        node = {"tag": "a", "href": "https://example.com/x", "content": "link"}
        out = structured_content_to_html(node)
        assert 'href="https://example.com/x"' in out

    def test_external_http_link_preserved(self):
        node = {"tag": "a", "href": "http://example.com/x", "content": "link"}
        out = structured_content_to_html(node)
        assert 'href="http://example.com/x"' in out

    def test_relative_link_still_preserved(self):
        # Relative paths remain safe (can't execute); only ?-internal is neutered.
        node = {"tag": "a", "href": "page.html#section", "content": "x"}
        out = structured_content_to_html(node)
        assert 'href="page.html#section"' in out

    def test_mailto_link_dropped(self):
        # The term-bank v3 href schema admits only ^(?:https?:|\?); mailto is not
        # a valid SC link and is dropped (tightened from the old allowance).
        node = {"tag": "a", "href": "mailto:x@example.com", "content": "mail"}
        out = structured_content_to_html(node)
        assert "mailto" not in out
        assert out == '<a class="gloss-sc-a">mail</a>'


class TestStyleValueSemantics:
    """Item 4.3: property-aware style-value coercion mirroring Yomitan's
    _setStructuredContentElementStyle. Directional margins interpret bare
    numbers as em; textDecorationLine accepts an array (joined); clip-path is
    allowed."""

    # valid-dictionary1 uses marginTop/Left/Right/Bottom = 1 (bare integers).
    @pytest.mark.parametrize("side", ["marginTop", "marginLeft", "marginRight", "marginBottom"])
    def test_numeric_directional_margin_gets_em_unit(self, side):
        node = {"tag": "div", "style": {side: 1}, "content": "x"}
        out = structured_content_to_html(node)
        kebab = {
            "marginTop": "margin-top",
            "marginLeft": "margin-left",
            "marginRight": "margin-right",
            "marginBottom": "margin-bottom",
        }[side]
        assert f"{kebab}: 1em" in out
        # No bare unitless value survives.
        assert f"{kebab}: 1;" not in out
        assert f'{kebab}: 1"' not in out

    def test_fractional_margin_gets_em_unit(self):
        node = {"tag": "div", "style": {"marginLeft": 0.5}, "content": "x"}
        out = structured_content_to_html(node)
        assert "margin-left: 0.5em" in out

    def test_integral_float_margin_has_no_trailing_zero(self):
        node = {"tag": "div", "style": {"marginTop": 2.0}, "content": "x"}
        out = structured_content_to_html(node)
        assert "margin-top: 2em" in out
        assert "2.0em" not in out

    def test_string_margin_passes_through_unchanged(self):
        node = {"tag": "div", "style": {"marginTop": "3px"}, "content": "x"}
        out = structured_content_to_html(node)
        assert "margin-top: 3px" in out

    def test_numeric_margin_via_top_level_shortcut(self):
        node = {"tag": "div", "marginBottom": 1, "content": "x"}
        out = structured_content_to_html(node)
        assert "margin-bottom: 1em" in out

    def test_non_finite_margin_dropped(self):
        node = {"tag": "div", "style": {"marginTop": float("inf")}, "content": "x"}
        out = structured_content_to_html(node)
        assert "margin-top" not in out
        assert "style=" not in out

    def test_numeric_font_weight_still_unitless(self):
        # Non-margin numeric props keep their bare value (font-weight: 700 is
        # valid CSS); only directional margins get the em unit.
        node = {"tag": "span", "style": {"fontWeight": 700}, "content": "x"}
        out = structured_content_to_html(node)
        assert "font-weight: 700" in out
        assert "700em" not in out

    def test_text_decoration_line_string_preserved(self):
        node = {"tag": "span", "style": {"textDecorationLine": "underline"}, "content": "x"}
        out = structured_content_to_html(node)
        assert "text-decoration-line: underline" in out

    def test_text_decoration_line_array_joined(self):
        node = {"tag": "span", "style": {"textDecorationLine": ["underline", "line-through"]}, "content": "x"}
        out = structured_content_to_html(node)
        assert "text-decoration-line: underline line-through" in out

    def test_text_decoration_line_array_via_shortcut(self):
        node = {"tag": "span", "textDecorationLine": ["overline", "underline"], "content": "x"}
        out = structured_content_to_html(node)
        assert "text-decoration-line: overline underline" in out

    def test_text_decoration_line_non_string_element_dropped(self):
        node = {"tag": "span", "style": {"textDecorationLine": ["underline", 5]}, "content": "x"}
        out = structured_content_to_html(node)
        assert "text-decoration-line" not in out

    def test_array_value_on_non_array_prop_dropped(self):
        node = {"tag": "span", "style": {"color": ["red", "blue"]}, "content": "x"}
        out = structured_content_to_html(node)
        assert "color" not in out

    def test_clip_path_allowed(self):
        node = {"tag": "div", "style": {"clipPath": "inset(10px)"}, "content": "x"}
        out = structured_content_to_html(node)
        assert "clip-path: inset(10px)" in out

    def test_clip_path_via_shortcut(self):
        node = {"tag": "div", "clipPath": "circle(50%)", "content": "x"}
        out = structured_content_to_html(node)
        assert "clip-path: circle(50%)" in out

    def test_clip_path_url_still_scrubbed(self):
        # url() references are blocked defensively even in clip-path.
        node = {"tag": "div", "style": {"clipPath": "url(https://evil/x.svg#c)"}, "content": "x"}
        out = structured_content_to_html(node)
        assert "evil" not in out
        assert "url(" not in out


class TestStructuredContentTextNodeNewlines:
    """Item 4.4: newlines inside a structured-content text node become <br> at
    any depth (Yomitan's _replaceNewlines walks every text node). Before this
    fix only top-level plain-string glossary items got \\n→<br>; \\n inside SC
    text collapsed to a space in the Anki webview."""

    def test_top_level_text_node_newline_to_br(self):
        assert structured_content_to_html("a\nb") == "a<br>b"

    def test_text_node_crlf_and_cr_normalized(self):
        assert structured_content_to_html("a\r\nb\rc") == "a<br>b<br>c"

    def test_text_node_escaped_then_br(self):
        assert structured_content_to_html("<b>\nx") == "&lt;b&gt;<br>x"

    def test_newline_inside_element_content(self):
        node = {"tag": "div", "content": "line1\nline2"}
        assert structured_content_to_html(node) == '<div class="gloss-sc-div">line1<br>line2</div>'

    def test_newline_in_deeply_nested_text_node(self):
        node = {"tag": "div", "content": [{"tag": "span", "content": "x\ny"}]}
        out = structured_content_to_html(node)
        assert '<span class="gloss-sc-span">x<br>y</span>' in out

    def test_newline_in_list_leaf(self):
        assert structured_content_to_html(["a\nb", "c"]) == "a<br>bc"
