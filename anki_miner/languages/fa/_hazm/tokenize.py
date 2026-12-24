"""hazm's word split (``word_tokenizer.py:63``), as spans.

Upstream pads its punctuation pattern with spaces and splits the result, which
loses every offset. Mining needs the offsets: a surface is always a verbatim
slice of the normalised line, so the same alternation runs as a scanner here and
the token list is derived from the spans, not the other way round.

``join_verb_parts`` is deliberately absent: it glues "gofte shode ast" into one
underscore-joined token, which is not a slice of any line.
"""

from __future__ import annotations

import re

#: hazm's pattern, alternative for alternative:
#: ``([\N{ARABIC QUESTION MARK}!?]+|[\d.:]+|[:.,;>)]}"<([{/\\])`` -- a run of
#: terminators, a number/clock run, then a single punctuation mark. The last two
#: alternatives are this port's addition: a word, and any other mark on its own.
#: Upstream never meets a dash, an ellipsis or a curly quote touching a word,
#: because its Normalizer rewrites or spaces them out first; ``fa_normalize``
#: leaves the user's text alone, so they come off here.
_PUNCTUATION = (
    ":."
    "\N{ARABIC COMMA}"
    "\N{ARABIC SEMICOLON}"
    "\N{RIGHT-POINTING DOUBLE ANGLE QUOTATION MARK}"
    "\N{LEFT-POINTING DOUBLE ANGLE QUOTATION MARK}"
    r"\]\)\}\[\({/\\\""
)
_TERMINATORS = "\N{ARABIC QUESTION MARK}" + "!?"

#: In-word characters: letters and digits, the joiners, and the combining marks
#: (category Mn, which ``\w`` leaves out: the hamza of xane-ye). A hyphen counts
#: between two of them only.
_IN_WORD = (
    r"(?:[^\W_]|["
    "\N{ZERO WIDTH NON-JOINER}\N{ZERO WIDTH JOINER}"
    "\N{COMBINING GRAVE ACCENT}-\N{COMBINING LATIN SMALL LETTER X}"
    "\N{ARABIC FATHATAN}-\N{ARABIC WAVY HAMZA BELOW}"
    "\N{ARABIC LETTER SUPERSCRIPT ALEF}"
    "\N{ARABIC SMALL HIGH LIGATURE SAD WITH LAM WITH ALEF MAKSURA}-\N{ARABIC SMALL LOW MEEM}"
    "])"
)

_TOKEN_RE = re.compile(f"[{_TERMINATORS}]+" r"|[\d.:]+" f"|[{_PUNCTUATION}]" f"|{_IN_WORD}+(?:-{_IN_WORD}+)*" r"|\S")


def iter_spans(text: str) -> list[tuple[int, int]]:
    """``(start, end)`` for every token, in order, never overlapping."""
    return [match.span() for match in _TOKEN_RE.finditer(text)]


def split_words(text: str) -> list[str]:
    """The tokens themselves, each a verbatim slice of *text*."""
    return [text[start:end] for start, end in iter_spans(text)]
