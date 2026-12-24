"""zh card render hooks (spec 9.1).

Each hook returns LOGICAL ``anki_fields`` keys; EpisodeProcessor phase 5 merges
them into ``extra_fields`` and ``anki_note_builder`` maps key -> Anki field name.
An unmapped key is skipped by the existing empty-name rule, so every hook field
is opt-in exactly like frequency/pitch/expression_audio.
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any

from anki_miner.languages.zh.reading import pinyin_syllables, syllable_tone
from anki_miner.languages.zh.variants import is_traditional, to_traditional

if TYPE_CHECKING:  # annotation-only: keeps profile.py's resource_catalog import out of the runtime path
    from anki_miner.config.config import AnkiMinerConfig
    from anki_miner.languages.profile import CardRenderHook

# CC-CEDICT writes classifiers inline in the gloss: "CL:家[jia1],個|个[ge4]".
# MarvNC's Yomitan packs (zh CC-CEDICT, yue CC-CEDICT.Canto) style the "CL:"
# as a label and each classifier as a ruby link, a pair joined by a full-width
# ｜, so the gloss's text reads "CL:個｜个,件" or "inn (CL:家)". Matched on
# _gloss_text: capture the first group, stop at a separator or a bracket.
_CL_RE = re.compile(r"CL\s*:\s*([^\s;,()]+)")
_PAIR_RE = re.compile(r"[|｜]")
#: A block boundary is a newline in the text, so a classifier that ends one
#: gloss item never runs into the next item's text.
_BLOCK_TAGS = frozenset({"br", "div", "li", "ol", "ul", "p"})
#: Not gloss text: ruby readings (the pack's pinyin over each classifier) and
#: the stylesheet attach_card_style_block appends to the card definition.
_SKIPPED_TAGS = frozenset({"rt", "rp", "style", "script"})
# 1 red / 2 orange / 3 green / 4 blue / 5 grey (surveyed convention, spec 9.1).
# The hex is the fallback a note type renders unless it sets --amn-tone-*
# values of its own; Anki Miner Note sets none and reaches 4.5:1 in both themes
# through its brightness filter. The fallback's
# lightness sits in the one band that clears 3.5:1 on BOTH a stock white Anki
# card and Anki night mode (#2f2f31): a fixed colour cannot adapt to the theme,
# and 4.5:1 on white would force under 3:1 on night mode.
_TONE_COLORS = {
    1: "var(--amn-tone-red, #e75353)",
    2: "var(--amn-tone-orange, #be7500)",
    3: "var(--amn-tone-green, #199a39)",
    4: "var(--amn-tone-blue, #4286e5)",
    5: "var(--amn-tone-grey, #868686)",
}


class ZhMeasureWordHook:
    """Measure word / classifier, best-effort from the fetched CC-CEDICT gloss.

    CC-CEDICT writes a two-script classifier as ``trad|simp`` (``CL:輛|辆``; the
    Yomitan packs render it ``輛｜辆`` with pinyin ruby), so the half the card shows follows ``config.script_variant`` — printing both
    put a traditional glyph on a simplified learner's card and read as two
    classifiers. The halves are PICKED, never converted: ``to_script`` does not
    fold 隻 to 只, and the dictionary already supplies the pair.

    With no variant set ("As written", and every yue card) the card's script is
    read off the text itself, front before sentence, and ``prefer`` is the
    answer when neither carries a script — a front spelt the same in both
    (狗, 朋友, and every Cantonese-only glyph), or an install with no OpenCC,
    which is what ``anki-miner[yue]`` is. yue therefore builds this hook
    traditional-first; zh takes the default.

    First classifier only, deliberately: a word with several (``CL:部,片,張|张``)
    gets the one CC-CEDICT lists first, not a list the field cannot hold.
    """

    def __init__(self, prefer: str = "simplified") -> None:
        self._prefer = prefer

    def field_names(self) -> tuple[str, ...]:
        return ("measure_word",)

    def render(self, word: Any, *, config: AnkiMinerConfig) -> dict[str, str]:
        match = _CL_RE.search(_gloss_text(getattr(word, "definition_html", "") or ""))
        if not match:
            return {}
        halves = [part.split("[")[0].strip() for part in _PAIR_RE.split(match.group(1))]
        halves = [half for half in halves if half]
        if not halves:
            return {}
        if len(halves) == 1:
            return {"measure_word": halves[0]}
        return {"measure_word": halves[-1] if self._wants_simplified(word, config) else halves[0]}

    def _wants_simplified(self, word: Any, config: AnkiMinerConfig) -> bool:
        """Whether the card's script is simplified, from the setting or the text."""
        variant = getattr(config, "script_variant", "")
        if variant:
            return variant == "simplified"
        for text in (getattr(word, "mined_form", ""), getattr(word, "sentence", "")):
            simplified = _script_is_simplified(text or "")
            if simplified is not None:
                return simplified
        return self._prefer == "simplified"


class _GlossText(HTMLParser):
    """A rendered gloss's visible text, without ruby readings, a newline at each block."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipped = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIPPED_TAGS:
            self._skipped += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED_TAGS:
            self._skipped = max(0, self._skipped - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skipped:
            self.parts.append(data)


def _gloss_text(markup: str) -> str:
    """The text of a definition as a reader sees it; plain text comes back as it is."""
    parser = _GlossText()
    parser.feed(markup)
    parser.close()
    return "".join(parser.parts)


def _script_is_simplified(text: str) -> bool | None:
    """Which script ``text`` is written in, or ``None`` when it does not say.

    Traditional evidence is tested first: a text with a simplified spelling of
    its own (裏, 汽車) is traditional, whichever standard spelt it. Only then
    does a text with a traditional spelling of its own count as simplified.
    :func:`is_traditional` is False and ``to_traditional`` returns its input
    when OpenCC is absent, so an install without it answers ``None`` for
    everything rather than guessing.
    """
    if is_traditional(text):
        return False
    if to_traditional(text) != text:
        return True
    return None


class ZhTraditionalHook:
    """Traditional-variant field; omitted when the form is script-invariant.

    ``to_traditional`` returns its input UNCHANGED both when OpenCC is missing
    and when the conversion raises, so "output == input" is the only signal for
    "no variant" there is — emitting it anyway would put a simplified spelling
    in the traditional field on every machine without OpenCC.

    A front that is already traditional is skipped before that: under "As
    written" it keeps the source spelling, and s2tw would answer with a
    DIFFERENT traditional spelling of the same word (裏面 -> 裡面,
    怎麽 -> 怎麼), which is not the variant this field promises.
    """

    def field_names(self) -> tuple[str, ...]:
        return ("expression_traditional",)

    def render(self, word: Any, *, config: AnkiMinerConfig) -> dict[str, str]:
        del config  # script_variant selects the CARD FRONT, not this extra field
        form = getattr(word, "mined_form", "") or ""
        if not form or is_traditional(form):
            return {}
        traditional = to_traditional(form)
        return {"expression_traditional": traditional} if traditional != form else {}


class ZhToneColorHook:
    """Pinyin for the extra field, tone-coloured when the config asks for it.

    ``config.reading_tone_color`` is the language-scoped field 2A.11 added; this
    hook is its only consumer, so it must reach the setting or the setting does
    nothing. Off, the field carries the same plain pinyin ``word_pinyin`` puts
    in the reading field.

    Inline ``style`` on purpose: the card must carry its own styling, never a
    note-type-global stylesheet (same rule as the glossary style block). Both
    branches escape — this is an HTML field either way, and real pinyin has
    nothing to escape, so the off branch stays character-identical to the plain
    reading.

    Syllables are joined with a SPACE, not concatenated: pinyin is a
    romanisation whose word boundaries are the spaces (yín háng, not yínháng),
    and the coloured field has to read like the plain one beside it.

    The syllables are the word's OWN reading, split back apart, not a fresh
    reading of the front: the two fields sit next to each other on the card and
    a dictionary-reconciled reading would otherwise be coloured as the reading
    it replaced. Recomputing is the fallback for a word that carries none —
    a front with no entry, or any caller that is not a mined word.
    """

    def field_names(self) -> tuple[str, ...]:
        return ("expression_pinyin",)

    def render(self, word: Any, *, config: AnkiMinerConfig) -> dict[str, str]:
        reading = (getattr(word, "expression_reading", "") or "").split()
        syllables = (
            [(piece, syllable_tone(piece)) for piece in reading]
            if reading
            else pinyin_syllables(getattr(word, "mined_form", "") or "")
        )
        if not syllables:
            return {}
        if not config.reading_tone_color:
            return {"expression_pinyin": " ".join(html.escape(text) for text, _ in syllables)}
        spans = " ".join(
            f'<span style="color:{_TONE_COLORS.get(tone, _TONE_COLORS[5])}">{html.escape(text)}</span>'
            for text, tone in syllables
        )
        return {"expression_pinyin": spans}


ZH_RENDER_HOOKS: tuple[CardRenderHook, ...] = (ZhMeasureWordHook(), ZhTraditionalHook(), ZhToneColorHook())
