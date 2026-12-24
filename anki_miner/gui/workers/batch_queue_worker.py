"""Worker thread for processing batch queue of multiple folder pairs."""

import contextlib
import logging
from collections.abc import Callable
from functools import partial
from pathlib import Path

from PyQt6.QtCore import QCoreApplication, pyqtSignal

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import AnkiConnectionError, OperationCancelled
from anki_miner.gui.utils.service_factory import (
    SharedLookupServices,
    create_episode_processor,
    create_shared_lookup_services,
    mining_warnings,
)
from anki_miner.gui.workers._queue_worker_base import (
    MAX_ATTEMPTS,
    RETRY_DELAY_S,
    AnkiClosedError,
    CurationEpisode,
    RunBoundaryControls,
    anki_write_state_of,
    exception_retry_eligible,
    is_anki_closed_text,
    queue_preflight_error,
    result_retry_eligible,
)
from anki_miner.gui.workers.base_worker import ProcessorOwningWorker
from anki_miner.interfaces.presenter import PresenterProtocol
from anki_miner.interfaces.progress import ProgressCallback
from anki_miner.languages.registry import config_language, get_profile, subtitle_language
from anki_miner.models.batch_queue import BatchQueue, QueueItem, QueueItemStatus
from anki_miner.models.processing import (
    NotMinedReport,
    ProcessingResult,
    WhitelistCoverage,
    ZeroCardsReason,
    result_error_text,
    shared_zero_cards_reason,
)
from anki_miner.models.word import TokenizedWord
from anki_miner.orchestration.episode_processor import (
    EpisodeProcessor,
    require_usable_offline_provider,
    verify_card_target_when_free,
)
from anki_miner.services.anki_service import AnkiService
from anki_miner.services.resource_staleness import stale_resource_reimport_error
from anki_miner.services.word_filter import best_sentence_key
from anki_miner.services.word_pool import (
    CaptureCurationCallback,
    MinePassStats,
    fixed_selection,
    merge_pools,
    split_selection,
)
from anki_miner.utils.file_pairing import FilePair
from anki_miner.utils.i18n import tr_format

logger = logging.getLogger(__name__)


class BatchQueueWorkerThread(RunBoundaryControls, ProcessorOwningWorker):
    """Worker thread for processing multiple folder pairs sequentially.

    Inherits thread-safe cancellation from CancellableWorker.
    """

    #: Whether a ``bypass_optional_filters`` run also skips the dictionary
    #: gates (definition viability, the offline-dictionary preflight). Batch
    #: never bypasses; Deck Builder sets False, since those gates are integrity
    #: gates (R2), not the optional filters a build ignores.
    bypass_skips_dictionary_gates = True

    # Signals for queue-level progress
    queue_started = pyqtSignal(int)  # total_items
    item_started = pyqtSignal(str, str)  # item_id, display_name
    # Real within-series position: how many of this run's pending pairs have
    # concluded their attempt. This is the only within-item number the bar may
    # draw — it is a count of finished episodes, not a stage-weight estimate.
    item_pairs_progress = pyqtSignal(str, int, int)  # item_id, pairs_done, pairs_total
    item_completed = pyqtSignal(str, int)  # item_id, run_cards_created
    item_failed = pyqtSignal(str, str, int)  # item_id, error_message, run_cards_created
    # Cancelled between pairs, or Anki closed: the item returns to PENDING with no terminal
    # signal, but the episodes it finished created real notes (BA-015).
    item_interrupted = pyqtSignal(str, int)  # item_id, run_cards_created
    # run_cards_created, the whitelist coverage folded over every pair this run
    # processed (None when no whitelist was in effect), the run's
    # NotMinedReport folded the same way (None when no pair reported one), and
    # the one ZeroCardsReason every pair gives (None when they differ).
    # This worker reports counts rather than results, so the run's one
    # coverage, report and reason travel here instead of per item.
    queue_finished = pyqtSignal(int, object, object, object)
    # The run stopped at a series boundary, and later left it again (D29-A).
    run_paused = pyqtSignal()
    run_resumed = pyqtSignal()

    def __init__(
        self,
        batch_queue: BatchQueue,
        config: AnkiMinerConfig,
        presenter: PresenterProtocol,
        progress_callback: ProgressCallback | None = None,
        stats_service=None,
        curation_callback: Callable[[list], list | None] | None = None,
        parent=None,
        items: list[QueueItem] | None = None,
    ):
        """Initialize the batch queue worker thread.

        Args:
            batch_queue: BatchQueue containing items to process
            config: Application configuration, used unmodified for the run's one
                processor; each item's own subtitle_offset is passed per
                process_episode call
            presenter: GUI presenter for output
            progress_callback: Optional progress callback for updates
            stats_service: Optional statistics recording service
            curation_callback: Optional callable forwarded to process_episode for word curation
            parent: Optional parent QObject
            items: The exact series to run, in the order the user arranged them
                (D29-A). Identities, not copies -- each ``QueueItem`` carries the
                episode receipts a retry must preserve. ``None`` falls back to
                every PENDING row, still snapshotted once at ``run()``: polling
                the live queue between series is what let a mid-run edit change
                what the run was doing.
        """
        super().__init__(parent)
        self.batch_queue = batch_queue
        self._requested_items = items
        self.config = config
        self.presenter = presenter
        self.progress_callback = progress_callback
        self.stats_service = stats_service
        self._current_processor: EpisodeProcessor | None = None
        self.curation_callback = curation_callback
        # Published per-pair for the GUI curation bridge: BatchProcessingTab reads
        # these _curation_* attrs to build the curator's media context.
        self._curation_video: Path | None = None
        self._curation_subtitle: Path | None = None
        self._curation_offset: float = 0.0
        self._curation_secondary: Path | None = None
        self._curation_secondary_offset: float = 0.0
        # Season mode: episode → CurationEpisode for every pre-passed pair,
        # published while the worker is parked at the curation gate so the tab
        # can build per-episode media contexts; cleared once the gate releases.
        self._curation_media_map: dict[Path, CurationEpisode] | None = None
        # The series this run will process, frozen at run() start.
        self._run_items: list[QueueItem] = []
        # Folded from every process_episode result this run produced; the one
        # per-word datum this counts-only worker hands to the receipt.
        self.whitelist_coverage: WhitelistCoverage | None = None
        self.not_mined: NotMinedReport | None = None
        # Every distinct reason an episode or series failed for; the tab's banner names a lone one.
        self.failure_reasons: set[str] = set()
        # Keyed by video: a season pair's mine pass replaces its pre-pass.
        self._zero_reasons: dict[Path, ZeroCardsReason | None] = {}
        # Set when Anki stayed closed: the failure text the run stops with.
        self._anki_closed: str | None = None
        self._retry_delay_s = RETRY_DELAY_S
        self._init_boundary_controls()

    @property
    def curation_processor(self) -> EpisodeProcessor | None:
        """The run's processor (one for the whole queue).

        Built before the first item's pairs are processed, so it is always the
        live processor by the time the curation bridge blocks the run loop.
        """
        return self._current_processor

    def cancel(self) -> None:
        """Cancel processing, propagating to the current processor.

        The boundary gate is released unconditionally: a run paused between
        series would otherwise never see the cancel.
        """
        super().cancel()
        self._release_boundary_gate()
        if self._current_processor is not None:
            self._current_processor.cancel()

    def _close_current_processor(self) -> None:
        """Release the run processor's sqlite handles + Session at the run's end.

        Closing must never abort the queue, so any error is swallowed (the
        processor is being discarded anyway). This is what stops run N's leaked
        handles/sockets from accumulating into run N+1 — the Windows
        back-to-back-mining freeze.
        """
        if self._current_processor is None:
            return
        with contextlib.suppress(Exception):
            self._current_processor.close()
        self._current_processor = None

    def run(self):
        """Process all pending items in queue sequentially."""
        self.log_start("BatchQueueWorkerThread", items=len(self.batch_queue.get_all_items()))
        total_cards = 0
        # Frozen here, before anything runs: from this point the run's item
        # total, its progress numbers and its receipt all describe the same set
        # of series, whatever happens to the panel (D29-A).
        self._run_items = self._snapshot_items()

        self.queue_started.emit(len(self._run_items))

        try:
            total_cards = self._run_queue(total_cards)
        except OperationCancelled:
            logger.info("BatchQueueWorker cancelled while waiting for Anki's sync")
        except Exception as e:  # noqa: BLE001 — surface every failure to GUI
            # Setup work OUTSIDE the per-item try (stale-dict gate,
            # AnkiService construction — which raises ValueError on missing
            # anki_fields — and get_next_pending) runs in the reimplemented
            # QThread.run(); an escaping exception here is a PyQt6 FATAL
            # abort. Catch it, surface via error, and still emit
            # queue_finished so the GUI leaves the running state.
            logger.exception("BatchQueueWorker run failed before/around the item loop")
            self.error.emit(str(e))
        finally:
            # Close the run's processor on every exit (normal, cancel, or
            # exception) so its sqlite handles / Session don't leak.
            self._close_current_processor()
            # Tallied off the frozen snapshot's terminal statuses, so the end
            # line describes the same set of series the start line named.
            self.log_end(
                items=len(self._run_items),
                completed=sum(1 for item in self._run_items if item.status == QueueItemStatus.COMPLETED),
                failed=sum(1 for item in self._run_items if item.status == QueueItemStatus.ERROR),
                cards=total_cards,
                cancelled=self.is_cancelled,
            )
            self.queue_finished.emit(
                total_cards,
                self.whitelist_coverage,
                self.not_mined,
                shared_zero_cards_reason(self._zero_reasons.values()),
            )

    def _snapshot_items(self) -> list[QueueItem]:
        """The exact series this run will process, in order.

        The caller's list when it supplied one; otherwise every PENDING row,
        read once. Either way the loop below iterates this snapshot rather than
        re-asking the queue between series.
        """
        if self._requested_items is not None:
            return list(self._requested_items)
        return [item for item in self.batch_queue.get_all_items() if item.status == QueueItemStatus.PENDING]

    def _fold_whitelist(self, result: ProcessingResult) -> None:
        """Union one pair's whitelist coverage into the run's.

        Mined outranks known, so a word this run carded in episode one does not
        come back as "already known" from episode two's own view of Anki.
        """
        coverage = getattr(result, "whitelist_coverage", None)
        if not isinstance(coverage, WhitelistCoverage):
            return
        self.whitelist_coverage = (
            coverage if self.whitelist_coverage is None else self.whitelist_coverage.merged(coverage)
        )

    def _fold_not_mined(self, result: ProcessingResult) -> None:
        """Union one pair's not-mined report into the run's (a later pair's mined front drops out)."""
        report = getattr(result, "not_mined", None)
        if not isinstance(report, NotMinedReport):
            return
        self.not_mined = report if self.not_mined is None else self.not_mined.merged(report)

    def _note_zero_reason(self, video: Path, result: ProcessingResult) -> None:
        """Keep why this pair made no card, for the run's one receipt line."""
        reason = getattr(result, "zero_cards_reason", None)
        self._zero_reasons[video] = reason if isinstance(reason, ZeroCardsReason) else None

    def _before_queue(self) -> None:
        """Run-level setup a subclass needs once the stale-index gate has passed.

        Called before anything else in the run is built, so a stale run sets
        nothing up. An exception here ends the run through :meth:`run`'s
        handler: logged, ``error``, then ``queue_finished``.
        """

    def _run_queue(self, total_cards: int) -> int:
        # Schema-staleness pre-loop gate (4.0): if any enabled indexed dict slot
        # needs reimport, abort the WHOLE queue with a single actionable error
        # up front rather than emitting one silent zero-card failure per item.
        stale_msg = stale_resource_reimport_error(self.config)
        if stale_msg is not None:
            self.error.emit(stale_msg)
            return total_cards
        self._before_queue()

        # Build ONE shared AnkiService for the whole run so its vocab cache
        # (get_existing_vocabulary) survives across all queue items. It is wired
        # into the run's single EpisodeProcessor; AnkiService has no close(),
        # and EpisodeProcessor.close() does NOT close it, so the run-end
        # _close_current_processor() is safe.
        shared_anki_service = AnkiService(self.config)

        # Build the lookup stack (dict registry + eager dict load + pitch CSV
        # parse + frequency registry load) ONCE for the whole run — on this
        # worker thread, same as the old per-item builds. Its load messages
        # surface once per run here; the run's create_episode_processor call
        # then skips those loads (and their messages) entirely. Processors built
        # over the bundle do NOT close its sqlite handles
        # (owns_lookup_services=False); the finally below is the run-level
        # Issue #30 teardown on every exit path.
        shared_lookup = create_shared_lookup_services(self.config)
        for msg in shared_lookup.load_result.info:
            self.presenter.show_info(msg)
        for msg in mining_warnings(shared_lookup.load_result):
            self.presenter.show_warning(msg)
        try:
            preflight_error = queue_preflight_error(
                partial(
                    verify_card_target_when_free,
                    shared_anki_service,
                    self.presenter,
                    lambda: self.is_cancelled,
                ),
                partial(
                    require_usable_offline_provider,
                    self.config,
                    shared_lookup.definition_service,
                    bypass_skips=self.bypass_skips_dictionary_gates,
                ),
            )
            if preflight_error is not None:
                self.error.emit(preflight_error)
                return total_cards
            total_cards = self._process_items(total_cards, shared_anki_service, shared_lookup)
        finally:
            try:
                shared_lookup.close()
            except Exception as e:  # noqa: BLE001 — cleanup must not replace the run result
                logger.exception("BatchQueueWorker shared lookup close failed")
                self.error.emit(str(e))
        return total_cards

    def _stopping(self) -> bool:
        """Whether no further episode may start: cancelled, or Anki stayed closed."""
        return self.check_cancelled() or self._anki_closed is not None

    def _process_pair(
        self,
        item: QueueItem,
        episode_processor: EpisodeProcessor,
        pair: FilePair,
        curation_callback: Callable[[list], list | None] | None,
    ) -> ProcessingResult:
        """``process_episode`` for one pair, repeated while Anki is closed.

        Same bound and same safety rule as the other queues: only a failure that
        wrote no note is repeated. The mine pass holds the season's word choices,
        so it waits for Anki instead of giving up.

        Raises:
            AnkiClosedError: Anki was closed on every attempt.
        """
        reviewed = getattr(curation_callback, "fixed_subset", None) is not None
        attempt = 0
        while True:
            attempt += 1
            try:
                result = episode_processor.process_episode(
                    pair.video,
                    pair.subtitle,
                    progress_callback=self.progress_callback,
                    curation_callback=curation_callback,
                    subtitle_offset=item.subtitle_offset,
                    secondary_subtitle_file=pair.secondary,
                    secondary_subtitle_offset=item.secondary_offset,
                )
                failure = result_error_text(result, default="")
                if not is_anki_closed_text(failure) or not result_retry_eligible(result):
                    return result
            except AnkiConnectionError as e:
                failure = str(e)
                if not is_anki_closed_text(failure) or not exception_retry_eligible(
                    e, anki_write_state_of(episode_processor)
                ):
                    raise
            if reviewed:
                again = episode_processor.wait_for_anki(self.progress_callback)
            else:
                again = attempt < MAX_ATTEMPTS and not self._cancel_event.wait(self._retry_delay_s)
            if not again:
                raise AnkiClosedError(failure)

    def _mine_pair(
        self,
        item: QueueItem,
        episode_processor: EpisodeProcessor,
        pair: FilePair,
        pair_key: tuple[Path, Path],
        curation_callback: Callable[[list], list | None] | None,
        committed_pair_keys: set[tuple[Path, Path]],
        failed_pairs: list[tuple[str, str]],
        pairs_done: int,
        pairs_total: int,
        *,
        log_label: str,
    ) -> tuple[int, bool]:
        """Mine one pair through ``process_episode`` and tick its progress.

        Shared by ``_process_items``' per-pair branch and
        ``_process_item_pairs_season``'s mine pass -- the two bodies were
        identical apart from ``curation_callback`` and the log message.
        Owns the ``process_episode`` call, its except arm, ``_fold_whitelist``,
        the ``committed_pair_keys``/``failed_pairs`` bookkeeping and the
        ``item_pairs_progress`` tick (emitted as ``pairs_done + 1`` so the
        caller's own counter stays the source of truth). Returns
        ``(cards_created, concluded)``: ``concluded`` is ``False`` only when
        ``process_episode`` raised, so each caller can keep its own
        exception-vs-result cancel-check shape identical to before this
        extraction. The caller still owns ``self.check_cancelled()``. A pair
        that found Anki closed is not a failed one: it sets ``_anki_closed``.
        """
        try:
            result = self._process_pair(item, episode_processor, pair, curation_callback)
        except AnkiClosedError as e:
            self._anki_closed = str(e)
            return 0, False
        except Exception as e:  # noqa: BLE001 — preflight (Issue #52) can raise
            # process_episode now runs the card-target preflight (Issue #52)
            # OUTSIDE its own try, so it can raise SetupError/AnkiConnectionError.
            # Without this guard a single transient AnkiConnect blip aborted the
            # item's remaining pairs AND dropped cards already created for
            # earlier pairs from the count. Record the failure and continue.
            logger.exception(log_label, pair.video.name)
            failed_pairs.append((pair.video.name, str(e)))
            self.item_pairs_progress.emit(item.id, pairs_done + 1, pairs_total)
            return 0, False
        self._fold_whitelist(result)
        self._fold_not_mined(result)
        self._note_zero_reason(pair.video, result)
        cards = result.cards_created
        if result.success:
            committed_pair_keys.add(pair_key)
        self.item_pairs_progress.emit(item.id, pairs_done + 1, pairs_total)
        if not result.success:
            # process_episode also returns soft failures as results with errors
            # populated; surface them per-item so the GUI marks the item ERROR
            # and offers retry (Issue #51).
            failed_pairs.append((pair.video.name, result.errors[0]))
        return cards, True

    def _process_items(
        self,
        total_cards: int,
        shared_anki_service: AnkiService,
        shared_lookup: SharedLookupServices,
    ) -> int:
        """Run the per-item loop over the run-scoped shared services."""
        for item in self._run_items:
            if self._stopping():
                break
            # Pause / Finish-current land between series, never inside an
            # episode or a SQLite/ffmpeg call (D29-A).
            if not self._wait_at_boundary():
                break

            # OWNERSHIP: during a run, this worker thread owns every QueueItem
            # status/result write, applied synchronously at pick/finish time so
            # get_next_pending() can never re-pick an in-flight item. Relying on
            # the queued GUI slots to write status raced the loop: a finished
            # (or fast-failed) item was still PENDING until the GUI event loop
            # caught up, and got picked again. BatchProcessingTab's slots are
            # render-only; between runs (retry reset, repopulation) the GUI
            # thread owns the model.
            with self._stop_claim_lock:
                if self._stop_after_current.is_set():
                    break
                if item.status != QueueItemStatus.PENDING:
                    continue  # already terminal from an earlier run in this session
                item.status = QueueItemStatus.PROCESSING
            self.item_started.emit(item.id, item.display_name)

            cards_for_item = 0
            try:
                # ONE processor for the whole queue. Only subtitle_offset used
                # to differ per item, and that is a per-call argument on
                # process_episode now, so a rebuild would only re-pay for a new
                # fugashi Tagger, a discarded parser memo set and a re-probed
                # media extractor. Built on first use so a run cancelled or
                # stopped before its first item never pays for it at all; the
                # shared AnkiService (vocab cache) and lookup bundle
                # (dict/pitch/frequency, closed by this worker) are injected.
                if self._current_processor is None:
                    self._current_processor = create_episode_processor(
                        self.config,
                        self.presenter,
                        self.stats_service,
                        anki_service=shared_anki_service,
                        shared_lookup=shared_lookup,
                    )
                    self._current_processor.bypass_skips_dictionary_gates = self.bypass_skips_dictionary_gates
                    self._current_processor.waits_for_anki_after_review = True
                episode_processor = self._current_processor

                # Use FilePairMatcher for cross-folder pairing
                from anki_miner.utils.file_pairing import FilePairMatcher

                # The setting is global and the row is not: a folder chosen while
                # it was on stays on the row, but only mines while it is on.
                pairs = FilePairMatcher.find_pairs_by_episode_number(
                    item.video_folder,
                    item.subtitle_folder,
                    secondary_folder=item.secondary_folder if self.config.secondary_subtitle_enabled else None,
                    language=subtitle_language(config_language(self.config)),
                )

                if not pairs:
                    # One pairing miss, one sentence naming it.
                    raise ValueError(
                        QCoreApplication.translate(
                            "BatchQueueWorkerThread",
                            "No subtitle file could be matched to any video file in those folders.",
                        )
                    )

                committed_pair_keys = item.committed_pair_keys
                pending_pairs = []
                for pair in pairs:
                    pair_key = (pair.video.resolve(), pair.subtitle.resolve())
                    if pair_key not in committed_pair_keys:
                        pending_pairs.append((pair, pair_key))

                # Process each pair using episode processor. The pending count
                # is real, so the GUI may compose it into the series bar; every
                # concluded attempt (success, soft failure, raise) ticks once.
                pairs_done = 0
                self.item_pairs_progress.emit(item.id, pairs_done, len(pending_pairs))
                interrupted = False
                failed_pairs: list[tuple[str, str]] = []  # (video name, first error)
                if self.curation_callback is not None:
                    # Season mode: one curator for the whole item — pre-pass
                    # every pair, review once, then mine. Replaces the per-pair
                    # loop below; the terminal-status block after it is shared.
                    cards_for_item, failed_pairs, interrupted = self._process_item_pairs_season(
                        item, episode_processor, pending_pairs, committed_pair_keys
                    )
                else:
                    # Per-pair mode: _mine_pair owns the process_episode call, its
                    # failure handling and the progress tick for each pair below.
                    for pair, pair_key in pending_pairs:
                        if self._stopping():
                            interrupted = True
                            break

                        self._curation_video = pair.video
                        self._curation_subtitle = pair.subtitle
                        self._curation_offset = item.subtitle_offset
                        self._curation_secondary = pair.secondary
                        self._curation_secondary_offset = item.secondary_offset
                        cards, concluded = self._mine_pair(
                            item,
                            episode_processor,
                            pair,
                            pair_key,
                            self.curation_callback,
                            committed_pair_keys,
                            failed_pairs,
                            pairs_done,
                            len(pending_pairs),
                            log_label="BatchQueueWorker pair %s failed",
                        )
                        cards_for_item += cards
                        pairs_done += 1
                        if not concluded:
                            continue
                        if self.check_cancelled():
                            interrupted = True
                            break

                interrupted = interrupted or self._anki_closed is not None
                # Partial successes still count toward the queue total (cards
                # created before a cancel exist in Anki).
                total_cards += cards_for_item
                item.cards_created = getattr(item, "cards_created", 0) + cards_for_item
                item.committed_pair_keys = committed_pair_keys
                if interrupted:
                    # Cancelled between pairs, or Anki closed: the item is partially processed,
                    # neither completed nor failed, so no terminal signal —
                    # falling through used to mark it COMPLETED. Return it to
                    # PENDING for a future run; the loop iterates a frozen
                    # snapshot and the cancel check at its top ends the run, so
                    # the item cannot be re-picked here.
                    item.status = QueueItemStatus.PENDING
                    self.item_interrupted.emit(item.id, cards_for_item)
                elif failed_pairs:
                    # The row states the count and names the first episode, not
                    # a raw error (A8-34); the reasons go to the Activity Log.
                    msg = tr_format(
                        QCoreApplication.translate(
                            "BatchQueueWorkerThread", "%1 of %2 episodes failed, starting with %3."
                        ),
                        len(failed_pairs),
                        len(pending_pairs),
                        failed_pairs[0][0],
                    )
                    item.status = QueueItemStatus.ERROR
                    item.error_message = msg
                    self.item_failed.emit(item.id, msg, cards_for_item)
                    self._report_failure_reasons(failed_pairs)
                else:
                    item.status = QueueItemStatus.COMPLETED
                    self.item_completed.emit(item.id, cards_for_item)

            except Exception as e:  # noqa: BLE001 — surface every failure to GUI
                logger.exception("BatchQueueWorker item %s failed", item.id)
                item.status = QueueItemStatus.ERROR
                item.error_message = str(e)
                self.failure_reasons.add(str(e))
                self.item_failed.emit(item.id, str(e), cards_for_item)

        if self._anki_closed is not None and not self.check_cancelled():
            self.error.emit(self._anki_closed)
        return total_cards

    def _report_failure_reasons(self, failed_pairs: list[tuple[str, str]]) -> None:
        """Say in the Activity Log why each episode failed, one line per distinct reason."""
        episodes_by_reason: dict[str, list[str]] = {}
        for episode, reason in failed_pairs:
            episodes_by_reason.setdefault(reason, []).append(episode)
        for reason, episodes in episodes_by_reason.items():
            self.presenter.show_error(f"{', '.join(episodes)}: {reason}")
        self.failure_reasons.update(episodes_by_reason)

    def _make_capture(self) -> CaptureCurationCallback:
        """The season pre-pass's capture callback.

        Overridable so a subclass (e.g. Deck Builder) can swap in a capture
        that discards sentence candidates it will never let a curator show.
        """
        return CaptureCurationCallback()

    def _prepass_message(self, pairs_total: int) -> str:
        """The presenter line shown while the season pre-pass runs.

        Overridable so a subclass can narrate its own pre-pass; the default
        text and translation context must stay verbatim (pylupdate keys on
        both).
        """
        return QCoreApplication.translate(
            "BatchQueueWorkerThread",
            "Collecting words from %n episode(s) for review...",
            "",
            pairs_total,
        )

    def _select_season_pool(
        self,
        pool: list[TokenizedWord],
        prepass_ok: list[tuple[FilePair, tuple[Path, Path]]],
        episode_processor: EpisodeProcessor,
    ) -> list[TokenizedWord] | None:
        """Pick the pool the season curator (or a subclass's own selection) sees.

        Called only when at least one pair pre-passed, before the "nothing to
        review" shortcut — so a subclass can act on an empty pool too. The
        default hands the merged pool through unchanged; ``None`` interrupts
        the item (mirrors a curator reject: nothing committed, item PENDING).
        """
        return pool

    def _process_item_pairs_season(
        self,
        item: QueueItem,
        episode_processor: EpisodeProcessor,
        pending_pairs: list[tuple[FilePair, tuple[Path, Path]]],
        committed_pair_keys: set[tuple[Path, Path]],
    ) -> tuple[int, list[tuple[str, str]], bool]:
        """Season mode: one curator for the whole series item.

        Pre-pass every pending pair through ``process_episode`` with a capture
        callback (words collected, zero cards), show the curator ONCE with the
        merged season pool, then mine each episode's curated subset. Returns
        ``(cards_for_item, failed_pairs, interrupted)`` for the caller's shared
        terminal-status block.

        The whole season item is one boundary unit: Pause / Finish-current
        still land only between items, and every ``committed_pair_keys`` write
        happens after the curator returns — a cancel at (or before) the
        curator leaves the item fully PENDING, so a retry re-pre-passes every
        uncommitted pair.

        Progress contract: ``item_pairs_progress`` ticks only in the mine pass
        (concluded mining attempts — the bar's documented meaning); the
        pre-pass narrates through the presenter + per-episode stage sweeps.
        """
        pairs_total = len(pending_pairs)
        pairs_done = 0
        cards_for_item = 0
        failed_pairs: list[tuple[str, str]] = []

        # --- Pre-pass: collect every episode's reviewable words (no cards). ---
        self.presenter.show_info(self._prepass_message(pairs_total))
        capture = self._make_capture()
        prepass_ok: list[tuple[FilePair, tuple[Path, Path]]] = []
        for pair, pair_key in pending_pairs:
            if self.check_cancelled():
                return cards_for_item, failed_pairs, True
            capture.set_episode(pair.video)
            try:
                result = self._process_pair(item, episode_processor, pair, capture)
            except AnkiClosedError as e:
                self._anki_closed = str(e)
                return cards_for_item, failed_pairs, True
            except Exception as e:  # noqa: BLE001 — preflight (Issue #52) can raise
                logger.exception("BatchQueueWorker season pre-pass pair %s failed", pair.video.name)
                failed_pairs.append((pair.video.name, str(e)))
                continue
            # The pre-pass is where this season's words are seen at all, so it
            # is where the whitelist's entries and already-known words come
            # from; the mine pass below folds the mined ones on top.
            self._fold_whitelist(result)
            self._fold_not_mined(result)
            self._note_zero_reason(pair.video, result)
            if self.check_cancelled():
                return cards_for_item, failed_pairs, True
            if not result.success:
                failed_pairs.append((pair.video.name, result.errors[0]))
                continue
            prepass_ok.append((pair, pair_key))

        profile = get_profile(config_language(self.config))
        # F-07 across episodes (OWNER-RULINGS C6). A Deck Builder build ignores
        # Sentences (bypass_optional_filters), so it keeps the first episode's line.
        best_sentence = (
            best_sentence_key(
                spaced=profile.sentence_rules.space_aware,
                max_duration=self.config.max_sentence_duration_seconds,
                max_chars=self.config.max_sentence_chars,
            )
            if self.config.pick_best_sentence and not self.config.bypass_optional_filters
            else None
        )
        pool = merge_pools(
            capture.pools,
            dedup_fold=profile.dedup_fold,
            best_sentence=best_sentence,
            # Phase 2's one-card-per-sentence condition: the season pick must not undo that dedup.
            one_per_sentence=self.config.deduplicate_sentences and not self.config.use_i_plus_one_filter,
        )
        if prepass_ok:
            selected = self._select_season_pool(pool, prepass_ok, episode_processor)
            if selected is None or self.check_cancelled():
                return cards_for_item, failed_pairs, True
            pool = selected
        if not pool or not prepass_ok:
            # Nothing to review anywhere: the pre-passed episodes ARE this
            # item's outcome (zero-card successes), no curator to show.
            for _pair, pair_key in prepass_ok:
                committed_pair_keys.add(pair_key)
                pairs_done += 1
                self.item_pairs_progress.emit(item.id, pairs_done, pairs_total)
            return cards_for_item, failed_pairs, False

        # --- One curator for the merged season pool. ---
        first_pair = prepass_ok[0][0]
        self._curation_video = first_pair.video
        self._curation_subtitle = first_pair.subtitle
        self._curation_offset = item.subtitle_offset
        self._curation_secondary = first_pair.secondary
        self._curation_secondary_offset = item.secondary_offset
        self._curation_media_map = {
            pair.video: CurationEpisode(pair.subtitle, item.subtitle_offset, pair.secondary, item.secondary_offset)
            for pair, _key in prepass_ok
        }
        try:
            assert self.curation_callback is not None  # season mode precondition
            selection = self.curation_callback(pool)
        finally:
            self._curation_media_map = None
        if selection is None or self.check_cancelled():
            # Reject cancels the whole run (the bridge already called
            # cancel()); nothing committed, item returns to PENDING.
            return cards_for_item, failed_pairs, True

        # --- Mine pass: each episode gets its curated subset. ---
        subsets = split_selection(selection)
        strays = subsets.pop(None, None)
        if strays:
            # Defensive: unstamped words mine from the first episode.
            subsets.setdefault(first_pair.video, []).extend(strays)

        original_stats = episode_processor.stats_service
        if original_stats is not None:
            # The pre-pass already recorded one difficulty row per episode;
            # the mine pass must not insert duplicates.
            episode_processor.stats_service = MinePassStats(original_stats)
        try:
            for pair, pair_key in prepass_ok:
                if self._stopping():
                    return cards_for_item, failed_pairs, True
                subset = subsets.get(pair.video, [])
                if not subset:
                    # User selected nothing from this episode — the pre-pass
                    # zero-card success stands; mirror per-episode [] = skip.
                    committed_pair_keys.add(pair_key)
                    pairs_done += 1
                    self.item_pairs_progress.emit(item.id, pairs_done, pairs_total)
                    continue
                cards, concluded = self._mine_pair(
                    item,
                    episode_processor,
                    pair,
                    pair_key,
                    # Curated objects pass through verbatim to phases 3-5:
                    # chosen sentence, clip_override and times are already
                    # this episode's (same offset both passes).
                    fixed_selection(subset),
                    committed_pair_keys,
                    failed_pairs,
                    pairs_done,
                    pairs_total,
                    log_label="BatchQueueWorker season mine pair %s failed",
                )
                cards_for_item += cards
                pairs_done += 1
                if not concluded:
                    continue
                if self.check_cancelled():
                    return cards_for_item, failed_pairs, True
        finally:
            episode_processor.stats_service = original_stats

        return cards_for_item, failed_pairs, False
