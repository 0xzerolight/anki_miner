"""Tests for per-dictionary styles.css scoping (Issue #87)."""

from __future__ import annotations

import time
from html.parser import HTMLParser

import pytest

from anki_miner.services.dictionary.dict_css_scope import prune_scoped_css, scope_dict_css

TITLE = "Jitendex.org [2026-06-06]"
SCOPE = '.yomitan-glossary [data-dictionary-id="Jitendex.org [2026-06-06]"]'


class _EnvelopeAttrs(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.attrs: dict[str, str | None] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "li" and not self.attrs:
            self.attrs = dict(attrs)


def _rule_targets_field(css: str, field_html: str) -> bool:
    envelope = _EnvelopeAttrs()
    envelope.feed(field_html)
    dict_id = envelope.attrs.get("data-dictionary-id")
    if dict_id is None:
        scope = (
            f'.yomitan-glossary [data-dictionary="{envelope.attrs["data-dictionary"]}"]:not([data-dictionary-id]) span'
        )
    else:
        scope = f'.yomitan-glossary [data-dictionary-id="{dict_id}"] span'
    selectors = css.partition(" {")[0].split(", ")
    return scope in selectors


def test_empty_input_returns_empty():
    assert scope_dict_css("", TITLE) == ""
    assert scope_dict_css("   \n  ", TITLE) == ""


def test_simple_rule_is_scoped():
    out = scope_dict_css("span[data-sc-class='tag'] { color: red; }", TITLE)
    assert out == f"{SCOPE} span[data-sc-class='tag'] {{color: red;}}"


def test_legacy_title_fallback_matches_pre_id_field_without_leaking_between_new_same_title_dicts():
    legacy_css = scope_dict_css("span { color: red }", "legacy-id", "Legacy Title")
    legacy_field = (
        '<div class="yomitan-glossary"><ol data-count="1">'
        '<li data-dictionary="Legacy Title"><span>legacy</span></li></ol></div>'
    )
    assert _rule_targets_field(legacy_css, legacy_field)

    css_a = scope_dict_css("span { color: red }", "a-dict", "Same Title")
    css_b = scope_dict_css("span { color: blue }", "b-dict", "Same Title")
    field_a = legacy_field.replace(
        'data-dictionary="Legacy Title"', 'data-dictionary="Same Title" data-dictionary-id="a-dict"'
    )
    field_b = legacy_field.replace(
        'data-dictionary="Legacy Title"', 'data-dictionary="Same Title" data-dictionary-id="b-dict"'
    )

    assert _rule_targets_field(css_a, field_a)
    assert not _rule_targets_field(css_b, field_a)
    assert not _rule_targets_field(css_a, field_b)
    assert _rule_targets_field(css_b, field_b)


def test_comma_selector_list_each_prefixed():
    out = scope_dict_css("a, b c { margin: 0 }", TITLE)
    assert out == f"{SCOPE} a, {SCOPE} b c {{margin: 0}}"


def test_comma_inside_parens_not_split():
    out = scope_dict_css(":is(a, b) span { color: red }", TITLE)
    # The :is(...) comma must not split into two scoped selectors.
    assert out == f"{SCOPE} :is(a, b) span {{color: red}}"


def test_title_quotes_and_backslash_escaped():
    out = scope_dict_css("p { color: red }", "stable-id", 'Weird "Dict" \\ name')
    assert '.yomitan-glossary [data-dictionary="Weird \\"Dict\\" \\\\ name"]:not([data-dictionary-id]) p' in out


def test_title_angle_brackets_stripped():
    # A hostile title cannot break out of the <style> element via the scope.
    out = scope_dict_css("p { color: red }", "stable-id", "Evil</style><script>")
    assert "<" not in out and ">" not in out


def test_media_query_recursed_and_preserved():
    css = "@media (max-width: 600px) { span { color: red } }"
    out = scope_dict_css(css, TITLE)
    assert out.startswith("@media (max-width: 600px) {")
    assert f"{SCOPE} span {{color: red}}" in out
    assert out.rstrip().endswith("}")


def test_supports_recursed():
    css = "@supports (color: red) { a { color: red } }"
    out = scope_dict_css(css, TITLE)
    assert "@supports (color: red) {" in out
    assert f"{SCOPE} a {{color: red}}" in out


def test_nested_body_preserved_verbatim():
    # CSS nesting (& or bare nested selector) is kept inside the body so it
    # resolves against the scoped parent — we do not flatten it.
    css = "div { color: red; & span { color: blue } }"
    out = scope_dict_css(css, TITLE)
    assert out == f"{SCOPE} div {{color: red; & span {{ color: blue }}}}"


def test_url_rule_dropped():
    css = "a { color: red } b { background: url(http://evil/x.png) }"
    out = scope_dict_css(css, TITLE)
    assert f"{SCOPE} a {{color: red}}" in out
    assert "url(" not in out
    assert "evil" not in out


def test_escaped_url_denied():
    css = r"a { color: red } b { background: \75 rl(https://evil.example/x.png) }"
    out = scope_dict_css(css, TITLE)
    assert f"{SCOPE} a {{color: red}}" in out
    assert "evil.example" not in out


def test_escaped_line_continuation_url_denied():
    css = "a { color: red } b { background: u\\\nrl(https://evil.example/x.png) }"
    out = scope_dict_css(css, TITLE)
    assert f"{SCOPE} a {{color: red}}" in out
    assert "evil.example" not in out


def test_import_at_rule_dropped():
    css = "@import url('http://evil/x.css'); a { color: red }"
    out = scope_dict_css(css, TITLE)
    assert "@import" not in out
    assert "evil" not in out
    assert f"{SCOPE} a {{color: red}}" in out


def test_font_face_dropped():
    css = "@font-face { font-family: x; } a { color: red }"
    out = scope_dict_css(css, TITLE)
    assert "@font-face" not in out
    assert f"{SCOPE} a {{color: red}}" in out


def test_style_close_tag_breakout_dropped():
    css = "a { color: red } b::after { content: '</style><script>alert(1)</script>' }"
    out = scope_dict_css(css, TITLE)
    assert "</style>" not in out
    assert "<script" not in out
    assert f"{SCOPE} a {{color: red}}" in out


def test_expression_dropped():
    css = "a { width: expression(alert(1)) }"
    assert scope_dict_css(css, TITLE) == ""


def test_oversized_input_skipped():
    big = "a { color: red }\n" * 50000
    assert scope_dict_css(big, TITLE) == ""


def test_image_funcs_dropped_with_and_without_vendor_prefix():
    # The forbidden-pattern rewrite must still drop remote-fetch image funcs,
    # bare and vendor-prefixed.
    for fn in ("image-set", "-webkit-image-set", "image-rect", "cross-fade", "-moz-element"):
        css = f"a {{ color: red }} b {{ background: {fn}(x) }}"
        out = scope_dict_css(css, TITLE)
        assert f"{SCOPE} a {{color: red}}" in out
        assert fn not in out


def test_pathological_under_cap_input_is_bounded_time():
    # Regression for the ReDoS in _FORBIDDEN_RE: a long single-token prelude
    # under the 512 KB cap must not trigger O(n^2) backtracking. Pre-fix this
    # ran for ~100 s; the O(n) form returns in milliseconds.
    css = ("x" * 100_000) + " { a: 1 }"
    start = time.perf_counter()
    scope_dict_css(css, TITLE)
    assert time.perf_counter() - start < 1.0


def test_comment_between_rules_ignored():
    css = "/* header */ a { color: red } /* footer */"
    out = scope_dict_css(css, TITLE)
    assert out == f"{SCOPE} a {{color: red}}"


def test_comment_in_prelude_with_angle_brackets_not_dropped():
    # Regression for Issue #89: a `<` inside a CSS comment in the prelude is a
    # false positive — the comment is never emitted (the selector list is
    # re-serialized comment-free), so the rule must survive. Mirrors Jitendex's
    # forms-table rule, whose leading comment mentions <div>/<li>.
    css = (
        '/* The "forms" section may be contained in a <div> or a <li>. */\n'
        'div[data-sc-content="forms"],\n'
        'li[data-sc-content="forms"] { & td { clip-path: circle(); } }\n'
    )
    out = scope_dict_css(css, TITLE)
    assert "clip-path: circle()" in out
    assert f'{SCOPE} div[data-sc-content="forms"]' in out
    assert f'{SCOPE} li[data-sc-content="forms"]' in out
    assert "<div>" not in out and "<li>" not in out  # comment never leaks


def test_body_comment_breakout_still_dropped():
    # Security guard: the body is emitted verbatim *including comments*, so a
    # `</style>` inside a body comment really would break out of <style>. The
    # body check must stay on the raw text — do NOT strip body comments.
    css = "a { color: red } b { /* </style><script>alert(1)</script> */ color: blue }"
    out = scope_dict_css(css, TITLE)
    assert "</style>" not in out
    assert "<script" not in out
    assert f"{SCOPE} a {{color: red}}" in out


def test_real_jitendex_shaped_rules():
    css = (
        'span[data-sc-class="tag"] { border-radius: 0.3em; font-weight: bold; }\n'
        'div[data-sc-content="example-sentence"] { border-color: #333; }\n'
        'div[data-sc-content="forms"] { & table { border-collapse: collapse; } }\n'
    )
    out = scope_dict_css(css, TITLE)
    assert f'{SCOPE} span[data-sc-class="tag"]' in out
    assert f'{SCOPE} div[data-sc-content="example-sentence"]' in out
    assert f'{SCOPE} div[data-sc-content="forms"]' in out
    assert "& table" in out  # nested body kept verbatim


def test_a_raw_newline_ends_a_string_so_a_smuggled_rule_is_scoped():
    # The browser ends the string at the newline, so `}` closes the first rule
    # and `.card, body` is a top-level rule: it must be scoped like any other.
    css = 'a { content: "\n} .card, body { background: red !important; } .x { content: " }'
    out = scope_dict_css(css, "evil-dict")
    scope = '.yomitan-glossary [data-dictionary-id="evil-dict"]'
    assert f"{scope} .card, {scope} body {{background: red !important;}}" in out
    assert "\n} .card" not in out


def test_an_escaped_brace_outside_a_string_does_not_swallow_the_next_rule():
    # The browser reads `\{` as an escaped ident char, so the first `}` closes
    # `.tag` and `.card *` is a top-level rule: it must be scoped like any other.
    out = scope_dict_css(".tag{--x:\\{}\n.card *{display:none}", "evil", "Evil")
    assert '.yomitan-glossary [data-dictionary-id="evil"] .card *' in out
    assert not any(line.lstrip().startswith(".card") for line in out.splitlines())


def test_an_escaped_quote_outside_a_string_does_not_open_a_string():
    out = scope_dict_css('.a\\"{color:red}\n.card{display:none}', "evil")
    assert '.yomitan-glossary [data-dictionary-id="evil"] .card {display:none}' in out
    assert not any(line.lstrip().startswith(".card") for line in out.splitlines())


DICT_ID = "jitendex-id"
ID_SCOPE = f'.yomitan-glossary [data-dictionary-id="{DICT_ID}"]'
TITLE_SCOPE = f'.yomitan-glossary [data-dictionary="{TITLE}"]:not([data-dictionary-id])'
TAG = '<span data-sc-content="tag">n</span>'


def _field(inner: str, *, with_id: bool = True) -> str:
    id_attr = f' data-dictionary-id="{DICT_ID}"' if with_id else ""
    return f'<div class="yomitan-glossary"><ol data-count="1"><li data-dictionary="{TITLE}"{id_attr}>{inner}</li></ol></div>'


def _prune(raw: str, field: str, *, display_name: str | None = TITLE, legacy: bool = False) -> str:
    return prune_scoped_css(scope_dict_css(raw, DICT_ID, display_name), field, legacy_envelopes=legacy)


class TestPruneScopedCss:
    """Only selectors that cannot match the field go; what the field shows is
    unchanged (the Chromium equivalence over real Jitendex fields backs this)."""

    def test_title_scope_goes_when_every_envelope_has_an_id(self):
        out = _prune('span[data-sc-content="tag"] { color: red }', _field(TAG))
        assert out == f'{ID_SCOPE} span[data-sc-content="tag"] {{color: red}}'

    def test_legacy_envelope_keeps_the_title_scope_and_drops_the_absent_id(self):
        out = _prune('span[data-sc-content="tag"] { color: red }', _field(TAG, with_id=False), legacy=True)
        assert out == f'{TITLE_SCOPE} span[data-sc-content="tag"] {{color: red}}'

    def test_a_rule_whose_literal_the_field_lacks_goes(self):
        raw = 'div[data-sc-content="xref"] { color: blue }\nspan[data-sc-content="tag"] { color: red }'
        out = _prune(raw, _field(TAG), display_name=None)
        assert out == f'{ID_SCOPE} span[data-sc-content="tag"] {{color: red}}'

    def test_a_selector_list_keeps_its_live_selectors(self):
        out = _prune(
            'span[data-sc-content="tag"], div[data-sc-content="xref"] { color: red }', _field(TAG), display_name=None
        )
        assert out == f'{ID_SCOPE} span[data-sc-content="tag"] {{color: red}}'

    def test_a_nested_rule_keeps_its_whole_selector_list(self):
        # A nested `&` takes the specificity of the parent's FULL list. Dropping
        # the (0,4,1) title selector would lower `& th` to (0,3,2), and the later
        # forms-header-row rule would win: Jitendex forms-table headers centred.
        raw = (
            'li[data-sc-content="forms"] { & th { text-align: left } }\n'
            'tr[data-sc-content="forms-header-row"] th { text-align: center }'
        )
        field = _field(
            '<li data-sc-content="forms"><table><tr data-sc-content="forms-header-row"><th>x</th></tr></table></li>'
        )
        out = _prune(raw, field)
        assert f'{TITLE_SCOPE} li[data-sc-content="forms"]' in out
        assert f'{TITLE_SCOPE} tr[data-sc-content="forms-header-row"] th' not in out
        assert f'{ID_SCOPE} tr[data-sc-content="forms-header-row"] th' in out

    def test_a_nested_rule_goes_once_every_selector_is_dead(self):
        assert _prune('div[data-sc-content="xref"] { & span { color: red } }', _field(TAG)) == ""

    def test_attribute_names_match_case_insensitively(self):
        css = scope_dict_css('[DATA-SC-CONTENT="tag"] { color: red }', DICT_ID)
        assert prune_scoped_css(css, _field(TAG), legacy_envelopes=False) == css

    @pytest.mark.parametrize("written", ["it&#x27;s", "it's"], ids=["renderer", "edited-in-anki"])
    def test_values_compare_unescaped(self, written):
        css = scope_dict_css('span[data-sc-content="it\'s"] { color: red }', DICT_ID)
        field = _field(f'<span data-sc-content="{written}">x</span>')
        assert prune_scoped_css(css, field, legacy_envelopes=False) == css

    @pytest.mark.parametrize(
        "selector",
        [
            'span:not([data-sc-content="nope"])',
            'span:is([data-sc-content="nope"], b)',
            '[data-sc-content|="nope"]',
            '[data-sc-content^="nope"]',
            '[data-sc-content="nope" i]',
            '[data-sc-content="n\\6f pe"]',
            'span[title="nope"]',
        ],
        ids=["not", "is", "dash-match", "prefix", "case-flag", "escape", "non-data-attr"],
    )
    def test_a_literal_the_field_may_lack_never_drops_the_selector(self, selector):
        css = scope_dict_css(f"{selector} {{ color: red }}", DICT_ID)
        assert prune_scoped_css(css, _field(TAG), legacy_envelopes=False) == css

    def test_at_rules_and_rules_outside_a_dictionary_scope_pass_through_byte_for_byte(self):
        css = (
            f'@media (min-width: 1px) {{\n{ID_SCOPE} div[data-sc-content="xref"] {{color: red}}\n}}\n'
            '.yomitan-glossary ol[data-count] [data-sc-content="example-sentence-a"]{unicode-bidi:plaintext}\n'
            ".dictA{}"
        )
        assert prune_scoped_css(css, _field(TAG), legacy_envelopes=False) == css

    def test_pruning_is_a_fixpoint(self):
        raw = (
            'span[data-sc-content="tag"] { color: red }\n'
            'div[data-sc-content="xref"] { color: blue }\n'
            'li[data-sc-content="forms"] { & th { text-align: left } }\n'
        )
        field = _field(TAG)
        once = _prune(raw, field)
        assert len(once) < len(scope_dict_css(raw, DICT_ID, TITLE))
        assert prune_scoped_css(once, field, legacy_envelopes=False) == once
