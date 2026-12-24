"""Portuguese SubtitleParser factory: the shared spaced factory plus the form-of front repair (``_spaced/form_of.py``).

Enclisis is handled in the tokenizer (``pt/tokenizer.py``), where the model sees the split words. The
repair is for what ``pt_core_news_sm``'s lemmatizer leaves behind: it backs off to the surface
(``sinto``, ``tens``, ``maçãs``) or invents a lemma (``Diga`` -> ``digar``), and wty-pt-en's form-of
rows name the lemma. It reads the tagger's lemma before the surface (``surface_first=False``): over 77
ordinary subtitle cues that order fixed 24 of 38 wrong fronts and broke none, where surface-first broke
7 whose surface is a headword of its own (``vamos`` for ``ir``, ``pais`` for ``pai``, ``calças``).

wty-pt-en files a word both countries spell their own way under one of the spellings, and the other as a form row
of it (``bebê`` of ``bebé``, ``embreagem`` of ``embraiagem``). ``pt_row_targets`` reads such a row as a headword, so
the card keeps the spelling the subtitle has. Only a standard spelling counts: an obsolete one still names its word.
"""

from __future__ import annotations

import html
import re
from typing import Any

from anki_miner.languages._spaced.form_of import lemma_row_targets

_RULES_RE = re.compile(r'data-inflection="([^"]*)"')
_COUNTRIES = frozenset({"Brazil", "Portugal"})


def pt_row_targets(content: str, tags: str) -> list[str] | None:
    """The default row reading, with one country's standard spelling read as a headword (module docstring)."""
    labels = {word for rules in _RULES_RE.findall(content) for word in html.unescape(rules).split()}
    if "standard" in labels and labels & _COUNTRIES:
        return None
    return lemma_row_targets(content, tags)


def create_parser(config: Any, **kwargs: Any) -> Any:
    from anki_miner.languages._spaced import create_spaced_parser
    from anki_miner.languages._spaced.form_of import FormOfLemmaPass

    kwargs.setdefault("token_post_pass", FormOfLemmaPass(surface_first=False, row_targets=pt_row_targets))
    return create_spaced_parser(config, **kwargs)
