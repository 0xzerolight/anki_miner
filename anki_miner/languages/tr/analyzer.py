"""zeyrek 0.2.0 behind the analyzer the tokenizer reads (spec §4.4, B.1; the Stage F spike in the tr plan).

Imported only by ``tokenizer.build_tagger``, function-locally, so zeyrek loads on first use.

zeyrek 0.2.0 fixed upstream (its PR #43) the four bugs this module used to patch with ported code: analyses that
drifted with history and followed ``PYTHONHASHSEED`` (``reddi``, ``adı``, ``tıbbı``), and suffix vowels harmonised
against the stem instead of the surface built so far (``konuşmalıyız``). Stock 0.2.0 analyses zeyrek's own
``first-10K`` list identically twice in a row and under hash seeds 0 and 2.

``_readings`` runs ``RuleBasedAnalyzer.analyze`` on zeyrek's normalised word, not ``MorphAnalyzer._parse``: 0.2.0's
``_parse`` reads ``X'suffix`` as the proper noun ``X`` alone and drops every dictionary reading (``Ekim'de`` lost
``ekim``, ``Mahkemesi'nde`` lost ``mahkeme``). The tokenizer's capital rule decides proper nouns instead.

``analyse`` orders readings by ``_ranked`` (plan decision 2).
"""

from __future__ import annotations

import collections
from pathlib import Path
from typing import Any

import zeyrek
from zeyrek.morphology import _normalize

from anki_miner.languages.tr.morphology import TrAnalysis, front_spelling, tr_casefold, upos

#: Readings of a lowercased word with no capital evidence: ``bize`` → ``Bize``, ``mu`` → ``Mu``.
MARKED_SECONDARY_POS = frozenset({"Prop", "Abbrv"})
#: Closed-class roots win a morpheme-count tie: ``bana`` is ``ben``, not ``banmak`` + optative.
CLOSED_CLASS_POS = frozenset({"Pron", "Postp", "Conj", "Det", "Ques"})
_APOSTROPHES = str.maketrans({"’": "'", "ʼ": "'"})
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


class TurkishAnalyzer:
    """``analyse(word)``: every distinct reading of one word, the card-front choice first."""

    def __init__(self) -> None:
        self._zeyrek = zeyrek.MorphAnalyzer()
        self._family = self._family_counts()

    def _readings(self, word: str) -> list[Any]:
        """zeyrek's dictionary readings of one word; see the module docstring for why not ``_parse``."""
        readings: list[Any] = self._zeyrek.analyzer.analyze(_normalize(word.translate(_APOSTROPHES)))
        return readings

    def _family_counts(self) -> collections.Counter[str]:
        """How many of zeyrek's own ``first-10K`` surfaces have a reading with each dictionary item (decision 2.5)."""
        counts: collections.Counter[str] = collections.Counter()
        path = Path(zeyrek.__file__).parent / "resources" / "tr" / "first-10K"
        for line in path.read_text(encoding="utf-8").splitlines():
            word = line.strip()
            if word[:1].isalpha():
                counts.update({reading.dict_item.id_ for reading in self._readings(word)})
        return counts

    def _ranked(self, readings: list[Any]) -> list[Any]:
        """Plan decision 2: a total, hash-seed-free order.

        zeyrek 0.2.0 voices adjectives, so a lexicalised participle reads its verb's forms in fewer morphemes:
        ``olmadığını`` came out as the adjective ``olmadık``. An inflected adjective whose stem is a verb reading's
        surface through its participle is marked, so ``olmadığını`` mines ``olmak``; a bare ``beklenmedik`` keeps
        its adjective.
        """
        content = {
            tr_casefold(front_spelling(r.dict_item.lemma, ""))
            for r in readings
            if r.dict_item.primary_pos.value != "Interj"
        }
        participles = _participle_stems(readings)

        def key(reading: Any) -> tuple[bool, bool, int, bool, int, int, str, str]:
            item = reading.dict_item
            primary = item.primary_pos.value
            shadowed = primary == "Interj" and tr_casefold(front_spelling(item.lemma, "")) in content
            participle = primary == "Adj" and bool(reading.suffix) and reading.stem in participles
            return (
                not (primary == "Ques" and not reading.suffix),
                _secondary(item) in MARKED_SECONDARY_POS or shadowed or participle,
                len(reading.morphemes),
                primary not in CLOSED_CLASS_POS,
                -self._family[item.id_],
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
