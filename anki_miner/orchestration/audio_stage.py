"""Expression- and sentence-audio stage extracted from ``EpisodeProcessor``.

This is the one seam the god-module keep-verdict sanctions: the audio cluster
touches no pipeline ctx — only the two fetchers, the presenter, the config
gates, and a live cancelled check — so it lifts cleanly out of the phase
methods, which stay inline. ``EpisodeProcessor`` still constructs and closes
the fetchers; :class:`AudioStage` only orchestrates the per-run fetch loops and
their progress-band accounting.

The two fetch entry points are structural clones (source-priority word audio vs
memoized sentence TTS); they share one cancel-aware loop skeleton
(:meth:`AudioStage._run_stage`) and one diagnosis helper
(:meth:`AudioStage._diagnose`).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PyQt6.QtCore import QCoreApplication

from anki_miner.config import AnkiMinerConfig
from anki_miner.interfaces import PresenterProtocol, ProgressCallback
from anki_miner.languages.registry import config_language, get_profile
from anki_miner.models import MediaData, TokenizedWord
from anki_miner.services.audio_fetch_common import (
    expression_audio_candidates as _expression_audio_candidates,
)
from anki_miner.services.audio_fetch_common import reset_fetch_outcome_rate_limit
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.logging_ext import capped, log_summary
from anki_miner.utils.timing import timed_phase

if TYPE_CHECKING:
    from anki_miner.interfaces.expression_audio import ExpressionAudioFetcher
    from anki_miner.interfaces.sentence_audio import SentenceAudioFetcher

logger = logging.getLogger(__name__)


def _candidate_ladder(fetcher: Any, word: TokenizedWord) -> list[tuple[str, str]]:
    """The fetcher's own ladder, or the Japanese one for a plain duck fetcher.

    The probe is load-bearing, not defensive: several existing suites inject
    minimal fetcher fakes that satisfy the ExpressionAudioFetcher Protocol and
    nothing more, and those must keep mining with the ja ladder.

    It looks the method up on the fetcher's TYPE rather than the instance
    because those suites pass a bare ``MagicMock``, on which every instance
    attribute auto-exists: an instance-level probe would hand the stage a
    MagicMock in place of the candidate list and silently take the ja path off
    the ladder. A real fetcher class declaring ``candidates_for`` is still
    honoured, mock or not.
    """
    if hasattr(type(fetcher), "candidates_for"):
        ladder: list[tuple[str, str]] = fetcher.candidates_for(word)
        return ladder
    return _expression_audio_candidates(word)


def _chain_label(kind: str, source_id: str | None, enabled: bool) -> str:
    """Render one chain member as ``kind:id``, marking a disabled entry.

    A bare count ("chain_entries=3") answers none of the questions a stalled
    or empty audio stage raises: which sources were in the chain, in what
    order, and which of them was switched off. The label carries no
    whitespace, so ``log_summary`` keeps the whole chain one token.
    """
    label = f"{kind}:{source_id}" if source_id else kind
    return label if enabled else f"{label}(disabled)"


def _expression_chain_labels(config: AnkiMinerConfig) -> tuple[list[str], int]:
    """Ordered ``kind:pack_id`` labels for the word-audio chain, plus enabled count."""
    labels = [_chain_label(entry.kind, entry.pack_id, entry.enabled) for entry in config.expression_audio_chain]
    enabled = sum(1 for entry in config.expression_audio_chain if entry.enabled)
    return labels, enabled


def _sentence_chain_labels(config: AnkiMinerConfig) -> tuple[list[str], int]:
    """Ordered provider labels for the sentence-TTS chain, plus enabled count.

    Sentence TTS has no chain dataclass — its providers are two flags — so the
    labels are built from those, keeping both stages' ``chain=`` field one
    vocabulary. The labels name what the mining language can actually use, the
    rule ``service_factory._build_sentence_audio_fetcher`` builds by: the web
    voice is ``AudioDefaults.sentence_web_voice`` (Edge for a language Google
    cannot speak), and each leg appears only when the language has a voice for it.
    """
    audio = get_profile(config_language(config)).audio
    web = audio.sentence_web_voice(config)
    providers = [(web, config.reading_tts_google_enabled)] if web else []
    if audio.papago_speaker:
        providers.append(("papago", config.reading_tts_papago_enabled))
    labels = [_chain_label(name, None, enabled) for name, enabled in providers]
    return labels, sum(1 for _, enabled in providers if enabled)


def _mounted_packs(fetcher: object) -> list[Any]:
    """Local audio packs reachable through *fetcher*, in chain order.

    Read off the chain's member list rather than the config: config names the
    packs a user asked for, while this names the packs that actually mounted
    (the registry drops a stale, cross-language or missing-folder pack). A
    fetcher that is not a chain is examined itself, so a single pack fetcher
    injected directly still reports.

    The member list is read defensively — a duck-typed or MagicMock fetcher
    hands back something that is not a sequence, and a pack is only counted
    when its ``pack_id`` is a real non-empty string.
    """
    members = getattr(fetcher, "_fetchers", None)
    candidates = list(members) if isinstance(members, (list, tuple)) else [fetcher]
    packs = []
    for member in candidates:
        pack_id = getattr(member, "pack_id", None)
        if isinstance(pack_id, str) and pack_id:
            packs.append(member)
    return packs


def _log_mounted_packs(packs: list[Any]) -> None:
    """Record which pack folders this run will read from, once per run.

    The diagnosis this exists for: an expression-audio stage that stalls names
    a pack id, and a bundle carried no way to map that id to the folder on the
    slow medium. ``entries`` is the pack's indexed row count, which separates
    "the pack is huge" from "the pack is empty and every word falls through".
    """
    log_summary(
        logger,
        "Audio packs mounted",
        packs=capped(
            f"id={pack.pack_id};dir={getattr(pack, 'pack_dir', None)};entries={getattr(pack, 'entry_count', None)}"
            for pack in packs
        ),
    )


def _dominant_transient_failure(counts: dict[str, int], attempts: int) -> str | None:
    """Return the dominant failure bucket when transient failures dominate.

    Shared threshold logic for the expression- and sentence-audio diagnoses.
    Only reports when failures cover at least half the attempted items — a
    genuine "not in any source" miss is never counted, so a high total means
    something systemic (expired certificate, outage, rate-limit) rather than
    items simply being absent. Scattered failures among mostly-successful
    fetches stay quiet (None).

    Ties resolve to the earliest bucket (ssl first) via ``max`` over a stable
    key order, matching Yomitan's priority on the most actionable cause.
    """
    total = sum(counts.values())
    if attempts <= 0 or total == 0:
        return None
    # Require failures to cover at least half the attempts before raising
    # the alarm; below that they are noise beside real hits and misses.
    if total * 2 < attempts:
        return None
    return max(counts, key=lambda key: counts[key])


def _audio_failure_diagnosis(counts: dict[str, int], attempts: int, slow_pack: str | None = None) -> str | None:
    """Name the dominant expression-audio failure cause, or None.

    ``counts`` is a ChainedExpressionAudioFetcher ``stats()`` tally keyed by
    failure bucket (ssl/connection/timeout/http_status/non_audio/slow),
    aggregated across every enabled word-audio source (packs, JPod101, custom
    URL/JSON, gTTS). Threshold/tie-break semantics live in
    :func:`_dominant_transient_failure`.

    ``slow_pack`` is the local pack the chain saw expire most often (its
    ``slowest_pack_id()``), or None when no pack did. It only changes the
    wording when "slow" is the dominant bucket.
    """
    dominant = _dominant_transient_failure(counts, attempts)
    if dominant is None:
        return None
    if dominant == "slow":
        if slow_pack:
            # A local pack that blows the budget is not "responding slowly";
            # its folder is. Every fresh hit copies one file out of that
            # folder, and on a cloud-placeholder, network or external drive
            # that copy is what cost 39-255s per word in the reported run.
            # Reordering or disabling the pack does not fix that; moving the
            # folder does, so name the pack and say so.
            return tr_format(
                QCoreApplication.translate(
                    "EpisodeProcessor",
                    "Audio pack '%1' reads too slowly — audio skipped; move its folder "
                    "to a local drive and re-import it.",
                ),
                slow_pack,
            )
        # Distinct from every other bucket: nothing failed and nothing is
        # retried differently next run. The source is reachable and answering,
        # just far slower than the per-word budget, so the actionable advice is
        # to reorder or disable it rather than to wait it out.
        return QCoreApplication.translate(
            "EpisodeProcessor",
            "Word-audio source is too slow — audio skipped; reorder or disable it in Settings → Word Audio.",
        )
    if dominant in ("ssl", "connection", "timeout"):
        return QCoreApplication.translate(
            "EpisodeProcessor",
            "Word-audio source connection/certificate failure — audio skipped this run, will retry next run",
        )
    if dominant == "http_status":
        return QCoreApplication.translate(
            "EpisodeProcessor",
            "Word-audio source returned repeated server errors — audio skipped this run, will retry next run",
        )
    return QCoreApplication.translate(
        "EpisodeProcessor",
        "Word-audio source returned non-audio responses (likely rate-limited) — audio skipped this run, will retry next run",
    )


def _sentence_audio_failure_diagnosis(counts: dict[str, int], attempts: int) -> str | None:
    """Name the dominant sentence-TTS failure cause, or None.

    Sentence analogue of :func:`_audio_failure_diagnosis`. ``attempts`` must
    be the UNIQUE-sentence count (the per-run memo dedups fetch calls, so the
    stats tally is per unique sentence) — a word-count denominator would
    dilute the ratio and silence the warning exactly when many words share a
    few failing sentences.
    """
    dominant = _dominant_transient_failure(counts, attempts)
    if dominant is None:
        return None
    if dominant in ("ssl", "connection", "timeout"):
        return QCoreApplication.translate(
            "EpisodeProcessor",
            "Sentence-audio TTS connection/certificate failure — sentence audio skipped this run, will retry next run",
        )
    if dominant == "http_status":
        return QCoreApplication.translate(
            "EpisodeProcessor",
            "Sentence-audio TTS returned repeated server errors — sentence audio skipped this run, will retry next run",
        )
    return QCoreApplication.translate(
        "EpisodeProcessor",
        "Sentence-audio TTS returned non-audio responses (likely rate-limited) — sentence audio skipped this run, will retry next run",
    )


class AudioStage:
    """Fetch expression (word) audio and sentence TTS into ``MediaData`` fields.

    Owns neither construction nor teardown of the fetchers — ``EpisodeProcessor``
    builds them and closes their sessions. This stage only decides whether each
    optional audio kind is active (the two gates) and runs its fetch loop.

    ``cancelled`` is a **live** callable (bridge to the processor's per-run
    external-cancel source), NOT a snapshot boolean: it is read afresh at the
    top of every loop iteration and forwarded into each fetch call so a slow
    response cannot stall a cancelled run.
    """

    def __init__(
        self,
        config: AnkiMinerConfig,
        presenter: PresenterProtocol,
        cancelled: Callable[[], bool],
        expression_audio_fetcher: ExpressionAudioFetcher | None,
        sentence_audio_fetcher: SentenceAudioFetcher | None,
    ) -> None:
        self.config = config
        self.presenter = presenter
        self._is_cancelled = cancelled
        self.expression_audio_fetcher = expression_audio_fetcher
        self.sentence_audio_fetcher = sentence_audio_fetcher

    @property
    def expression_audio_active(self) -> bool:
        """True when the expression-audio stage should run and occupy a progress band.

        The two-part gate (Issue #73, simplified): fetcher injected AND the
        expression_audio Anki field mapped (non-empty). The field name is the
        sole on/off switch, matching the frequency/pitch optional fields — no
        dedicated enable flag. Checked in two places — the processor's
        ``process_episode`` (band registration) and
        :meth:`fetch_expression_audio` (band consumption) — via this property so
        the conditions can't drift apart.
        """
        return self.expression_audio_fetcher is not None and bool(self.config.anki_fields.get("expression_audio"))

    @property
    def reading_tts_active(self) -> bool:
        """True when the sentence-TTS stage should run and occupy a progress band.

        Five-part gate: fetcher injected AND the master flag on AND the
        sentence-audio Anki field (key ``audio``) mapped AND at least one
        provider selected AND the chain built a provider for the mining
        language (a Papago-only selection for a language Papago cannot speak
        builds none). The dedicated ``reading_tts_enabled`` flag exists
        because — unlike expression_audio — the ``audio`` field is mapped by
        default, so field-presence cannot express consent. Checked in two
        places — the processor's ``process_reading`` (band registration) and
        :meth:`fetch_sentence_audio` (band consumption) — via this property so
        the conditions can't drift apart.

        ``has_providers`` is read with a default of True and compared to
        ``False`` by identity: a duck-typed fetcher without it, or a MagicMock
        whose auto-attribute is truthy, keeps the stage on.
        """
        return (
            self.sentence_audio_fetcher is not None
            and self.config.reading_tts_enabled
            and bool(self.config.anki_fields.get("audio"))
            and (self.config.reading_tts_google_enabled or self.config.reading_tts_papago_enabled)
            and getattr(self.sentence_audio_fetcher, "has_providers", True) is not False
        )

    def attach_expression_audio_probe(self, words: list[TokenizedWord]) -> None:
        """Stamp ``word.expression_audio_available`` from a zero-network probe.

        Runs on the mining worker thread just before the curation callback (both
        mining paths, through ``EpisodeProcessor._run_curation``) so the Word
        Curator opens with an Audio column already right for every word some
        source has cached. Nothing is downloaded here: the curator's own
        background prefetch resolves what is left at None, and phase 3's fetch
        loop is unchanged.

        A no-op when the expression-audio stage is not active — the column is
        hidden then — and a no-op for a fetcher whose TYPE does not declare the
        duck-typed ``has_cached_candidates``, which leaves every word at None
        ("not knowable"), the state the column already shows. The lookup is on
        the TYPE for the same reason :func:`_candidate_ladder` does it: the
        suites inject bare MagicMocks, on which every instance attribute
        auto-exists, and an instance-level probe would stamp a MagicMock onto
        every word.
        """
        fetcher = self.expression_audio_fetcher
        if not self.expression_audio_active or not hasattr(type(fetcher), "has_cached_candidates"):
            return
        # Duck-typed, deliberately not on the ExpressionAudioFetcher Protocol
        # (see interfaces/expression_audio.py) — mypy can't narrow the TYPE-level
        # hasattr guard above, so the call goes through getattr.
        probe = getattr(fetcher, "has_cached_candidates")  # noqa: B009
        for word in words:
            # Between-words, like the fetch loop in _run_stage: unlike the other
            # attaches this one touches disk and sqlite per candidate form, so a
            # pack on a slow volume would otherwise run to the end of the list
            # before the user's cancel is seen.
            if self._is_cancelled():
                return
            word.expression_audio_available = probe(_candidate_ladder(fetcher, word))

    @property
    def curation_fetch_fn(self) -> Callable[[TokenizedWord, Callable[[], bool] | None], bool] | None:
        """One-word expression-audio fetch for the Word Curator, or None.

        ``None`` is the Audio column's off switch as well as the prefetch's: it
        is exactly :attr:`expression_audio_active`, so the column appears under
        the same condition the feature itself does (a mapped
        ``expression_audio`` field plus a fetcher).

        The returned callable drives the SAME chained fetcher phase 3 will use
        — same cache, same politeness delay, same per-word budget — so a word
        the curator resolved is a warm cache hit when phase 3 asks for it. It
        runs on the curator's prefetch thread while the mining worker is parked
        in the curation gate; the gate, plus the tab's cancel-then-join
        discipline, is what keeps the two off this fetcher at the same time
        (see ``MiningTabBase._join_curation_prefetch``).
        """
        fetcher = self.expression_audio_fetcher
        if not self.expression_audio_active or fetcher is None:
            return None

        def _fetch(word: TokenizedWord, cancelled_check: Callable[[], bool] | None = None) -> bool:
            return fetcher.fetch_candidates(_candidate_ladder(fetcher, word), cancelled_check) is not None

        return _fetch

    def _run_stage(
        self,
        media_results: list[tuple[TokenizedWord, MediaData]],
        progress_callback: ProgressCallback | None,
        stage: str,
        chain_labels: list[str],
        enabled_entries: int,
        fetcher: object,
        diagnose_fn: Callable[[dict[str, int], int], str | None],
        start_label: str,
        item_template: str,
        per_item: Callable[[TokenizedWord, MediaData], bool | None],
        done_fields: Callable[[], dict[str, object]] | None = None,
    ) -> tuple[bool, int, int, int]:
        """Cancel-aware loop skeleton shared by both fetch entry points.

        Band-invariant (the one behavior a naive extraction drops): once the
        stage is active, ``on_start``/``on_complete`` are called UNCONDITIONALLY
        — even when ``media_results`` is empty — to consume the dedicated
        progress band the processor registered for this stage. Skipping them
        would let ``StageWeightedProgress.on_start`` advance into the wrong band
        on the next phase (definitions), silently stealing its weight. The gate
        (checked by the caller) must NOT include ``media_results``.

        ``per_item`` returns True for a new successful fetch, False for a new
        miss, and None when no fetch was attempted (blank sentence or a memoized
        sentence). This keeps the shared boundary authoritative for attempts,
        hits, and misses without logging inside the hot loop.

        Returns ``(completed, attempts, hits, misses)``. ``completed`` is False
        when cancelled mid-loop (``on_complete`` already emitted; caller must
        return early without a presenter summary). The diagnostic and log
        summary are emitted here only after a completed loop.

        ``done_fields`` contributes the caller's stage-specific fields to the
        ``Audio stage done`` receipt (the stalling pack and its folder, for
        expression audio); it is called once, after the loop.
        """
        words = len(media_results)
        # Each run gets a fresh first-occurrence WARNING per (source, reason):
        # the counters are process-wide, so without this the second run in a
        # session reports its failures at DEBUG and the log looks clean while
        # every word misses.
        reset_fetch_outcome_rate_limit()
        # Always a snapshot: the Word Curator's prefetch (curation_fetch_fn) may
        # already have driven this fetcher before the stage's first run.
        failure_counts_before = self._failure_counts(fetcher)
        log_summary(
            logger,
            "Audio stage",
            stage=stage,
            words=words,
            chain=chain_labels,
            enabled=enabled_entries,
        )
        attempts = 0
        hits = 0
        misses = 0
        with timed_phase(f"{stage}_audio", logger):
            if progress_callback is not None:
                progress_callback.on_start(words, start_label)
            for i, (word, media) in enumerate(media_results):
                if self._is_cancelled():
                    if progress_callback is not None:
                        progress_callback.on_complete()
                    return False, attempts, hits, misses
                outcome = per_item(word, media)
                if outcome is not None:
                    attempts += 1
                    if outcome:
                        hits += 1
                    else:
                        misses += 1
                if progress_callback is not None:
                    progress_callback.on_progress(i + 1, tr_format(item_template, word.mined_form))
            if progress_callback is not None:
                progress_callback.on_complete()

            failure_counts = self._diagnose(
                fetcher,
                diagnose_fn,
                attempts,
                misses,
                stage,
                failure_counts_before,
            )
            done_summary: dict[str, object] = {
                "stage": stage,
                "words": words,
                "attempts": attempts,
                "hits": hits,
                "misses": misses,
                **failure_counts,
            }
            if done_fields is not None:
                done_summary.update(done_fields())
            log_summary(logger, "Audio stage done", level=logging.INFO, **done_summary)
        return True, attempts, hits, misses

    @staticmethod
    def _failure_counts(fetcher: object) -> dict[str, int]:
        stats_fn = getattr(fetcher, "stats", None)
        if not callable(stats_fn):
            return {}
        counts = stats_fn()
        if not isinstance(counts, dict):
            return {}
        return {key: value for key, value in counts.items() if isinstance(key, str) and isinstance(value, int)}

    def _diagnose(
        self,
        fetcher: object,
        diagnose_fn: Callable[[dict[str, int], int], str | None],
        attempts: int,
        misses: int,
        stage: str,
        counts_before: dict[str, int],
    ) -> dict[str, int]:
        """Warn when transient failures dominate, so a systemic cause reads as
        actionable rather than an indistinguishable low "X/Y available".

        ``stats()`` is duck-typed (like ``close()``); the local-pack fetcher
        omits it, so a chain without a network source simply has nothing to
        report. Counts are lifetime-cumulative, so only deltas since this stage
        started may be compared with its per-stage attempt count. Counter resets
        clamp to zero. Invalid stats never break a run.

        The tally counts failed requests per source, including those a later
        source then satisfied, so it only names the cause: the warning needs at
        least half the attempted items to have ended without audio.

        A source given up on during the run (``newly_stopped()``, duck-typed
        too) is named instead: it was asked only a few times, so its failures
        never dominate the tally. Info when the other sources filled in.
        """
        current = self._failure_counts(fetcher)
        counts = {key: max(0, value - counts_before.get(key, 0)) for key, value in current.items()}
        mostly_missing = misses * 2 >= attempts
        newly_stopped = getattr(fetcher, "newly_stopped", None)
        stopped = newly_stopped() if callable(newly_stopped) else None
        if isinstance(stopped, list) and stopped:
            show = self.presenter.show_warning if mostly_missing else self.presenter.show_info
            for name in stopped:
                show(
                    tr_format(
                        QCoreApplication.translate(
                            "EpisodeProcessor",
                            "%1 is not answering. It is skipped for the rest of this run; the next run tries it again.",
                        ),
                        name,
                    )
                )
            return counts
        diagnosis = diagnose_fn(counts, attempts) if mostly_missing else None
        if diagnosis is not None:
            log_summary(
                logger,
                "Audio stage diagnosis",
                level=logging.WARNING,
                stage=stage,
                diagnosis=diagnosis,
            )
            self.presenter.show_warning(diagnosis)
        return counts

    def fetch_expression_audio(
        self,
        media_results: list[tuple[TokenizedWord, MediaData]],
        progress_callback: ProgressCallback | None,
    ) -> None:
        # Expression (pronunciation) audio, Issue #73. Sequential on purpose:
        # the fetcher rate-limits and caches internally and never raises, so
        # the loop needs no try/except, no sleep, and no parallelism. Gated on
        # the toggle AND a mapped field — fetching audio no card would use is
        # wasted network. Cancellation: a cancelled_check callable is passed into
        # each fetch() call (mirrors the extractor's cancelled_check convention)
        # so a slow/timing-out response does not stall the worker beyond the
        # request timeout; the between-words cancel check in _run_stage exits the
        # loop early. The caller's post-phase checkpoint owns the cancel result.
        #
        # Progress note: on_start/on_complete MUST be called unconditionally when
        # this stage is active (even when media_results is empty) to consume the
        # dedicated band that process_episode registered — see _run_stage.
        active = self.expression_audio_active
        reason: str | None = None
        if not active:
            reason = "field_not_mapped" if not self.config.anki_fields.get("expression_audio") else "chain_empty"
        log_summary(logger, "Expression audio gate", active=active, reason=reason)
        if not active:
            return
        chain_labels, enabled_entries = _expression_chain_labels(self.config)
        packs = _mounted_packs(self.expression_audio_fetcher)
        _log_mounted_packs(packs)
        pack_dirs = {pack.pack_id: getattr(pack, "pack_dir", None) for pack in packs}

        def _per_item(word: TokenizedWord, media: MediaData) -> bool:
            # Source-priority outer / candidate-ladder inner: each source
            # tries ALL candidate forms before the chain falls through to a
            # lower-priority source, so a synthetic fallback can't satisfy
            # the surface form before JPod101 sees the lemma it actually has.
            path = self.expression_audio_fetcher.fetch_candidates(  # type: ignore[union-attr]
                _candidate_ladder(self.expression_audio_fetcher, word),
                cancelled_check=self._is_cancelled,
            )
            if path is not None:
                media.expression_audio_path = path
                media.expression_audio_filename = path.name
                return True
            return False

        slowest_pack = getattr(self.expression_audio_fetcher, "slowest_pack_id", None)

        def _slow_pack_id() -> str | None:
            # Duck-typed like stats(): the chain names the pack that expired;
            # anything else (a bare Protocol fetcher, a MagicMock) yields a
            # non-string and is treated as absent.
            pack = slowest_pack() if callable(slowest_pack) else None
            return pack if isinstance(pack, str) and pack else None

        def _diagnose(counts: dict[str, int], attempts: int) -> str | None:
            return _audio_failure_diagnosis(counts, attempts, slow_pack=_slow_pack_id())

        def _done_fields() -> dict[str, object]:
            # The user-facing warning names the pack; the log line adds the
            # folder, because moving that folder off the slow medium is the
            # whole remedy and a bundle otherwise carries no path for it.
            pack = _slow_pack_id()
            return {"slow_pack": pack, "slow_pack_dir": pack_dirs.get(pack) if pack else None}

        completed, _, hits, _ = self._run_stage(
            media_results,
            progress_callback,
            "expression",
            chain_labels,
            enabled_entries,
            self.expression_audio_fetcher,
            _diagnose,
            QCoreApplication.translate("EpisodeProcessor", "Fetching expression audio"),
            QCoreApplication.translate("EpisodeProcessor", "Expression audio: %1"),
            _per_item,
            done_fields=_done_fields,
        )
        if not completed:
            return
        self.presenter.show_info(
            tr_format(
                QCoreApplication.translate("EpisodeProcessor", "Expression audio: %1/%2 available"),
                hits,
                len(media_results),
            )
        )

    def fetch_sentence_audio(
        self,
        media_results: list[tuple[TokenizedWord, MediaData]],
        progress_callback: ProgressCallback | None,
    ) -> None:
        # Sentence TTS for reading sources. Structural clone of
        # fetch_expression_audio: sequential on purpose (the fetcher
        # rate-limits, caches, and never raises — no try/except, no sleep, no
        # parallelism here). Reads word.sentence AFTER curation/i+1 swap
        # (phase order guarantees it), so audio always matches the card's
        # final sentence.
        #
        # Progress note: on_start/on_complete MUST be called unconditionally when
        # this stage is active (even when media_results is empty) to consume the
        # band process_reading registered — same discipline as expression audio,
        # centralized in _run_stage.
        active = self.reading_tts_active
        reason: str | None = None
        chain_labels, enabled_entries = _sentence_chain_labels(self.config)
        if not active:
            if not self.config.reading_tts_enabled:
                reason = "disabled"
            elif not self.config.anki_fields.get("audio"):
                reason = "field_not_mapped"
            else:
                reason = "chain_empty"
        log_summary(logger, "Sentence audio gate", active=active, reason=reason)
        if not active:
            return
        # Words share sentences (novel sentence-units, manga bubbles):
        # synthesize once per unique sentence and share the Path. Failures
        # are memoized too, so a failing shared bubble is not re-hammered.
        memo: dict[str, Path | None] = {}

        def _per_item(word: TokenizedWord, media: MediaData) -> bool | None:
            if media.audio_path is not None:
                # The source brought a real recording (Anki deck); synthesis
                # is only the stand-in for a line with none.
                return None
            sentence = word.sentence
            if sentence.strip():
                if sentence in memo:
                    path = memo[sentence]
                    outcome = None
                else:
                    path = self.sentence_audio_fetcher.fetch(  # type: ignore[union-attr]
                        sentence,
                        cancelled_check=self._is_cancelled,
                    )
                    memo[sentence] = path
                    outcome = path is not None
                if path is not None:
                    media.audio_path = path
                    media.audio_filename = path.name
                return outcome
            return None

        completed, attempts, hits, _ = self._run_stage(
            media_results,
            progress_callback,
            "sentence",
            chain_labels,
            enabled_entries,
            self.sentence_audio_fetcher,
            _sentence_audio_failure_diagnosis,
            QCoreApplication.translate("EpisodeProcessor", "Generating sentence audio"),
            QCoreApplication.translate("EpisodeProcessor", "Sentence audio: %1"),
            _per_item,
        )
        # Nothing synthesized (every card brought its own clip, or no line had
        # text): a "0/0 sentences" line would say nothing.
        if not completed or not attempts:
            return
        self.presenter.show_info(
            tr_format(
                QCoreApplication.translate("EpisodeProcessor", "Sentence audio: %1/%2 sentences"),
                hits,
                attempts,
            )
        )
