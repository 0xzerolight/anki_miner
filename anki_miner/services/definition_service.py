"""Walk a configured list of DictionaryProvider implementations until one hits."""

from __future__ import annotations

import contextlib
import logging
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING

from PyQt6.QtCore import QCoreApplication

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import AnkiMinerException
from anki_miner.interfaces import ProgressCallback
from anki_miner.services.dictionary.glossary_label import label_stacked
from anki_miner.services.number_counters import counter_entry, counter_of
from anki_miner.services.subtitle_parser import _differs_by_okurigana_only
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.logging_ext import capped, log_summary

if TYPE_CHECKING:
    from anki_miner.interfaces import DictionaryProvider

    # TYPE_CHECKING-only on purpose: languages/profile.py imports
    # services.resource_catalog at module level and languages/ja/support.py
    # imports THIS module inside its method body, so a runtime import here
    # would close that cycle. `from __future__ import annotations` keeps the
    # annotation a string.
    from anki_miner.languages.profile import LookupStrategy
    from anki_miner.models import TokenizedWord
    from anki_miner.services.dictionary.registry import DictionaryRegistry

logger = logging.getLogger(__name__)


def _log_provider_failure(
    provider: DictionaryProvider,
    operation: str,
    exc: Exception,
    *,
    subject: str | None = None,
) -> None:
    """One WARNING naming the provider, its slot on disk and the failing input.

    "Definitions are missing" is unactionable without knowing WHICH dictionary
    failed and where its index lives: two slots can carry the same display name,
    and the chain silently continues past the failure. ``dict_id``/``db`` come
    from the offline provider surface (``IndexedDictProvider``); stub providers
    carry neither and render ``-``.

    A typed :class:`AnkiMinerException` is an anticipated, self-describing
    failure and gets no traceback (matching ``CancellableWorker.report_failure``);
    anything else is a bug in a provider and keeps its stack.
    """
    logger.warning(
        "Provider '%s' raised during %s%s; skipping: dict_id=%s db=%s %s: %s",
        provider.name,
        operation,
        f" of '{subject}'" if subject is not None else "",
        getattr(provider, "dict_id", None) or "-",
        getattr(provider, "_db_path", None) or "-",
        type(exc).__name__,
        exc,
        # The exception object, not True: this helper runs one frame below the
        # `except` clause, so relying on the ambient sys.exc_info() would break
        # the moment a caller logs outside its handler.
        exc_info=None if isinstance(exc, AnkiMinerException) else exc,
        # 2, so %(lineno)d resolves to the failing call site, not to this helper.
        stacklevel=2,
    )


def _word_unique_batches(
    pairs: list[tuple[str, str | None]],
) -> Iterator[list[tuple[str, str | None]]]:
    """Split pairs so each provider batch contains each word at most once."""
    pending = pairs
    while pending:
        batch: list[tuple[str, str | None]] = []
        deferred: list[tuple[str, str | None]] = []
        seen_words: set[str] = set()
        for pair in pending:
            word, _reading = pair
            if word in seen_words:
                deferred.append(pair)
                continue
            seen_words.add(word)
            batch.append(pair)
        yield batch
        pending = deferred


def _token_kwargs(
    batch: list[tuple[str, str | None]],
    lemma_context: dict[str, str] | None,
    pos_context: dict[str, str] | None,
) -> dict[str, dict[str, str]]:
    """The ``lemmas=`` / ``pos=`` kwargs a batch provider's ``lookup_many`` takes for ``batch``.

    Each is passed only when some word of the batch has one, so providers and
    stubs predating the kwarg keep working (the legacy call shape).
    """
    kwargs: dict[str, dict[str, str]] = {}
    for name, context in (("lemmas", lemma_context), ("pos", pos_context)):
        scoped = {w: context[w] for w, _ in batch if w in context} if context else {}
        if scoped:
            kwargs[name] = scoped
    return kwargs


def collect_dictionary_css_entries(config: AnkiMinerConfig) -> list[tuple[str, str, str]]:
    """Collect ``(dict_id, display_name, scoped_css)`` for every enabled
    dictionary that ships a ``styles.css``.

    Builds the configured provider chain from disk, loads each provider, and
    gathers the per-dictionary scoped CSS (``IndexedDictProvider.dictionary_css``)
    in chain order. Both stable ``dict_id`` and ``display_name`` are retained:
    new envelopes match by ID, while pre-ID envelopes still match by title.
    Entries with no usable CSS are skipped (dicts without ``styles.css``), and
    the list is ORDERED with duplicates preserved: ``display_name`` is not
    guaranteed unique across providers, so this is deliberately not a dict.

    The result feeds each styled field's self-contained trailing ``<style>``
    block via ``card_style_block.attach_card_style_block`` at the
    ``EpisodeProcessor._phase5_create`` seam — this collection runs once per
    episode; blocks are assembled per card/field (Issue #93).

    Does light per-dictionary SQLite I/O (registry scan + ``read_meta`` +
    ``open_readonly`` via each provider's ``load()``), so it runs off the GUI
    thread (inside the card-creation worker). Returns ``[]`` when no enabled
    dictionary ships styles. Never raises: a provider that fails to load is
    skipped, mirroring the never-raises provider boundary elsewhere here. Each
    provider opened here is closed before returning so no ``index.sqlite`` handle
    leaks.
    """
    # Local import avoids any import-time coupling to the registry module.
    from anki_miner.services.dictionary.registry import DictionaryRegistry

    registry = DictionaryRegistry(config.dicts_root)
    registry.load()
    entries: list[tuple[str, str, str]] = []
    for provider in registry.build_provider_chain(config):
        css = ""
        try:
            provider.load()
            css = getattr(provider, "dictionary_css", "")
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Failed to collect CSS from provider '%s': %s", provider.name, e)
        finally:
            closer = getattr(provider, "close", None)
            if callable(closer):
                with contextlib.suppress(Exception):
                    closer()
        if css and css.strip():
            dict_id = getattr(provider, "dict_id", None)
            if isinstance(dict_id, str):
                entries.append((dict_id, provider.name, css.strip()))
    return entries


def collect_dictionary_css(config: AnkiMinerConfig) -> str:
    """Concatenate every enabled indexed dictionary's scoped ``styles.css``.

    Thin join over ``collect_dictionary_css_entries`` (byte-equivalent to the
    pre-entries implementation; pinned by test). For callers that want one
    unfiltered whole-config blob rather than per-field filtering.
    """
    return "\n\n".join(css for _, _, css in collect_dictionary_css_entries(config))


def preferred_dictionaries(words: Iterable[TokenizedWord]) -> dict[str, str]:
    """Card front -> the dictionary the Word Curator picked for it (F-10).

    The one reader of ``TokenizedWord.dictionary_pick``. The first pick for a
    front wins, as the definition batch keeps the first of duplicate fronts.
    Empty when nothing was picked, which keeps the lookup call unchanged.
    """
    picks: dict[str, str] = {}
    for word in words:
        if word.dictionary_pick:
            picks.setdefault(word.mined_form, word.dictionary_pick)
    return picks


class DefinitionService:
    """Look up definitions through an ordered provider chain.

    The chain is constructed externally (typically by DictionaryRegistry) and
    passed in. The service only walks it.
    """

    def __init__(
        self,
        config: AnkiMinerConfig,
        providers: list[DictionaryProvider],
        *,
        registry: DictionaryRegistry | None = None,
        lookup: LookupStrategy | None = None,
    ):
        self.config = config
        self._providers = providers
        self._registry = registry
        self._lookup = lookup
        self._loaded = False
        # Per-run cache for _provider_attest_quality, keyed on (id(provider),
        # include_readings). See clear_run_cache() for scope/lifetime. Using
        # id(provider) is safe because self._providers strong-holds all provider
        # objects for this instance's lifetime. Plain dict is fine unlocked
        # because a DefinitionService (like the rest of this class —
        # ensure_loaded/_loaded above included) is only ever touched from the
        # one worker thread processing a run.
        self._attest_cache: dict[tuple[int, bool], dict[str, dict[str, frozenset[str]]]] = {}

    def ensure_loaded(self) -> bool:
        """Call load() on every provider exactly once. Returns True if at
        least one provider became available."""
        if self._loaded:
            return any(p.is_available() for p in self._providers)
        self._loaded = True
        for provider in self._providers:
            try:
                provider.load()
            except Exception as e:  # pragma: no cover - defensive
                logger.warning("Failed to load provider '%s': %s", provider.name, e)
        return any(p.is_available() for p in self._providers)

    def css_entries(self) -> list[tuple[str, str, str]]:
        """(dict_id, display_name, scoped_css) from the ALREADY-LOADED chain.

        Same filters and order as the scan-based ``collect_dictionary_css_entries``
        (non-str ``dict_id`` skipped, empty/blank CSS skipped, ``.strip()``
        applied, chain order) but reads straight off ``self._providers`` —
        no ``DictionaryRegistry`` construction, no per-dict SQLite open/close.
        This is the ``EpisodeProcessor._phase5_create`` seam (PB1): by Phase 5
        the processor already holds a fully loaded chain, so rescanning
        ``dicts_root`` and reopening every dict's ``index.sqlite`` per episode
        is pure waste.

        Known asymmetry vs. the scan-based collector: a provider whose
        ``load()`` failed at run start contributes no CSS here (its CSS
        attribute stays empty), whereas the scan-based collector calls
        ``load()`` fresh each time and would retry. Callers with no
        already-loaded chain (``card_backfiller`` — once per run) should keep
        using ``collect_dictionary_css_entries``.
        """
        self.ensure_loaded()
        entries: list[tuple[str, str, str]] = []
        for provider in self._providers:
            css = getattr(provider, "dictionary_css", "")
            if not css or not css.strip():
                continue
            dict_id = getattr(provider, "dict_id", None)
            if isinstance(dict_id, str):
                entries.append((dict_id, provider.name, css.strip()))
        return entries

    def has_usable_offline_provider(self) -> bool:
        """Whether the loaded chain has an available, non-empty offline index.

        Provider availability alone is insufficient: a schema-current index with
        zero declared entries opens normally. The registry snapshot that built
        this chain is therefore authoritative. No disk scan or metadata read
        occurs here.
        """
        if self._registry is None:
            return False
        self.ensure_loaded()
        for provider in self._available_offline_providers():
            dict_id = getattr(provider, "dict_id", None)
            if not isinstance(dict_id, str):
                continue
            meta = self._registry.get(dict_id)
            if meta is not None and meta.schema_ok and meta.entry_count > 0:
                return True
        return False

    def close(self) -> None:
        """Close every provider that exposes a ``close()`` method.

        Needed so the GUI can release per-dict ``index.sqlite`` handles before
        deleting a dictionary folder — on Windows, an open SQLite connection
        keeps a file lock that blocks ``rmtree`` (Issue #30). The Protocol does
        not require ``close``; probe via ``getattr`` so providers without it
        are silently skipped. Resets ``_loaded`` so a later ``ensure_loaded()``
        will re-open the chain cleanly.
        """
        for provider in self._providers:
            closer = getattr(provider, "close", None)
            if not callable(closer):
                continue
            try:
                closer()
            except Exception as e:  # pragma: no cover - defensive
                logger.warning("Failed to close provider '%s': %s", provider.name, e)
        self._loaded = False

    @staticmethod
    def _fallback_candidates(word: str, orth_base: str, ctype: str | None) -> list[tuple[str, int]]:
        """Ordered ``(candidate_text, conditions)`` list for a lookup miss.

        Ported from Yomitan's lookup fan-out (``Translator._getAlgorithmDeinflections``
        + preprocessor variants, ext/js/language/translator.js, upstream e2ed450):
        a miss on the exact key is retried against spelling/kana variants and
        rule-driven deinflection hypotheses. Here:

        * A non-identical ``orth_base`` alternate is emitted with
          ``conditions=0`` only when it differs by trailing okurigana over the
          same kanji stem. UniDic lemmas that change kanji can name a different
          homograph and are skipped. Katakana/hiragana folds of ``word`` remain
          unconditional pure variants.
        * Deinflection hypotheses come from the already-loaded Japanese
          deinflector; each carries the terminal ``conditions`` bitmask used for
          the entry's rules-column POS check. They are pre-filtered by the
          ``cType`` condition mask (``ctype`` unknown ⇒ mask 0 ⇒ no filter, the
          user-input case) and ordered fewest-steps-first (Yomitan ranks by
          shortest inflection chain).

        The exact ``word`` is never re-emitted (already probed) and duplicates
        collapse to their first, highest-priority occurrence.
        """
        from anki_miner.services.deinflection import (
            conditions_match_mask,
            get_japanese_deinflector,
        )
        from anki_miner.utils.text_utils import hiragana_to_katakana, katakana_to_hiragana

        deinflector = get_japanese_deinflector()
        mask = deinflector.mask_for_ctype(ctype)
        candidates: list[tuple[str, int]] = []
        seen: set[str] = {word}  # never re-probe the exact key

        def _add(text: str, conditions: int) -> None:
            if text and text not in seen:
                seen.add(text)
                candidates.append((text, conditions))

        # A number + counter card (4人) is in no dictionary; its counter's entry is.
        counter = counter_of(word)
        if counter is not None:
            _add(counter, 0)
        if orth_base and (orth_base == word or _differs_by_okurigana_only(word, orth_base)):
            _add(orth_base, 0)
        _add(katakana_to_hiragana(word), 0)
        _add(hiragana_to_katakana(word), 0)
        for result in sorted(deinflector.transform(word), key=lambda r: len(r.trace)):
            if conditions_match_mask(result.conditions, mask):
                _add(result.text, result.conditions)
        return candidates

    def fallback_candidates(self, word: str, orth_base: str, ctype: str | None) -> list[tuple[str, int]]:
        """Instance dispatch for the lookup-miss fan-out.

        ``None`` strategy keeps the JA static verbatim, so an unconfigured
        service (tests, scripts/engine_golden_contract_v2.py) is unchanged.
        """
        if self._lookup is None:
            return self._fallback_candidates(word, orth_base, ctype)
        return self._lookup.candidates(word, orth_base, ctype)

    def _fallback_hits_offline(
        self,
        word: str,
        orth_base: str,
        ctype: str | None,
        is_cancelled: Callable[[], bool] | None = None,
        pos: str | None = None,
        providers: list[DictionaryProvider] | None = None,
    ) -> list[str]:
        """Every offline provider's rules-validated hit for the first candidate any of them answers.

        Candidates are tried in priority order (variants, then fewest-step
        deinflections); for each, offline providers are walked in chain order,
        and the first candidate with a hit ends the walk, so a deeper candidate
        never mixes into a nearer one's hits. Providers lacking
        ``lookup_fallback`` are skipped. Never raises: a provider that throws
        degrades to "skip + continue". Cancellation returns the hits so far.

        ``pos`` is the token's part of speech (the batch's ``pos_context``), so a
        candidate's form row reads only the target rows the profile lets that
        class read, as the direct lookup does. Passed only when known, the
        ``_token_kwargs`` convention.

        ``providers`` narrows the walk to those providers (the F-10 pick's own
        ladder); ``None`` walks the whole chain.
        """
        token_kwargs = {"pos": pos} if pos else {}
        hits: list[str] = []
        for cand_text, cand_conditions in self.fallback_candidates(word, orth_base, ctype):
            for provider in self._providers if providers is None else providers:
                if is_cancelled is not None and is_cancelled():
                    return hits
                if not provider.is_available():
                    continue
                fb = getattr(provider, "lookup_fallback", None)
                if not callable(fb):
                    continue
                try:
                    html: str | None = fb(cand_text, cand_conditions, **token_kwargs)
                except Exception as e:
                    _log_provider_failure(provider, "lookup_fallback", e, subject=cand_text)
                    continue
                if html:
                    hits.append(html)
            if hits:
                return hits
        return hits

    def _fallback_lookup_offline(
        self,
        word: str,
        orth_base: str,
        ctype: str | None,
        is_cancelled: Callable[[], bool] | None = None,
        pos: str | None = None,
    ) -> str | None:
        """First rules-validated fallback hit across offline providers, else None.

        The first of ``_fallback_hits_offline`` (mirrors ``get_definitions_batch``
        first-hit-wins).
        """
        hits = self._fallback_hits_offline(word, orth_base, ctype, is_cancelled, pos)
        return hits[0] if hits else None

    def _chain_description(self) -> list[str]:
        """Render the walked chain as ``name:dict_id:availability`` per provider.

        The receipt has to answer "which dictionaries were actually consulted",
        which the configured chain alone cannot: a slot whose index is stale or
        missing reports itself unavailable and is silently skipped, and that is
        the usual cause of a batch that resolves nothing.
        """
        described: list[str] = []
        for provider in self._providers:
            try:
                availability = "y" if provider.is_available() else "n"
            except Exception:
                # The receipt is a diagnostic; a provider that cannot even
                # answer this must not take the batch down with it.
                availability = "?"
            described.append(f"{provider.name}:{getattr(provider, 'dict_id', None) or '-'}:{availability}")
        return described

    def _lookup_pairs(
        self,
        provider: DictionaryProvider,
        pairs: list[tuple[str, str | None]],
        lemma_context: dict[str, str] | None,
        pos_context: dict[str, str] | None,
    ) -> dict[tuple[str, str | None], str]:
        """*pairs* that *provider* alone answers, with their entries; {} when it raises.

        The provider boundary never raises (see :meth:`get_definitions_batch`):
        a broken dictionary is a miss, logged, and the chain walk goes on.
        """
        found: dict[tuple[str, str | None], str] = {}
        batch_fn = getattr(provider, "lookup_many", None)
        try:
            if callable(batch_fn):
                for batch in _word_unique_batches(pairs):
                    hits = batch_fn(batch, **_token_kwargs(batch, lemma_context, pos_context))
                    for pair in batch:
                        html = hits.get(pair[0])
                        if html:
                            found[pair] = html
            else:
                for pair in pairs:
                    html = provider.lookup(pair[0])
                    if html:
                        found[pair] = html
        except Exception as e:
            _log_provider_failure(provider, "lookup_many" if callable(batch_fn) else "lookup", e)
        return found

    def _resolve_preferred(
        self,
        remaining: list[tuple[str, str | None]],
        preferred: dict[str, str],
        resolved: dict[tuple[str, str | None], str],
        hits_by_provider: Counter[str],
        lemma_context: dict[str, str] | None,
        pos_context: dict[str, str] | None,
        fallback_context: dict[str, tuple[str, str | None]] | None,
        is_cancelled: Callable[[], bool] | None,
    ) -> list[tuple[str, str | None]]:
        """F-10: answer each picked word from its picked dictionary; return the pairs still open.

        The picked dictionary gets every rung the batch would give it, before
        the chain walk: the exact front, then the counter rung, then its own
        lookup ladder. The curator pane offers the pick on entries any of those
        rungs found, and another dictionary's exact entry must not beat it.
        A pick naming a dictionary that is not in the chain, not loaded, or
        without an entry on any rung leaves that word to the normal walk.
        Picks name a provider's display name (``provider.name``, what the
        curator pane shows); two providers with one name resolve to the first.
        """
        by_name: dict[str, DictionaryProvider] = {}
        for provider in self._providers:
            by_name.setdefault(provider.name, provider)
        for name in dict.fromkeys(preferred.values()):
            picked = by_name.get(name)
            if picked is None or not picked.is_available():
                continue
            wanted = [pair for pair in remaining if preferred.get(pair[0]) == name]
            for pair, html in self._lookup_pairs(picked, wanted, lemma_context, pos_context).items():
                resolved[pair] = html
                hits_by_provider[picked.name] += 1
            for pair in wanted:
                if pair in resolved:
                    continue
                word = pair[0]
                entry = counter_entry(word)
                if entry is not None and any(
                    text == entry[0] for text, _conditions in self.fallback_candidates(word, "", None)
                ):
                    counter_html = self._lookup_pairs(picked, [entry], None, None).get(entry)
                    if counter_html:
                        resolved[pair] = counter_html
                        hits_by_provider[picked.name] += 1
                        continue
                ctx = fallback_context.get(word) if fallback_context else None
                if ctx is None:
                    continue
                hits = self._fallback_hits_offline(
                    word,
                    ctx[0],
                    ctx[1],
                    is_cancelled,
                    pos_context.get(word) if pos_context else None,
                    providers=[picked],
                )
                if hits:
                    resolved[pair] = hits[0]
                    hits_by_provider[picked.name] += 1
        return [pair for pair in remaining if pair not in resolved]

    def get_definitions_batch(
        self,
        words: list[tuple[str, str | None]],
        progress_callback: ProgressCallback | None = None,
        fallback_context: dict[str, tuple[str, str | None]] | None = None,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        lemma_context: dict[str, str] | None = None,
        pos_context: dict[str, str] | None = None,
        preferred_dictionaries: dict[str, str] | None = None,
    ) -> list[str | None]:
        """Resolve definitions for a list of ``(word, reading | None)`` pairs,
        preserving first-hit-wins. The reading is a per-word ranking BOOST
        threaded to each offline provider's ``lookup_many`` (matching-reading
        senses lead; ``None`` = wildcard). Output stays a ``list[str | None]``
        aligned to the input pairs.

        Fast path: providers exposing the optional ``lookup_many`` batch method
        are queried once per word-unique sub-batch of still-unfilled pairs (one
        IN-clause SQLite query per sub-batch instead of one query per word).
        Words an earlier provider resolves are removed from the remaining set
        BEFORE the next provider is consulted, so chain semantics are
        first-hit-wins across the provider order. Providers without
        ``lookup_many`` are consulted per-word for the remaining words.

        Lookup-miss fallback (plan item 5.2): ``fallback_context`` maps a lookup
        word to its ``(orth_base, cType)``. For any word STILL unresolved after
        the whole chain, the deinflection/variant fallback is retried against
        offline providers (miss-only, so the hot path pays nothing). A
        non-identical ``orth_base`` is intrinsically guarded to the same-kanji,
        okurigana-only case; callers may pass an empty alternate while retaining
        kana/deinflection fallback. Absent (``None``) ⇒ no fallback, preserving
        pre-5.2 behavior for callers that don't supply context.

        ``lemma_context`` maps a lookup word to its token's UniDic lemma,
        forwarded to each offline provider's ``lookup_many`` for the Rule A′
        homograph scope: a kana front (ゆう, lemma 言う) that resolves only via
        the folded-reading scan keeps its own lexeme's rows instead of the
        highest-scored same-reading homograph (有/夕/結う). Absent/empty ⇒
        providers are called with the legacy shape, so older stubs keep working.

        ``pos_context`` maps a lookup word to its token's part of speech,
        forwarded the same way as ``pos=`` for the profile's row rank: a wty
        verb opens on its verb row, not on the noun row the index put first.
        The miss ladder hands it to ``lookup_fallback`` for the profile's
        splice test. Absent/empty ⇒ no ``pos`` kwarg, as with ``lemma_context``.

        ``preferred_dictionaries`` maps a lookup word to the display name of the
        dictionary the Word Curator picked for it (F-10). Those words are
        answered by that dictionary first, on every rung (exact, counter, its
        lookup ladder); one it cannot answer, or that is not loaded, walks the
        chain as before. Absent/empty: unchanged behaviour.
        """
        if progress_callback:
            progress_callback.on_start(
                len(words),
                QCoreApplication.translate("DefinitionService", "Fetching definitions"),
            )

        self.ensure_loaded()

        cancelled = False

        def cancellation_requested() -> bool:
            nonlocal cancelled
            if is_cancelled is not None and is_cancelled():
                cancelled = True
            return cancelled

        # Reading is part of lookup identity. Exact duplicate pairs collapse,
        # but the same spelling with two readings must resolve twice.
        resolved: dict[tuple[str, str | None], str] = {}
        remaining = list(dict.fromkeys(words))
        # Which provider actually produced each hit — the attribution the
        # "definitions are missing" report needs and the chain order alone
        # cannot give.
        hits_by_provider: Counter[str] = Counter()
        if preferred_dictionaries:
            remaining = self._resolve_preferred(
                remaining,
                preferred_dictionaries,
                resolved,
                hits_by_provider,
                lemma_context,
                pos_context,
                fallback_context,
                is_cancelled,
            )

        # NOTE: the two ``except Exception`` clauses below are deliberately broad,
        # not an oversight. This is the never-raises provider boundary: a provider
        # (an offline index, a user-imported dict) that raises an UNANTICIPATED
        # exception type must degrade to "miss + continue to the next provider",
        # never abort the whole mine. Narrowing to specific types would let a
        # single buggy/edge-case provider crash a run. Words it failed to resolve
        # fall through to the next provider, and any earlier hits are kept.
        for provider in self._providers:
            if not remaining or cancellation_requested():
                break
            if not provider.is_available():
                continue
            batch_fn = getattr(provider, "lookup_many", None)
            if callable(batch_fn):
                still_remaining: list[tuple[str, str | None]] = []
                batches = list(_word_unique_batches(remaining))
                for batch_index, batch in enumerate(batches):
                    if cancellation_requested():
                        break
                    try:
                        hits = batch_fn(batch, **_token_kwargs(batch, lemma_context, pos_context))
                    except Exception as e:
                        _log_provider_failure(provider, "lookup_many", e)
                        still_remaining.extend(batch)
                        for uncalled in batches[batch_index + 1 :]:
                            still_remaining.extend(uncalled)
                        break
                    for pair in batch:
                        word, _reading = pair
                        result = hits.get(word)
                        if result:
                            resolved[pair] = result
                            hits_by_provider[provider.name] += 1
                        else:
                            still_remaining.append(pair)
                if cancelled:
                    break
                remaining = still_remaining
            else:
                # Per-word fallback for providers lacking the batch method (the
                # reading boost applies only to the offline batch path).
                still_remaining = []
                for pair in remaining:
                    if cancellation_requested():
                        break
                    word, _reading = pair
                    try:
                        result = provider.lookup(word)
                    except Exception as e:
                        _log_provider_failure(provider, "lookup", e, subject=word)
                        still_remaining.append(pair)
                        continue
                    if result:
                        resolved[pair] = result
                        hits_by_provider[provider.name] += 1
                    else:
                        still_remaining.append(pair)
                if cancelled:
                    break
                remaining = still_remaining

        # A number + counter card (4人) is in no dictionary: it takes its
        # counter's entry, looked up with the counter's own reading so the
        # counter sense leads (人 にん 'counter for people', not 人 ひと). Only
        # where the language's ladder has the counter rung (ja): zh's 三本 is not
        # a Japanese counter word.
        counter_pairs = {
            pair: entry
            for pair in remaining
            if (entry := counter_entry(pair[0])) is not None
            and any(text == entry[0] for text, _conditions in self.fallback_candidates(pair[0], "", None))
        }
        if counter_pairs and not cancellation_requested():
            entries: list[tuple[str, str | None]] = list(dict.fromkeys(counter_pairs.values()))
            found = dict(zip(entries, self.get_definitions_batch(entries, is_cancelled=is_cancelled), strict=True))
            for pair, entry in counter_pairs.items():
                html = found[entry]
                if html:
                    resolved[pair] = html
                    hits_by_provider["counter"] += 1
            remaining = [pair for pair in remaining if pair not in resolved]

        # Miss-only fallback: for words the whole chain left unresolved, retry
        # deinflection/variant candidates against offline providers. Gated on
        # fallback_context so the hot path (words that hit) pays nothing.
        if fallback_context:
            for pair in remaining:
                if cancellation_requested():
                    break
                word, _reading = pair
                ctx = fallback_context.get(word)
                if ctx is None:
                    continue
                orth_base, ctype = ctx
                html = self._fallback_lookup_offline(
                    word,
                    orth_base,
                    ctype,
                    is_cancelled,
                    pos_context.get(word) if pos_context else None,
                )
                if html:
                    resolved[pair] = html
                    hits_by_provider["fallback"] += 1

        results: list[str | None] = []
        for i, pair in enumerate(words, 1):
            word, _reading = pair
            definition = resolved.get(pair)
            results.append(definition)
            if progress_callback and not cancelled:
                if definition:
                    progress_callback.on_progress(
                        i,
                        tr_format(
                            QCoreApplication.translate("DefinitionService", "Definition found: %1"),
                            word,
                        ),
                    )
                else:
                    progress_callback.on_progress(
                        i,
                        tr_format(
                            QCoreApplication.translate("DefinitionService", "No definition: %1"),
                            word,
                        ),
                    )

        if progress_callback and not cancellation_requested():
            progress_callback.on_complete()

        # Counted over the returned list, not over the internal ``resolved``
        # map: duplicate pairs collapse there, so only the output tells the
        # user how many of the words they asked for actually got a definition.
        missed_words = list(dict.fromkeys(word for (word, _r), hit in zip(words, results, strict=True) if not hit))
        resolved_count = sum(1 for hit in results if hit)
        log_summary(
            logger,
            "Definitions batch",
            requested=len(words),
            resolved=resolved_count,
            missed=len(results) - resolved_count,
            chain=capped(self._chain_description()),
            hits=capped(f"{name}:{count}" for name, count in hits_by_provider.most_common()),
        )
        if missed_words:
            # DEBUG, and capped: the miss list is the follow-up question after
            # the counts, and a full-episode miss list would otherwise push the
            # receipt itself out of a readable log.
            log_summary(logger, "Definitions missed", level=logging.DEBUG, words=capped(missed_words))
        return results

    def has_offline_definitions(self, words: list[str]) -> dict[str, bool]:
        """Report which words have a definition in any OFFLINE provider.

        Offline-only existence probe used to drop no-definition words BEFORE
        the curation dialog (the curator must not surface words that can never
        become cards). Mirrors the fast-path structure of get_definitions_batch.

        A word is True iff some offline provider returns a truthy hit. The same
        never-raises provider boundary applies: a provider raising an
        unanticipated exception degrades to "miss + continue", never aborting.

        Returns a dict keyed by the deduped input words; every input word is
        present exactly once.
        """
        self.ensure_loaded()

        deduped = list(dict.fromkeys(words))
        found: dict[str, bool] = dict.fromkeys(deduped, False)
        remaining = list(deduped)

        for provider in self._providers:
            if not remaining:
                break
            if not provider.is_available():
                continue
            batch_fn = getattr(provider, "lookup_many", None)
            if callable(batch_fn):
                try:
                    # Existence probe: no reading boost needed, so wildcard pairs.
                    # scope_homographs=False keeps the unfiltered term-OR-reading
                    # semantics — this is the gate AND the kana-recovery attest path
                    # (service_factory wires kana_attest_lookup to THIS method), so a
                    # kana-front word attested only via a kana-term reading row must
                    # survive; the render-path Rule A/B scope would drop it.
                    hits = batch_fn([(w, None) for w in remaining], scope_homographs=False)
                except Exception as e:
                    _log_provider_failure(provider, "lookup_many", e)
                    continue
                still_remaining: list[str] = []
                for word in remaining:
                    if hits.get(word):
                        found[word] = True
                    else:
                        still_remaining.append(word)
                remaining = still_remaining
            else:
                still_remaining = []
                for word in remaining:
                    try:
                        result = provider.lookup(word)
                    except Exception as e:
                        _log_provider_failure(provider, "lookup", e, subject=word)
                        still_remaining.append(word)
                        continue
                    if result:
                        found[word] = True
                    else:
                        still_remaining.append(word)
                remaining = still_remaining

        return found

    def offline_terms_exist(self, terms: list[str]) -> set[str]:
        """Union of exact-headword existence across available OFFLINE providers.

        Compound-matching probe: "does any enabled offline dictionary attest
        this string as a headword". Walks the chain like
        ``has_offline_definitions`` (offline-only, never raises), removing
        found terms before consulting the next provider — union-with-early-exit,
        equivalent to a full union for existence but cheaper.

        Per-word fallback is intentionally omitted (unlike the batch walk in
        ``has_offline_definitions``): every offline provider that can attest
        headwords implements ``has_terms``; the ``lookup`` fallback there exists
        for providers lacking ``lookup_many``, which does not apply here. A
        provider without ``has_terms`` simply attests nothing.
        """
        self.ensure_loaded()

        remaining = list(dict.fromkeys(terms))
        found: set[str] = set()

        for provider in self._providers:
            if not remaining:
                break
            if not provider.is_available():
                continue
            has_terms_fn = getattr(provider, "has_terms", None)
            if not callable(has_terms_fn):
                continue
            try:
                hits = has_terms_fn(remaining)
            except Exception as e:
                _log_provider_failure(provider, "has_terms", e)
                continue
            found.update(hits)
            remaining = [t for t in remaining if t not in hits]

        return found

    def offline_deinflection_terms_exist(self, candidates: list[tuple[str, int]]) -> set[str]:
        """Rules-compatible deinflection headwords across offline providers.

        ``candidates`` preserves each deinflection hypothesis's terminal
        condition mask. Entry rules come from the same ``attest_quality`` data
        and use the same flag/match helpers as ``IndexedDictProvider``'s fallback
        path. This probe is deliberately stricter for non-zero deinflections:
        ``rules=''`` means a non-inflecting entry and does not wildcard-match.
        The general definition fallback keeps its legacy ruleless-dictionary
        compatibility separately. Legacy providers are skipped; provider
        failures degrade to misses and never abort subtitle parsing.
        """
        from anki_miner.services.deinflection import condition_flags_from_rules, conditions_match

        self.ensure_loaded()

        conditions_by_term: dict[str, set[int]] = {}
        for term, conditions in dict.fromkeys(candidates):
            conditions_by_term.setdefault(term, set()).add(conditions)

        found: set[str] = set()
        terms = list(conditions_by_term)
        for provider in self._available_offline_providers():
            quality = self._provider_attest_quality(provider, terms, include_readings=False)
            for term, conditions_set in conditions_by_term.items():
                if term in found:
                    continue
                term_rules = quality.get(term, {}).get("term_rules", frozenset())
                if any(
                    conditions_match(conditions, condition_flags_from_rules(rules))
                    for rules in term_rules
                    for conditions in conditions_set
                ):
                    found.add(term)

        return found

    def offline_term_readings(self, terms: list[str]) -> dict[str, list[str]]:
        """Attested readings per headword across available OFFLINE providers.

        Reading-attestation probe for merged compounds
        (``morphology.attest_merged_readings``): "which readings does an
        enabled offline dictionary attest for this exact headword". Walks the
        chain exactly like :meth:`offline_terms_exist` — offline-only,
        ``ensure_loaded`` first, per-provider try/except so a provider failure
        can never raise from inside subtitle parsing — with first-provider-wins
        semantics per term: once a chain member attests a term's readings,
        later providers are not consulted for it (chain order is the user's
        priority order).
        """
        self.ensure_loaded()

        remaining = list(dict.fromkeys(terms))
        found: dict[str, list[str]] = {}

        for provider in self._providers:
            if not remaining:
                break
            if not provider.is_available():
                continue
            terms_readings_fn = getattr(provider, "terms_readings", None)
            if not callable(terms_readings_fn):
                continue
            try:
                hits = terms_readings_fn(remaining)
            except Exception as e:
                _log_provider_failure(provider, "terms_readings", e)
                continue
            found.update(hits)
            remaining = [t for t in remaining if t not in hits]

        return found

    def offline_term_rows(self, terms: list[str]) -> dict[str, list[tuple[str, str]]]:
        """Exact-headword ``(content, tags)`` rows across available OFFLINE providers (spec R36).

        The form-lookup probe a language's token post-pass reads: "what does the dictionary say
        under this exact headword". Walks the chain exactly like :meth:`offline_term_readings` --
        offline-only, ``ensure_loaded`` first, per-provider try/except so a provider failure can
        never raise from inside subtitle parsing -- with first-provider-wins semantics per term.

        A provider that answers a term with an EMPTY row list is treated as not having answered, so
        that term stays in ``remaining`` and the next provider is asked. Without that, a chain whose
        first member is a dictionary for another language would answer every term and silently
        starve the rest of the chain.
        """
        return self._walk_term_rows(terms, bool)

    def offline_tagged_term_rows(self, terms: list[str]) -> dict[str, list[tuple[str, str]]]:
        """:meth:`offline_term_rows` for a caller that reads the entry TAGS (int, vs, n).

        The first provider whose rows for a term carry a tag answers it. A monolingual dictionary
        ships no tags, so its rows say nothing here, and above JMdict they would hide JMdict's tags.
        """
        return self._walk_term_rows(terms, lambda rows: any(tags.strip() for _content, tags in rows))

    def _walk_term_rows(
        self, terms: list[str], answers: Callable[[list[tuple[str, str]]], bool]
    ) -> dict[str, list[tuple[str, str]]]:
        """Each term's rows from the first available offline provider whose rows ``answers`` accepts."""
        self.ensure_loaded()

        remaining = list(dict.fromkeys(terms))
        found: dict[str, list[tuple[str, str]]] = {}

        for provider in self._providers:
            if not remaining:
                break
            if not provider.is_available():
                continue
            term_rows_fn = getattr(provider, "term_rows", None)
            if not callable(term_rows_fn):
                continue
            try:
                hits = {term: rows for term, rows in term_rows_fn(remaining).items() if answers(rows)}
            except Exception as e:
                _log_provider_failure(provider, "term_rows", e)
                continue
            found.update(hits)
            remaining = [t for t in remaining if t not in hits]

        return found

    def offline_term_identities(
        self,
        pairs: list[tuple[str, str]],
    ) -> dict[tuple[str, str], set[tuple[str, int, str]]]:
        """Exact dictionary identities for offline ``(term, reading)`` pairs.

        Identity is ``(dictionary_id, sequence, normalized_reading)``. Every
        available indexed provider is queried: short-circuiting a term after its
        first hit could hide the lower-priority dictionary that attests both
        orthographic aliases. Providers without the optional exact probe and
        failures contribute nothing.
        """
        self.ensure_loaded()

        found: dict[tuple[str, str], set[tuple[str, int, str]]] = {}
        for provider in self._available_offline_providers():
            dict_id = getattr(provider, "dict_id", None)
            exact_sequences_fn = getattr(provider, "exact_term_sequences", None)
            if not isinstance(dict_id, str) or not callable(exact_sequences_fn):
                continue
            try:
                hits = exact_sequences_fn(pairs)
            except Exception as e:
                _log_provider_failure(provider, "exact_term_sequences", e)
                continue
            for (term, reading), sequences in hits.items():
                identities = found.setdefault((term, reading), set())
                identities.update((dict_id, sequence, reading) for sequence in sequences)

        return found

    def _available_offline_providers(self) -> list[DictionaryProvider]:
        """Available providers in chain order (commonness/quality probes)."""
        return [p for p in self._providers if p.is_available()]

    @staticmethod
    def _provider_commonness_aware(provider: DictionaryProvider) -> bool:
        """Whether ``provider`` exposes a truthy ``commonness_aware`` property.

        Optional surface (like ``lookup_many`` / ``has_terms``): a provider
        lacking it (a legacy dict) is not aware. Never raises: a property that
        throws degrades to False."""
        try:
            return bool(getattr(provider, "commonness_aware", False))
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Provider '%s' raised reading commonness_aware; treating as unaware: %s", provider.name, e)
            return False

    def clear_run_cache(self) -> None:
        """Drop the per-run ``_provider_attest_quality`` cache.

        Called by ``EpisodeProcessor._run_pipeline`` at the end of every
        episode/reading item. A provider's dictionary content cannot change
        mid-run, so nothing here is invalidated by clearing — this exists
        purely to bound memory: ``SharedLookupServices`` keeps one
        ``DefinitionService`` alive across an entire multi-item batch, so
        without this the cache would accumulate every distinct surface ever
        probed across the whole batch instead of just the current item's
        vocabulary. That per-item ceiling is also why no size cap is needed
        (contrast the clear-on-cap memos in ``SubtitleParserService``, which
        bound a single corpus-wide instance): this cache clears out from under
        itself before the next item has a chance to grow it back.
        """
        self._attest_cache.clear()

    def _provider_attest_quality(
        self, provider: DictionaryProvider, words: list[str], include_readings: bool
    ) -> dict[str, dict[str, frozenset[str]]]:
        """Cached, never-raises wrapper over ``provider.attest_quality``.

        Cached per ``(provider, include_readings)`` for the run (see
        ``clear_run_cache``): ``offline_deinflection_terms_exist``,
        ``offline_term_commonness`` and ``offline_kana_attest_quality`` all
        read the same per-word rule sets off the same providers, so a word
        already probed by one is free to the others. Only words NOT already
        cached for this ``(provider, include_readings)`` pair trigger a
        provider call, and that call covers just the missing words — a later
        call that introduces new words does an incremental batch for the
        delta, never a re-probe of words already known.

        Providers without the optional method (or that raise) contribute
        nothing (empty entries for every requested word — and that miss is
        itself cached, since a provider that can't answer now won't answer
        later within the same run), so a single buggy provider can never
        abort the probe."""
        cached = self._attest_cache.setdefault((id(provider), include_readings), {})
        missing = [w for w in dict.fromkeys(words) if w not in cached]
        if missing:
            fn = getattr(provider, "attest_quality", None)
            fresh: dict[str, dict[str, frozenset[str]]] = {}
            if callable(fn):
                try:
                    fresh = fn(missing, include_readings)
                except Exception as e:
                    _log_provider_failure(provider, "attest_quality", e)
            # A provider that raises is cached as an empty verdict for the rest
            # of the episode (sticky): fresh remains {} so .get(w, empty) fills
            # with empty entries. A future provider that raises transiently should
            # know this — one raise poisons the cache for the full run.
            empty = {"term_rules": frozenset[str](), "common_rules": frozenset[str]()}
            for w in missing:
                cached[w] = fresh.get(w, empty)
        return {w: cached[w] for w in words if w in cached}

    def offline_term_commonness(self, terms: list[str]) -> dict[str, bool] | None:
        """Whether each term is a COMMON headword in a commonness-aware offline dict.

        Foundation probe for the dict-commonness units (U10 infra). Returns
        ``None`` iff NO available offline provider is commonness-aware — the
        monolingual-only case, where the caller has no commonness signal and must
        stay byte-identical to pre-U10 behavior. Otherwise returns a dict keyed by
        the deduped terms: ``True`` iff some commonness-AWARE provider attests the
        term with a term-exact common row (``attest_quality`` ``common_rules``
        non-empty on the term-only, ``include_readings=False`` probe). Unaware
        providers are ignored; never raises (provider boundary)."""
        self.ensure_loaded()
        aware = [p for p in self._available_offline_providers() if self._provider_commonness_aware(p)]
        if not aware:
            return None
        deduped = list(dict.fromkeys(terms))
        result: dict[str, bool] = dict.fromkeys(deduped, False)
        for provider in aware:
            quality = self._provider_attest_quality(provider, deduped, include_readings=False)
            for term in deduped:
                if result[term]:
                    continue
                wq = quality.get(term)
                if wq and wq["common_rules"]:
                    result[term] = True
        return result

    def offline_kana_attest_quality(self, words: list[str]) -> dict[str, dict[str, frozenset[str]]] | None:
        """Term/common rule sets per word across offline dicts (kana-recovery quality).

        Foundation probe for the kana-recovery quality gate (U10 infra), run with
        the reading arm ON (``include_readings=True``). Returns ``None`` iff NO
        available offline provider is commonness-aware. Otherwise, per deduped
        word:

        * ``term_rules`` — union of ``attest_quality`` ``term_rules`` over ALL
          available offline providers (aware or not: term attestation does not
          need commonness tags).
        * ``common_rules`` — union of ``common_rules`` over commonness-AWARE
          providers only (an unaware dict's ``common_rules`` is empty regardless).

        Never raises (provider boundary)."""
        self.ensure_loaded()
        offline = self._available_offline_providers()
        aware = {id(p): self._provider_commonness_aware(p) for p in offline}
        if not any(aware.values()):
            return None
        deduped = list(dict.fromkeys(words))
        term_acc: dict[str, set[str]] = {w: set() for w in deduped}
        common_acc: dict[str, set[str]] = {w: set() for w in deduped}
        for provider in offline:
            quality = self._provider_attest_quality(provider, deduped, include_readings=True)
            provider_aware = aware[id(provider)]
            for word in deduped:
                wq = quality.get(word)
                if not wq:
                    continue
                term_acc[word].update(wq["term_rules"])
                if provider_aware:
                    common_acc[word].update(wq["common_rules"])
        return {w: {"term_rules": frozenset(term_acc[w]), "common_rules": frozenset(common_acc[w])} for w in deduped}

    def get_glossaries_batch(
        self,
        words: list[tuple[str, str | None]],
        progress_callback: ProgressCallback | None = None,
        fallback_context: dict[str, tuple[str, str | None]] | None = None,
        *,
        is_cancelled: Callable[[], bool] | None = None,
        lemma_context: dict[str, str] | None = None,
        pos_context: dict[str, str] | None = None,
    ) -> list[str | None]:
        """Collect glossary HTML for ``(word, reading | None)`` pairs, preserving
        input order. The reading is a per-word ranking BOOST threaded to each
        offline provider's ``lookup_many``.

        Fast path (OVH-050): offline providers that expose ``lookup_many`` are
        queried once per word-unique sub-batch (one IN-clause SQLite query per
        sub-batch instead of N per-word queries). Walk semantics:
        * Every available provider is queried in chain order; each provider's
          returned HTML is concatenated (each provider wraps its hit in
          ``<div class="yomitan-glossary">…</div>``, so the result is a sequence
          of those wrappers — compatible with the Senren toggle). When two or
          more blocks stack, ``label_stacked`` names each one's dictionary.
        Providers lacking ``lookup_many`` are consulted per-word.

        ``fallback_context`` is ``get_definitions_batch``'s lookup-miss ladder:
        a word nothing answered retries the candidates, and every offline
        provider's hit for the first candidate any of them answers is joined
        like a direct hit, through ``label_stacked`` (labelled when two or more
        stack). Absent (``None``) ⇒ no ladder.

        ``lemma_context`` mirrors ``get_definitions_batch``: word → token lemma,
        forwarded to batch-capable offline providers for the Rule A′ kana-front
        homograph scope; absent/empty keeps the legacy call shape.
        ``pos_context`` (word → token part of speech) likewise mirrors it.
        """
        if progress_callback:
            progress_callback.on_start(
                len(words),
                QCoreApplication.translate("DefinitionService", "Fetching glossary entries"),
            )

        self.ensure_loaded()

        cancelled = False

        def cancellation_requested() -> bool:
            nonlocal cancelled
            if is_cancelled is not None and is_cancelled():
                cancelled = True
            return cancelled

        # Every available provider, batch-capable or per-word.
        providers = [p for p in self._providers if p.is_available()]

        # Exact duplicate pairs collapse; distinct readings stay separate.
        unique_pairs = list(dict.fromkeys(words))

        # Pair-keyed accumulator: each reading keeps its provider-ranked HTML.
        offline_hits: dict[tuple[str, str | None], list[str]] = {pair: [] for pair in unique_pairs}

        for provider in providers:
            if cancellation_requested():
                break
            batch_fn = getattr(provider, "lookup_many", None)
            if callable(batch_fn):
                for batch in _word_unique_batches(unique_pairs):
                    if cancellation_requested():
                        break
                    try:
                        provider_results = batch_fn(batch, **_token_kwargs(batch, lemma_context, pos_context))
                    except Exception as e:
                        _log_provider_failure(provider, "lookup_many", e)
                        break
                    for pair in batch:
                        word, _reading = pair
                        html = provider_results.get(word)
                        if html:
                            offline_hits[pair].append(html)
            else:
                for pair in unique_pairs:
                    if cancellation_requested():
                        break
                    word, _reading = pair
                    try:
                        html = provider.lookup(word)
                    except Exception as e:
                        _log_provider_failure(provider, "lookup", e, subject=word)
                        continue
                    if html:
                        offline_hits[pair].append(html)

        # A number + counter card (4人) takes its counter's entry by the counter's
        # own reading, as in get_definitions_batch, so both open on one sense.
        counter_pairs = {
            pair: entry
            for pair in unique_pairs
            if not offline_hits[pair]
            and (entry := counter_entry(pair[0])) is not None
            and any(text == entry[0] for text, _conditions in self.fallback_candidates(pair[0], "", None))
        }
        if counter_pairs and not cancellation_requested():
            entries: list[tuple[str, str | None]] = list(dict.fromkeys(counter_pairs.values()))
            found = dict(zip(entries, self.get_glossaries_batch(entries, is_cancelled=is_cancelled), strict=True))
            for pair, entry in counter_pairs.items():
                counter_glossary = found[entry]
                if counter_glossary:
                    offline_hits[pair] = [counter_glossary]

        # Miss-only ladder, after the whole chain as in get_definitions_batch.
        if fallback_context:
            for pair in unique_pairs:
                if cancellation_requested():
                    break
                word, _reading = pair
                ctx = fallback_context.get(word)
                if ctx is None or offline_hits[pair]:
                    continue
                orth_base, ctype = ctx
                offline_hits[pair] = self._fallback_hits_offline(
                    word, orth_base, ctype, is_cancelled, pos_context.get(word) if pos_context else None
                )

        results: list[str | None] = []
        for i, pair in enumerate(words, 1):
            word, _reading = pair
            glossary: str | None = label_stacked(offline_hits[pair]) or None
            results.append(glossary)
            if progress_callback and not cancelled:
                if glossary:
                    progress_callback.on_progress(
                        i,
                        tr_format(
                            QCoreApplication.translate("DefinitionService", "Glossary found: %1"),
                            word,
                        ),
                    )
                else:
                    progress_callback.on_progress(
                        i,
                        tr_format(
                            QCoreApplication.translate("DefinitionService", "No glossary: %1"),
                            word,
                        ),
                    )

        if progress_callback and not cancellation_requested():
            progress_callback.on_complete()
        return results

    def lookup_all_offline(self, word: str, lemma: str | None = None, pos: str | None = None) -> list[tuple[str, str]]:
        """Aggregate results from all available OFFLINE providers.

        Returns a list of (provider_name, html) tuples for every offline
        provider that returns a hit, in chain order.

        Lookup-miss fallback (plan item 5.2) runs UNCONDITIONALLY here (not
        miss-only): after the exact-``word`` hit, each provider is also probed
        with the deinflection/variant candidates, so a pasted inflected form
        (食べさせられた → 食べる) or an orthography variant surfaces its base
        entry — reproducing Yomitan's core lookup UX in the in-app dialog. This
        is user input, so no orth_base/cType is available; the deinflector plus
        kana folds carry it. Each provider's fallback hits are appended after its
        exact hit, deduped by rendered HTML so a variant re-rendering the exact
        entry is not shown twice.

        Args:
            word: Japanese word (raw user input or a lemma form).
            lemma: the token's UniDic lemma, for the curator side pane's Rule
                A′ homograph scope (mirrors ``get_definitions_batch``'s
                ``lemma_context``, one word at a time) — the card and the pane
                beside it must agree on which lexeme a kana front (ゆう, lemma
                言う) names, not just the reading. When non-empty, the exact
                ``word`` hit is routed through a provider's optional
                ``lookup_many`` (via the same getattr probe used elsewhere) so
                the storage-side ``_homograph_keep_mask`` can prefer the
                lemma-exact rows; a provider without ``lookup_many`` (e.g. a
                legacy offline stub) keeps the arity-1 ``lookup(word)`` path.
                ``None``/empty skips the probe entirely, so this is
                byte-identical to pre-A′ behavior for every existing caller.
            pos: the token's part of speech, for the profile's row rank
                (mirrors ``get_definitions_batch``'s ``pos_context``): a wty
                verb's pane opens on the verb row its card opens on. Routed
                like ``lemma``, and each is passed to ``lookup_many`` only
                when set; with neither, ``lookup(word)`` runs as before.

        Returns:
            List of (provider_name, html) tuples in provider chain order. Empty
            list if no offline provider returns any (exact or fallback) hit.
        """
        self.ensure_loaded()
        candidates = self.fallback_candidates(word, "", None)
        # The counter rung stands in for a number + counter word no dictionary
        # lists (4人); a listed one (一人, 十分) keeps its own entries alone.
        counter = counter_entry(word)
        if counter is not None and self.has_offline_definitions([word]).get(word):
            candidates = [candidate for candidate in candidates if candidate[0] != counter[0]]
        pair: list[tuple[str, str | None]] = [(word, None)]
        token_kwargs = _token_kwargs(pair, {word: lemma} if lemma else None, {word: pos} if pos else None)
        fallback_kwargs = {"pos": pos} if pos else {}
        out: list[tuple[str, str]] = []
        for p in self._providers:
            if not p.is_available():
                continue
            seen_html: set[str] = set()
            batch_fn = getattr(p, "lookup_many", None) if token_kwargs else None
            try:
                html = batch_fn(pair, **token_kwargs).get(word) if callable(batch_fn) else p.lookup(word)
            except Exception as e:
                _log_provider_failure(p, "lookup", e, subject=word)
                html = None
            if html:
                out.append((p.name, html))
                seen_html.add(html)
            fb = getattr(p, "lookup_fallback", None)
            if not callable(fb):
                continue
            many = getattr(p, "lookup_many", None)
            for cand_text, cand_conditions in candidates:
                try:
                    if counter is not None and cand_text == counter[0] and callable(many):
                        # By the counter's own reading, as the card looks it up.
                        fhtml = many([counter]).get(cand_text)
                    else:
                        fhtml = fb(cand_text, cand_conditions, **fallback_kwargs)
                except Exception as e:
                    _log_provider_failure(p, "lookup_fallback", e, subject=cand_text)
                    continue
                if fhtml and fhtml not in seen_html:
                    out.append((p.name, fhtml))
                    seen_html.add(fhtml)
        return out
