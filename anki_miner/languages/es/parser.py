"""Spanish SubtitleParser factory: the shared spaced factory plus the form-of front repair (``_spaced/form_of.py``).

The verb repair in the tagger (``es/tokenizer.py``) fronts attested infinitives; this one is for what it leaves
behind, a lemma wty-es-en does not list: ``tía`` -> ``tir``, ``reconoces`` -> ``reconoz``, ``tenés`` -> ``tenés``.
Measured over the 8,000 most common OpenSubtitles forms tagged alone and one Argentine film's opening:

* **Surface first, then the lemma.** The model's invented lemma is often a form of an unrelated verb: lemma-first
  made ``feria`` ``feriar``, ``dios`` ``dar`` and ``afuera`` ``aforar``. The second, lemma-first pass takes what the
  surface leaves open: ``órdenes`` names ``orden`` and ``órden``, and ``órden`` names ``orden``.
* **A word stays the front.** wty-es-en files an alternative spelling (``vídeo`` of ``video``), a diminutive
  (``autito``) and a feminine noun (``enfermera`` of ``enfermero``) only as a form row. Where the text has that word
  or its inflection, the lemma is right.
* **A masculine is no form of its feminine.** ``pibes`` is filed as the plural of ``pibe`` and as the masculine
  plural of ``piba``; the second row is not read, so the first decides.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from anki_miner.languages._spaced.form_of import FormOfLemmaPass, form_targets, is_lemma_row, lemma_row_targets
from anki_miner.languages._spaced.pos import UPOS_ALLOWED

if TYPE_CHECKING:  # annotation-only: services must not load at profile build
    from anki_miner.services.morphology import AttestLookup, FormLookup

_RULES_RE = re.compile(r'data-inflection="([^"]*)"')
#: Labels of a form row whose key is a word of its own; a misspelling is filed as an alternative too.
_OWN_WORD = frozenset({"alternative", "diminutive", "augmentative", "superlative"})

Row = tuple[str, str]


def _labels(content: str) -> set[str]:
    return {word for rules in _RULES_RE.findall(content) for word in html.unescape(rules).split()}


def es_row_targets(content: str, tags: str) -> list[str] | None:
    """The default row reading, minus the rows that file a masculine under its feminine (module docstring)."""
    targets = lemma_row_targets(content, tags)
    if targets:
        labels = _labels(content)
        if "masculine" in labels and "feminine" not in labels and all(target.endswith("a") for target in targets):
            return []
    return targets


def _is_own_word(pos1: str, rows: Iterable[Row]) -> bool:
    """Whether *rows*, a lemma's, file it as a word of its own though only as form rows."""
    for content, tags in rows:
        if is_lemma_row(tags):
            continue
        labels = _labels(content)
        if labels & _OWN_WORD and "misspelling" not in labels:
            return True
        if pos1 == "NOUN" and "female" in labels:  # "female equivalent"
            return True
    return False


class SpanishFormOfPass:
    """``token_post_pass``: the form-of repair, surface first and then lemma first, over the lemmas that are no word."""

    def __init__(self) -> None:
        self._passes = (
            FormOfLemmaPass(row_targets=es_row_targets),
            FormOfLemmaPass(surface_first=False, row_targets=es_row_targets),
        )

    def __call__(self, tokens: list[Any], attest: AttestLookup | None, forms: FormLookup | None) -> list[Any]:
        if forms is None:
            return tokens
        content = [token for token in tokens if token.feature.pos1 in UPOS_ALLOWED]
        if not content:
            return tokens
        rows = forms(
            list(dict.fromkeys(key for token in content for key in (token.feature.lemma, token.surface.lower())))
        )
        loose = [token for token in content if not self._keeps(token, rows)]
        for repair in self._passes:
            repair(loose, attest, forms)  # repairs in place: the line keeps its order
        return tokens

    @staticmethod
    def _keeps(token: Any, rows: dict[str, list[Row]]) -> bool:
        """The lemma is a word of its own, and the one the text has: the surface, or named by the surface's rows."""
        lemma, surface = token.feature.lemma, token.surface.lower()
        if not _is_own_word(token.feature.pos1, rows.get(lemma, ())):
            return False
        return lemma == surface or any(
            lemma in form_targets(content) for content, tags in rows.get(surface, ()) if not is_lemma_row(tags)
        )


def create_parser(config: Any, **kwargs: Any) -> Any:
    from anki_miner.languages._spaced import create_spaced_parser

    kwargs.setdefault("token_post_pass", SpanishFormOfPass())
    return create_spaced_parser(config, **kwargs)
