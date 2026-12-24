"""Add-flow controller for the YouTube tab: gate, probe, classify, expand.

Extracted from :mod:`anki_miner.gui.widgets.youtube_tab` so the tab keeps only
queue/run/widget concerns. :class:`PlaylistAddController` owns the *Add* side
of the YouTube queue:

* Input gating (T-34): :func:`_is_acceptable_add_input` rejects option-leading
  tokens before classification, on both the single-video and playlist paths.
* Pasted lists: :func:`split_url_lines` validates a block of lines and
  :meth:`PlaylistAddController.add_urls` queues them, skipping any video already
  queued or repeated in the paste.
* Single videos: one :class:`YouTubeProbeWorker` per video, at most
  ``_MAX_PARALLEL_PROBES`` at once (the rest wait their turn); results are
  classified by :func:`_classify_probe_result` into READY or PROBE_ERROR.
* Playlists (Issue #70): playlist-shaped URLs spawn a
  :class:`YouTubePlaylistResolveWorker` (flat-playlist probe), the user
  confirms via :meth:`PlaylistAddController._ask_playlist_choice`, and the
  chosen entries are expanded into ordinary queue rows whose metadata is
  filled in sequentially by a single :class:`YouTubePlaylistProbeWorker`.
  At most one playlist may be resolving/probing at a time; further pasted
  playlists wait in a backlog and start in paste order.

The controller is a plain (non-QObject) collaborator constructed and driven on
the GUI thread; every signal connection below is made on the GUI thread, so
PyQt's slot proxies deliver worker emissions back onto the GUI thread exactly
as they did when these slots lived on the tab. It reaches back into the tab
only through :class:`PlaylistAddCallbacks`. Queue *run* semantics (the frozen
``_run_items`` idx mapping, mid-run skip-set wiring) stay in the tab — this
class never touches a running :class:`YouTubeQueueWorker`.
"""

from __future__ import annotations

import contextlib
import logging
import re
import weakref
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qs, urlparse

from PyQt6.QtCore import QCoreApplication
from PyQt6.QtWidgets import QMessageBox, QWidget

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.utils.run_off_thread import join_or_retain, still_running
from anki_miner.gui.workers.youtube_playlist_probe_worker import (
    YouTubePlaylistProbeWorker,
    YouTubePlaylistResolveWorker,
)
from anki_miner.gui.workers.youtube_probe_worker import YouTubeProbeWorker
from anki_miner.models.youtube import (
    PlaylistEntry,
    PlaylistInfo,
    SubtitleSource,
    VideoInfo,
)
from anki_miner.models.youtube_queue import YouTubeItemStatus, YouTubeQueueItem
from anki_miner.services.youtube_fetcher import YouTubeFetcherService

# Moved to the service layer so the command line can use it without widgets;
# the private name stays for this module's call site and its existing tests.
from anki_miner.services.youtube_fetcher import classify_probe_result as _classify_probe_result
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.youtube_url import YouTubeUrlInfo, classify_youtube_url, is_youtube_host

logger = logging.getLogger(__name__)

# Bare 11-char YouTube video id (same alphabet as the fetcher's _VIDEO_ID_RE).
_BARE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

# Bounded join for yt-dlp probe/playlist workers at tab/app shutdown. The SAME
# budget as ``background_tasks._CLOSE_JOIN_GRACE_MS``: :meth:`shutdown` can join
# three of these back to back on the GUI thread, and any that outlive the grace
# is retained and reported by :meth:`iter_close_workers`, which
# ``background_tasks.shutdown`` folds into ``defer_close``. Waiting longer here
# only delays the close — it never changes the outcome.
_PROBE_JOIN_TIMEOUT_MS = 2000

# Parallel single-video probes. Each is a yt-dlp process; a pasted list of fifty
# links must not start fifty of them at once (memory, and YouTube's bot checks).
_MAX_PARALLEL_PROBES = 4


def _is_acceptable_add_input(url: str) -> bool:
    """Reject inputs that would reach yt-dlp as an *option*, not a URL (T-34).

    The fetcher already inserts a ``--`` end-of-options separator, but this
    is belt-and-braces: a ``-``/``--``-leading token (``--update-to=…`` etc.)
    is never a real video reference, so refuse it before it is queued.

    Accept when the input is an explicit ``http(s)`` URL (yt-dlp stays the
    final validator for non-YouTube-shaped URLs), a YouTube-classified URL,
    or a bare 11-char video id. Everything else — option-leading tokens,
    other schemes, junk — is rejected.
    """
    candidate = url.strip()
    if not candidate:
        return False
    try:
        scheme = urlparse(candidate).scheme.lower()
    except ValueError:
        return False
    if scheme in ("http", "https"):
        return True
    if _BARE_VIDEO_ID_RE.match(candidate):
        return True
    return classify_youtube_url(candidate).kind != "unknown"


# One web link inside other text. It runs until whitespace or CJK / full-width
# punctuation (curly quotes, 、。【】「」, ，！？ …), which Chinese text puts
# straight after a link with no space. Letters, CJK ones included, stay: a
# path may carry them.
_EMBEDDED_URL_RE = re.compile(
    r"https?://[^\s‘-‟　-〿！-／：-＠［-｀｛-･]+",
    re.IGNORECASE,
)


def extract_link(line: str) -> str | None:
    """The link a pasted or dropped line carries, or ``None``.

    A line holding exactly one http(s) link yields that link alone, whatever
    surrounds it: Bilibili's Share button copies "【标题】 https://b23.tv/…",
    and forwarded text glues punctuation to it ("https://b23.tv/…，看看"). A
    line with no link (a bare YouTube id, a scheme-less YouTube URL) comes back
    as it is when it is acceptable. Either way the result must pass
    :func:`_is_acceptable_add_input` on its own (T-34).
    """
    candidate = line.strip()
    if not candidate:
        return None
    found = _EMBEDDED_URL_RE.findall(candidate)
    if len(found) > 1:
        return None  # two links on one line: which one was meant?
    if found:
        # Sentence punctuation typed after the link is not part of it.
        link = found[0].rstrip(".,;:!?)]}>'\"")
        return link if _is_acceptable_add_input(link) else None
    if any(ch.isspace() for ch in candidate):
        return None
    return candidate if _is_acceptable_add_input(candidate) else None


def split_url_lines(text: str) -> tuple[list[str], list[str]]:
    """Split a pasted block into (accepted, rejected) lines, blank lines dropped.

    Acceptance is :func:`extract_link`, so a line that passes here is one the
    add flow will queue, reduced to the link it carries.
    """
    accepted: list[str] = []
    rejected: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        link = extract_link(line)
        if link is None:
            rejected.append(line)
        else:
            accepted.append(link)
    return accepted, rejected


# A Bilibili list link that opens one of its videos, what a video opened from a
# favourites list shows: bilibili.com/list/<id>?bvid=BV… (or the older
# /medialist/play/<id>). Hosts and paths are those yt-dlp's BilibiliPlaylist
# extractor takes.
_BILIBILI_HOSTS = frozenset({"bilibili.com", "www.bilibili.com"})
_BILIBILI_LIST_PATH_RE = re.compile(r"^/(?:list|medialist/play)/\w+")


def _probed_playlist_url_info(url: str) -> YouTubeUrlInfo:
    """How to offer the playlist another site's pasted link probed as.

    Most such links name only the list (a multi-part video, a collection), so
    :func:`classify_youtube_url` says "unknown" and the list expands with no
    question under the cap. A Bilibili list link that also names one video is
    video-in-playlist: yt-dlp takes the whole list unless told
    ``--no-playlist``, as for YouTube's ``watch?v=…&list=…``, so the user is
    asked first.
    """
    try:
        parts = urlparse(url)
    except ValueError:
        return classify_youtube_url(url)
    if (
        (parts.hostname or "").lower() in _BILIBILI_HOSTS
        and _BILIBILI_LIST_PATH_RE.match(parts.path)
        and parse_qs(parts.query).get("bvid")
    ):
        return YouTubeUrlInfo(kind="video_in_playlist", video_id=None, playlist_id=None)
    return classify_youtube_url(url)


@dataclass(frozen=True)
class PlaylistAddCallbacks:
    """Tab-side seams the add-flow controller calls back into.

    Every callable runs on the GUI thread. The queue accessors wrap the tab's
    :class:`~anki_miner.models.youtube_queue.YouTubeQueue` so the controller
    never holds the model itself — adds and membership checks stay visible at
    the tab boundary.
    """

    enqueue: Callable[[str], YouTubeQueueItem]
    """``YouTubeQueue.add`` — create a PENDING item for a URL."""

    queued_items: Callable[[], list[YouTubeQueueItem]]
    """``YouTubeQueue.all_items`` — snapshot of the live queue."""

    render_new_item: Callable[[YouTubeQueueItem], None]
    """Create the row widget for a freshly queued item."""

    refresh_row: Callable[[YouTubeQueueItem], None]
    """Re-render a row after the item's fields changed."""

    remove_item: Callable[[YouTubeQueueItem], None]
    """Drop an item and its row: a pasted link whose probe found a playlist."""

    recompute_buttons: Callable[[], None]
    """Re-derive button enabled/visible state from queue + workers."""

    run_active: Callable[[], bool]
    """Whether a mining run owns the queue right now — freezes the sweep."""

    log_info: Callable[[str], None]
    log_warning: Callable[[str], None]
    log_error: Callable[[str], None]


class PlaylistAddController:
    """Owns the YouTube tab's add flow: probes, playlist expansion, dialog.

    State owned here (moved off the tab):

    * the in-flight single-video probe workers,
    * the at-most-one playlist resolve / playlist entry-probe workers and the
      frozen ``_playlist_probe_items`` idx snapshot,
    * the ``_playlist_generation`` counter that drops late resolves,
    * the shutdown guard that permanently closes worker dispatch,
    * a frozen :class:`AnkiMinerConfig` snapshot (refreshed via
      :meth:`update_config` alongside the fetcher).

    The tab drives it through four entry points: :meth:`add_urls` on Mine,
    :attr:`is_busy` while a Mine waits for its links to be checked,
    :meth:`invalidate_pending` on Clear, and :meth:`shutdown` from
    ``YouTubeTab.shutdown()``.
    """

    def __init__(
        self,
        fetcher: YouTubeFetcherService,
        config: AnkiMinerConfig,
        callbacks: PlaylistAddCallbacks,
        parent: QWidget | None = None,
    ) -> None:
        """Initialize the controller.

        Args:
            fetcher: YouTube fetcher service used for metadata probes.
            config: Frozen application configuration snapshot.
            callbacks: Tab-side seams (queue access, row rendering, logging).
            parent: Widget used as Qt parent for spawned worker threads and
                as the playlist choice dialog's parent — the tab, preserving
                the pre-extraction QObject ownership tree.
        """
        self._fetcher = fetcher
        self._config = config
        self._callbacks = callbacks
        self._parent = parent

        # In-flight probe workers — kept alive until they finish.
        self._probe_workers: list[YouTubeProbeWorker] = []
        # Videos waiting for a free probe slot (_MAX_PARALLEL_PROBES).
        self._probe_backlog: deque[YouTubeQueueItem] = deque()
        # Rows that stand for one video: a playlist's entries and a "Just this
        # video" pick. Their probes keep --no-playlist (probe_metadata), so a
        # retried entry that is itself a multi-part video re-checks that entry
        # instead of expanding its parts. Weak: a removed row is not kept alive.
        self._one_video_rows: weakref.WeakSet[YouTubeQueueItem] = weakref.WeakSet()

        # Playlist expansion state (Issue #70). At most one playlist may be
        # resolving or probing at a time; later ones wait in _playlist_backlog.
        self._playlist_resolve_worker: YouTubePlaylistResolveWorker | None = None
        self._playlist_probe_worker: YouTubePlaylistProbeWorker | None = None
        # Frozen snapshot of the items handed to the playlist probe worker,
        # indexed by its per-entry idx signals — same identity-based pattern
        # as the tab's _run_items/_item_at (YouTubeQueueItem is eq=False).
        self._playlist_probe_items: list[YouTubeQueueItem] = []
        # Bumped on Clear so a late playlist_resolved from a pre-Clear Add is
        # ignored instead of popping a dialog over an emptied queue.
        self._playlist_generation = 0
        # Pasted playlists not yet resolved, in paste order. A third element is
        # a playlist another site's link already probed as (``probe_link``); it
        # skips the resolve worker.
        self._playlist_backlog: deque[tuple[str, YouTubeUrlInfo, PlaylistInfo | None]] = deque()
        # True while the playlist choice dialog is open. Its nested event loop can
        # deliver the resolve worker's finished signal, so the worker handle alone
        # cannot say the playlist is still being added.
        self._awaiting_choice = False
        self._shutdown_started = False
        # The run's requested subtitle source. Session-only, like the tab's
        # review-words checkbox: it is a per-run choice, not a setting.
        self._subtitle_source: SubtitleSource = "auto"

    # ------------------------------------------------------------------
    # Tab-facing API
    # ------------------------------------------------------------------

    @property
    def is_busy(self) -> bool:
        """True while pasted links are still becoming checked queue rows.

        Covers the work with no PROBING row to show for it: playlists waiting,
        resolving, awaiting the user's choice or probing their entries, and
        videos waiting for a probe slot.
        """
        return bool(self._playlist_backlog) or bool(self._probe_backlog) or self._playlist_busy()

    def add_urls(self, urls: Sequence[str]) -> None:
        """Queue *urls*: videos are probed now, playlists resolve one at a time.

        Callers validate with :func:`split_url_lines` first. A video already in
        the queue, or repeated in *urls*, is skipped: mining it twice would only
        download it twice.
        """
        if self._shutdown_started:
            return
        videos: list[str] = []
        for raw_url in urls:
            url = raw_url.strip()
            # Normalise a bare 11-char video id to a canonical watch URL so that
            # item.url always classifies correctly in dedup (OVH-036).
            if _BARE_VIDEO_ID_RE.match(url):
                url = f"https://www.youtube.com/watch?v={url}"
            url_info = classify_youtube_url(url)
            if url_info.kind in ("playlist", "video_in_playlist"):
                self._playlist_backlog.append((url, url_info, None))
            else:
                # "video" and "unknown" both take the single-video probe path —
                # yt-dlp remains the final validator for unrecognised URLs.
                videos.append(url)
        self._add_videos(videos)
        self._start_next_playlist()

    def invalidate_pending(self) -> None:
        """Invalidate pending playlist work on Clear.

        Bumps the generation so a late ``playlist_resolved`` from a pre-Clear
        Add is dropped instead of popping a dialog over the queue the user
        just emptied, and cancels an active playlist entry probe — cancel()
        only; never wait() on the GUI thread. The finished slot clears the
        handle + snapshot.
        """
        self._playlist_generation += 1
        self._probe_backlog.clear()
        self._playlist_backlog.clear()
        if self._playlist_probe_worker is not None:
            self._playlist_probe_worker.cancel()

    def update_config(self, config: AnkiMinerConfig, fetcher: YouTubeFetcherService) -> None:
        """Adopt a new frozen config + rebuilt fetcher (Settings change).

        In-flight workers are unaffected — they captured the old fetcher at
        construction; only probes spawned after this call use the new one.
        """
        self._config = config
        self._fetcher = fetcher

    def shutdown(self) -> None:
        """Tear down probe + playlist workers (tab shutdown).

        Single-video probes are bounded by their subprocess timeout, so
        quit() + join returns within ~timeout_s. The playlist probe worker
        checks cancellation between entries and each in-flight subprocess is
        timeout-bounded, so the join has the same guarantee (Issue #70). The
        joins are nonetheless bounded by :func:`join_or_retain`: a wedged yt-dlp
        subprocess must never freeze the GUI thread at shutdown — on timeout we
        log and retain the handle for deferred close tracking.
        """
        self._shutdown_started = True
        self._playlist_generation += 1
        self._probe_backlog.clear()
        self._playlist_backlog.clear()

        lagging_probes: list[YouTubeProbeWorker] = []
        for probe in list(self._probe_workers):
            probe.quit()
            probe_laggard = join_or_retain(probe, timeout_ms=_PROBE_JOIN_TIMEOUT_MS)
            if probe_laggard is not None:
                logger.warning(
                    "Lingering YouTube probe worker did not stop within %d ms; retaining it for deferred close",
                    _PROBE_JOIN_TIMEOUT_MS,
                )
                lagging_probes.append(probe)
        self._probe_workers = lagging_probes

        if self._playlist_probe_worker is not None:
            self._playlist_probe_worker.quit()
            playlist_probe_laggard = join_or_retain(self._playlist_probe_worker, timeout_ms=_PROBE_JOIN_TIMEOUT_MS)
            if playlist_probe_laggard is not None:
                logger.warning(
                    "Lingering YouTube playlist probe worker did not stop within %d ms; retaining it for deferred close",
                    _PROBE_JOIN_TIMEOUT_MS,
                )
            else:
                self._playlist_probe_worker = None
                self._playlist_probe_items = []
        if self._playlist_resolve_worker is not None:
            self._playlist_resolve_worker.quit()
            resolve_laggard = join_or_retain(self._playlist_resolve_worker, timeout_ms=_PROBE_JOIN_TIMEOUT_MS)
            if resolve_laggard is not None:
                logger.warning(
                    "Lingering YouTube playlist resolve worker did not stop within %d ms; retaining it for deferred close",
                    _PROBE_JOIN_TIMEOUT_MS,
                )
            else:
                self._playlist_resolve_worker = None

    def iter_close_workers(self) -> tuple:
        """Return every live add-flow worker for deferred close tracking."""
        workers = [
            *self._probe_workers,
            self._playlist_probe_worker,
            self._playlist_resolve_worker,
        ]
        return tuple(worker for worker in workers if still_running(worker))

    # ------------------------------------------------------------------
    # Single-video probe lifecycle
    # ------------------------------------------------------------------

    def _queued_keys(self) -> set[str]:
        """Video ids (or URLs, for non-YouTube links), and every queued row's URL.

        A single-added row keeps ``video_id=None`` until its probe completes, so
        the id falls back to the one in its URL; otherwise a video added while
        its probe is in flight slips the dedup and gets fetched twice for the
        same ``YT:<video_id>``.
        """
        keys: set[str] = set()
        for item in self._callbacks.queued_items():
            keys.add(item.video_id or classify_youtube_url(item.url).video_id or item.url)
            # The URL too: another site's row is keyed by yt-dlp's id once
            # probed, and a re-pasted link of the same video cannot know that id.
            keys.add(item.url)
        return keys

    def _add_videos(self, urls: Sequence[str], *, one_video: bool = False) -> None:
        """Queue each video in *urls* that is not already queued or repeated.

        *one_video* marks the rows as one video each (a "Just this video" pick):
        their probes keep ``--no-playlist``, see ``_one_video_rows``.
        """
        queued = self._queued_keys()
        skipped = 0
        for url in urls:
            key = classify_youtube_url(url).video_id or url
            if key in queued:
                skipped += 1
                continue
            queued.add(key)
            self._add_single_url(url, one_video=one_video)
        if skipped:
            self._callbacks.log_warning(
                tr_format(
                    QCoreApplication.translate("PlaylistAddController", "Skipped %1 already in the queue."),
                    skipped,
                )
            )

    def _add_single_url(self, url: str, *, one_video: bool = False) -> None:
        """Queue *url* as a single video and probe it."""
        item = self._callbacks.enqueue(url)
        if one_video:
            self._one_video_rows.add(item)
        self._callbacks.render_new_item(item)
        self._start_probe(item)

    def retry_probe(self, item: YouTubeQueueItem) -> None:
        """Probe an already-queued row again (Retry selected, D28).

        A probe failure is retried by probing, not by mining: the row never
        reached the miner, so the only thing that can change its verdict is
        another look at the video.

        Args:
            item: The queued row to re-probe, in place.
        """
        if self._shutdown_started:
            return
        self._start_probe(item)

    def _start_probe(self, item: YouTubeQueueItem) -> None:
        """Put *item* into PROBING and probe it, or queue it for a free slot."""
        if self._shutdown_started:
            return
        # The queue model defaults to PENDING; flip to PROBING up-front so the
        # row widget renders the checking state immediately, waiting or not.
        item.status = YouTubeItemStatus.PROBING
        item.error_message = None
        self._callbacks.refresh_row(item)
        if len(self._probe_workers) >= _MAX_PARALLEL_PROBES:
            self._probe_backlog.append(item)
            self._callbacks.recompute_buttons()
            return
        self._spawn_probe(item)

    def _spawn_probe(self, item: YouTubeQueueItem) -> None:
        """Spawn a metadata probe worker for *item*."""
        probe = YouTubeProbeWorker(
            self._fetcher, item.url, parent=self._parent, single_video=item in self._one_video_rows
        )
        probe.probe_done.connect(lambda info, it=item: self._on_probe_done(it, info))
        probe.probe_error.connect(lambda msg, it=item: self._on_probe_error(it, msg))
        probe.finished.connect(lambda pw=probe: self._on_probe_finished(pw))
        self._probe_workers.append(probe)
        probe.start()
        self._callbacks.recompute_buttons()

    def _on_probe_done(self, item: YouTubeQueueItem, info: object) -> None:
        """Probe succeeded — classify the result, or expand a link that was a playlist."""
        if self._shutdown_started:
            # A worker's queued result can land after the window is destroyed
            # (app.py drains deferred deletes past close); every callback below
            # touches a widget. Same for the other result/finished slots.
            return
        if isinstance(info, PlaylistInfo):
            self._queue_probed_playlist(item, info)
            return
        if not isinstance(info, VideoInfo):  # pragma: no cover - signal guard
            self._mark_probe_error(item, "Invalid probe result.")
            return
        if not is_youtube_host(item.url) and self._queued_elsewhere(item, info.video_id):
            # Two links to one video. A YouTube link dedups on the id in its URL
            # before the probe (and keeps that behaviour unchanged); another
            # site's links differ per share (b23.tv codes, vd_source /
            # spm_id_from), so only the probed id can tell. Mining it twice
            # would only download and transcribe it twice.
            self._callbacks.remove_item(item)
            self._callbacks.log_warning(
                tr_format(QCoreApplication.translate("PlaylistAddController", "Skipped %1 already in the queue."), 1)
            )
            self._callbacks.recompute_buttons()
            return
        self._apply_classification(item, info)

    def _queued_elsewhere(self, item: YouTubeQueueItem, video_id: str) -> bool:
        """Whether a queued row other than *item* already carries *video_id*."""
        queued = self._callbacks.queued_items()
        return item in queued and any(other is not item and other.video_id == video_id for other in queued)

    def _queue_probed_playlist(self, item: YouTubeQueueItem, pl: PlaylistInfo) -> None:
        """Swap a pasted link's row for the playlist its probe found.

        Only another site's link gets here (``probe_link``), for example a
        Bilibili multi-part video or collection. Its row stood for the whole
        list, so it goes. The list then waits its turn in the playlist backlog
        like a pasted YouTube playlist, already resolved: one playlist adds and
        probes at a time.
        """
        if self._shutdown_started or item not in self._callbacks.queued_items():
            return  # removed or cleared while its probe ran: expand nothing
        # Order matters. The backlog entry keeps is_busy true *before* the row
        # goes, so a Mine waiting on its links (_start_pending_run_when_checked,
        # run on every recompute) cannot start in the gap and leave the parts out.
        self._playlist_backlog.append((item.url, _probed_playlist_url_info(item.url), pl))
        self._callbacks.remove_item(item)
        self._start_next_playlist()
        self._callbacks.recompute_buttons()

    def _apply_classification(self, item: YouTubeQueueItem, info: VideoInfo) -> None:
        """Resolve one probed item against the current subtitle source.

        Safe to re-run offline: every input is already on the item, so flipping
        the picker re-decides a row without a second probe. Both fields below are
        written on the reject path too — ``video_id`` because a later promotion
        would otherwise trip YouTubeQueueWorker._mine_one's completeness guard,
        and ``resolved_sub_mode`` because a stale mode outlives the row's READY
        state and is read again by the tab's retry path.
        """
        item.video_info = info
        item.video_id = info.video_id
        mineable, error, sub_mode = _classify_probe_result(info, self._config, self._subtitle_source)
        if not mineable:
            item.resolved_sub_mode = None
            self._mark_probe_error(item, error or "Probe rejected.")
            return

        item.resolved_sub_mode = sub_mode
        item.error_message = None
        item.status = YouTubeItemStatus.READY
        self._callbacks.refresh_row(item)
        self._callbacks.recompute_buttons()

    def set_subtitle_source(self, source: SubtitleSource) -> None:
        """Adopt a new subtitle source and re-decide every already-probed row.

        Refused mid-run: the worker thread reads ``resolved_sub_mode`` off
        unclaimed READY rows, so mutating them under it is a race. The tab also
        disables the picker while a run is active; this guard is the one that
        actually holds.

        Rows with no ``video_info`` are skipped — those never probed, or the
        probe itself failed, and no subtitle source can fix a failed probe.
        """
        if source == self._subtitle_source:
            return
        self._subtitle_source = source
        if self._callbacks.run_active():
            return
        for item in self._callbacks.queued_items():
            if item.video_info is None:
                continue
            if item.status not in (YouTubeItemStatus.READY, YouTubeItemStatus.PROBE_ERROR):
                continue
            self._apply_classification(item, item.video_info)

    def _on_probe_error(self, item: YouTubeQueueItem, message: str) -> None:
        """Probe failed — the item is unmineable."""
        self._mark_probe_error(item, message)

    def _mark_probe_error(self, item: YouTubeQueueItem, message: str) -> None:
        """Shared transition into PROBE_ERROR with consistent fields."""
        if self._shutdown_started:
            return  # late signal after shutdown: see _on_probe_done
        # The row shows the reason only on hover (D31), so the Activity log is
        # where it is read. A picker flip that re-reaches the same verdict
        # (set_subtitle_source) is not a new failure and is not logged again.
        if not (item.status is YouTubeItemStatus.PROBE_ERROR and item.error_message == message):
            self._callbacks.log_error(
                tr_format(
                    QCoreApplication.translate("PlaylistAddController", "Cannot mine %1: %2"),
                    item.url,
                    message,
                )
            )
        item.status = YouTubeItemStatus.PROBE_ERROR
        item.error_message = message
        self._callbacks.refresh_row(item)
        self._callbacks.recompute_buttons()

    def _on_probe_finished(self, probe: YouTubeProbeWorker) -> None:
        """Drop the probe handle once its QThread emits finished."""
        with contextlib.suppress(ValueError):
            self._probe_workers.remove(probe)
        probe.deleteLater()
        if self._shutdown_started:
            return
        queued = self._callbacks.queued_items()
        while self._probe_backlog and len(self._probe_workers) < _MAX_PARALLEL_PROBES:
            waiting = self._probe_backlog.popleft()
            # A row removed or cleared while it waited is not probed.
            if waiting in queued and waiting.status is YouTubeItemStatus.PROBING:
                self._spawn_probe(waiting)

    # ------------------------------------------------------------------
    # Playlist resolve + expansion (Issue #70)
    # ------------------------------------------------------------------

    def _playlist_busy(self) -> bool:
        """Whether a playlist is resolving, awaiting its choice, or probing entries."""
        return (
            self._playlist_resolve_worker is not None
            or self._playlist_probe_worker is not None
            or self._awaiting_choice
        )

    def _start_next_playlist(self) -> None:
        """Resolve the next pasted playlist once the previous one is fully added."""
        if self._shutdown_started or self._playlist_busy() or not self._playlist_backlog:
            return
        url, url_info, resolved = self._playlist_backlog.popleft()
        if resolved is not None:
            self._on_playlist_resolved(
                url, url_info, resolved, self._playlist_generation, self._config.youtube_playlist_max
            )
            return
        self._begin_playlist_resolve(url, url_info)

    def _begin_playlist_resolve(self, url: str, url_info: YouTubeUrlInfo) -> None:
        """Spawn a flat-playlist resolve worker for *url*."""
        if self._shutdown_started:
            return
        self._callbacks.log_info(QCoreApplication.translate("PlaylistAddController", "Resolving playlist…"))

        cap = self._config.youtube_playlist_max
        worker = YouTubePlaylistResolveWorker(
            self._fetcher,
            url,
            limit=cap,
            parent=self._parent,
        )
        worker.playlist_resolved.connect(
            lambda pl, u=url, ui=url_info, g=self._playlist_generation, c=cap: self._on_playlist_resolved(
                u, ui, pl, g, c
            )
        )
        worker.playlist_error.connect(
            lambda msg, u=url, ui=url_info, g=self._playlist_generation: self._on_playlist_resolve_error(u, ui, msg, g)
        )
        worker.finished.connect(self._on_playlist_resolve_finished)
        self._playlist_resolve_worker = worker
        worker.start()
        self._callbacks.recompute_buttons()

    def _on_playlist_resolve_error(self, url: str, url_info: YouTubeUrlInfo, message: str, generation: int) -> None:
        """Resolve failed — log it; the finished slot handles state cleanup.

        A link that also names one video still queues that video: Watch Later
        and private lists cannot be read, but the video can be mined.
        """
        if self._shutdown_started:
            return  # late signal after shutdown: see _on_probe_done
        self._callbacks.log_error(
            tr_format(
                QCoreApplication.translate("PlaylistAddController", "Playlist resolve failed: %1"),
                message,
            )
        )
        if url_info.kind == "video_in_playlist" and generation == self._playlist_generation:
            self._add_videos([url], one_video=True)

    def _on_playlist_resolve_finished(self) -> None:
        """Drop the resolve handle once its QThread emits finished.

        Release the finished QThread via deleteLater() (mirrors the single-video
        ``_on_probe_finished``) so its C++ object is reclaimed promptly instead
        of one lingering per playlist add.
        """
        worker = self._playlist_resolve_worker
        self._playlist_resolve_worker = None
        if worker is not None:
            worker.deleteLater()
        if self._shutdown_started:
            return  # late signal after shutdown: see _on_probe_done
        self._start_next_playlist()
        self._callbacks.recompute_buttons()

    def _on_playlist_resolved(
        self,
        original_url: str,
        url_info: YouTubeUrlInfo,
        pl: object,
        generation: int,
        cap: int,
    ) -> None:
        """Resolve succeeded — confirm with the user, then expand or fall back."""
        if self._shutdown_started or generation != self._playlist_generation:
            return  # Clear or shutdown invalidated this resolve.
        if not isinstance(pl, PlaylistInfo):  # pragma: no cover - signal guard
            return

        # Over-cap contract from YouTubeFetcherService.probe_playlist: the
        # fetcher returns up to cap+1 entries untruncated, and total_count is
        # the authoritative size when yt-dlp reports it.
        over_cap = len(pl.entries) > cap or (pl.total_count is not None and pl.total_count > cap)
        entries = pl.entries[:cap]

        self._awaiting_choice = True
        try:
            choice = self._ask_playlist_choice(url_info, pl, cap, over_cap)
            if choice == "single":
                self._add_videos([original_url], one_video=True)
            elif choice == "playlist":
                self._expand_playlist(entries, pl.title, pl.unavailable_count)
            else:
                self._callbacks.log_info(QCoreApplication.translate("PlaylistAddController", "Playlist add cancelled."))
        finally:
            self._awaiting_choice = False
        self._start_next_playlist()
        self._callbacks.recompute_buttons()

    def _ask_playlist_choice(
        self,
        url_info: YouTubeUrlInfo,
        pl: PlaylistInfo,
        cap: int,
        over_cap: bool,
    ) -> Literal["single", "playlist", "cancel"]:
        """Ask the user how to handle a resolved playlist.

        Pure playlist URLs under the cap skip the dialog entirely — the user
        already expressed intent by pasting a playlist URL. A dialog appears
        only for mixed video+playlist URLs (ambiguous intent) or over-cap
        playlists (truncation needs consent).
        """
        # A pasted YouTube playlist, or another site's link that probed as one
        # ("unknown"): the user asked for the list, so under the cap there is
        # nothing to ask. A Bilibili list link that names one video arrives as
        # video_in_playlist instead (_probed_playlist_url_info) and is asked.
        if url_info.kind in ("playlist", "unknown") and not over_cap:
            return "playlist"

        if pl.total_count is not None:
            total_text = str(pl.total_count)
        elif over_cap:
            total_text = tr_format(QCoreApplication.translate("PlaylistAddController", "more than %1"), cap)
        else:
            total_text = str(len(pl.entries))

        box = QMessageBox(self._parent)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(QCoreApplication.translate("PlaylistAddController", "Add Playlist"))

        single_button = None
        if url_info.kind == "video_in_playlist":
            box.setText(
                tr_format(
                    QCoreApplication.translate(
                        "PlaylistAddController",
                        "This video is part of the playlist '%1' (%2 videos). Add just this video, or the playlist?",
                    ),
                    pl.title,
                    total_text,
                )
            )
            single_button = box.addButton(
                QCoreApplication.translate("PlaylistAddController", "Just this video"),
                QMessageBox.ButtonRole.ActionRole,
            )
            playlist_label = (
                tr_format(QCoreApplication.translate("PlaylistAddController", "Add first %1 of %2"), cap, total_text)
                if over_cap
                else tr_format(QCoreApplication.translate("PlaylistAddController", "Add all %1"), total_text)
            )
        else:
            box.setText(
                tr_format(
                    QCoreApplication.translate(
                        "PlaylistAddController",
                        "Playlist '%1' has %2 videos. Add the first %3?",
                    ),
                    pl.title,
                    total_text,
                    cap,
                )
            )
            playlist_label = tr_format(QCoreApplication.translate("PlaylistAddController", "Add first %1"), cap)

        playlist_button = box.addButton(playlist_label, QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.exec()

        clicked = box.clickedButton()
        if clicked is playlist_button:
            return "playlist"
        if single_button is not None and clicked is single_button:
            return "single"
        return "cancel"

    def _expand_playlist(self, entries: Sequence[PlaylistEntry], playlist_title: str, unavailable: int = 0) -> None:
        """Add *entries* as PROBING queue rows and start the sequential probe.

        *unavailable* private or deleted videos were left out of *entries*; the log line says how many.
        """
        if self._shutdown_started:
            return
        existing_ids = self._queued_keys()
        seen: set[str] = set()
        kept_entries: list[PlaylistEntry] = []
        skipped = 0
        for entry in entries:
            if entry.video_id in existing_ids or entry.video_id in seen:
                skipped += 1
                continue
            seen.add(entry.video_id)
            kept_entries.append(entry)

        if skipped:
            self._callbacks.log_warning(
                tr_format(
                    QCoreApplication.translate("PlaylistAddController", "Skipped %1 already in the queue."),
                    skipped,
                )
            )
        if not kept_entries:
            self._callbacks.log_info(
                tr_format(
                    QCoreApplication.translate("PlaylistAddController", "No new videos to add from playlist '%1'."),
                    playlist_title,
                )
            )
            return

        kept_items: list[YouTubeQueueItem] = []
        for entry in kept_entries:
            item = self._callbacks.enqueue(entry.url)
            item.video_id = entry.video_id
            item.display_title = entry.title
            item.status = YouTubeItemStatus.PROBING
            self._one_video_rows.add(item)
            self._callbacks.render_new_item(item)
            kept_items.append(item)

        # Snapshot BEFORE starting the worker — idx signals resolve against
        # this frozen list so user row-removals can't shift the mapping.
        self._playlist_probe_items = kept_items
        worker = YouTubePlaylistProbeWorker(self._fetcher, [e.url for e in kept_entries], parent=self._parent)
        worker.entry_probed.connect(self._on_playlist_entry_probed)
        worker.entry_failed.connect(self._on_playlist_entry_failed)
        worker.finished.connect(self._on_playlist_probe_finished)
        self._playlist_probe_worker = worker
        worker.start()

        added = tr_format(
            (
                QCoreApplication.translate("PlaylistAddController", "Added %1 video from playlist '%2'.")
                if len(kept_items) == 1
                else QCoreApplication.translate("PlaylistAddController", "Added %1 videos from playlist '%2'.")
            ),
            len(kept_items),
            playlist_title,
        )
        if unavailable:
            left_out = (
                QCoreApplication.translate("PlaylistAddController", "%1 is private or deleted.")
                if unavailable == 1
                else QCoreApplication.translate("PlaylistAddController", "%1 are private or deleted.")
            )
            added = f"{added} {tr_format(left_out, unavailable)}"
        self._callbacks.log_info(added)
        self._callbacks.recompute_buttons()

    def _playlist_item_at(self, idx: int) -> YouTubeQueueItem | None:
        """Map a playlist-probe ``idx`` back to a queue item.

        Resolves against the frozen ``_playlist_probe_items`` snapshot, then
        confirms the item is still queued — a row the user removed mid-probe
        is skipped (no status mutation on a detached item).
        """
        if not (0 <= idx < len(self._playlist_probe_items)):
            return None
        item = self._playlist_probe_items[idx]
        if item not in self._callbacks.queued_items():
            return None
        return item

    def _on_playlist_entry_probed(self, idx: int, info: object) -> None:
        """Entry probe succeeded — reuse the single-video probe-done logic."""
        item = self._playlist_item_at(idx)
        if item is None:
            return
        self._on_probe_done(item, info)

    def _on_playlist_entry_failed(self, idx: int, message: str) -> None:
        """Entry probe failed — reuse the single-video probe-error transition."""
        item = self._playlist_item_at(idx)
        if item is None:
            return
        self._mark_probe_error(item, message)

    def _on_playlist_probe_finished(self) -> None:
        """Drop the probe handle + snapshot once its QThread emits finished.

        Release the finished QThread via deleteLater() (mirrors the single-video
        ``_on_probe_finished``) so its C++ object is reclaimed promptly instead
        of one lingering per playlist add.
        """
        worker = self._playlist_probe_worker
        self._playlist_probe_worker = None
        self._playlist_probe_items = []
        if worker is not None:
            worker.deleteLater()
        if self._shutdown_started:
            return  # late signal after shutdown: see _on_probe_done
        self._start_next_playlist()
        self._callbacks.recompute_buttons()
