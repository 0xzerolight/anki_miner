"""Korean tokenizer: kiwipiepy behind the shared parse lock, emitting duck tokens.

build_tagger() is the name tagger_provider's generic non-ja branch resolves
(importlib.import_module("anki_miner.languages.ko.tokenizer").build_tagger()),
so Korean needs NO ko-specific code in tagger_provider and the built tagger is
stored in the process-wide {lang: tagger} cache rather than returned past it.
LockedTagger is reused verbatim from the ja stack (services/tagger.py:40): the
app's concurrent mining tabs hammer one instance, and one uncontended acquire
per subtitle line is the whole cost.

Tokens are anki_miner.languages.token.LanguageToken - the fugashi-shaped duck
token for NON-ja tokenizers. It is deliberately NOT services.morphology.
SyntheticToken: that class's isinstance gates (morphology.py:531, :581) drive
ja-only attested-reading and span-replacement passes a Korean token must never
enter.

surface is the VERBATIM SOURCE SLICE text[tok.start:tok.end], not tok.form:
kiwi restores irregular stems (걸어 -> 걷) and z_coda-splits colloquial codas, and
morphology.iter_token_spans locates each token with str.find from a running
cursor, dropping anything it cannot find. The dictionary form survives on
feature.lemma, which is what the mined-form policy reads.

POS is two-level, like zh's (coarse pos1, full flag in pos2) and like UniDic's
(名詞/固有名詞): pos1 is the two-letter Sejong class, pos2 the full base tag when
it differs. The shared gate tests pos2 against excluded_subtypes
(morphology.py:1071), so a flat one-level tag would make KO_EXCLUDED_SUBTYPES
dead config - see languages/ko/morphology.py.

Z_CODA tokens are dropped here. kiwi synthesises them from a colloquial coda
fused onto an ending (먹었어욥 -> ... + ᆸ/Z_CODA); the jamo does not stand alone in
the source line and its span overlaps the token before it, so it carries no
mineable content and would only desynchronise iter_token_spans' running cursor.
z_coda=True still matters: without it the whole colloquial form is swallowed
into one unanalysable NNG.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterable, Sequence
from importlib.util import find_spec
from typing import Any

from anki_miner.languages.ko.availability import KO_FROZEN_MODEL_REASON, KO_MODEL_DOWNLOAD_HINT
from anki_miner.languages.ko.overrides import KO_PRE_ANALYZED_FORMS, KO_PRE_ANALYZED_SCORE
from anki_miner.languages.token import LanguageToken
from anki_miner.services.tagger import LockedTagger, PrefetchedResults
from anki_miner.utils.logging_ext import log_summary

logger = logging.getLogger(__name__)

#: kiwi's own synthetic coda tag - never mined, never emitted (see docstring).
Z_CODA_TAG = "Z_CODA"


def resolve_model_path() -> str | None:
    """Return the Kiwi ``model_path``, or None to let Kiwi resolve it itself.

    The ladder, in order:

    1. The ``kiwipiepy_model`` PACKAGE. A pip install with the ``[ko]`` extra and
       every dev/CI env has it, and Kiwi's own native loader finds it — so the
       answer is None and nothing about those environments changes.
    2. The in-app download PACK (``services.language_pack_installer``), or the
       pre-pack ``ko_model/`` directory it still reads. The frozen bundle
       deliberately excludes the ~88 MB model, so this is the path a bundled
       install takes once the user has downloaded it.
    3. Neither: raise ``ImportError`` naming the download. ``tagger_provider``
       chains it into the ``ValueError`` every caller already handles, so the
       reason reaches the user instead of a bare "No tokenizer registered". A
       frozen build gets the pack-naming sentence (no pip to point at); a pip
       install gets the package-naming one, shared verbatim with
       ``availability.ko_missing_required_reason``.

    Resolved through ``find_spec`` and a couple of stat calls — nothing is
    imported or loaded here.
    """
    try:
        package_present = find_spec("kiwipiepy_model") is not None
    except (ImportError, ValueError) as exc:
        # A raising probe means the model package IS installed and broken. The
        # ladder still falls through to the pack, but the user whose pip model
        # silently stopped counting needs the reason recorded.
        log_summary(
            logger,
            "Language module probe failed",
            level=logging.WARNING,
            module="kiwipiepy_model",
            exc=f"{type(exc).__name__}: {exc}",
        )
        package_present = False
    if package_present:
        return None

    from anki_miner.services.language_pack_installer import component_path

    model_dir = component_path("ko", "kiwipiepy_model")
    if model_dir is not None:
        return str(model_dir)
    if getattr(sys, "frozen", False):
        raise ImportError(KO_FROZEN_MODEL_REASON)
    raise ImportError(f"The Korean language model is not installed. {KO_MODEL_DOWNLOAD_HINT}")


def _create_kiwi() -> Any:
    """Build a raw kiwipiepy.Kiwi against whichever model this install has.

    Imported function-locally: an install without the [ko] extra must fail here,
    with an actionable message, not at module import time. The forms kiwi's
    model misreads are registered on the new instance (languages/ko/overrides.py).
    """
    from kiwipiepy import Kiwi

    model_path = resolve_model_path()
    kiwi = Kiwi() if model_path is None else Kiwi(model_path=model_path)
    for form, analysis in KO_PRE_ANALYZED_FORMS.items():
        kiwi.add_pre_analyzed_word(form, analysis, KO_PRE_ANALYZED_SCORE)
    return kiwi


def base_tag(tag: str) -> str:
    """Return the Sejong base tag, dropping kiwi's -R/-I regularity suffix."""
    return tag.split("-", 1)[0]


def coarse_tag(tag: str) -> str:
    """Return the two-letter Sejong class of *tag* (NNG -> NN, VV-I -> VV)."""
    return base_tag(tag)[:2]


def _source_slice(tok: Any, text: str) -> str:
    """Verbatim source substring for *tok*, falling back to its form."""
    start = getattr(tok, "start", None)
    end = getattr(tok, "end", None)
    if isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= len(text):
        return text[start:end]
    return str(tok.form)


def to_duck_tokens(kiwi_tokens: Iterable[Any], text: str) -> list[LanguageToken]:
    """Convert kiwi Tokens to fugashi-shaped LanguageTokens.

    A contracted syllable gives two morphemes the same source span (해 = 하/XSV
    2-3 + 어/EC 2-3). Copying that slice twice lets iter_token_spans' running
    cursor match the second copy at a LATER occurrence of the syllable and drop
    every token in between, so a token already covered by an emitted span is
    skipped and a partly covered one keeps only its uncovered tail. A token with
    an empty span is dropped for the same reason: kiwi restores a copula the line
    leaves out (공짜야 = 공짜 + 이/VCP + 야), and searching for its 이 lost every word
    up to the next 이 in the line.
    """
    out: list[LanguageToken] = []
    covered_end = 0
    for tok in kiwi_tokens:
        raw_tag = str(getattr(tok, "tag", "") or "")
        base = base_tag(raw_tag)
        if base == Z_CODA_TAG:
            continue
        surface = _source_slice(tok, text)
        start = getattr(tok, "start", None)
        end = getattr(tok, "end", None)
        if isinstance(start, int) and isinstance(end, int) and 0 <= start < end <= len(text):
            if end <= covered_end or start == end:
                continue
            if start < covered_end:
                surface = text[covered_end:end]
            covered_end = end
        coarse = base[:2]
        lemma = str(getattr(tok, "lemma", "") or "") or str(tok.form)
        out.append(
            LanguageToken(
                surface=surface,
                pos1=coarse,
                pos2="" if base == coarse else base,
                lemma=lemma,
                kana="",
            )
        )
    return out


class KiwiTagger:
    """Callable with the fugashi tagger contract: tagger(text) -> tokens."""

    def __init__(self, kiwi: Any) -> None:
        self._kiwi = kiwi
        self._prefetched = PrefetchedResults()

    def prefetch(self, texts: Sequence[str]) -> None:
        """Analyse ``texts`` in one ``Kiwi.tokenize`` call; the next call of each text uses its result.

        Why: a list is analysed across Kiwi's own C++ worker threads, ~5x faster
        than one call per line, with every line's tokens identical to a lone call
        (perf audit 2026-11-28, 700 cues).
        """
        self._prefetched.add(texts, self._kiwi.tokenize(list(texts), z_coda=True))

    def discard_prefetch(self) -> None:
        """Drop the results no call has taken."""
        self._prefetched.clear()

    def __call__(self, text: str, **_: Any) -> list[LanguageToken]:
        kiwi_tokens = self._prefetched.take(text)
        if kiwi_tokens is None:
            kiwi_tokens = self._kiwi.tokenize(text, z_coda=True)
        return to_duck_tokens(kiwi_tokens, text)

    def parse(self, text: str) -> list[LanguageToken]:
        """fugashi-compatible alias so ``LockedTagger.parse`` delegates cleanly."""
        return self(text)


def build_tagger() -> LockedTagger:
    """Build the lock-guarded Korean tokenizer (tagger_provider's entry point)."""
    return LockedTagger(KiwiTagger(_create_kiwi()))
