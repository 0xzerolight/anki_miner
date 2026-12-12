"""Scope a dictionary's ``styles.css`` to its own glossary markup (Issue #87).

Yomitan dictionaries (Jitendex, NHK, 三省堂, pitch dicts, …) ship a ``styles.css``
at the root of their zip that styles the structured-content DOM they emit — tag
pills, example-sentence boxes, forms tables, and so on. anki_miner historically
ignored that file, so its cards rendered dictionary content unstyled (Issue #87,
"Bug 1").

This module replicates Yomitan's own Anki behavior: prefix every top-level
selector with scopes for the dictionary's stable ID and its legacy display-title
markup. The title scope excludes envelopes carrying a stable ID, so it restores
pre-ID cards without allowing same-title new dictionaries to bleed into one
another.

Because the output is injected verbatim into an HTML ``<style>`` element inside a
card field, the CSS is third-party and untrusted. We sanitize defensively:

* Rules referencing remote/dynamic resources (``url()``, ``image-set()``,
  ``expression()``, …) are dropped wholesale.
* Any rule whose text contains ``<`` is dropped — a ``</style>`` sequence would
  otherwise terminate the ``<style>`` element early and allow HTML injection.
  The prelude is checked *comment-stripped* (its comments are never emitted; they
  are dropped when the selector list is re-serialized), but the body is checked
  *raw* (it is emitted verbatim, comments included, so a ``</style>`` inside a
  body comment really would break out).
* At-rules other than the conditional group rules (``@media`` / ``@supports`` /
  ``@container`` / ``@layer``) are removed — notably ``@import`` and
  ``@font-face`` (remote fetch vectors).

The parser is intentionally hand-rolled (no CSS library dependency, matching
:mod:`anki_miner.services.dictionary.yomitan_renderer`). It does not resolve CSS
nesting: a rule body is kept verbatim, so a dictionary's own ``&`` nesting still
resolves against the scoped parent selector — exactly as it does under Yomitan.
"""

from __future__ import annotations

import html
import logging
import re

logger = logging.getLogger(__name__)

# Skip pathological stylesheets outright rather than spend time scoping them. A
# real dictionary styles.css is a few KB; Jitendex's is ~6 KB. 512 KB is far
# beyond any legitimate file and bounds the work a hostile zip can impose.
_MAX_STYLES_BYTES = 512 * 1024

# At-rules that wrap nested style rules. We recurse into their block and keep the
# wrapper; everything else (@import, @font-face, @charset, @keyframes, @page, …)
# is dropped — none carry scoped selectors, and @import/@font-face can fetch
# remote resources.
_CONDITIONAL_GROUP_AT_RULES = frozenset({"@media", "@supports", "@container", "@layer", "@scope"})

# Forbidden substrings/patterns in any rule's prelude or body. Mirrors the
# inline-style scrubbing in yomitan_renderer (url()/image funcs/expression/
# scheme handlers) and adds two emission-context guards:
#   * ``@import`` — remote stylesheet fetch.
#   * ``<``       — a ``</style>`` (or ``</STYLE >``) sequence would close the
#                   surrounding <style> element and let arbitrary HTML through;
#                   real CSS never needs a literal ``<``. Checked against the
#                   comment-stripped prelude (its comments are dropped before
#                   emission) but the raw body (emitted verbatim with comments).
# A match drops the whole rule (coarse but safe: a single tainted declaration
# forfeits its rule block, including any nested rules — legitimate dictionaries
# never trip this).
#
# ReDoS note: the image-function branches match an optional single vendor prefix
# (``-webkit-``/``-moz-``) anchored by a token-boundary lookbehind, NOT an
# unbounded ``[a-z-]*`` greedy prefix. A greedy prefix makes ``.search`` O(n²)
# on a long single-token prelude/body (it re-consumes the run from every start
# position) — a hostile under-cap styles.css would hang dictionary load. The
# anchored form fails in O(1) per position, so the whole scan stays O(n).
_FORBIDDEN_RE = re.compile(
    r"""(?ix)
    url\s*\( |
    (?<![a-z-])(?:-[a-z]+-)?(?:image-set|image-rect|cross-fade|element|image)\s*\( |
    paint\s*\( |
    src\s*\( |
    expression\s*\( |
    javascript: |
    vbscript: |
    @import |
    @charset |
    <
    """,
)

_CSS_ESCAPE_RE = re.compile(r"\\(?:(\r\n|[\n\r\f])|([0-9a-fA-F]{1,6})(?:\r\n|[ \t\n\r\f])?|([^\r\n\f]))")


def _decode_css_escapes(value: str) -> str:
    """Decode CSS escapes for security scanning only; emitted CSS stays verbatim."""

    def _replace(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            return ""
        if match.group(2) is None:
            return match.group(3) or ""
        codepoint = int(match.group(2), 16)
        if codepoint == 0 or codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
            return "\N{REPLACEMENT CHARACTER}"
        return chr(codepoint)

    return _CSS_ESCAPE_RE.sub(_replace, value)


def _has_forbidden(value: str) -> bool:
    return _FORBIDDEN_RE.search(_decode_css_escapes(value)) is not None


def css_string_escape(title: str) -> str:
    """Escape a dictionary title for use inside a CSS attribute-selector string.

    Backslash and double-quote are escaped per CSS string rules (matching
    Yomitan's ``addDictionaryScopeToCss``). ``<``/``>`` and control characters
    are stripped so a hostile title can neither break out of the ``<style>``
    element nor smuggle in markup; a real title (e.g. ``Jitendex.org
    [2026-06-06]``) is unaffected.

    Note: this CSS-string escaping intentionally differs from the HTML-attribute
    escaping the renderer applies to the same title (``html.escape``). For an
    exotic title containing ``<``/``>``/``&``/``"`` the scoped selector and the
    rendered ``data-dictionary`` attribute can therefore diverge, so the
    ``<style>`` block simply fails to match its own markup — fail-safe (no style
    applied, no bleed, no injection). Real titles never trip this.
    """
    escaped = title.replace("\\", "\\\\").replace('"', '\\"')
    return "".join(ch for ch in escaped if ch not in "<>" and ord(ch) >= 0x20)


def _iter_rules(css: str):
    """Yield ``(prelude, body)`` for each top-level rule in ``css``.

    ``body`` is ``None`` for a statement at-rule (``@import …;``) — no block.
    See ``_iter_rule_spans`` for how the text is split.
    """
    for start, open_idx, end, body in _iter_rule_spans(css):
        yield (css[start:end], None) if open_idx is None else (css[start:open_idx], body)


def _iter_rule_spans(css: str):
    """Yield ``(start, open_idx, end, body)`` for each top-level rule in ``css``.

    ``css[start:end]`` is the whole rule, with the whitespace and comments before
    it; ``css[start:open_idx]`` is its prelude and ``body`` the text inside its
    braces. A statement (``@import …;``) has ``open_idx`` and ``body`` ``None``.
    Strings, comments, and brace nesting inside a rule are respected so a
    ``{``/``}``/``;`` embedded in any of them does not split a rule prematurely.
    A backslash outside a string escapes the next character, as in the browser
    tokenizer, so ``\\{`` is ident text and never opens a block (the same applies
    in every scanner below).
    """
    i, n = 0, len(css)
    prelude_start = 0
    while i < n:
        ch = css[i]
        # Comment: skip to the closing */ (only outside the prelude-accumulation
        # sense — a comment inside a prelude is preserved by virtue of i moving).
        if ch == "/" and i + 1 < n and css[i + 1] == "*":
            end = css.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch == "\\":
            i += 2  # escape: the next char is ident text (e.g. ``\{``), as in the browser
            continue
        if ch in "\"'":
            i = _skip_string(css, i)
            continue
        if ch == "{":
            open_idx = i
            body, i = _read_block(css, i)
            yield prelude_start, open_idx, i, body
            prelude_start = i
            continue
        if ch == ";":
            # Statement (e.g. @import …;) — no block. Surface prelude+';' so the
            # scoper can decide to drop it.
            i += 1
            yield prelude_start, None, i, None
            prelude_start = i
            continue
        i += 1
    # Trailing junk without a closing brace is ignored.


def _skip_string(css: str, i: int) -> int:
    """Return the index just past the string literal starting at ``css[i]``.

    An unescaped newline ends the string as a bad-string without consuming the
    newline, as the browser tokenizer does (CSS Syntax 3, "consume a string
    token"). Reading on to the next quote would let a ``}`` after the newline
    close the rule in the browser while the scoper still saw string text, so
    the following rule would reach the card unscoped.
    """
    quote = css[i]
    i += 1
    n = len(css)
    while i < n:
        c = css[i]
        if c == "\\":
            i += 2
            continue
        if c == quote:
            return i + 1
        if c in "\n\r\f":
            return i
        i += 1
    return n


def _read_block(css: str, open_idx: int) -> tuple[str, int]:
    """Read a ``{ … }`` block opening at ``open_idx``.

    Returns ``(inner, next_index)`` where ``inner`` is the text between the
    braces and ``next_index`` points just past the closing ``}``. Brace
    nesting, strings, and comments inside are respected.
    """
    i = open_idx + 1
    n = len(css)
    depth = 1
    while i < n:
        c = css[i]
        if c == "/" and i + 1 < n and css[i + 1] == "*":
            end = css.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if c == "\\":
            i += 2
            continue
        if c in "\"'":
            i = _skip_string(css, i)
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return css[open_idx + 1 : i], i + 1
        i += 1
    # Unbalanced — treat the remainder as the block body.
    return css[open_idx + 1 : n], n


def _strip_css_comments(s: str) -> str:
    """Remove ``/* … */`` comments, leaving string literals intact."""
    out: list[str] = []
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if c == "/" and i + 1 < n and s[i + 1] == "*":
            end = s.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if c == "\\":
            out.append(s[i : i + 2])
            i += 2
            continue
        if c in "\"'":
            j = _skip_string(s, i)
            out.append(s[i:j])
            i = j
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _split_top_level_commas(prelude: str) -> list[str]:
    """Split a selector list on commas that sit outside (), [], and strings."""
    parts: list[str] = []
    depth = 0
    start = 0
    i, n = 0, len(prelude)
    while i < n:
        c = prelude[i]
        if c == "\\":
            i += 2
            continue
        if c in "\"'":
            i = _skip_string(prelude, i)
            continue
        if c in "([":
            depth += 1
        elif c in ")]":
            depth = max(0, depth - 1)
        elif c == "," and depth == 0:
            parts.append(prelude[start:i])
            start = i + 1
        i += 1
    parts.append(prelude[start:])
    return parts


def scope_dict_css(styles_css: str, dict_id: str, display_name: str | None = None) -> str:
    """Return ``styles_css`` scoped to one dictionary's glossary markup.

    Every top-level selector is prefixed with the stable-ID scope. When
    ``display_name`` is supplied, it also gets a legacy-title scope guarded by
    ``:not([data-dictionary-id])``. Conditional group at-rules are recursed into
    and preserved; unsafe rules and other at-rules are dropped (see module
    docstring).

    Returns ``""`` for empty input, oversized input, or input that scopes to
    nothing — callers treat that as "this dictionary contributes no styling".
    """
    if not styles_css or not styles_css.strip():
        return ""
    if len(styles_css) > _MAX_STYLES_BYTES:
        logger.debug("styles.css for %r exceeds %d bytes; skipping", dict_id, _MAX_STYLES_BYTES)
        return ""
    scopes: tuple[str, ...] = (f'.yomitan-glossary [data-dictionary-id="{css_string_escape(dict_id)}"]',)
    if display_name is not None:
        scopes += (
            f'.yomitan-glossary [data-dictionary="{css_string_escape(display_name)}"]:not([data-dictionary-id])',
        )
    return _scope_block(styles_css, scopes)


def _scope_block(css: str, scopes: tuple[str, ...]) -> str:
    """Scope every rule in one block of CSS. Used at top level and recursively
    for the body of conditional group at-rules."""
    out: list[str] = []
    for prelude, body in _iter_rules(css):
        stripped = _strip_css_comments(prelude).strip()
        if not stripped:
            continue
        if stripped.startswith("@"):
            rule = _scope_at_rule(stripped, body, scopes)
            if rule:
                out.append(rule)
            continue
        if body is None:
            continue  # bare statement that is not an at-rule — drop
        # Prelude check uses the comment-stripped text: prelude comments are
        # dropped on re-serialization (line below) so a ``<`` inside one can
        # never reach the output (Issue #89). Body is checked raw — it is emitted
        # verbatim with its comments, so a ``</style>`` in a body comment is real.
        if _has_forbidden(stripped) or _has_forbidden(body):
            logger.debug("Dropping dictionary CSS rule with forbidden construct: %s", stripped[:80])
            continue
        selectors = [s.strip() for s in _split_top_level_commas(stripped)]
        scoped = ", ".join(f"{scope} {selector}" for selector in selectors if selector for scope in scopes)
        if scoped:
            out.append(f"{scoped} {{{body.strip()}}}")
    return "\n".join(out)


def _scope_at_rule(prelude: str, body: str | None, scopes: tuple[str, ...]) -> str:
    """Scope a single at-rule. Recurse into conditional group rules, drop the
    rest (including statement at-rules like ``@import``)."""
    name = re.match(r"@[\w-]+", prelude)
    if name is None or name.group(0).lower() not in _CONDITIONAL_GROUP_AT_RULES:
        return ""
    if body is None:
        return ""  # a group at-rule with no block is malformed — drop
    if _has_forbidden(prelude):
        return ""
    inner = _scope_block(body, scopes)
    if not inner:
        return ""
    return f"{prelude.strip()} {{\n{inner}\n}}"


# ---------------------------------------------------------------------------
# Per-field pruning. The scoped sheet carries every rule of the dictionary, twice
# scoped; one field matches a fraction of them (Jitendex: 17 KB → ~5 KB), and
# the block is repeated in every styled field of every card, so dead selectors
# alone cost a 13k-card collection hundreds of MB. Only selectors under a
# dictionary scope are ever dropped, and only ones that cannot match the field.
# ---------------------------------------------------------------------------

_DICT_SCOPE = ".yomitan-glossary [data-dictionary"
_TITLE_SCOPE_OPEN = '.yomitan-glossary [data-dictionary="'
_TITLE_SCOPE_GUARD = "]:not([data-dictionary-id])"

# An exact-match data attribute in a selector. Any other operator (``|=``,
# ``^=``, ``~=``, …), a case flag (`` i]``), spaces inside the brackets or a
# single-quoted value fails to match, so it never counts as required. ``data-*``
# values match case-sensitively in HTML; the name does not, hence IGNORECASE.
_EXACT_DATA_ATTR_RE = re.compile(r'\[(data-[\w-]*)="([^"]*)"\]', re.IGNORECASE)

# Attributes in field HTML, however quoted: the renderer writes them, but Anki's
# editor re-serializes a field the user has edited.
_FIELD_ATTR_RE = re.compile(r"""([^\s"'<>/=]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""")


def _field_attribute_pairs(field_html: str) -> set[tuple[str, str]]:
    """Every ``(name.lower(), unescaped value)`` attribute pair in ``field_html``."""
    pairs: set[tuple[str, str]] = set()
    for match in _FIELD_ATTR_RE.finditer(field_html):
        value = next(v for v in match.group(2, 3, 4) if v is not None)
        pairs.add((match.group(1).lower(), html.unescape(value)))
    return pairs


def _outside_parentheses(selector: str) -> str:
    """``selector`` without anything inside ``(…)``: ``:not()``, ``:is()``,
    ``:where()`` and ``:has()`` arguments never make a literal required."""
    out: list[str] = []
    depth = 0
    i, n = 0, len(selector)
    while i < n:
        c = selector[i]
        if c in "\"'":
            j = _skip_string(selector, i)
            if depth == 0:
                out.append(selector[i:j])
            i = j
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(c)
        i += 1
    return "".join(out)


def _has_nested_block(body: str) -> bool:
    """Whether a rule body holds a nested rule (``& th { … }``)."""
    i, n = 0, len(body)
    while i < n:
        c = body[i]
        if c == "/" and i + 1 < n and body[i + 1] == "*":
            end = body.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if c == "\\":
            i += 2
            continue
        if c in "\"'":
            i = _skip_string(body, i)
            continue
        if c == "{":
            return True
        i += 1
    return False


def _is_title_scoped(selector: str) -> bool:
    """Whether ``selector`` carries ``scope_dict_css``'s legacy-title scope."""
    if not selector.startswith(_TITLE_SCOPE_OPEN):
        return False
    close = _skip_string(selector, len(_TITLE_SCOPE_OPEN) - 1)
    return selector.startswith(_TITLE_SCOPE_GUARD, close)


def _selector_is_dead(selector: str, present: set[tuple[str, str]], legacy_envelopes: bool) -> bool:
    if not selector.startswith(_DICT_SCOPE):
        return False
    if not legacy_envelopes and _is_title_scoped(selector):
        return True
    if "\\" in selector:
        return False  # an escape could hide or fake a literal: keep the selector
    return any(
        (name.lower(), value) not in present
        for name, value in _EXACT_DATA_ATTR_RE.findall(_outside_parentheses(selector))
    )


def prune_scoped_css(css: str, field_html: str, *, legacy_envelopes: bool) -> str:
    """``css`` without the dictionary-scoped selectors ``field_html`` cannot match.

    ``css`` is scoped dictionary CSS as ``scope_dict_css`` writes it, or the
    carried tail of an embedded block (which may also hold the RTL rule and CSS
    from older versions). A selector under a dictionary scope
    (``.yomitan-glossary [data-dictionary…``) is dead when:

    * it carries the legacy-title scope (``:not([data-dictionary-id])``) and
      ``legacy_envelopes`` is false: the field has no envelope without an ID,
      so the scope matches nothing in it; or
    * one of its exact ``[data-*="v"]`` literals outside parentheses is not an
      attribute of the field: every element it targets lies inside the field.

    A flat rule loses its dead selectors and goes when none is left. A rule
    with a nested block keeps its whole list until every selector is dead,
    because a nested ``&`` takes the specificity of the parent's full list.
    At-rules, statements and every other rule are copied byte-for-byte, so the
    result is a fixpoint: pruning it again against the same field is a no-op.
    """
    present = _field_attribute_pairs(field_html)
    out: list[str] = []
    pos = 0
    for start, open_idx, end, body in _iter_rule_spans(css):
        if open_idx is None or body is None:
            continue
        prelude = css[start:open_idx]
        stripped = _strip_css_comments(prelude).strip()
        if stripped.startswith("@"):
            continue
        selectors = [s.strip() for s in _split_top_level_commas(stripped)]
        live = [s for s in selectors if not _selector_is_dead(s, present, legacy_envelopes)]
        if len(live) == len(selectors):
            continue
        if not live:
            replacement = ""
        elif _has_nested_block(body):
            continue
        else:
            leading = prelude[: len(prelude) - len(prelude.lstrip())]
            replacement = f"{leading}{', '.join(live)} {css[open_idx:end]}"
        out.append(css[pos:start])
        out.append(replacement)
        pos = end
    out.append(css[pos:])
    return "".join(out).strip()
