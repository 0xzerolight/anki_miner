"""FileQueueWorker running several items at once (``_MAX_PARALLEL_ITEMS`` > 1).

Condense, Retime and Track Extract run up to four files at once (owner ruling
2026-11-29). The pool threads never emit: every signal reaches its connections
from the thread that called ``run()``, as in a one-at-a-time run. These tests
use a fake tool so the rules are pinned once; each tool's own file covers what
is specific to it.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

pytest.importorskip("PyQt6.QtCore")

from anki_miner.gui.workers.file_queue_worker import FileQueueWorker
from anki_miner.models import TerminalOutcome, classify_terminal_outcome

_WAIT_S = 5


class _FatalToolError(RuntimeError):
    pass


class _Tool(FileQueueWorker):
    """Runs *work(worker, idx, item)* per item; *key* groups items into chains."""

    _MAX_PARALLEL_ITEMS = 4
    _FATAL_QUEUE_EXCEPTIONS = (_FatalToolError,)

    def __init__(self, items, work: Callable[..., None], key: Callable[[int, Any], Any] | None = None) -> None:
        super().__init__()
        self._items = list(items)
        self._work = work
        self._key = key
        self.item_threads: dict[int, int] = {}

    def _queue_items(self):
        return self._items

    def _item_chain_key(self, idx, item):
        return idx if self._key is None else self._key(idx, item)

    def _process_item(self, idx, item):
        self.item_threads[idx] = threading.get_ident()
        self._work(self, idx, item)


def _finish_ok(worker: FileQueueWorker, idx: int, item: Any) -> None:
    worker._emit(worker.file_progress, idx, 50, f"half of {item}")
    worker._emit(worker.file_finished, idx, f"/out/{item}", None)


class _Log:
    """Every signal with its arguments and the thread it reached its slot on."""

    def __init__(self, worker: FileQueueWorker) -> None:
        self.events: list[tuple[str, tuple[Any, ...], int]] = []
        for name in ("file_started", "file_progress", "file_finished", "file_skipped", "queue_finished"):
            getattr(worker, name).connect(
                lambda *args, _name=name: self.events.append((_name, args, threading.get_ident()))
            )

    def of(self, name: str) -> list[tuple[Any, ...]]:
        return [args for event, args, _thread in self.events if event == name]

    def started(self) -> list[int]:
        return [args[0] for args in self.of("file_started")]

    def terminal(self) -> dict[int, str]:
        out = {idx: ("error: " + err if err else "ok") for idx, _path, err in self.of("file_finished")}
        out.update({args[0]: "skipped" for args in self.of("file_skipped")})
        return out

    def outcome(self) -> TerminalOutcome:
        ((outcome,),) = self.of("queue_finished")
        return outcome


@pytest.fixture
def eight_cores(monkeypatch):
    monkeypatch.setattr("os.cpu_count", lambda: 8)


def test_four_items_are_in_flight_at_once(qapp, eight_cores):
    barrier = threading.Barrier(4, timeout=_WAIT_S)

    def work(worker, idx, item):
        barrier.wait()  # breaks (and fails the item) unless four run at once
        _finish_ok(worker, idx, item)

    worker = _Tool("abcd", work)
    log = _Log(worker)
    worker.run()

    assert log.terminal() == {0: "ok", 1: "ok", 2: "ok", 3: "ok"}
    assert len(set(worker.item_threads.values())) == 4
    assert threading.get_ident() not in worker.item_threads.values()
    assert log.outcome() is TerminalOutcome.SUCCESS


def test_every_signal_reaches_its_slot_on_the_run_thread_before_run_returns(qapp, eight_cores):
    worker = _Tool("abcdef", _finish_ok)
    log = _Log(worker)
    worker.run()

    # Plain lambdas: a pool thread's own emit would be queued to this thread's
    # event loop, which no one runs here, and would be missing below.
    assert len(log.of("file_started")) == 6 and len(log.of("file_finished")) == 6
    assert {thread for _event, _args, thread in log.events} == {threading.get_ident()}
    # The DirectConnection counters saw them on that thread too.
    assert (worker._succeeded_count, worker._failed_count) == (6, 0)
    assert worker._outbox is None


def test_each_items_signals_keep_their_order_and_queue_finished_is_last(qapp, eight_cores):
    worker = _Tool("abcdef", _finish_ok)
    log = _Log(worker)
    worker.run()

    for idx in range(6):
        mine = [event for event, args, _thread in log.events if event != "queue_finished" and args[0] == idx]
        assert mine == ["file_started", "file_progress", "file_finished"], (idx, mine)
    assert [event for event, _args, _thread in log.events].count("queue_finished") == 1
    assert log.events[-1][0] == "queue_finished"


def test_items_of_one_chain_never_overlap_and_keep_queue_order(qapp, eight_cores):
    keys = ["a", "b", "a", "c", "a", "b", "c", "a"]
    lock = threading.Lock()
    running: dict[str, int] = {}
    order: dict[str, list[int]] = {}
    overlaps: list[str] = []
    peak = [0]

    def work(worker, idx, key):
        with lock:
            if running.get(key):
                overlaps.append(key)
            running[key] = running.get(key, 0) + 1
            order.setdefault(key, []).append(idx)
            peak[0] = max(peak[0], sum(running.values()))
        time.sleep(0.05)
        with lock:
            running[key] -= 1
        _finish_ok(worker, idx, key)

    worker = _Tool(keys, work, key=lambda _idx, key: key)
    log = _Log(worker)
    worker.run()

    assert overlaps == []
    assert order == {"a": [0, 2, 4, 7], "b": [1, 5], "c": [3, 6]}
    assert peak[0] >= 2  # the chains did run at once
    assert len(log.of("file_finished")) == len(keys)


def test_a_cancel_reaches_every_running_item_and_starts_no_other(qapp, eight_cores):
    saw_cancel: list[int] = []
    lock = threading.Lock()
    barrier = threading.Barrier(4, timeout=_WAIT_S)

    def work(worker, idx, item):
        barrier.wait()
        if idx == 0:
            worker.cancel()
        assert worker._cancel_event.wait(_WAIT_S)
        with lock:
            saw_cancel.append(idx)
        # A cancelled item reports nothing (the tools' CANCELLED status).

    worker = _Tool("abcdefgh", work)
    log = _Log(worker)
    worker.run()

    assert sorted(saw_cancel) == [0, 1, 2, 3]
    assert sorted(log.started()) == [0, 1, 2, 3]
    assert log.of("file_finished") == []
    assert log.events[-1][0] == "queue_finished"
    assert log.outcome() is TerminalOutcome.CANCELLED


def test_an_error_in_one_item_leaves_the_others_as_a_one_at_a_time_run_does(qapp, eight_cores, monkeypatch):
    def work(worker, idx, item):
        if item == "b":
            raise RuntimeError("boom")
        _finish_ok(worker, idx, item)

    parallel = _Tool("abcd", work)
    parallel_log = _Log(parallel)
    parallel.run()
    monkeypatch.setattr(_Tool, "_MAX_PARALLEL_ITEMS", 1)
    sequential = _Tool("abcd", work)
    sequential_log = _Log(sequential)
    sequential.run()

    assert parallel_log.terminal() == sequential_log.terminal() == {0: "ok", 1: "error: boom", 2: "ok", 3: "ok"}
    assert parallel_log.outcome() is sequential_log.outcome() is TerminalOutcome.PARTIAL
    assert parallel.fatal_exception is None


def test_a_fatal_error_starts_no_new_item_and_keeps_the_first_fatal(qapp, eight_cores):
    """Items already running finish and report; the first fatal is the one the tab names."""
    barrier = threading.Barrier(4, timeout=_WAIT_S)
    first = _FatalToolError("encoder missing")

    def work(worker, idx, item):
        barrier.wait()
        if idx == 0:
            raise first
        deadline = time.monotonic() + _WAIT_S
        while not worker._stop_queue:  # wait until item 0's fatal is recorded
            assert time.monotonic() < deadline
            time.sleep(0.001)
        if idx == 1:
            raise _FatalToolError("encoder missing, again")
        _finish_ok(worker, idx, item)

    worker = _Tool("abcdef", work)
    log = _Log(worker)
    seen_by_slot: list[BaseException | None] = []
    worker.file_finished.connect(lambda idx, _out, _err: seen_by_slot.append(worker.fatal_exception))
    worker.run()

    assert sorted(log.started()) == [0, 1, 2, 3]  # items 4 and 5 never started
    assert log.terminal() == {
        0: "error: encoder missing",
        1: "error: encoder missing, again",
        2: "ok",
        3: "ok",
    }
    assert worker.fatal_exception is first
    # Recorded before any of these file_finished signals reached a slot, the first fatal's included.
    assert len(seen_by_slot) == 4 and all(seen is first for seen in seen_by_slot)
    assert log.outcome() is classify_terminal_outcome(2, 2, fatal=True) is TerminalOutcome.FAILED
    assert worker.is_cancelled is False


@pytest.mark.parametrize(
    ("max_items", "cores", "key"),
    [
        (1, 8, None),  # a one-at-a-time tool
        (4, 8, lambda _idx, _item: "one"),  # every item in one chain
        (4, 1, None),  # one core
        (4, None, None),  # core count unknown
    ],
    ids=["one-slot", "one-chain", "one-core", "unknown-cores"],
)
def test_one_slot_or_one_chain_keeps_the_loop_on_the_run_thread(qapp, monkeypatch, max_items, cores, key):
    monkeypatch.setattr("os.cpu_count", lambda: cores)
    monkeypatch.setattr(_Tool, "_MAX_PARALLEL_ITEMS", max_items)
    worker = _Tool("abc", _finish_ok, key=key)
    log = _Log(worker)
    worker.run()

    assert set(worker.item_threads.values()) == {threading.get_ident()}
    assert log.started() == [0, 1, 2]
    assert [args[0] for args in log.of("file_finished")] == [0, 1, 2]


def test_never_more_items_at_once_than_cores(qapp, monkeypatch):
    monkeypatch.setattr("os.cpu_count", lambda: 2)
    lock = threading.Lock()
    running = [0]
    peak = [0]

    def work(worker, idx, item):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.03)
        with lock:
            running[0] -= 1
        _finish_ok(worker, idx, item)

    worker = _Tool("abcdef", work)
    _Log(worker)
    worker.run()

    assert peak[0] == 2


def test_an_empty_queue_still_finishes_once(qapp, eight_cores):
    worker = _Tool("", _finish_ok)
    log = _Log(worker)
    worker.run()

    assert [event for event, _args, _thread in log.events] == ["queue_finished"]
    assert log.outcome() is TerminalOutcome.SUCCESS


def test_emits_go_straight_out_again_after_a_parallel_run(qapp, eight_cores):
    """Condense's merge step runs after the pool, on the run thread, and emits at once."""
    worker = _Tool("abcd", _finish_ok)
    log = _Log(worker)
    worker.run()

    worker._emit(worker.file_started, 9)

    assert log.of("file_started")[-1] == (9,)
