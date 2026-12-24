"""Factory for creating service instances used in episode processing.

Optional data sources warn and disable themselves when they cannot load, so a
missing dictionary or word list degrades the run instead of failing it. That
rule stops at ``MemoryError``. The wordset union alone is roughly 45 MiB across
480K entries, and swallowing an allocation failure there would silently drop
the proper-noun filter the user configured, then keep writing cards from a
memory-starved interpreter — wrong output rather than a failed run. Every
optional-service ``except Exception`` here therefore re-raises ``MemoryError``
first.
"""

import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict, cast

from PyQt6.QtCore import QCoreApplication

from anki_miner.config import AnkiMinerConfig
from anki_miner.config.paths import ANKI_MINER_HOME
from anki_miner.interfaces.expression_audio import ExpressionAudioFetcher
from anki_miner.interfaces.presenter import PresenterProtocol
from anki_miner.interfaces.sentence_audio import SentenceAudioFetcher
from anki_miner.languages.profile import LanguageProfile, LookupStrategy
from anki_miner.languages.registry import bound_mined_form, config_language, get_profile
from anki_miner.orchestration.episode_processor import EpisodeProcessor
from anki_miner.services.anki_service import AnkiService
from anki_miner.services.audio_packs.fetcher import LocalAudioPackFetcher
from anki_miner.services.audio_packs.registry import AudioPackRegistry
from anki_miner.services.custom_audio_fetcher import CustomAudioFetcher, custom_audio_slug
from anki_miner.services.definition_service import DefinitionService
from anki_miner.services.dictionary.registry import DictionaryRegistry
from anki_miner.services.edge_tts_audio_fetcher import EdgeTtsAudioFetcher
from anki_miner.services.expression_audio_fetcher import ChainedExpressionAudioFetcher, JPod101AudioFetcher
from anki_miner.services.frequency.multi_frequency_service import MultiFrequencyService
from anki_miner.services.frequency.registry import FrequencySourceRegistry
from anki_miner.services.google_translate_audio_fetcher import GoogleTranslateAudioFetcher
from anki_miner.services.known_word_db import KnownWordDB
from anki_miner.services.media_extractor import MediaExtractorService
from anki_miner.services.pitch_accent.multi_pitch_service import MultiPitchAccentService
from anki_miner.services.pitch_accent.registry import PitchSourceRegistry
from anki_miner.services.sentence_tts_fetcher import (
    ChainedSentenceAudioFetcher,
    EdgeSentenceTtsFetcher,
    GoogleSentenceTtsFetcher,
    PapagoSentenceTtsFetcher,
)
from anki_miner.services.stats_service import StatsService
from anki_miner.services.subtitle_parser import SubtitleParserService
from anki_miner.services.wikimedia_audio_fetcher import WikimediaAudioFetcher
from anki_miner.services.word_filter import WordFilterService
from anki_miner.services.word_list_service import WordListService, active_whitelist
from anki_miner.services.wordset_service import WordsetService
from anki_miner.services.youtube_fetcher import YouTubeFetcherService
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.ja_normalize import chinese_style_lines, is_chinese_line, strip_caption_labels
from anki_miner.utils.subtitle_encoding import script_check_kwarg

logger = logging.getLogger(__name__)


@dataclass
class ServiceLoadResult:
    """Result of loading optional services, including any warnings."""

    warnings: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Services:
    """Bundle of services required to construct an :class:`EpisodeProcessor`.

    Attribute names mirror the historical tuple-position names so callers
    that previously unpacked ``create_services(...)`` can switch to
    attribute access without renaming locals.
    """

    subtitle_parser: SubtitleParserService
    word_filter: WordFilterService
    media_extractor: MediaExtractorService
    definition_service: DefinitionService
    anki_service: AnkiService
    pitch_accent_service: MultiPitchAccentService | None
    frequency_service: MultiFrequencyService | None
    known_word_db: KnownWordDB | None
    word_list_service: WordListService | None
    wordset_service: WordsetService | None
    youtube_fetcher: YouTubeFetcherService
    expression_audio_fetcher: ExpressionAudioFetcher
    # Sentence-TTS chain for reading sources (manga/novels). Non-Optional like
    # expression_audio_fetcher: a disabled feature yields an empty chain.
    sentence_audio_fetcher: SentenceAudioFetcher
    # Loaded dictionary registry (same handle that built the provider chain),
    # injected into the EpisodeProcessor so its per-slot DictMeta.schema_ok
    # backs the 4.0 staleness gate — NOT the built chain, which drops stale
    # slots and would make the gate never fire.
    dictionary_registry: DictionaryRegistry
    # Scanned frequency / pitch registries (the same handles that built the
    # chains above), injected for the staleness gate. None when the family is
    # inactive or its scan failed — which is precisely when nothing should be
    # gated, since frequency and pitch are optional.
    frequency_registry: FrequencySourceRegistry | None
    pitch_registry: PitchSourceRegistry | None
    # Scanned audio pack registry (the handle that built the fetcher chain
    # above), injected for the same gate. None when the expression_audio field
    # is unmapped or no pack entry is enabled — the two conditions under which
    # no pack is ever consulted, so None is exactly when nothing should gate.
    audio_pack_registry: AudioPackRegistry | None
    load_result: ServiceLoadResult


def _load_dict_registry(
    config: AnkiMinerConfig,
    load_result: ServiceLoadResult | None = None,
) -> DictionaryRegistry:
    """Construct + scan a :class:`DictionaryRegistry` for ``config.dicts_root``.

    Shared by :func:`build_definition_service` and :func:`create_services` so the
    disk scan happens once per service build and the same handle drives both the
    provider chain and the 4.0 staleness gate (``DictMeta.schema_ok``).
    """
    registry = DictionaryRegistry(config.dicts_root)
    try:
        registry.load()
    except OSError as e:
        # OSError here means the registry guard inside load() didn't catch it
        # (shouldn't happen after OVH-048 fix, but belt-and-suspenders).
        msg = f"Could not scan dictionaries folder: {e}"
        logger.warning(msg)
        if load_result is not None:
            load_result.warnings.append(
                tr_format(QCoreApplication.translate("ServiceFactory", "Couldn't scan dictionaries folder: %1"), e)
            )
    return registry


class _LoadResultKwarg(TypedDict, total=False):
    """The ``load_result=`` keyword bundle a chain-build call is splatted with."""

    load_result: ServiceLoadResult


def _load_result_kwarg(config: AnkiMinerConfig, load_result: ServiceLoadResult | None) -> _LoadResultKwarg:
    """``{"load_result": sink}``, or nothing at all for a Japanese session.

    The four chain builders take the sink only to report a slot stamped for
    another mining language — a state a Japanese session cannot reach through
    the UI, since the chains are language-scoped config and every legacy slot
    reads "ja". Omitting the keyword is therefore behaviour-neutral for JA and
    keeps the call byte-identical to the pre-transition one, including for the
    pre-existing test doubles that mirror a builder's exact signature
    (``test_service_factory_no_dictionary_warning._FakeRegistry``). Same shape
    and same reason as ``services/_sqlite_index.language_kwarg``.
    """
    if load_result is None or config_language(config) == "ja":
        return {}
    return {"load_result": load_result}


class _LookupKwarg(TypedDict, total=False):
    """The ``lookup=`` keyword bundle a ``DefinitionService`` call is splatted with."""

    lookup: LookupStrategy


def _lookup_kwarg(config: AnkiMinerConfig) -> _LookupKwarg:
    """``{"lookup": strategy}``, or nothing at all for the default JA strategy.

    ``DefinitionService``'s ``lookup=None`` default *is* the JA candidate ladder
    and the JA strategy is a pure delegate to it, so for Japanese the two calls
    are the same behaviour — and only the shorter one is byte-identical to the
    pre-transition call. That matters here because pre-existing tests pin the
    exact JA construction shape (``assert_called_once_with(config,
    providers=..., registry=...)``), which any extra keyword would break; task
    1A.4's controller ruling therefore keeps the JA path byte-identical and
    passes the keyword only for a non-JA profile. Mirrors Stage 0's
    ``services/_sqlite_index.language_kwarg``.

    Gated on the strategy *object*, not on ``config.language`` — outside
    ``anki_miner/languages/`` there are no language-code checks.
    """
    lookup = get_profile(config_language(config)).lookup
    return {} if lookup is get_profile("ja").lookup else {"lookup": lookup}


def import_decode_ladder(config: AnkiMinerConfig) -> tuple[str, ...] | None:
    """The decode ladder a user's own text file is read with, or the sentinel.

    One rule for every file the user picked rather than the app wrote — the
    novel/subtitle loaders, the word lists — so the Japanese carve-out below
    cannot hold at one of them and not the other.

    ``None`` is not "no ladder": it selects the caller's built-in Japanese
    path, which is strictly more than an ordered list of encodings — a UTF-16
    BOM branch (``reading/_util._decode``) or plain UTF-8 with the BOM stripped
    (``WordListService``). EUC-JP bytes decode without error as cp932, so
    replaying Japanese through its own ``import_encodings`` would return that
    mojibake and change Japanese output. Gated on the profile object rather
    than on ``config.language``, the way :func:`_lookup_kwarg` is.
    """
    profile = get_profile(config_language(config))
    return None if profile is get_profile("ja") else profile.import_encodings


def _named_words_only(words: frozenset[str], profile: LanguageProfile) -> WordListService:
    """A word-list service holding only *words* as its whitelist, loaded."""
    service = WordListService(
        dedup_fold=profile.dedup_fold,
        normalize=profile.normalize,
        # No file is read, so no ladder applies; None is the UTF-8 default.
        encodings=None,
        extra_whitelist=words,
    )
    service.load()
    return service


def build_definition_service(
    config: AnkiMinerConfig,
    load_result: ServiceLoadResult | None = None,
    *,
    registry: DictionaryRegistry | None = None,
) -> DefinitionService:
    """Build the dictionary provider chain and its :class:`DefinitionService`.

    Constructs the registry, loads it, assembles the provider chain, and wraps
    it in a DefinitionService. When ``config.dictionary_chain`` has any enabled
    indexed entry, the chain is eagerly loaded (``ensure_loaded``) — this is the
    one path that touches sqlite, so it stays gated on having an enabled entry:
    a config with none stays I/O-free.

    Args:
        config: Mining configuration.
        load_result: Optional sink for human-readable load info/warnings
            (used by :func:`create_services`). ``None`` skips that reporting;
            the eager-load failure is then re-raised for the caller to handle.
        registry: Optional pre-loaded registry to reuse (``create_services``
            passes the one it also hands to the processor for the staleness
            gate). ``None`` builds + scans its own (the PrewarmWorker path).

    Returns:
        The constructed DefinitionService (loaded iff an indexed entry is on).
    """
    if registry is None:
        registry = _load_dict_registry(config, load_result)
    providers = registry.build_provider_chain(config, **_load_result_kwarg(config, load_result))
    # The single DefinitionService construction site, so injecting here covers
    # create_services, create_shared_lookup_services and the PrewarmWorker.
    definition_service = DefinitionService(config, providers=providers, registry=registry, **_lookup_kwarg(config))

    # Fully-disabled chain: nothing below the indexed gate can fire, so warn
    # here.
    if load_result is not None and not any(e.enabled for e in config.dictionary_chain):
        load_result.warnings.append(_no_dictionary_warning())

    if any(e.kind == "indexed" and e.enabled for e in config.dictionary_chain):
        try:
            definition_service.ensure_loaded()
        except MemoryError:
            raise  # never an optional-source miss; see the module note
        except Exception as e:
            if load_result is None:
                raise
            logger.warning("Could not load dictionary chain: %s", e)
            load_result.warnings.append(
                QCoreApplication.translate(
                    "ServiceFactory", "Your dictionaries could not be loaded. Reimport them in Settings → Dictionaries."
                )
            )
        else:
            if load_result is not None:
                available = [p.name for p in providers if p.is_available()]
                failed = [p.name for p in providers if not p.is_available()]
                if available:
                    load_result.info.append(
                        tr_format(
                            QCoreApplication.translate("ServiceFactory", "Dictionary chain loaded: %1"),
                            ", ".join(available),
                        )
                    )
                for name in failed:
                    load_result.warnings.append(
                        tr_format(
                            QCoreApplication.translate(
                                "ServiceFactory",
                                "Dictionary '%1' could not be loaded. Reimport it in Settings → Dictionaries.",
                            ),
                            name,
                        )
                    )
                # Nothing in the chain can answer (Issue #100), so say so.
                if not available:
                    load_result.warnings.append(_no_dictionary_warning())

    return definition_service


def _no_dictionary_warning() -> str:
    """The actionable no-definition-source warning (Issue #100)."""
    return QCoreApplication.translate(
        "ServiceFactory", "Mining needs a dictionary. Add one in Settings → Dictionaries."
    )


def mining_warnings(load_result: ServiceLoadResult) -> list[str]:
    """The load warnings a mining run shows: all but the no-dictionary one.

    A mining run refuses to start without a dictionary and says so itself.
    """
    no_dictionary = _no_dictionary_warning()
    return [message for message in load_result.warnings if message != no_dictionary]


def _already_named(resource_language: str, config: AnkiMinerConfig) -> bool:
    """Whether the registry already warned about a source indexed for another language.

    It does so wherever :func:`_load_result_kwarg` hands it the sink.
    """
    language = config_language(config)
    return language not in ("ja", resource_language)


def _build_pitch_service(
    config: AnkiMinerConfig,
    load_result: ServiceLoadResult,
) -> tuple[MultiPitchAccentService | None, PitchSourceRegistry | None]:
    """Build + load the optional first-hit-wins pitch accent chain.

    Extracted from :func:`create_services` so :func:`create_shared_lookup_services`
    constructs the identical service — single source of truth for the load,
    the entry-count info line, and the failure-to-warning downgrade.

    Returns the service *and* the scanned registry, because the staleness gate
    needs the per-slot ``schema_ok`` metas rather than the built chain — which
    drops stale slots and would make the gate never fire. Both are ``None`` when
    pitch is inactive, which is exactly when nothing should be gated.
    """
    if not config.pitch_active:
        return None, None
    registry = PitchSourceRegistry(config.pitch_root)
    try:
        registry.load()
        loaded_providers = [
            p for p in registry.build_sources(config, **_load_result_kwarg(config, load_result)) if p.load()
        ]
        providers_by_id: dict[str, list] = {}
        for provider in loaded_providers:
            providers_by_id.setdefault(provider.source_id, []).append(provider)
        providers = []
        for entry in config.pitch_chain:
            if not entry.enabled:
                continue
            available = providers_by_id.get(entry.source_id, [])
            if not available:
                meta = registry.get(entry.source_id)
                if meta is not None and _already_named(meta.language, config):
                    continue
                load_result.warnings.append(
                    tr_format(
                        QCoreApplication.translate(
                            "ServiceFactory",
                            "Pitch accent source '%1' could not be loaded. Reimport it in Settings → Pitch Accent.",
                        ),
                        meta.source_name if meta is not None else entry.source_id,
                    )
                )
            else:
                providers.append(available.pop(0))
        if not providers:
            # Nothing enabled / on-disk: no providers loaded. Not an error —
            # an enabled chain entry can still point at a missing on-disk index.
            # The registry still goes back: a slot that is present but stale is
            # exactly what the gate must see here.
            return None, registry
        pitch_accent_service = MultiPitchAccentService(providers)
        total_entries = sum(meta.entry_count for p in providers if (meta := registry.get(p.source_id)) is not None)
        load_result.info.append(
            tr_format(
                QCoreApplication.translate("ServiceFactory", "Pitch accent data loaded: %1 source(s), %2 entries"),
                len(providers),
                f"{total_entries:,}",
            )
        )
        return pitch_accent_service, registry
    except MemoryError:
        raise  # never an optional-source miss; see the module note
    except Exception as e:
        logger.warning("Could not load pitch accent data: %s", e)
        load_result.warnings.append(
            QCoreApplication.translate(
                "ServiceFactory", "Pitch accent data could not be loaded. Reimport it in Settings → Pitch Accent."
            )
        )
        return None, None


def _build_frequency_service(
    config: AnkiMinerConfig,
    load_result: ServiceLoadResult,
) -> tuple[MultiFrequencyService | None, FrequencySourceRegistry | None]:
    """Build + load the optional multi-source frequency service.

    Extracted from :func:`create_services` for the same single-source-of-truth
    reason as :func:`_build_pitch_service`, and returns its scanned registry for
    the same staleness-gate reason.
    """
    if not config.frequency_active:
        return None, None
    registry = FrequencySourceRegistry(config.freqs_root)
    try:
        registry.load()
        providers = [p for p in registry.build_sources(config, **_load_result_kwarg(config, load_result)) if p.load()]
        if not providers:
            # Nothing enabled / on-disk: no providers loaded. Not an error —
            # an enabled chain entry can still point at a missing on-disk index.
            # The registry still goes back: a slot that is present but stale is
            # exactly what the gate must see here.
            return None, registry
        frequency_service = MultiFrequencyService(providers)
        # Sum entry counts from the registry meta for the enabled chain
        # entries that actually produced a loaded provider. The provider
        # exposes .name (display) and .source_id, not the count — counts
        # live on FreqSourceMeta — so resolve each via registry.get().
        total_entries = sum(meta.entry_count for p in providers if (meta := registry.get(p.source_id)) is not None)
        load_result.info.append(
            tr_format(
                QCoreApplication.translate("ServiceFactory", "Frequency data loaded: %1 source(s), %2 entries"),
                len(providers),
                f"{total_entries:,}",
            )
        )
        return frequency_service, registry
    except MemoryError:
        raise  # never an optional-source miss; see the module note
    except Exception as e:
        logger.warning("Could not load frequency data: %s", e)
        load_result.warnings.append(
            QCoreApplication.translate(
                "ServiceFactory", "Frequency data could not be loaded. Reimport it in Settings → Frequency."
            )
        )
        return None, None


@dataclass(frozen=True)
class SharedLookupServices:
    """Offset-independent lookup services shared across one multi-item run.

    Owned by the worker that built it: an :class:`EpisodeProcessor`
    constructed over this bundle gets ``owns_lookup_services=False`` and must
    NOT close these services between items — the worker closes the bundle in a
    ``finally`` at end of run, preserving the Issue #30 (Windows file-lock)
    teardown guarantee at run granularity instead of item granularity.

    Bundle over loose injection kwargs: one param threads through both factory
    layers, the coordinated :meth:`close` is what the worker's ``finally``
    needs, and ``load_result`` carries the once-per-run load messages.
    """

    dictionary_registry: DictionaryRegistry
    definition_service: DefinitionService
    pitch_accent_service: MultiPitchAccentService | None
    frequency_service: MultiFrequencyService | None
    # Scanned frequency / pitch registries (the same handles that built the
    # chains above), injected for the staleness gate. None when the family is
    # inactive or its scan failed — which is precisely when nothing should be
    # gated, since frequency and pitch are optional.
    frequency_registry: FrequencySourceRegistry | None
    pitch_registry: PitchSourceRegistry | None
    # Scanned audio pack registry (mirrors frequency_registry/pitch_registry
    # above — same handle that would build the fetcher chain, injected for the
    # staleness gate). None when no pack is in play (see
    # _load_audio_pack_registry), OR when a bundle was built by a constructor
    # site that predates this field — create_services' fallback treats both
    # the same way (a cheap re-check of the config, not a rescan for the
    # legitimate case) so a missed call site degrades to per-item scanning
    # instead of silently losing the gate. Defaulted + kw_only so it can sit
    # next to its siblings above rather than after the defaultless
    # load_result field.
    audio_pack_registry: AudioPackRegistry | None = field(default=None, kw_only=True)
    load_result: ServiceLoadResult

    def close(self) -> None:
        """Release the bundle's sqlite handles. Idempotent, never raises.

        Closes the definition service's per-dict handles and every frequency
        provider's per-source handle (``MultiFrequencyService.close`` is itself
        idempotent/never-raises). The pitch chain holds no handles after load
        (providers read SQLite fully into memory and close immediately).
        """
        with contextlib.suppress(Exception):
            self.definition_service.close()
        if self.frequency_service is not None:
            # MultiFrequencyService.close is itself documented never-raises;
            # the suppress keeps this bundle's contract independent of that.
            with contextlib.suppress(Exception):
                self.frequency_service.close()


def create_shared_lookup_services(config: AnkiMinerConfig) -> SharedLookupServices:
    """Build the offset-independent lookup stack once for a multi-item run.

    Same construction as :func:`create_services` (shared private builders), so
    a bundle-backed processor behaves byte-identically to a per-item build:
    registry scan + eager dict load, pitch CSV parse, frequency registry load,
    audio pack registry scan. The caller owns the bundle's lifetime — close it
    in a ``finally``.
    """
    load_result = ServiceLoadResult()
    dictionary_registry = _load_dict_registry(config, load_result)
    definition_service = build_definition_service(config, load_result, registry=dictionary_registry)
    pitch_accent_service, pitch_registry = _build_pitch_service(config, load_result)
    frequency_service, frequency_registry = _build_frequency_service(config, load_result)
    audio_pack_registry = _load_audio_pack_registry(config)
    return SharedLookupServices(
        dictionary_registry=dictionary_registry,
        definition_service=definition_service,
        pitch_accent_service=pitch_accent_service,
        frequency_service=frequency_service,
        frequency_registry=frequency_registry,
        pitch_registry=pitch_registry,
        audio_pack_registry=audio_pack_registry,
        load_result=load_result,
    )


def _load_audio_pack_registry(config: AnkiMinerConfig) -> AudioPackRegistry | None:
    """Scan the audio pack registry, but only when a pack could be consulted.

    ``None`` unless the expression_audio Anki field is mapped AND at least one
    enabled ``kind="pack"`` entry is present — the same two conditions that
    make the fetcher chain consult a pack at all. That keeps a default
    (unmapped field) or jpod101-only config free of disk access, and makes
    ``None`` mean "no pack is in play", which is exactly when the staleness
    gate must stay quiet.
    """
    if not config.anki_fields.get("expression_audio"):
        return None
    if not any(e.kind == "pack" and e.enabled for e in config.expression_audio_chain):
        return None
    registry = AudioPackRegistry(config.audio_packs_root)
    registry.load()
    return registry


def _build_expression_audio_fetcher(
    config: AnkiMinerConfig,
    load_result: ServiceLoadResult | None = None,
    *,
    pack_registry: AudioPackRegistry | None = None,
) -> ExpressionAudioFetcher:
    """Build the expression audio fetcher chain from ``config.expression_audio_chain``.

    Constructs a :class:`~anki_miner.services.expression_audio_fetcher.ChainedExpressionAudioFetcher`
    whose members follow config order.  ``kind="jpod101"`` entries become
    :class:`~anki_miner.services.expression_audio_fetcher.JPod101AudioFetcher`;
    ``kind="googletts"`` entries become
    :class:`~anki_miner.services.google_translate_audio_fetcher.GoogleTranslateAudioFetcher`;
    ``kind="edgetts"`` entries become
    :class:`~anki_miner.services.edge_tts_audio_fetcher.EdgeTtsAudioFetcher`
    speaking with the profile's ``AudioDefaults.edge_voice`` (none when it is "");
    ``kind="wikimedia"`` entries become
    :class:`~anki_miner.services.wikimedia_audio_fetcher.WikimediaAudioFetcher`
    over the profile's ``AudioDefaults.wikimedia_prefixes`` (none when they are empty);
    ``kind="pack"`` entries are resolved against :class:`AudioPackRegistry`;
    ``kind="custom"``/``"custom_json"`` entries become
    :class:`~anki_miner.services.custom_audio_fetcher.CustomAudioFetcher` (cached
    under a per-URL ``audio_cache/custom_<slug>/`` dir).  These online fetchers
    open only a cheap ``requests.Session`` at build time (no disk scan), so no
    I/O gating is needed — and none is in the default chain, so a default config
    never constructs them.

    I/O neutrality: the ``AudioPackRegistry`` scan is owned by
    :func:`_load_audio_pack_registry`, which returns ``None`` unless a pack
    could actually be consulted — mirrors the dictionary eager-load gating so a
    default (unmapped field) or jpod101-only config causes no disk access.  With
    the field unmapped the fetcher is never consulted (Phase 3 two-part gate),
    so pack entries are skipped silently; jpod101 entries are still constructed
    (I/O-free) to keep the chain shape uniform and
    ``Services.expression_audio_fetcher`` non-Optional.

    Args:
        config: Mining configuration.
        load_result: Optional sink for human-readable warnings (e.g. missing
            pack_id). ``None`` suppresses those messages; logger always fires.
        pack_registry: Already-scanned registry to resolve pack entries against.
            ``create_services`` passes the handle it keeps for the staleness
            gate so the folder is scanned once, not twice; ``None`` scans here.

    Returns:
        A :class:`ChainedExpressionAudioFetcher` wrapping the resolved list.
        The list may be empty (all entries disabled) — the chain returns None.
    """
    # One profile read for the whole chain: the gtts language code, the word
    # stem prefix and the custom-source {language} value all come from here, so
    # no member has to know the language code itself.
    audio = get_profile(config_language(config)).audio
    gtts_lang = audio.resolved_gtts_lang(config)
    audio_cache_root = ANKI_MINER_HOME / "audio_cache"
    jpod_cache = audio_cache_root / "jpod101"
    googletts_cache = audio_cache_root / "googletts"
    edgetts_cache = audio_cache_root / "edgetts"
    wikimedia_cache = audio_cache_root / "wikimedia"
    pack_cache = audio_cache_root / "local_packs"

    # Scan only when needed — see _load_audio_pack_registry for the predicate.
    field_mapped = bool(config.anki_fields.get("expression_audio"))
    pack_fetchers_by_id: dict[str, LocalAudioPackFetcher] = {}
    registry = pack_registry if pack_registry is not None else _load_audio_pack_registry(config)
    if registry is not None:
        for pack_fetcher in registry.build_fetcher_chain(config, pack_cache, **_load_result_kwarg(config, load_result)):
            pack_fetchers_by_id[pack_fetcher.pack_id] = pack_fetcher

    fetchers: list[ExpressionAudioFetcher] = []
    for entry in config.expression_audio_chain:
        if not entry.enabled:
            continue
        if entry.kind == "jpod101":
            fetchers.append(
                JPod101AudioFetcher(
                    cache_dir=jpod_cache,
                    delay=config.expression_audio_delay,
                )
            )
        elif entry.kind == "googletts":
            if not gtts_lang:
                # A language with no Google voice (gtts_lang == "") has no leg.
                continue
            fetchers.append(
                GoogleTranslateAudioFetcher(
                    cache_dir=googletts_cache,
                    delay=config.expression_audio_delay,
                    gtts_lang=gtts_lang,
                    cache_stem_prefix=audio.resolved_cache_stem_prefix(config),
                    speakable=audio.speakable,
                )
            )
        elif entry.kind == "edgetts":
            if not audio.edge_voice:
                # A language with no Edge voice (edge_voice == "") has no leg.
                continue
            fetchers.append(
                EdgeTtsAudioFetcher(
                    cache_dir=edgetts_cache,
                    delay=config.expression_audio_delay,
                    voice=audio.edge_voice,
                    speakable=audio.speakable,
                )
            )
        elif entry.kind == "wikimedia":
            wikimedia_prefixes = audio.resolved_wikimedia_prefixes(config)
            if not wikimedia_prefixes:
                # A language with no Commons prefixes (ja, zh) has no leg.
                continue
            fetchers.append(
                WikimediaAudioFetcher(
                    cache_dir=wikimedia_cache,
                    delay=config.expression_audio_delay,
                    prefixes=wikimedia_prefixes,
                    language=audio.resolved_wikimedia_stem_language(config),
                )
            )
        elif entry.kind in ("custom", "custom_json"):
            if not entry.url:
                msg = f"Skipping {entry.kind} audio chain entry with no URL"
                logger.warning(msg)
                if load_result is not None:
                    load_result.warnings.append(
                        tr_format(
                            QCoreApplication.translate("ServiceFactory", "Skipping %1 audio entry with no URL"),
                            entry.kind,
                        )
                    )
                continue
            # {language} makes the same template serve several mining languages;
            # key the cache and the media name per language too, or de 'die' and
            # en 'die' share one file. Templates without it keep their slug.
            slug_key = entry.url
            if "{language}" in entry.url:
                slug_key = f"{entry.url}\n{audio.custom_fetcher_language}"
            slug = custom_audio_slug(slug_key)
            fetchers.append(
                CustomAudioFetcher(
                    url_template=entry.url,
                    kind=entry.kind,
                    cache_dir=audio_cache_root / f"custom_{slug}",
                    file_prefix=f"custom_{slug}",
                    delay=config.expression_audio_delay,
                    language=audio.custom_fetcher_language,
                    speakable=audio.speakable,
                )
            )
        elif entry.kind == "pack":
            if not field_mapped:
                # Field unmapped → fetcher never consulted (Phase 3 two-part gate);
                # skip silently so a disabled feature surfaces no pack noise.
                continue
            if entry.pack_id is None:
                # warning already logged by registry.build_fetcher_chain
                if load_result is not None:
                    load_result.warnings.append(
                        QCoreApplication.translate("ServiceFactory", "Skipping audio pack entry with no pack ID")
                    )
                continue
            resolved_pack = pack_fetchers_by_id.get(entry.pack_id)
            if resolved_pack is None:
                # Registry skipped it (unknown/missing); warning already logged
                # there — add to load_result for UI surfacing.
                meta = registry.get(entry.pack_id) if registry is not None else None
                if load_result is not None and not (meta is not None and _already_named(meta.language, config)):
                    load_result.warnings.append(
                        tr_format(
                            QCoreApplication.translate(
                                "ServiceFactory",
                                "Audio pack '%1' could not be loaded. Reimport it in Settings → Word Audio.",
                            ),
                            (meta.source if meta is not None else "") or entry.pack_id,
                        )
                    )
                continue
            fetchers.append(resolved_pack)  # duplicate pack_ids pass through (same object queried twice)

    return ChainedExpressionAudioFetcher(fetchers, candidates=audio.candidates)


def create_expression_audio_fetcher(
    config: AnkiMinerConfig,
    load_result: ServiceLoadResult | None = None,
    *,
    pack_registry: AudioPackRegistry | None = None,
) -> ExpressionAudioFetcher:
    """Public entry point for :func:`_build_expression_audio_fetcher`.

    :func:`create_shared_lookup_services` deliberately does NOT build a
    word-audio fetcher: only a caller that actually fetches needs one, and the
    chain's online members hold a live ``requests.Session``, so the bundle stays
    free of an object with a lifetime to manage. Card Backfill's scan worker
    builds one for the duration of a scan and closes it in a ``finally`` — the
    caller owns the lifetime.
    """
    return _build_expression_audio_fetcher(config, load_result, pack_registry=pack_registry)


def _build_sentence_audio_fetcher(config: AnkiMinerConfig) -> SentenceAudioFetcher:
    """Build the sentence-TTS chain for reading sources.

    Fixed provider order (the web voice first, Papago fallback); the two config
    bools only select membership. I/O neutrality: with the master flag off the chain
    is returned empty immediately — no ``requests.Session`` (Papago) is ever
    constructed for a disabled feature, so a default config is byte-for-byte
    pre-feature. Constructors touch no disk or network (Session only); the
    cache dir is created lazily on first fetch.
    """
    if not config.reading_tts_enabled:
        return ChainedSentenceAudioFetcher([])

    audio = get_profile(config_language(config)).audio
    cache_dir = ANKI_MINER_HOME / "audio_cache" / "sentence_tts"
    fetchers: list[SentenceAudioFetcher] = []
    if config.reading_tts_google_enabled:
        # reading_tts_google_enabled is the web-voice leg: Google, or the
        # profile's Edge voice for a language Google has no voice for (fa, sl).
        web_voice = audio.sentence_web_voice(config)
        if web_voice == "google":
            fetchers.append(
                GoogleSentenceTtsFetcher(
                    cache_dir=cache_dir,
                    delay=config.expression_audio_delay,
                    gtts_lang=audio.resolved_gtts_lang(config),
                    cache_stem_prefix=audio.resolved_sentence_cache_stem_prefix(config),
                )
            )
        elif web_voice == "edge":
            fetchers.append(
                EdgeSentenceTtsFetcher(
                    cache_dir=cache_dir,
                    delay=config.expression_audio_delay,
                    voice=audio.edge_voice,
                    cache_stem_prefix=audio.resolved_sentence_cache_stem_prefix(config),
                )
            )
    # Papago speaks Japanese and Korean only, so membership follows the
    # profile's own speaker rather than the config bool alone. Coercing a
    # missing speaker to the JA voice would read a Chinese sentence in
    # Japanese; a language with no Papago voice simply has no Papago leg.
    if config.reading_tts_papago_enabled and audio.papago_speaker:
        fetchers.append(
            PapagoSentenceTtsFetcher(
                cache_dir=cache_dir,
                delay=config.expression_audio_delay,
                cache_stem_prefix=audio.resolved_sentence_cache_stem_prefix(config),
                speaker=audio.papago_speaker,
            )
        )
    return ChainedSentenceAudioFetcher(fetchers)


def resolve_known_words_db_path(config: AnkiMinerConfig) -> Path:
    """The known-words database for the active mining language.

    Japanese keeps ``config.known_words_db_path`` verbatim — same file, same
    bytes, no migration. Every other language gets a sibling
    ``<stem>.<lang><suffix>``, so 学生 being known in Japanese never marks it
    known in Chinese and no WHERE-audit of Card Backfill / Deck Filter is
    needed: each receives the right database by construction.

    Sole derivation site. Never inline this rule at a call site.
    """
    base = config.known_words_db_path
    if config.language == "ja":
        return base
    return base.with_name(f"{base.stem}.{config.language}{base.suffix}")


def _create_subtitle_parser(config: AnkiMinerConfig, **lookups: Any) -> SubtitleParserService:
    """Build the run's parser through the active language's profile factory.

    Without this the composition root hands every language the Japanese parser
    branch: no ``mined_form_policy`` (card fronts fall back to
    ``models.word.select_mined_form``) and no ``reading_support`` (the reading
    field is read off ``feature.kana``, empty on every ``LanguageToken``). Both
    failures are silent — wrong cards, not an exception.

    Dispatch is gated on the factory *object*, never on ``config.language``, the
    way ``_lookup_kwarg`` gates on the strategy object. For the ja profile the
    construction stays the literal ``SubtitleParserService(...)`` call this
    module has always made: ja's ``_create_parser`` forwards to the same class
    with ja's script gate and Chinese-line skip, which this branch passes too,
    so the two build the same object, but only the direct call reaches this module's
    ``SubtitleParserService`` attribute — which
    ``test_batch_queue_worker.test_one_subtitle_parser_service_for_the_whole_queue``
    patches to count the parsers a queue run builds. A profile-routed ja build
    bypasses that patch and the run looks parser-less.

    Every profile returns the same concrete class (the factories inject
    policies, they do not subclass), which is what the ``cast`` records.
    """
    profile = get_profile(config_language(config))
    if profile.create_parser is get_profile("ja").create_parser:
        return SubtitleParserService(
            config,
            has_target_script=profile.script.contains_target_script,
            skip_line=is_chinese_line,
            strip_labels=strip_caption_labels,
            skip_style_lines=chinese_style_lines,
            name_piece_rejects=True,
            **lookups,
        )
    return cast(SubtitleParserService, profile.create_parser(config, **lookups))


def create_line_parser(config: AnkiMinerConfig) -> SubtitleParserService:
    """The mining language's parser for reading a subtitle file's lines, without loading its tokenizer.

    ``parse_raw_entries`` cleans lines exactly as mining does (the profile's
    normalizer and script gate), so the ``--api media`` call reads the lines a
    ``mine`` reads, at a fraction of the start-up cost.
    """
    return _create_subtitle_parser(config, defer_tagger=True)


def create_profile_parser(
    config: AnkiMinerConfig, ja_parser_cls: Callable[..., SubtitleParserService]
) -> SubtitleParserService:
    """A parser for display-only parsing (``parse_raw_entries``), built like the run's.

    Cue text shown in the curator and matched by a line expansion must be cleaned
    exactly as mining cleans it, so a non-ja language gets its profile factory's
    seams. ja keeps the caller's own class, with the script gate and the
    Chinese-line skip its factory adds: the display sites import
    ``SubtitleParserService`` themselves and their tests patch that name.
    """
    profile = get_profile(config_language(config))
    if profile.create_parser is get_profile("ja").create_parser:
        return ja_parser_cls(
            config,
            has_target_script=profile.script.contains_target_script,
            skip_line=is_chinese_line,
            strip_labels=strip_caption_labels,
        )
    return cast(SubtitleParserService, profile.create_parser(config))


def create_services(
    config: AnkiMinerConfig,
    subtitle_parser: SubtitleParserService | None = None,
    anki_service: AnkiService | None = None,
    shared_lookup: SharedLookupServices | None = None,
    *,
    extra_whitelist: frozenset[str] = frozenset(),
) -> Services:
    """Create all services needed for episode processing.

    Args:
        config: Mining configuration
        subtitle_parser: Optional pre-built parser to reuse instead of
            constructing a fresh one. A caller that already parsed a file once
            may pass that parser here so a second pass hits its already-filled
            per-file tokenization cache. The caller owns ensuring the parser's
            parse-relevant config matches ``config`` (bold target / allowed POS
            / excluded subtypes / excluded wordsets / subtitle-filter fields /
            the whitelist fields its rescue was built under —
            ``PARSE_RELEVANT_CONFIG_FIELDS``); the parser reads only those, so
            reuse is byte-identical for a matching config. The subtitle offset
            is NOT among them: it is a per-call argument on the parse entry
            points and the cached line state is offset-neutral, which is what
            lets the batch queue run one processor over items with different
            offsets.
        anki_service: Optional pre-built :class:`AnkiService` to reuse.
            When provided the existing instance (and its populated vocab cache)
            is reused rather than constructing a fresh one. The batch queue
            worker passes a single shared instance so the cache survives across
            all items in the run. Default ``None`` preserves single-episode
            behaviour (a fresh instance per call).
        shared_lookup: Optional pre-built :class:`SharedLookupServices` bundle.
            When provided, the dictionary registry scan, eager dictionary load,
            pitch CSV parse, frequency registry load, and audio pack registry
            scan are all SKIPPED and the bundle's instances are used — the
            batch queue worker builds one bundle per run so N queue items pay
            one lookup-stack build instead of N. The bundle's owner (the
            worker) closes it; processors built over it must not
            (``owns_lookup_services=False``). The returned ``load_result``
            then excludes the bundle's load messages — the owner surfaces
            those once per run.
        extra_whitelist: Words that count as whitelisted for this run besides the
            whitelist file (the ``--api`` run's named words). Honoured only while
            ``config.use_whitelist`` is on, which the API forces.

    Returns:
        A frozen :class:`Services` bundle holding every constructed
        service plus a :class:`ServiceLoadResult` describing any
        warnings or info messages produced during optional-service
        initialization.
    """
    load_result = ServiceLoadResult()

    if shared_lookup is not None:
        dictionary_registry = shared_lookup.dictionary_registry
        definition_service = shared_lookup.definition_service
        frequency_registry = shared_lookup.frequency_registry
        pitch_registry = shared_lookup.pitch_registry
    else:
        # Scan the dictionary registry ONCE, then reuse the same handle for both the
        # provider chain and the EpisodeProcessor's staleness gate (4.0). Built
        # BEFORE the parser because the parser's compound matcher borrows the
        # DefinitionService's offline_terms_exist.
        dictionary_registry = _load_dict_registry(config, load_result)
        definition_service = build_definition_service(config, load_result, registry=dictionary_registry)

    # Load the exact same union used by the late exclusion filter before parser
    # construction. Its batch membership seam also supplies raw name boundaries;
    # keeping one service instance prevents parser/filter resource drift.
    wordset_service: WordsetService | None = None
    if config.excluded_wordsets:
        try:
            wordset_service = WordsetService(enabled_ids=config.excluded_wordsets)
            wordset_service.load()
            if wordset_service.is_available():
                load_result.info.append(
                    tr_format(
                        QCoreApplication.translate("ServiceFactory", "Name wordsets loaded: %1 set(s) enabled"),
                        len(config.excluded_wordsets),
                    )
                )
            else:
                wordset_service = None
        except MemoryError:
            raise  # never an optional-source miss; see the module note
        except Exception as e:
            logger.warning("Could not load name wordsets: %s", e)
            load_result.warnings.append(
                tr_format(QCoreApplication.translate("ServiceFactory", "Couldn't load name wordsets: %1"), e)
            )
            wordset_service = None

    profile = get_profile(config_language(config))
    # Loaded before the parser: the whitelist is the parser's rescue probe (R1).
    word_list_service = None
    if config.use_blacklist or config.use_whitelist or extra_whitelist:
        try:
            ladder = import_decode_ladder(config)
            word_list_service = WordListService(
                blacklist_path=config.blacklist_path if config.use_blacklist else None,
                whitelist_path=config.whitelist_path if config.use_whitelist else None,
                dedup_fold=profile.dedup_fold,
                normalize=profile.normalize,
                extra_whitelist=extra_whitelist,
                encodings=ladder,
                **script_check_kwarg(ladder, profile.script),
            )
            word_list_service.load()
        except MemoryError:
            raise  # never an optional-source miss; see the module note
        except Exception as e:
            logger.warning("Could not load word lists: %s", e)
            load_result.warnings.append(
                tr_format(QCoreApplication.translate("ServiceFactory", "Couldn't load word lists: %1"), e)
            )
            # Named words are not a file and cannot fail to load: keep them
            # whitelisted when a list file does (the API's named words).
            word_list_service = _named_words_only(extra_whitelist, profile) if extra_whitelist else None

    if subtitle_parser is None:
        # Headword-existence probe: injected iff an indexed offline dict is
        # enabled (compound matching, services/compound_matcher.py, is always on)
        # — it borrows the DefinitionService's offline_terms_exist seam, so a
        # config with no enabled dictionary stays I/O-free.
        #
        # A caller that leaves ``subtitle_parser`` unset flows through THIS
        # fresh-parser branch, so every parse it runs over the same instance
        # shares this probe via the parser's line cache. A caller that
        # pre-builds a parser elsewhere must wire term_lookup the same way or
        # the two diverge.
        has_indexed_dict = any(e.kind == "indexed" and e.enabled for e in config.dictionary_chain)
        term_lookup = definition_service.offline_terms_exist if has_indexed_dict else None
        # Attested-readings probe (merged-compound reading fix, audit F2):
        # gated ONLY on an indexed dict being present — the morphology merges it
        # corrects (noun-suffix/prefix/nominalizer) run regardless.
        reading_lookup = definition_service.offline_term_readings if has_indexed_dict else None
        # Reading-capable existence probe for pure-hiragana kana recovery (WS2):
        # term-OR-reading (has_offline_definitions), NOT the term-only
        # offline_terms_exist above — きれい is attested only as 綺麗's reading.
        # None ⇒ no offline dict ⇒ no recovery (safe degrade, pre-WS2 behavior).
        kana_attest_lookup = definition_service.has_offline_definitions if has_indexed_dict else None
        # Commonness probe for the verb-front resolver (U11): narrows the
        # deinflection override pool to headwords a commonness-aware offline dict
        # tags common. Gated the same way as the sibling probes; the probe itself
        # returns None when no chain member is commonness-aware (degrade).
        term_common_lookup = definition_service.offline_term_commonness if has_indexed_dict else None
        term_rules_lookup = definition_service.offline_deinflection_terms_exist if has_indexed_dict else None
        # R36: the row read a language's token post-pass resolves its card fronts
        # with (he). Gated on the same indexed-dict probe as its five siblings and
        # built the same way — but reachable ONLY through a profile's
        # token_post_pass or its create_parser (uk's S24 stress), so any other
        # language is unaffected by its presence.
        form_lookup = definition_service.offline_term_rows if has_indexed_dict else None
        tag_lookup = definition_service.offline_tagged_term_rows if has_indexed_dict else None
        name_lookup = wordset_service.excluded_terms if wordset_service is not None else None
        # R1: the run's whitelist rescues tokens the parse gates would drop,
        # under the same gate as the phase-2 partition (off under bypass).
        whitelist = active_whitelist(config, word_list_service)
        subtitle_parser = _create_subtitle_parser(
            config,
            term_lookup=term_lookup,
            name_lookup=name_lookup,
            reading_lookup=reading_lookup,
            kana_attest_lookup=kana_attest_lookup,
            term_common_lookup=term_common_lookup,
            term_rules_lookup=term_rules_lookup,
            form_lookup=form_lookup,
            tag_lookup=tag_lookup,
            force_include=whitelist.is_whitelisted if whitelist is not None else None,
        )
    # Share the parser's tagger with the word filter so i+1 swap can
    # rebuild bolded sentence fields without spinning up a second tagger
    # (fugashi.Tagger initialization is non-trivial). Through the parser's
    # accessor, not the engine object: a second reference would survive the
    # parser's S23 release_tagger and keep the outgoing language's engine.
    word_filter = WordFilterService(
        config,
        tagger_source=subtitle_parser._tagger,
        mined_form=bound_mined_form(profile, config),
        script=profile.script,
        dedup_fold=profile.dedup_fold,
        # D6: whether the front follows the surface is the mined-form policy's
        # question; a policy that does not answer it keeps the ja literal.
        expression_tracks_surface=getattr(profile.mined_form, "expression_tracks_surface", None),
        sentence_annotation=profile.sentence_annotator is not None,
        # A regenerated sentence (line expansion, the --api word on its line)
        # reads from the parser's own display stream, with its corrections.
        sentence_tokens=subtitle_parser.sentence_display_tokens,
    )
    media_extractor = MediaExtractorService(config)
    if anki_service is None:
        # Injected from the profile this factory already resolved, the way
        # WordFilterService's script is: the composition root is the one site a
        # stubbed non-ja profile is reachable from (ruling R6 keeps unregistered
        # codes out of the registry). The other fourteen AnkiService sites take
        # the constructor's own default, which resolves the same profile.
        anki_service = AnkiService(
            config,
            script=get_profile(config_language(config)).script,
            dedup_fold=get_profile(config_language(config)).dedup_fold,
        )
    youtube_fetcher = YouTubeFetcherService(config=config)
    # Scanned once here, then handed to both consumers: the fetcher chain that
    # resolves pack entries, and Services, whose EpisodeProcessor reads it for
    # the staleness gate (the built chain drops stale packs, so gating off it
    # would mean the gate never fires). Reused from the bundle on the shared
    # path like dictionary/pitch/frequency above — a bundle whose field is
    # None (either legitimately, per _load_audio_pack_registry's predicate, or
    # because a constructor site predates this field) falls back to a fresh
    # scan; the legitimate case still costs no I/O since the predicate
    # short-circuits before touching disk.
    if shared_lookup is not None:
        audio_pack_registry = (
            shared_lookup.audio_pack_registry
            if shared_lookup.audio_pack_registry is not None
            else _load_audio_pack_registry(config)
        )
    else:
        audio_pack_registry = _load_audio_pack_registry(config)
    expression_audio_fetcher = _build_expression_audio_fetcher(config, load_result, pack_registry=audio_pack_registry)
    sentence_audio_fetcher = _build_sentence_audio_fetcher(config)

    # Optional services (reused from the bundle on the shared path).
    if shared_lookup is not None:
        pitch_accent_service = shared_lookup.pitch_accent_service
        frequency_service = shared_lookup.frequency_service
    else:
        pitch_accent_service, pitch_registry = _build_pitch_service(config, load_result)
        frequency_service, frequency_registry = _build_frequency_service(config, load_result)

    # Always construct the DB: the constructor is I/O-free and the user-curated
    # ignore list (source='user', Issue #42) must be applied on every run even
    # when use_known_words_db is off. Only eagerly initialize the file for the
    # sync cache; the curator/Manage dialog initialize lazily on first write so
    # users who never touch the feature get no empty file.
    known_word_db: KnownWordDB | None = None
    try:
        known_word_db = KnownWordDB(resolve_known_words_db_path(config), language=config_language(config))
        if config.use_known_words_db:
            known_word_db.initialize()
    except MemoryError:
        raise  # never an optional-source miss; see the module note
    except Exception as e:
        logger.warning("Could not initialize known word database: %s", e)
        load_result.warnings.append(
            tr_format(QCoreApplication.translate("ServiceFactory", "Couldn't initialize known word database: %1"), e)
        )
        known_word_db = None

    return Services(
        frequency_registry=frequency_registry,
        pitch_registry=pitch_registry,
        audio_pack_registry=audio_pack_registry,
        subtitle_parser=subtitle_parser,
        word_filter=word_filter,
        media_extractor=media_extractor,
        definition_service=definition_service,
        anki_service=anki_service,
        pitch_accent_service=pitch_accent_service,
        frequency_service=frequency_service,
        known_word_db=known_word_db,
        word_list_service=word_list_service,
        wordset_service=wordset_service,
        youtube_fetcher=youtube_fetcher,
        expression_audio_fetcher=expression_audio_fetcher,
        sentence_audio_fetcher=sentence_audio_fetcher,
        dictionary_registry=dictionary_registry,
        load_result=load_result,
    )


def create_episode_processor(
    config: AnkiMinerConfig,
    presenter: PresenterProtocol,
    stats_service: StatsService | None = None,
    subtitle_parser: SubtitleParserService | None = None,
    anki_service: AnkiService | None = None,
    shared_lookup: SharedLookupServices | None = None,
    *,
    with_known_words_db: bool = True,
    run_temp_root: Path | None = None,
    extra_whitelist: frozenset[str] = frozenset(),
) -> EpisodeProcessor:
    """Create an EpisodeProcessor with all required services.

    Args:
        config: Mining configuration
        presenter: Output presenter for messages
        stats_service: Optional statistics recording service
        subtitle_parser: Optional pre-built parser to reuse (see
            :func:`create_services`); a caller may pass a pre-built parser
            here to reuse its filled tokenization cache for a second pass.
        anki_service: Optional pre-built :class:`AnkiService` to reuse across
            multiple calls (see :func:`create_services`). The batch queue worker
            passes a single shared instance to preserve the populated vocab
            cache across all queue items. Default ``None`` builds a fresh one.
        shared_lookup: Optional shared lookup bundle (see
            :func:`create_services`). When provided the processor is built with
            ``owns_lookup_services=False`` so its ``close()`` leaves the
            bundle's sqlite handles for the owning worker's ``finally``.
        with_known_words_db: False leaves known_words.db alone (no mined-word
            writes): the ``--api`` callers keep their own record.
        run_temp_root: Where each run's temp folder is created (see
            ``EpisodeProcessor``); ``None`` is the system temp dir.
        extra_whitelist: See :func:`create_services`.

    Returns:
        Configured EpisodeProcessor instance
    """
    services = create_services(
        config,
        subtitle_parser=subtitle_parser,
        anki_service=anki_service,
        shared_lookup=shared_lookup,
        extra_whitelist=extra_whitelist,
    )

    # Surface service load feedback to the user
    for msg in services.load_result.info:
        presenter.show_info(msg)
    for msg in mining_warnings(services.load_result):
        presenter.show_warning(msg)

    return EpisodeProcessor(
        config=config,
        subtitle_parser=services.subtitle_parser,
        word_filter=services.word_filter,
        media_extractor=services.media_extractor,
        definition_service=services.definition_service,
        anki_service=services.anki_service,
        presenter=presenter,
        pitch_accent_service=services.pitch_accent_service,
        frequency_service=services.frequency_service,
        known_word_db=services.known_word_db if with_known_words_db else None,
        word_list_service=services.word_list_service,
        wordset_service=services.wordset_service,
        stats_service=stats_service,
        youtube_fetcher=services.youtube_fetcher,
        expression_audio_fetcher=services.expression_audio_fetcher,
        sentence_audio_fetcher=services.sentence_audio_fetcher,
        dictionary_registry=services.dictionary_registry,
        frequency_registry=services.frequency_registry,
        pitch_registry=services.pitch_registry,
        audio_pack_registry=services.audio_pack_registry,
        owns_lookup_services=shared_lookup is None,
        # Resolved once here so both processors of a shared-lookup run agree on
        # one profile instance (the registry caches per code, so they would
        # anyway — passing it keeps the composition root the single resolver).
        profile=get_profile(config_language(config)),
        run_temp_root=run_temp_root,
    )


def create_youtube_fetcher(config: AnkiMinerConfig) -> YouTubeFetcherService:
    """Create a standalone YouTubeFetcherService for the YouTube tab.

    Args:
        config: Mining configuration

    Returns:
        Configured YouTubeFetcherService instance
    """
    return YouTubeFetcherService(config=config)
