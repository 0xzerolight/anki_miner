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
from anki_miner.languages.ko.overrides import (
    KO_CONTRACTED_VERBS,
    KO_PRE_ANALYZED_FORMS,
    KO_PRE_ANALYZED_SCORE,
    KO_SPLIT_VERBS,
    KO_USER_WORDS,
    KO_VERB_STEMS,
)
from anki_miner.languages.token import LanguageToken
from anki_miner.services.tagger import LockedTagger, PrefetchedResults
from anki_miner.utils.logging_ext import log_summary

logger = logging.getLogger(__name__)

#: kiwi's own synthetic coda tag - never mined, never emitted (see docstring).
Z_CODA_TAG = "Z_CODA"

#: Particles that mark the phrase before them for a predicate still to come:
#: subject, complement, object, adverbial. The vocative and the genitive are not
#: among them (민수야, 와! can be either).
_CASE_PARTICLES = frozenset({"JKS", "JKC", "JKO", "JKB"})


def resolve_model_path() -> str | None:
    """Return the Kiwi ``model_path``, or None to let Kiwi resolve it itself.

    The ladder, in order:

    1. The ``kiwipiepy_model`` PACKAGE. A pip install with the ``[ko]`` extra and
       every dev/CI env has it, and Kiwi's own native loader finds it — so the
       answer is None and nothing about those environments changes.
    2. The in-app download PACK (``services.language_pack_installer``), once its
       model is complete at the pinned version. The frozen bundle deliberately
       excludes the ~98 MB model, so this is the path a bundled install takes once
       the user has downloaded it. The pack root is on ``sys.path``, so a model an
       interrupted upgrade left behind is importable too; tier 1 must not take it,
       because the engine refuses a model of another minor version.
    3. Neither: raise ``ImportError`` naming the download. ``tagger_provider``
       chains it into the ``ValueError`` every caller already handles, so the
       reason reaches the user instead of a bare "No tokenizer registered". A
       frozen build gets the pack-naming sentence (no pip to point at); a pip
       install gets the package-naming one, shared verbatim with
       ``availability.ko_missing_required_reason``.

    Resolved through ``find_spec`` and a couple of stat calls — nothing is
    imported or loaded here.
    """
    from anki_miner.services.language_pack_installer import component_path, imports_from_pack

    try:
        package_present = find_spec("kiwipiepy_model") is not None and not imports_from_pack("ko", "kiwipiepy_model")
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

    model_dir = component_path("ko", "kiwipiepy_model")
    if model_dir is not None:
        return str(model_dir)
    if getattr(sys, "frozen", False):
        raise ImportError(KO_FROZEN_MODEL_REASON)
    raise ImportError(f"The Korean language model is not installed. {KO_MODEL_DOWNLOAD_HINT}")


def _create_kiwi() -> tuple[Any, Any]:
    """Build a raw kiwipiepy.Kiwi against whichever model this install has, and its blocklist.

    Imported function-locally: an install without the [ko] extra must fail here,
    with an actionable message, not at module import time. The forms kiwi's
    model misreads are registered on the new instance, and the compounds it
    should cut are the blocklist (both: languages/ko/overrides.py).
    """
    from kiwipiepy import Kiwi, MorphemeSet

    model_path = resolve_model_path()
    kiwi = Kiwi() if model_path is None else Kiwi(model_path=model_path)
    for form, analysis in KO_PRE_ANALYZED_FORMS.items():
        kiwi.add_pre_analyzed_word(form, analysis, KO_PRE_ANALYZED_SCORE)
    for word, tag, score in KO_USER_WORDS:
        kiwi.add_user_word(word, tag, score)
    return kiwi, MorphemeSet(kiwi, KO_SPLIT_VERBS)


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


def _misread_verb(tokens: Sequence[Any], index: int) -> str | None:
    """Dictionary form of the verb kiwi read as the interjection (IC) at *index*, or None.

    An interjection stands alone, which leaves two places one cannot be
    (tables: languages/ko/overrides.py):

    * right after a case particle, or after an auxiliary particle (JX: 나도 와)
      unless a comma sets it off (오빠는 와, 진짜 대단해). A following 하다 quotes
      the sound instead: 관중이 와 하고 함성을 질렀다;
    * right before an ending or particle written onto it (아세요, 자요).
    """
    tok = tokens[index]
    following = tokens[index + 1] if index + 1 < len(tokens) else None
    if following is not None and following.tag[0] in "EJ" and following.start <= tok.end:
        return KO_VERB_STEMS.get(tok.form)
    previous = base_tag(tokens[index - 1].tag) if index else ""
    if previous not in _CASE_PARTICLES and previous != "JX":
        return None
    if following is not None and (following.lemma == "하다" or (previous == "JX" and following.tag == "SP")):
        return None
    return KO_CONTRACTED_VERBS.get(tok.form)


def _is_eat_honorific(tokens: Sequence[Any], index: int, text: str) -> bool:
    """Whether the 드세/VA (드세다 "tough") at *index* is 드세요, 들다 + -시-, after a subject in 가.

    The registered 드세요 row loses to 드세다 there (할머니가 드세요), and no score wins it back without splitting
    힘드세요. The subjects that are tough take 이 (성격이, 고집이, 바람이) and keep 드세다.
    """
    tok = tokens[index]
    previous = tokens[index - 1] if index else None
    return (
        tok.form == "드세"
        and text[tok.end : tok.end + 1] == "요"
        and previous is not None
        and (previous.tag, previous.form) == ("JKS", "가")
    )


def _is_obvious_root(tokens: Sequence[Any], index: int) -> bool:
    """Whether the 뻔/NNB at *index* is the root of 뻔하다 "obvious", not the bound noun of 죽을 뻔했다 "almost".

    The bound noun always follows a modifier ending (ETM).
    """
    return (
        tokens[index].form == "뻔"
        and tokens[index + 1 : index + 2] != []
        and tokens[index + 1].tag == "XSA"
        and (index == 0 or tokens[index - 1].tag != "ETM")
    )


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

    A verb misread as an interjection (``_misread_verb``) is emitted as the verb.
    That is the whole correction: a rightly read 와 is 오/VV + 어/EF on one span,
    and the rule above keeps only the first of the two. So is an auxiliary verb
    that opens a sentence, where it has no verb to help (드셨어요? came out as
    들/VX, a class that is not mined). ``_is_eat_honorific`` and
    ``_is_obvious_root`` settle one word each.
    """
    out: list[LanguageToken] = []
    covered_end = 0
    tokens = list(kiwi_tokens)
    for index, tok in enumerate(tokens):
        raw_tag = str(getattr(tok, "tag", "") or "")
        base = base_tag(raw_tag)
        if base == Z_CODA_TAG:
            continue
        surface = _source_slice(tok, text)
        start = getattr(tok, "start", None)
        end = getattr(tok, "end", None)
        if isinstance(start, int) and isinstance(end, int) and 0 <= start <= end <= len(text):
            if end <= covered_end or start == end:
                continue
            if start < covered_end:
                surface = text[covered_end:end]
            covered_end = end
        coarse = base[:2]
        lemma = str(getattr(tok, "lemma", "") or "") or str(tok.form)
        verb = _misread_verb(tokens, index) if base == "IC" else None
        if verb is not None:
            base = coarse = "VV"
            lemma = verb
        elif base == "VX" and (index == 0 or tokens[index - 1].tag == "SF"):
            base = coarse = "VV"
        elif base == "VA" and _is_eat_honorific(tokens, index, text):
            base = coarse = "VV"
            lemma = "들다"
        elif base == "NNB" and _is_obvious_root(tokens, index):
            base = coarse = "XR"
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

    def __init__(self, kiwi: Any, blocklist: Any = None) -> None:
        self._kiwi = kiwi
        self._blocklist = blocklist
        self._prefetched = PrefetchedResults()

    def _tokenize(self, text: str | list[str]) -> Any:
        """The one ``Kiwi.tokenize`` call, so a line reads the same alone and in a batch."""
        return self._kiwi.tokenize(text, z_coda=True, blocklist=self._blocklist)

    def prefetch(self, texts: Sequence[str]) -> None:
        """Analyse ``texts`` in one ``Kiwi.tokenize`` call; the next call of each text uses its result.

        Why: a list is analysed across Kiwi's own C++ worker threads, ~5x faster
        than one call per line, with every line's tokens identical to a lone call
        (perf audit 2026-11-28, 700 cues).
        """
        self._prefetched.add(texts, self._tokenize(list(texts)))

    def discard_prefetch(self) -> None:
        """Drop the results no call has taken."""
        self._prefetched.clear()

    def __call__(self, text: str, **_: Any) -> list[LanguageToken]:
        kiwi_tokens = self._prefetched.take(text)
        if kiwi_tokens is None:
            kiwi_tokens = self._tokenize(text)
        return to_duck_tokens(kiwi_tokens, text)

    def parse(self, text: str) -> list[LanguageToken]:
        """fugashi-compatible alias so ``LockedTagger.parse`` delegates cleanly."""
        return self(text)


def build_tagger() -> LockedTagger:
    """Build the lock-guarded Korean tokenizer (tagger_provider's entry point)."""
    return LockedTagger(KiwiTagger(*_create_kiwi()))
