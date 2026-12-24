"""Profile registry. Import ``get_profile`` and ``available_languages`` from
HERE, never from the package ``__init__`` — that module is Stage 0's
AVAILABLE_LANGUAGES surface and stays untouched (an eager re-export would drag
services.resource_catalog into every ``import anki_miner.languages``).

``_CACHE`` is process-wide and never evicted in production; a test that
registers a builder of its own resets it with ``_CACHE.clear()``.
"""

from __future__ import annotations

import functools
import importlib.util
import logging
import threading
from collections.abc import Callable
from typing import Any

from anki_miner.languages import AVAILABLE_LANGUAGES
from anki_miner.languages.profile import LanguageProfile, MinedFormPolicy
from anki_miner.utils.audio_track_detector import TitleLanguage, matches_language_tag
from anki_miner.utils.file_pairing import SubtitleLanguage

logger = logging.getLogger(__name__)

_BUILDERS: dict[str, Callable[[], LanguageProfile]] = {}
_CACHE: dict[str, LanguageProfile] = {}
_LOCK = threading.Lock()

#: Codes already reported by :func:`config_language`. Roughly ninety sites read
#: the mining language, several of them per-word, so the warning is emitted once
#: per code rather than once per read.
_DEGRADE_WARNED: set[str] = set()


def _register(code: str, builder: Callable[[], LanguageProfile]) -> None:
    _BUILDERS[code] = builder


def _make_builder(code: str) -> Callable[[], LanguageProfile]:
    """A lazy, code-specific loader — the import stays inside the closure, not
    at module scope, so a ja session never pays for (or fails on) the zh/ko
    engines' optional dependency sets.

    A factory, not an inline closure in the loop below: a closure that reads
    the loop variable `code` directly late-binds to whatever `code` was on
    its LAST iteration once actually called, not the value at definition
    time. The factory's parameter freezes it instead.
    """

    def _build() -> LanguageProfile:
        module = importlib.import_module(f"anki_miner.languages.{code}")
        return module.build_profile()  # type: ignore[no-any-return]

    return _build


def _discover() -> None:
    """Register every ``AVAILABLE_LANGUAGES`` code with a package on disk.

    The ``find_spec`` gate runs HERE, at registration time, never inside the
    lazy builder above: ``config_language`` degrades an unknown code by
    checking ``language not in _BUILDERS`` membership, so a whitelisted code
    without a package must never enter ``_BUILDERS`` in the first place.
    ``find_spec`` locates the module without executing it — this loop imports
    no language package, only its own already-imported parent.
    """
    for code in AVAILABLE_LANGUAGES:
        if importlib.util.find_spec(f"anki_miner.languages.{code}") is not None:
            _register(code, _make_builder(code))


_discover()


def config_language(config: Any) -> str:
    """The mining-language code carried by *config*, ``"ja"`` when unusable.

    Two degrade paths, both landing on Japanese:

    * *config* has no string ``language`` at all. Four pre-existing test files
      build their config as a bare ``MagicMock`` (test_alass_engine.py:61,
      test_audio_condenser.py:508, test_retime_reference.py:64,
      test_subtitle_retimer.py:80) and may not be edited; the pre-Stage-1
      behaviour at every site reading this was "Japanese".
    * The code is whitelisted by ``config.config._LANGUAGE_CODES`` but has no
      registered profile — every whitelisted code has one today, so this is the
      path a code declared ahead of its profile takes. A
      hand-edited ``gui_config.json`` would otherwise raise out of every
      ``get_profile(config_language(config))`` site, including Settings'
      ``load_from_config`` and ``AnkiService.__init__``, with no in-app
      recovery. Membership is checked directly, so no profile is built to find
      out; the moment the real profile registers, the code is honoured.
    """
    language = getattr(config, "language", "ja")
    if not isinstance(language, str):
        return "ja"
    if language not in _BUILDERS:
        if language not in _DEGRADE_WARNED:
            _DEGRADE_WARNED.add(language)
            logger.warning(
                "No language profile is registered for %r; mining as Japanese.",
                language,
            )
        return "ja"
    return language


def available_languages() -> tuple[str, ...]:
    """Codes with a registered profile, in registration order."""
    return tuple(_BUILDERS)


def get_profile(code: str) -> LanguageProfile:
    """Return the cached profile for ``code``. Unknown codes raise ValueError."""
    cached = _CACHE.get(code)
    if cached is not None:
        return cached
    with _LOCK:
        cached = _CACHE.get(code)
        if cached is not None:
            return cached
        builder = _BUILDERS.get(code)
        if builder is None:
            raise ValueError(f"Unknown language code: {code!r}")
        profile = builder()
        _CACHE[code] = profile
        return profile


@functools.cache
def _every_language_tag() -> frozenset[str]:
    """Every code a registered mining language answers to (ja, jpn, en, eng, pt, ...)."""
    return frozenset().union(*(get_profile(code).audio_track_codes for code in available_languages()))


def _language_names(code: str) -> frozenset[str]:
    """The casefolded names an audio stream's title can give *code* by: its native and
    English names and its codes of three letters or more (``日本語``, ``japanese``, ``jpn``).

    Two-letter codes are left out: in a title they are ordinary words ("Commentary
    in English", "It", "No"), not Indonesian, Italian or Norwegian.
    """
    profile = get_profile(code)
    names = {tag for tag in profile.audio_track_codes if len(tag) >= 3} | {profile.display_name, profile.english_name}
    return frozenset(name.casefold() for name in names if name)


@functools.cache
def _every_language_name() -> frozenset[str]:
    """:func:`_language_names` of every registered mining language."""
    return frozenset().union(*(_language_names(code) for code in available_languages()))


def audio_title_language(code: str) -> TitleLanguage:
    """How audio stream titles read for mining language *code*: "Japanese [Stereo]" is ja's, "English" another's."""
    mining = _language_names(code)
    return TitleLanguage(mining=mining, known=_every_language_name() | mining)


def subtitle_language(code: str, *, with_caption_codes: bool = False) -> SubtitleLanguage:
    """How subtitle filenames read for mining language *code*: ``ep01.ja.srt`` is its own, ``ep01.en.srt`` another's.

    *with_caption_codes* also counts the caption codes fetched for it as its own
    (yue's ``zh-HK`` / ``zh-Hant`` fallbacks), lowercased: ``matches_language_tag``
    folds the tag, not the codes. Only a filter that tolerates ties takes them
    (Readability's folder scan). Pairing must not: a fallback would tie with
    ``ep01.yue.srt``, and pairing refuses a tie.
    """
    profile = get_profile(code)
    mining = profile.audio_track_codes
    if with_caption_codes:
        mining |= {caption.lower() for caption in profile.captions.codes}
    return SubtitleLanguage(mining=mining, known=_every_language_tag() | mining)


def bound_mined_form(profile: LanguageProfile, config: Any) -> MinedFormPolicy:
    """*profile*'s card-front policy for *config*.

    A policy whose front depends on settings (zh ``script_variant``) offers
    ``for_config(config)``; every other policy is returned as-is. The parser
    that produces a run's fronts and the word filter that recomputes them for an
    i+1 swap must both take the policy from here, or a converted front never
    matches its recomputation and every candidate line is rejected.
    """
    bind = getattr(profile.mined_form, "for_config", None)
    return profile.mined_form if bind is None else bind(config)


def audio_track_language_name(language_tag: str) -> str:
    """The English name of the mining language *language_tag* (``eng``, ``en-US``) belongs to, else the tag."""
    for code in available_languages():
        profile = get_profile(code)
        if matches_language_tag(language_tag, profile.audio_track_codes):
            return profile.english_name or language_tag
    return language_tag


def language_display_name(code: str) -> str:
    """The native name of *code*, or the upper-cased code where none builds.

    Services name a language for the user (the cross-language slot warnings in
    the four resource registries) and cannot reach
    ``gui.utils.language_choices``, which delegates here.
    """
    try:
        return get_profile(code).display_name
    except (LookupError, ValueError, ImportError):
        return code.upper()
