"""zeyrek 1.1.0 behind the analyzer the tokenizer reads (spec §4.4, B.1; the Stage F spike in the tr plan).

Imported only by ``tokenizer.build_tagger``, function-locally, so zeyrek loads on first use.

``_readings`` calls zeyrek's pure-Python ``RuleBasedAnalyzer``: ``_ranked`` needs each reading's dictionary item, stem
and morpheme surfaces, which the ``Parse`` of the Rust analyzer (zeyrek-rs) leaves out. So the pack ships no zeyrek-rs.

``analyse`` orders readings by ``_ranked`` (plan decision 2).
"""

from __future__ import annotations

import collections
from pathlib import Path
from typing import Any

import zeyrek
from zeyrek import tr
from zeyrek.morphology import _normalize

from anki_miner.languages.tr.morphology import TrAnalysis, front_spelling, tr_casefold, upos

#: Readings of a lowercased word with no capital evidence: ``bize`` → ``Bize``, ``mu`` → ``Mu``.
MARKED_SECONDARY_POS = frozenset({"Prop", "Abbrv"})
#: Closed-class roots win a morpheme-count tie: ``bana`` is ``ben``, not ``banmak`` + optative.
CLOSED_CLASS_POS = frozenset({"Pron", "Postp", "Conj", "Det", "Ques"})
#: Direction words zeyrek also lists as postpositions (``kapıdan içeri``). That reading is unmined, and ``içeri gir`` has
#: the adverb.
_DIRECTIONS = frozenset({"aşağı", "dışarı", "içeri", "yukarı"})
_NO_APOSTROPHE = str.maketrans("", "", "'’ʼ")
_PARTICIPLES = frozenset({"PastPart", "FutPart"})


def _participle_stems(readings: list[Any]) -> set[str]:
    """Each verb reading's surface through its first participle: ``olmadığını`` → ``olmadığ`` (``ol+ma+dığ``)."""
    stems: set[str] = set()
    for reading in readings:
        if reading.dict_item.primary_pos.value != "Verb":
            continue
        surface = ""
        for morpheme, part in reading.morphemes:
            surface += part
            if morpheme.id_ in _PARTICIPLES:
                stems.add(surface)
                break
    return stems


def _secondary(item: Any) -> str:
    value = item.secondary_pos.value
    return "" if value in (None, "Unk") else str(value)


def _marked(item: Any) -> bool:
    return _secondary(item) in MARKED_SECONDARY_POS


def _lexeme(item: Any) -> tuple[str, str, str]:
    """Homograph items count as one word: ``uğur_Noun`` and ``uğur_Noun_1`` together outrank ``uğru`` "thief"."""
    return item.lemma, item.primary_pos.value, _secondary(item)


class TurkishAnalyzer:
    """``analyse(word)``: every distinct reading of one word, the card-front choice first."""

    def __init__(self) -> None:
        self._zeyrek = zeyrek.MorphAnalyzer(pure_python=True)
        self._family = self._family_counts()

    def _readings(self, word: str) -> list[Any]:
        """zeyrek's dictionary readings of one word, its apostrophe left out (``Ekim'de`` is ``ekim`` + locative).

        zeyrek keeps only the readings whose lemma has the word's circumflex, so the name ``Lâzım`` hid ``lazım``
        from ``lâzım``. When no common word is left, the word is read again without the circumflex.
        """
        normalized = _normalize(word.translate(_NO_APOSTROPHE))
        readings: list[Any] = self._zeyrek.analyzer.analyze(normalized)
        plain = tr.normalize_circumflex(normalized)
        if plain != normalized and all(_marked(reading.dict_item) for reading in readings):
            readings = self._zeyrek.analyzer.analyze(plain)
        return readings

    def _family_counts(self) -> collections.Counter[tuple[str, str, str]]:
        """How many of zeyrek's own ``first-10K`` surfaces have a reading with each lexeme (decision 2.5)."""
        counts: collections.Counter[tuple[str, str, str]] = collections.Counter()
        path = Path(zeyrek.__file__).parent / "resources" / "tr" / "first-10K"
        for line in path.read_text(encoding="utf-8").splitlines():
            word = line.strip()
            if word[:1].isalpha():
                counts.update({_lexeme(reading.dict_item) for reading in self._readings(word)})
        return counts

    def _ranked(self, readings: list[Any]) -> list[Any]:
        """Plan decision 2: a total, hash-seed-free order.

        zeyrek voices adjectives, so a lexicalised participle reads its verb's forms in fewer morphemes:
        ``olmadığını`` came out as the adjective ``olmadık``. An inflected adjective whose stem is a verb reading's
        surface through its participle is marked, so ``olmadığını`` mines ``olmak``; a bare ``beklenmedik`` keeps
        its adjective. An interjection is marked when a common word shares its spelling, not when only a name or an
        abbreviation does (``lan``, ``LAN``).
        """
        content = {
            tr_casefold(front_spelling(r.dict_item.lemma, ""))
            for r in readings
            if r.dict_item.primary_pos.value != "Interj" and not _marked(r.dict_item)
        }
        participles = _participle_stems(readings)

        def key(reading: Any) -> tuple[bool, bool, int, bool, int, int, str, str]:
            item = reading.dict_item
            primary = item.primary_pos.value
            shadowed = primary == "Interj" and tr_casefold(front_spelling(item.lemma, "")) in content
            participle = primary == "Adj" and bool(reading.suffix) and reading.stem in participles
            direction = primary == "Postp" and item.lemma in _DIRECTIONS
            return (
                not (primary == "Ques" and not reading.suffix),
                _marked(item) or shadowed or participle or direction,
                len(reading.morphemes),
                primary not in CLOSED_CLASS_POS,
                -self._family[_lexeme(item)],
                -len(reading.stem),
                item.lemma,
                item.id_,
            )

        return sorted(readings, key=key)

    def analyse(self, word: str) -> list[TrAnalysis]:
        """One ``TrAnalysis`` per distinct lemma and POS, in ``_ranked`` order; a verb's flags cover all its readings."""
        out: dict[tuple[str, str, str], TrAnalysis] = {}
        for reading in self._ranked(self._readings(word)):
            item = reading.dict_item
            secondary = _secondary(item)
            pos1 = upos(item.primary_pos.value, secondary)
            lemma = front_spelling(item.lemma, word)
            key = (lemma if pos1 == "PROPN" else tr_casefold(lemma), pos1, secondary)
            morphemes = {morpheme.id_ for morpheme, _surface in reading.morphemes} if pos1 == "VERB" else set()
            seen = out.get(key, TrAnalysis(*key))
            out[key] = TrAnalysis(
                *key, imperative=seen.imperative or "Imp" in morphemes, aorist=seen.aorist or "Aor" in morphemes
            )
        return list(out.values())
