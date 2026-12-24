"""Queue-worker base for the file-processing tools (subtitle gen / retime / condense).

Hoists the byte-identical 5-signal contract and the per-file queue loop shared by
:class:`~anki_miner.gui.workers.subtitle_gen_worker.SubtitleGenWorker`,
:class:`~anki_miner.gui.workers.subtitle_retime_worker.SubtitleRetimeWorker`, and
:class:`~anki_miner.gui.workers.condense_worker.CondenseWorker`.

Signal contract (inherited by every subclass — PyQt6 propagates base-class
signals, so the per-worker declarations were removed):
    ``file_started(int)``                  — start of each item (idx)
    ``file_progress(int, int, str)``       — (idx, pct 0-100 or UNMEASURED, message)
    ``file_finished(int, object, object)`` — (idx, out_path|None, error_str|None)
    ``file_skipped(int, object, str)``     — (idx, out_path, reason) when output exists and overwrite is False
    ``queue_finished()``                   — emitted once after the last item

Subclasses implement two hooks and keep their own per-item logic:
    ``_queue_items()``           — the ordered items to process.
    ``_process_item(idx, item)`` — per-item work (resolve output, skip-or-run).
        Must not raise, EXCEPT for a member of :attr:`_FATAL_QUEUE_EXCEPTIONS`,
        which the loop converts into a per-item error plus a whole-queue stop.

A subclass that sets :attr:`~FileQueueWorker._MAX_PARALLEL_ITEMS` above 1 runs
that many items at once on pool threads, and must then emit every signal
through :meth:`~FileQueueWorker._emit`. Items' signals then interleave; each
item's own signals keep their order, and ``queue_finished`` is still last.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
from collections.abc import Hashable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from PyQt6.QtCore import Qt, pyqtSignal, pyqtSlot

from anki_miner.gui.workers.base_worker import CancellableWorker
from anki_miner.models import classify_terminal_outcome
from anki_miner.utils.logging_ext import log_summary

logger = logging.getLogger(__name__)

#: ``file_progress`` pct for an emit with no measured position (a phase with no
#: denominator, or a fraction that restarts mid-item). A one-file run shows its
#: item's pct as the run's position, so a placeholder 0 or 100 would be a claim.
UNMEASURED = -1

#: Put on the outbox by a pool thread when its chain of items is done.
_CHAIN_DONE = object()


class FileQueueWorker(CancellableWorker):
    """Process an ordered list of items, emitting per-item progress signals.

    ``run()`` walks :meth:`_queue_items`, honouring cancellation between items,
    and always emits :attr:`queue_finished` afterwards. A member of
    :attr:`_FATAL_QUEUE_EXCEPTIONS` raised by :meth:`_process_item` stops the
    queue (every remaining item would fail the same way) after emitting the
    triggering item's error — distinct from a user cancel (``is_cancelled``
    stays False).

    With :attr:`_MAX_PARALLEL_ITEMS` above 1, up to that many items (never more
    than the machine's cores) run at once, so items' signals interleave; each
    item's own signals keep their order. Items with equal
    :meth:`_item_chain_key` run one after another in queue order. After a fatal
    exception no new item starts; items already running finish and report.
    """

    #: Emitted at the start of each item; argument is the 0-based item index.
    file_started = pyqtSignal(int)
    #: (idx, pct, message) — progress within a single item. pct is a measured
    #: position 0-100, or :data:`UNMEASURED`.
    file_progress = pyqtSignal(int, int, str)
    #: (idx, out_path|None, error_str|None) — outcome for each item.
    file_finished = pyqtSignal(int, object, object)
    #: (idx, out_path, reason) — emitted when the output already exists and
    #: overwrite is False. ``reason`` is the user-facing skip explanation,
    #: written to follow the file's name; the tab logs it, so a skip is never silent.
    file_skipped = pyqtSignal(int, object, str)
    #: Emitted once after all items have been processed (or skipped / errored).
    queue_finished = pyqtSignal(object)

    #: Exceptions that abort the WHOLE queue when raised by :meth:`_process_item`
    #: (a missing tool/encoder dooms every remaining item). The loop reports the
    #: triggering item's error, then stops WITHOUT touching ``_cancel_event`` —
    #: ``is_cancelled`` must stay False so callers can tell a tool error from a
    #: user cancel. Subclasses override, e.g. condense's
    #: ``(EncoderUnavailableError,)``. The default
    #: empty tuple means no exception stops the queue — retiming's self-tuning
    #: engine chain shortens itself on a missing alass rather than raising, so
    #: it declares no override.
    _FATAL_QUEUE_EXCEPTIONS: tuple[type[BaseException], ...] = ()

    #: Items processed at once (capped by the machine's cores). 1 keeps the
    #: queue loop on the worker thread, one item after another. A subclass
    #: that raises it must emit through :meth:`_emit` only, and make every
    #: item's files distinct or give items that share files one
    #: :meth:`_item_chain_key`.
    _MAX_PARALLEL_ITEMS: int = 1

    def __init__(self, parent=None) -> None:
        """Initialise the worker."""
        super().__init__(parent)
        # Set when a _FATAL_QUEUE_EXCEPTIONS member fires: stops the queue
        # without poisoning is_cancelled (a tool error, not a user cancel).
        self._stop_queue = False
        self._succeeded_count = 0
        self._skipped_count = 0
        self._failed_count = 0
        self._fatal_error = False
        #: The exception that stopped the queue, when one of
        #: :attr:`_FATAL_QUEUE_EXCEPTIONS` did. Set before that item's
        #: ``file_finished`` is emitted, so the tab reading it from the slot sees
        #: it; lets a tab name a typed fault in its own words (E13).
        self.fatal_exception: BaseException | None = None
        #: The service status of the last item that returned one. Set before that
        #: item's ``file_finished`` is emitted; a one-item run's tab reads it to
        #: say why the item failed. Meaningless across several items.
        self.item_status: object = None
        #: Set while items run on pool threads: :meth:`_emit` queues signals
        #: here for the worker thread to emit.
        self._outbox: queue.SimpleQueue[Any] | None = None
        #: Guards the first-fatal-wins update of the stop state across pool threads.
        self._state_lock = threading.Lock()
        self.file_finished.connect(self._record_file_finished, Qt.ConnectionType.DirectConnection)
        self.file_skipped.connect(self._record_file_skipped, Qt.ConnectionType.DirectConnection)

    def run(self) -> None:
        """Process every queued item on the background thread."""
        # type(self).__name__ so the three subclasses that inherit this run()
        # (condense, subtitle generation, subtitle retiming) each identify
        # themselves rather than all reporting as FileQueueWorker.
        self.log_start(type(self).__name__)
        try:
            self._process_queue()
        except Exception as exc:  # noqa: BLE001 - never escape QThread.run
            self._fatal_error = True
            logger.exception("%s queue run failed", type(self).__name__)
            self.error.emit(str(exc))
        finally:
            outcome = classify_terminal_outcome(
                self._succeeded_count,
                self._failed_count,
                skipped=self._skipped_count,
                cancelled=self.is_cancelled,
                fatal=self._fatal_error,
            )
            # In the finally so a cancelled or crashed queue still closes its
            # own start line: an unclosed start must keep meaning "the worker
            # never returned" and nothing else.
            self.log_end(
                succeeded=self._succeeded_count,
                skipped=self._skipped_count,
                failed=self._failed_count,
                cancelled=self.is_cancelled,
                outcome=outcome.name,
            )
            self.queue_finished.emit(outcome)

    @pyqtSlot(int, object, object)
    def _record_file_finished(self, _idx: int, _out_path: object, error: object) -> None:
        if error:
            self._failed_count += 1
        else:
            self._succeeded_count += 1

    @pyqtSlot(int, object, str)
    def _record_file_skipped(self, _idx: int, _out_path: object, _reason: str) -> None:
        self._skipped_count += 1

    def _emit(self, signal: Any, *args: Any) -> None:
        """Emit *signal* now, or, in a parallel run, queue it for the worker thread.

        In a parallel run the worker thread emits every queued signal, in the
        order it was queued, so each existing connection (the
        ``DirectConnection`` counters in ``__init__``, a test's lambda, the
        tab's queued slots) is called on exactly the thread it is called on in
        a one-at-a-time run.
        """
        outbox = self._outbox
        if outbox is None:
            signal.emit(*args)
        else:
            outbox.put((signal, args))

    def _process_queue(self) -> None:
        items = list(self._queue_items())
        slots = min(self._MAX_PARALLEL_ITEMS, os.cpu_count() or 1)
        chains: dict[Hashable, list[tuple[int, Any]]] = {}
        if slots > 1:
            for idx, item in enumerate(items):
                chains.setdefault(self._item_chain_key(idx, item), []).append((idx, item))
        if len(chains) <= 1:
            # One item at a time on this thread: the loop every tool had.
            for idx, item in enumerate(items):
                if not self._run_item(idx, item):
                    break
            return

        outbox: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self._outbox = outbox
        try:
            with ThreadPoolExecutor(
                max_workers=min(slots, len(chains)), thread_name_prefix=type(self).__name__
            ) as pool:
                # Submitted in first-index order: the pool starts chains in that order.
                futures = [pool.submit(self._run_chain, chain, outbox) for chain in chains.values()]
                running = len(futures)
                while running:
                    entry = outbox.get()
                    if entry is _CHAIN_DONE:
                        running -= 1
                        continue
                    signal, args = entry
                    signal.emit(*args)
            for future in futures:
                # An exception that escaped a chain reaches run()'s handler, as it
                # did from the one-at-a-time loop.
                future.result()
        finally:
            self._outbox = None

    def _run_chain(self, chain: list[tuple[int, Any]], outbox: queue.SimpleQueue[Any]) -> None:
        """Pool thread: run one chain's items in queue order until one says stop."""
        try:
            for idx, item in chain:
                if not self._run_item(idx, item):
                    break
        finally:
            outbox.put(_CHAIN_DONE)

    def _run_item(self, idx: int, item: Any) -> bool:
        """Run one item; False when the queue is cancelled or stopped and *item* did not start."""
        if self.is_cancelled or self._stop_queue:
            return False

        self._emit(self.file_started, idx)

        try:
            self._process_item(idx, item)
        except self._FATAL_QUEUE_EXCEPTIONS as exc:
            # Missing tool/encoder affects every remaining item — report this
            # item's failure, then flag the queue to stop. Do NOT touch
            # _cancel_event: is_cancelled must stay False so callers can tell
            # a tool error from a user cancel.
            #
            # WARNING, and its own event: the user-visible result changes
            # for every item after this one. A 40-file Condense queue that
            # died on a missing encoder used to leave one per-item error and
            # no record at all of why the other 39 never ran.
            log_summary(
                logger,
                "Queue aborted by fatal tool error",
                level=logging.WARNING,
                worker=type(self).__name__,
                idx=idx,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            # First fatal wins, and it is set before this item's file_finished
            # is emitted, so the tab reading it from that slot sees it.
            with self._state_lock:
                if self.fatal_exception is None:
                    self.fatal_exception = exc
                self._fatal_error = True
                self._stop_queue = True
            self._emit(self.file_finished, idx, None, str(exc))
        except Exception as exc:  # noqa: BLE001 - per-item QThread boundary
            logger.exception("%s item %d failed", type(self).__name__, idx)
            self._emit(self.file_finished, idx, None, str(exc))
        return True

    # ------------------------------------------------------------------
    # Subclass hooks
    # ------------------------------------------------------------------

    def _queue_items(self) -> Sequence[Any]:
        """Return the ordered items to process."""
        raise NotImplementedError

    def _process_item(self, idx: int, item: Any) -> None:
        """Process one item (resolve output, skip-or-run); see class docstring."""
        raise NotImplementedError

    def _item_chain_key(self, idx: int, item: Any) -> Hashable:
        """Items with equal keys run one after another in queue order (parallel runs only).

        The default puts every item in a chain of its own. A tool whose items
        can write, read or delete the same files returns a key they share.
        """
        return idx
