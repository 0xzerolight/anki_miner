"""Process-wide shared fugashi tagger with lazy, double-checked-locked construction.

The shared tagger is wrapped in a ``LockedTagger`` that serialises every
``tagger(text)`` and ``.parse()`` call with an ``threading.RLock``.  Concurrent
mining sessions (multiple tabs, batch + single, etc.) are therefore safe: each
call acquires the lock, tokenises, then releases.  The single-flight assumption
that previously guarded against MeCab non-reentrancy is **no longer load-bearing**
and has been removed.

The RLock is used (rather than a plain Lock) so that same-thread re-entry
(e.g. nested parse calls on one thread) does not deadlock; cross-thread mutual
exclusion is the primary safety goal.

Background warming via ``gui/workers/prewarm_worker.py`` calls
``get_shared_tagger()`` to pay the unidic-lite / lattice init cost early.
Prewarm intentionally does NOT call ``.parse()`` — it only constructs the tagger.
This is safe: ``get_shared_tagger()`` / wrapper construction is itself guarded by
a separate ``threading.Lock`` (double-checked lock), so concurrent first calls
from multiple threads do not double-build.
"""

import logging
import threading
import time
from collections import deque
from collections.abc import Sequence
from typing import Any

logger = logging.getLogger(__name__)

_tagger_lock = threading.Lock()
_tagger: Any | None = None
_locked_tagger: "LockedTagger | None" = None

#: Lines one ``LockedTagger.prefetch`` call tags, and spaCy's ``nlp.pipe`` batch size. ``prefetch``
#: holds the one process-wide parse lock for the whole call, stalling every other tab's tagging (ja
#: included): 256 lines hold it ~0.27 s on de (~1.9 s on hu's larger model), a whole file several
#: times that, for no more speed (de, 700 lines: 0.74 s in chunks of 128 or 256, 0.83 s in 32s).
PREFETCH_BATCH = 256


def _create_tagger() -> Any:
    import fugashi

    return fugashi.Tagger()


class LockedTagger:
    """Thread-safe wrapper around a ``fugashi.Tagger``.

    Serialises ``__call__`` and ``parse`` via a module-level ``threading.RLock``
    so that concurrent mining sessions cannot call the underlying MeCab tagger
    simultaneously.  All other attribute access is transparently delegated to the
    wrapped tagger via ``__getattr__``.

    The return value of ``__call__`` is the node iterable returned by the
    underlying tagger, so callers that do ``list(tagger(text))`` continue to work
    unchanged. Each node's ``feature`` is read before the lock is released: fugashi
    parses it on first use, from memory the next call (any tab's) reuses.
    """

    # The single process-wide lock shared across ALL LockedTagger instances
    # (there is only ever one, but the class-level placement makes the scope clear).
    _parse_lock: threading.RLock = threading.RLock()

    # Perf-audit counter (Task 28): log a cumulative lock-wait DEBUG summary
    # every this-many calls rather than per-call — a per-call log line would
    # be per-subtitle-line noise (see utils/timing.py's hot-loop warning).
    # Gates the PB7 threading.local() rewrite: only worth it if concurrent-tab
    # contention is material.
    _LOCK_WAIT_LOG_INTERVAL = 200

    def __init__(self, inner: Any) -> None:
        # Store as a name that will NOT be caught by __getattr__.
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_lock_wait_time_s", 0.0)
        object.__setattr__(self, "_lock_wait_call_count", 0)

    # ------------------------------------------------------------------
    # Locked interface
    # ------------------------------------------------------------------

    def __call__(self, text: str, *args: Any, **kwargs: Any) -> Any:
        """Acquire the parse lock, tokenise ``text``, return the node iterable."""
        return self._locked_call(self._tag, text, *args, **kwargs)

    def _tag(self, text: str, *args: Any, **kwargs: Any) -> Any:
        """The inner tagger's nodes with their features read; runs under the parse lock."""
        nodes = self._inner(text, *args, **kwargs)
        if isinstance(nodes, list):
            for node in nodes:
                getattr(node, "feature", None)
        return nodes

    def parse(self, *args: Any, **kwargs: Any) -> Any:
        """Acquire the parse lock and delegate to the wrapped tagger's ``parse``."""
        return self._locked_call(self._inner.parse, *args, **kwargs)

    @property
    def can_prefetch(self) -> bool:
        """Whether the engine tags many lines in one call (``prefetch``): spaCy and Kiwi, not fugashi.

        A property on the class, so ``__getattr__`` never answers it, and read
        off the engine's class: a ``Mock`` engine answers every attribute on the
        instance, never on its class, so a test double keeps the per-line path.
        """
        return callable(getattr(type(self._inner), "prefetch", None))

    def prefetch(self, texts: Sequence[str]) -> None:
        """Tag ``texts`` ahead in one engine call, under the parse lock; each later call of a text takes its result."""
        self._locked_call(self._inner.prefetch, texts)

    def discard_prefetch(self) -> None:
        """Drop every result ``prefetch`` made that no call has taken."""
        self._locked_call(self._inner.discard_prefetch)

    def _locked_call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        """Acquire ``_parse_lock``, call ``fn``, release, and record wait time.

        Timing covers ONLY the ``acquire()`` — the contention a concurrent tab
        would see — not the tokenize work done while holding the lock.
        Exception-transparent: a failure in ``fn`` still releases the lock and
        propagates untouched; only the periodic DEBUG summary is incidental.
        """
        wait_start = time.perf_counter()
        self._parse_lock.acquire()
        object.__setattr__(self, "_lock_wait_time_s", self._lock_wait_time_s + (time.perf_counter() - wait_start))
        try:
            return fn(*args, **kwargs)
        finally:
            self._parse_lock.release()
            count = self._lock_wait_call_count + 1
            object.__setattr__(self, "_lock_wait_call_count", count)
            if count % self._LOCK_WAIT_LOG_INTERVAL == 0:
                logger.debug(
                    "[timing] tagger lock-wait: calls=%d cumulative=%.4fs",
                    count,
                    self._lock_wait_time_s,
                )

    # ------------------------------------------------------------------
    # Transparent delegation
    # ------------------------------------------------------------------

    def __getattr__(self, name: str) -> Any:
        """Delegate all other attribute access to the wrapped tagger."""
        return getattr(object.__getattribute__(self, "_inner"), name)

    def __repr__(self) -> str:
        inner = object.__getattribute__(self, "_inner")
        return f"LockedTagger({inner!r})"


class PrefetchedResults:
    """An engine's results computed ahead for given texts, handed out one per call of the same text.

    Each text keeps a queue, one result per time it was given: no result is
    shared by two calls, because a call may change what it got (spaCy's
    ``relemmatise_capitalised`` rewrites a doc's lemmas). Touched only under the
    engine's ``LockedTagger`` lock.
    """

    def __init__(self) -> None:
        self._by_text: dict[str, deque[Any]] = {}

    def add(self, texts: Sequence[str], results: Any) -> None:
        """Queue each of ``results`` under the text at the same position of ``texts``."""
        for text, result in zip(texts, results, strict=True):
            self._by_text.setdefault(text, deque()).append(result)

    def take(self, text: str) -> Any | None:
        """The oldest queued result for ``text``, removed; ``None`` when none is queued."""
        queued = self._by_text.get(text)
        if not queued:
            return None
        result = queued.popleft()
        if not queued:
            del self._by_text[text]
        return result

    def clear(self) -> None:
        """Drop every queued result."""
        self._by_text.clear()


def get_shared_tagger() -> LockedTagger:
    """Return the process-wide lock-guarded fugashi tagger.

    Builds the underlying ``fugashi.Tagger`` once (double-checked lock) and
    wraps it in a ``LockedTagger`` that serialises every ``.parse()`` /
    ``__call__``.  The wrapper is also built once and cached.

    Concurrent callers from multiple threads are safe: construction is
    double-checked-locked; post-construction every tokenisation acquires the
    ``LockedTagger._parse_lock`` before touching the underlying MeCab tagger.
    """
    global _tagger, _locked_tagger
    if _locked_tagger is None:
        with _tagger_lock:
            if _locked_tagger is None:
                # Build the raw tagger if not already built.
                if _tagger is None:
                    _tagger = _create_tagger()
                _locked_tagger = LockedTagger(_tagger)
    return _locked_tagger
