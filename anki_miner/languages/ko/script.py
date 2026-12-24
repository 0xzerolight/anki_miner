"""Korean script classification, normalisation, sentence rules, dict folding.

NFC normalisation is not cosmetic: macOS filenames and some subtitle sources
carry NFD hangul, where 학 is three conjoining jamo. Un-composed text compares
unequal to every dictionary key, so normalisation runs before any lookup,
storage or known-word comparison.

contains_target_script is the ingestion/mining gate: Korean accepts hangul OR
han, because Sino-Korean words appear in hanja in subtitles and dictionaries and
a hangul-only gate would silently drop them.
"""

from __future__ import annotations

import re
import unicodedata

from anki_miner.languages.profile import ROW_READING_ATTR, ScriptFilterOption, SentenceRules
from anki_miner.utils.ja_normalize import is_cjk_ideograph

#: Hangul syllables plus every jamo block: conjoining (U+1100-11FF),
#: compatibility (U+3130-318F), extended-A (U+A960-A97F), extended-B
#: (U+D7B0-D7FF). Decomposed text hits the jamo blocks, not the syllable block.
#: No shared helper covers hangul, so the table lives here.
_HANGUL_RANGES: tuple[tuple[int, int], ...] = (
    (0xAC00, 0xD7A3),
    (0x1100, 0x11FF),
    (0x3130, 0x318F),
    (0xA960, 0xA97F),
    (0xD7B0, 0xD7FF),
)


def is_hangul(char: str) -> bool:
    """True when *char* is a hangul syllable or jamo."""
    code = ord(char)
    return any(low <= code <= high for low, high in _HANGUL_RANGES)


def is_hanja(char: str) -> bool:
    """True when *char* is a CJK ideograph.

    Delegates to the shared ported range table (utils/ja_normalize.py:126)
    rather than keeping a second copy: it already carries U+F900-FAFF, the
    compatibility block where Korean sources put the dual-reading hanja
    (樂 = U+F914 락 / U+F95C 악), plus every extension block. Ideograph
    membership is language-neutral; only the name here is Korean.
    """
    return is_cjk_ideograph(char)


def ko_normalize(text: str) -> str:
    """Normalise Korean text to NFC (jamo composition)."""
    return unicodedata.normalize("NFC", text)


#: Korean prose mixes CJK terminators (rips from CJK tooling) with the ASCII set,
#: and unlike Japanese it is space-delimited, so the splitter rejoins fragments
#: on spaces instead of concatenating them bare. Books write dialogue in “ ” and
#: inner speech in ‘ ’, so those pairs nest like the brackets: without them a
#: quoted “엄마, 나 왔어! 밥 있어?” is cut into two cards at the "!".
KO_SENTENCE_RULES = SentenceRules(
    terminators=frozenset("。｡！？!?‼⁉⁇⁈."),
    ellipses=frozenset("…‥"),
    openers=frozenset("「｢『（〔［｛〈《【([{｟〝“‘"),
    closers=frozenset("」｣』）〕］｝〉》】)]}｠〟”’"),
    space_aware=True,
)


class KoreanScript:
    """ScriptSupport for Korean.

    The two boolean config fields are the language-scoped script-exclusion
    slots; their names are JA-historical (they are in LANGUAGE_SCOPED_FIELDS and
    each profile decides what its own options mean), and no new setting is
    introduced for Korean.
    """

    def filter_options(self) -> tuple[ScriptFilterOption, ...]:
        """Script filters offered in Settings -> Word Filters for Korean."""
        return (
            ScriptFilterOption(
                option_id="hangul_only",
                label="Exclude hangul-only words",
                config_field="exclude_hiragana_only_words",
            ),
            ScriptFilterOption(
                option_id="hanja_containing",
                label="Exclude words containing hanja",
                config_field="exclude_katakana_only_words",
            ),
        )

    def matches(self, option_id: str, form: str) -> bool:
        """True when *form* belongs to the class named by *option_id*."""
        text = ko_normalize(form)
        if not text:
            return False
        if option_id == "hangul_only":
            return all(is_hangul(c) for c in text)
        if option_id == "hanja_containing":
            return any(is_hanja(c) for c in text)
        return False

    def contains_target_script(self, text: str) -> bool:
        """True when *text* contains hangul or hanja."""
        return any(is_hangul(c) or is_hanja(c) for c in text)


#: Both row shapes of the yomitan-ko-dic builds are read below. An installed
#: 1.0.0 copy never updates itself (its index.json names no update URL), so its
#: shape stays supported beside 2.0.0's.
#:
#: A KRDICT row that only redirects (카톨릭 → 가톨릭, 1.0.0's 팔-(팔고, 팔아…)→ 팔다)
#: carries the arrow and no English gloss.
_POINTER = "→"
_ENGLISH_GLOSS = 'lang="en"'
#: The row's headword as rendered: its first bold Korean span in 1.0.0, its
#: ``hw`` span in 2.0.0, which prints one only for a homograph or an affix.
_HEADWORD = re.compile(r'(?:lang="ko" style="font-weight: bold"|data-sc-class="hw")>([^<]*)<')
#: The hangul of a hanja-keyed row in 2.0.0, which prints only the hanja: the
#: reading of the row the definition opens on, as the provider writes it out.
_ROW_READING = re.compile(rf'{ROW_READING_ATTR}="([^"]*)"')
#: KRDICT's beginner grade (초급), one tag token: 1.0.0's emoji, 2.0.0's star.
_BASIC_GRADES = frozenset({"⭐⭐⭐", "★★★"})


def _row_headword(content: str) -> str:
    """The headword *content* prints first, or "" when it prints none."""
    match = _HEADWORD.search(content)
    return match.group(1) if match else ""


def _is_affix(headword: str) -> bool:
    """True for an affix or ending headword, hyphenated on the side it attaches (-하다, 맨-)."""
    return headword.startswith("-") or headword.endswith("-")


def krdict_headword(definition_html: str) -> str:
    """The hangul headword of the row the definition opens on when it is all syllables, else "".

    KRDICT keys a Sino-Korean word's hanja row on the hanja (學校). 1.0.0 bolds
    the hangul headword in its content (학교 〔學校〕); 2.0.0 keeps it in the
    reading column, which reaches the HTML as ``ROW_READING_ATTR``. Syllables
    only (U+AC00-U+D7A3): an affix headword (-물) or a spaced phrase is no card
    front. Only the markup is checked, not the dictionary: any row with that
    attribute, or whose first printed headword is all syllables, yields it.
    """
    reading = _ROW_READING.search(definition_html)
    headword = reading.group(1) if reading else _row_headword(definition_html)
    if headword and all("\uac00" <= ch <= "\ud7a3" for ch in headword):
        return headword
    return ""


class KoreanDictKeys:
    """DictKeyFolding for Korean: NFC only, Rule-A-only homograph mask.

    No kana ladder and no Rule B: Japanese Rules A'/B reconcile kana spellings
    against kanji headwords, which has no Korean analogue. Rule A - term-exact
    rows win, plus the same-content carve-out that preserves the dedup-before-cap
    tag union - is the whole policy. Arity and return mirror
    services/dictionary/storage.py:247 exactly, ``lemma`` default included.
    """

    def fold_term(self, s: str) -> str:
        """Fold a lookup/storage term key."""
        return unicodedata.normalize("NFC", s)

    def fold_reading(self, s: str | None) -> str | None:
        """Fold a reading key (Korean readings are hangul; NFC only)."""
        return None if s is None else unicodedata.normalize("NFC", s)

    def homograph_keep_mask(self, word: str, rows: list[tuple[str, str]], lemma: str | None = None) -> list[bool]:
        """Rule-A-only keep mask aligned to *rows* ((term, content) pairs)."""
        term_exact = [term == word for term, _ in rows]
        if not any(term_exact):
            return [True] * len(rows)
        exact_contents = {content for (_, content), ex in zip(rows, term_exact, strict=True) if ex}
        return [ex or content in exact_contents for (_, content), ex in zip(rows, term_exact, strict=True)]

    def front_in_reading(self, word: str, content: str) -> bool:
        """True when *content* is a row whose hangul headword only its reading column may hold.

        An all-hanja *word*, the one kind ``KoHanjaHook`` moves off the front,
        and no affix row: 2.0.0 files -물 under 物 with the reading 물, which is
        no card front.
        """
        return bool(word) and all(is_hanja(ch) for ch in word) and not _is_affix(_row_headword(content))

    def sense_rank(self, content: str, tags: str, pos: str | None) -> int:
        """Where a KRDICT row sorts among the rows sharing its term/reading priority.

        KRDICT 1.0.0 gives every row score 0 and sequence 1, so without this
        the homograph number orders them: 먹다 1 "be deaf" opened the card before
        먹다 2 "eat", the -하다 suffix before the verb 하다, and 팔's stem pointer
        (팔- → 팔다) before "arm" - 22 of 197 and 19 of 151 cards on two
        dialogue corpora. 2.0.0 scores its rows by grade, then homograph number,
        which still puts -하다 first. ``3`` for a pointer row (an arrow and no
        English gloss); ``2`` for an affix or ending row, whose headword starts
        or ends with a hyphen (-하다, 맨-); ``0`` for a row of the beginner grade
        (⭐⭐⭐, or ★★★ in 2.0.0), a tag of its own beside the part of speech;
        ``1`` for every other row. Nothing is dropped, and storage keeps the
        score and index order inside each rank. ``pos`` is part of the one
        cross-language signature and unused: KRDICT's part-of-speech tags are
        English words (Verb, Noun), not the tokenizer's Sejong tags.
        """
        if _POINTER in content and _ENGLISH_GLOSS not in content:
            return 3
        if _is_affix(_row_headword(content)):
            return 2
        return 1 if _BASIC_GRADES.isdisjoint(tags.split(" ")) else 0
