"""Tests for the YouTube queue mining tab.

The tab now drives a :class:`YouTubeQueue` instead of a single-URL state
machine. Behaviour under test:

* Add: creates a PROBING item, spawns a probe worker, clears the URL field.
* Probe outcomes: success → READY; failure → PROBE_ERROR.
* Buttons: enabled iff ≥1 READY item exists and no run is active.
* Mine: instantiates :class:`YouTubeQueueWorker` over a READY-items snapshot
  and starts it.
* Stop All: forwards to ``worker.cancel()``.
* Per-item signals (``item_started`` / ``item_progress`` / ``item_finished``)
  update the queue model + row widgets + progress widget.
* ``queue_finished`` clears the worker handle and recomputes buttons.
* ``shutdown()`` cancels the worker and quits all probe workers.
* ``update_config()`` rebuilds fetcher/processor only when no run is active.
* Playlist URLs (Issue #70): Add spawns a resolve worker, the resolved
  playlist expands into PROBING rows (deduped), and per-entry probe signals
  reuse the single-video classification path.

Qt threads are never started — ``YouTubeProbeWorker``, ``YouTubeQueueWorker``,
``YouTubePlaylistResolveWorker``, and ``YouTubePlaylistProbeWorker`` are
class-level patched so their ``start()`` is a no-op and we can inspect
constructor arguments. The add flow (probe + playlist workers, generation
counter, choice dialog) lives on ``tab._add_flow``, a
:class:`~anki_miner.gui.widgets.youtube_playlist_flow.PlaylistAddController`;
those worker classes are therefore patched at ``youtube_playlist_flow``,
while ``YouTubeQueueWorker`` (run flow) stays patched at ``youtube_tab``.
"""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtCore import Qt

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.utils import queue_state_store
from anki_miner.gui.utils.queue_state_store import QueueItemSnapshot, QueueSnapshot
from anki_miner.gui.widgets.base.ytdlp_availability import YTDLP_DOWNLOAD_ACTION
from anki_miner.gui.widgets.youtube_playlist_flow import _probed_playlist_url_info, split_url_lines
from anki_miner.gui.widgets.youtube_tab import YouTubeTab
from anki_miner.models.youtube import PlaylistEntry, PlaylistInfo, VideoInfo
from anki_miner.models.youtube_queue import YouTubeItemStatus
from anki_miner.utils.youtube_url import classify_youtube_url


def _make_video_info(
    *,
    video_id: str = "abc123",
    title: str = "Sample Video",
    duration_s: int = 600,
    has_manual_ja_subs: bool = True,
    has_auto_ja_subs: bool = False,
    has_dub_ja_subs: bool = False,
    is_live: bool = False,
    is_age_restricted: bool = False,
) -> VideoInfo:
    """Factory for :class:`VideoInfo` with sensible defaults."""
    return VideoInfo(
        video_id=video_id,
        title=title,
        duration_s=duration_s,
        has_manual_ja_subs=has_manual_ja_subs,
        has_auto_ja_subs=has_auto_ja_subs,
        has_dub_ja_subs=has_dub_ja_subs,
        is_live=is_live,
        is_age_restricted=is_age_restricted,
    )


def _make_playlist_entry(
    *,
    video_id: str,
    title: str = "Playlist Video",
    duration_s: int | None = 120,
) -> PlaylistEntry:
    """Factory for :class:`PlaylistEntry` with a canonical watch URL."""
    return PlaylistEntry(
        video_id=video_id,
        title=title,
        duration_s=duration_s,
        url=f"https://www.youtube.com/watch?v={video_id}",
    )


def _make_playlist_info(
    *,
    n: int = 3,
    playlist_id: str | None = "PLabcdefghijkl",
    title: str = "My Playlist",
    total_count: int | None = None,
) -> PlaylistInfo:
    """Factory for :class:`PlaylistInfo` with *n* sequential entries."""
    entries = tuple(_make_playlist_entry(video_id=f"vid{i:08d}", title=f"Video {i}") for i in range(n))
    return PlaylistInfo(playlist_id=playlist_id, title=title, entries=entries, total_count=total_count)


PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLabcdefghijkl"
MIXED_URL = "https://www.youtube.com/watch?v=abcdefghijk&list=PLabcdefghijkl"
PLAYLIST_URL_2 = "https://www.youtube.com/playlist?list=PLzyxwvutsrqpo"


@pytest.fixture
def tab(qtbot, test_config: AnkiMinerConfig):
    """Instantiate a YouTubeTab with patched probe/queue/playlist worker classes.

    Worker classes are patched at the module where they are looked up — the
    probe/playlist workers on ``youtube_playlist_flow`` (the add-flow
    controller), the queue worker on ``youtube_tab`` — so their ``start()``
    doesn't spawn a real QThread.
    """
    cfg = replace(
        test_config,
        youtube_max_duration_s=7200,
        youtube_cookies_from_browser=None,
    )

    probe_patch = patch("anki_miner.gui.widgets.youtube_playlist_flow.YouTubeProbeWorker", autospec=False)
    queue_patch = patch("anki_miner.gui.widgets.youtube_tab.YouTubeQueueWorker", autospec=False)
    resolve_patch = patch("anki_miner.gui.widgets.youtube_playlist_flow.YouTubePlaylistResolveWorker", autospec=False)
    pl_probe_patch = patch("anki_miner.gui.widgets.youtube_playlist_flow.YouTubePlaylistProbeWorker", autospec=False)
    with (
        probe_patch as probe_cls,
        queue_patch as queue_cls,
        resolve_patch as resolve_cls,
        pl_probe_patch as pl_probe_cls,
    ):
        # Each instantiation returns a fresh MagicMock with start/cancel/quit/wait stubs.
        probe_cls.side_effect = lambda *a, **kw: MagicMock(name="ProbeWorker")
        queue_cls.side_effect = lambda *a, **kw: MagicMock(name="QueueWorker")
        resolve_cls.side_effect = lambda *a, **kw: MagicMock(name="PlaylistResolveWorker")
        pl_probe_cls.side_effect = lambda *a, **kw: MagicMock(name="PlaylistProbeWorker")

        widget = YouTubeTab(
            config=cfg,
            processor=MagicMock(name="EpisodeProcessor"),
            fetcher=MagicMock(name="Fetcher"),
            presenter=MagicMock(name="Presenter"),
        )
        qtbot.addWidget(widget)
        widget._probe_worker_cls = probe_cls  # type: ignore[attr-defined]
        widget._queue_worker_cls = queue_cls  # type: ignore[attr-defined]
        widget._playlist_resolve_worker_cls = resolve_cls  # type: ignore[attr-defined]
        widget._playlist_probe_worker_cls = pl_probe_cls  # type: ignore[attr-defined]
        try:
            yield widget
        finally:
            widget.deleteLater()


def _add_ready_item(tab, url: str = "https://www.youtube.com/watch?v=abc", **probe_kwargs):
    """Helper: add URL, simulate successful probe, return the item."""
    tab._add_flow.add_urls([url])
    item = tab._queue.all_items()[-1]
    info = _make_video_info(**probe_kwargs)
    tab._add_flow._on_probe_done(item, info)
    return item


class TestInitialState:
    """Empty queue: Add enabled, all action buttons disabled."""

    def test_empty_queue_buttons(self, tab):
        assert tab._queue.all_items() == []
        assert not tab.mine_button.isEnabled()
        assert not tab.clear_button.isEnabled()
        assert tab.stop_button.isHidden()
        assert tab.worker_thread is None

    def test_list_widget_empty(self, tab):
        assert tab.list_widget.count() == 0


class TestQueueRecovery:
    @pytest.mark.parametrize("missing_field", ["video_id", "resolved_sub_mode", "video_info"])
    def test_retry_restored_failure_reprobes_before_it_can_mine(self, tab, missing_field):
        snapshot = QueueSnapshot(
            key=tab.QUEUE_STATE_KEY,
            items=(
                QueueItemSnapshot(
                    item_id="restored-failure",
                    source=queue_state_store.url_source("https://youtu.be/abc123"),
                    status=queue_state_store.STATUS_ERROR,
                    error="download failed",
                ),
            ),
        )
        assert tab.restore_queue_snapshot(snapshot) == 1
        item = tab._queue.all_items()[0]
        item.video_id = "abc123"
        item.resolved_sub_mode = "manual_only"
        item.video_info = _make_video_info()
        setattr(item, missing_field, None)
        probes_before = tab._probe_worker_cls.call_count

        should_mine = tab._retry_item(item)

        assert should_mine is False
        assert item.status is YouTubeItemStatus.PROBING
        assert tab._probe_worker_cls.call_count == probes_before + 1
        assert getattr(item, missing_field) is None


class TestAddUrl:
    """Adding a URL spawns a probe and creates a row in PROBING state."""

    def test_add_creates_probing_item(self, tab):
        tab._add_flow.add_urls(["https://youtu.be/abc123"])

        items = tab._queue.all_items()
        assert len(items) == 1
        assert items[0].url == "https://youtu.be/abc123"
        assert items[0].status == YouTubeItemStatus.PROBING

    def test_add_spawns_probe_worker(self, tab):
        probe_cls = tab._probe_worker_cls  # patched
        tab._add_flow.add_urls(["https://youtu.be/abc123"])
        assert probe_cls.call_count == 1
        # Probe instance kept alive in tab's list.
        assert len(tab._add_flow._probe_workers) == 1

    def test_add_renders_row_widget(self, tab):
        tab._add_flow.add_urls(["https://youtu.be/abc123"])
        assert tab.list_widget.count() == 1
        item = tab._queue.all_items()[0]
        assert item in tab._row_widgets

    def test_multiple_adds_parallel_probes(self, tab):
        probe_cls = tab._probe_worker_cls
        for i in range(3):
            tab._add_flow.add_urls([f"https://youtu.be/v{i}"])
        assert probe_cls.call_count == 3
        assert len(tab._add_flow._probe_workers) == 3


class TestAddUrlRejection:
    """Mine refuses lines that aren't http(s) / a YouTube URL / a video id (T-34).

    Guards against an option-leading "URL" reaching yt-dlp as an argument
    (e.g. ``--update-to=...`` -> attacker-repo self-replacement on the probe).
    A rejected line must queue nothing, spawn no probe, leave the box as it was
    and name the line in a screen issue.
    """

    @pytest.mark.parametrize(
        "bad",
        ["--update-to=evil/fork@tag", "--config-location=/tmp/evil.conf", "https://["],
    )
    def test_rejected_line_queues_nothing(self, tab, bad):
        tab.url_edit.setPlainText(bad)

        tab._on_mine_clicked()

        assert tab._queue.all_items() == []
        assert tab._probe_worker_cls.call_count == 0
        assert len(tab._add_flow._probe_workers) == 0
        assert tab.url_edit.toPlainText() == bad
        issue = tab.issue_banner().current_issue()
        assert issue is not None
        assert bad in issue.details

    def test_plain_https_url_still_accepted(self, tab):
        # http(s) inputs remain accepted — yt-dlp stays the final validator
        # for non-YouTube-shaped URLs (no behaviour change for that path).
        tab.url_edit.setPlainText("https://example.com/whatever")
        tab._on_mine_clicked()
        assert len(tab._queue.all_items()) == 1
        assert tab._probe_worker_cls.call_count == 1

    def test_bare_video_id_accepted(self, tab):
        tab._add_flow.add_urls(["dQw4w9WgXcQ"])
        assert len(tab._queue.all_items()) == 1
        assert tab._probe_worker_cls.call_count == 1

    def test_bare_video_id_normalised_to_watch_url(self, tab):
        """OVH-036: bare id must be normalised to a canonical watch URL so that
        the item classifies correctly in playlist dedup (classify_youtube_url)."""
        tab._add_flow.add_urls(["dQw4w9WgXcQ"])
        item = tab._queue.all_items()[-1]
        assert item.url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


class TestProbeOutcomes:
    """Probe done/error flip the item's status and refresh buttons."""

    def test_probe_done_flips_to_ready_enables_buttons(self, tab):
        tab._add_flow.add_urls(["https://youtu.be/abc"])
        item = tab._queue.all_items()[-1]

        tab._add_flow._on_probe_done(item, _make_video_info())

        assert item.status == YouTubeItemStatus.READY
        assert item.video_info is not None
        assert item.video_id == "abc123"
        assert item.resolved_sub_mode == "manual_only"
        assert tab.mine_button.isEnabled()
        assert tab.clear_button.isEnabled()

    def test_probe_done_auto_only(self, tab):
        tab._add_flow.add_urls(["https://youtu.be/abc"])
        item = tab._queue.all_items()[-1]

        tab._add_flow._on_probe_done(item, _make_video_info(has_manual_ja_subs=False, has_auto_ja_subs=True))

        assert item.status == YouTubeItemStatus.READY
        assert item.resolved_sub_mode == "auto_only"

    def test_probe_done_auto_dub(self, tab):
        tab._add_flow.add_urls(["https://youtu.be/abc"])
        item = tab._queue.all_items()[-1]

        tab._add_flow._on_probe_done(
            item,
            _make_video_info(has_manual_ja_subs=False, has_auto_ja_subs=False, has_dub_ja_subs=True),
        )

        assert item.status == YouTubeItemStatus.READY
        assert item.resolved_sub_mode == "auto_dub"

    def test_probe_done_manual_beats_dub(self, tab):
        """Priority: a manual track wins even when the dub flag is also set."""
        tab._add_flow.add_urls(["https://youtu.be/abc"])
        item = tab._queue.all_items()[-1]

        tab._add_flow._on_probe_done(
            item,
            _make_video_info(has_manual_ja_subs=True, has_dub_ja_subs=True),
        )

        assert item.resolved_sub_mode == "manual_only"

    def test_probe_done_no_subs_still_rejected(self, tab):
        """All three flags False keeps the original rejection message."""
        tab._add_flow.set_subtitle_source("captions")
        tab._add_flow.add_urls(["https://youtu.be/abc"])
        item = tab._queue.all_items()[-1]

        tab._add_flow._on_probe_done(
            item,
            _make_video_info(has_manual_ja_subs=False, has_auto_ja_subs=False),
        )

        assert item.status == YouTubeItemStatus.PROBE_ERROR
        assert "No Japanese subtitles" in (item.error_message or "")

    def test_probe_done_live_marks_probe_error(self, tab):
        tab._add_flow.add_urls(["https://youtu.be/abc"])
        item = tab._queue.all_items()[-1]

        tab._add_flow._on_probe_done(item, _make_video_info(is_live=True))

        assert item.status == YouTubeItemStatus.PROBE_ERROR
        assert "live" in (item.error_message or "").lower()
        assert not tab.mine_button.isEnabled()

    def test_probe_done_too_long_marks_probe_error(self, tab):
        tab._add_flow.add_urls(["https://youtu.be/abc"])
        item = tab._queue.all_items()[-1]

        tab._add_flow._on_probe_done(
            item,
            _make_video_info(duration_s=tab.config.youtube_max_duration_s + 1),
        )

        assert item.status == YouTubeItemStatus.PROBE_ERROR

    def test_probe_done_age_locked_without_cookies(self, tab):
        tab._add_flow.add_urls(["https://youtu.be/abc"])
        item = tab._queue.all_items()[-1]

        tab._add_flow._on_probe_done(item, _make_video_info(is_age_restricted=True))

        assert item.status == YouTubeItemStatus.PROBE_ERROR
        assert "age" in (item.error_message or "").lower()

    def test_probe_done_no_subs_transcribes_under_the_default_source(self, tab):
        """Auto is the default: a caption-less video is mined by transcribing it."""
        tab._add_flow.add_urls(["https://youtu.be/abc"])
        item = tab._queue.all_items()[-1]

        tab._add_flow._on_probe_done(item, _make_video_info(has_manual_ja_subs=False, has_auto_ja_subs=False))

        assert item.status == YouTubeItemStatus.READY
        assert item.resolved_sub_mode == "transcribe"

    def test_probe_done_no_subs_marks_probe_error_under_captions_only(self, tab):
        tab._add_flow.set_subtitle_source("captions")
        tab._add_flow.add_urls(["https://youtu.be/abc"])
        item = tab._queue.all_items()[-1]

        tab._add_flow._on_probe_done(item, _make_video_info(has_manual_ja_subs=False, has_auto_ja_subs=False))

        assert item.status == YouTubeItemStatus.PROBE_ERROR

    def test_probe_error_flips_to_probe_error(self, tab):
        tab._add_flow.add_urls(["https://youtu.be/abc"])
        item = tab._queue.all_items()[-1]

        tab._add_flow._on_probe_error(item, "yt-dlp exploded")

        assert item.status == YouTubeItemStatus.PROBE_ERROR
        assert item.error_message == "yt-dlp exploded"
        assert not tab.mine_button.isEnabled()

    def test_probe_error_reason_reaches_the_activity_log(self, tab):
        """The row shows the reason only on hover (D31); the log must carry it."""
        tab._add_flow.add_urls(["https://youtu.be/abc"])
        item = tab._queue.all_items()[-1]

        tab._add_flow._on_probe_error(item, "YouTube requires login")

        assert "Cannot mine https://youtu.be/abc: YouTube requires login" in tab.log_widget.text_edit.toPlainText()

    def test_probe_error_with_ready_sibling_keeps_buttons_enabled(self, tab):
        # First item ready
        _add_ready_item(tab, "https://youtu.be/ok")

        # Second item errors
        tab._add_flow.add_urls(["https://youtu.be/bad"])
        bad = tab._queue.all_items()[-1]
        tab._add_flow._on_probe_error(bad, "nope")

        assert tab.mine_button.isEnabled()

    def test_probe_finished_removes_worker_and_calls_delete_later(self, tab):
        """_on_probe_finished removes the handle from _probe_workers and calls
        deleteLater() so the finished QThread's C++ object is reclaimed promptly
        instead of lingering until the tab is destroyed (OVH-058)."""
        tab._add_flow.add_urls(["https://youtu.be/abc123"])

        assert len(tab._add_flow._probe_workers) == 1
        probe = tab._add_flow._probe_workers[0]

        tab._add_flow._on_probe_finished(probe)

        assert probe not in tab._add_flow._probe_workers
        probe.deleteLater.assert_called_once()

    def test_probe_finished_unknown_probe_still_calls_delete_later(self, tab):
        """_on_probe_finished calls deleteLater even when the probe is not in
        the list (defensive: finished signal fired after a race removal)."""
        stray = MagicMock(name="StrayProbe")
        tab._add_flow._on_probe_finished(stray)

        stray.deleteLater.assert_called_once()


class TestDeferredProcessor:
    """Startup-deferral contract: tab accepts ``processor=None`` and rebuilds
    lazily via service_factory, threading ``stats_service`` through so YouTube
    mining sessions land in analytics.
    """

    def test_constructs_with_none_processor(self, qtbot, test_config: AnkiMinerConfig):
        cfg = replace(test_config, youtube_max_duration_s=7200)
        sentinel = MagicMock(name="StatsService")
        with (
            patch("anki_miner.gui.widgets.youtube_playlist_flow.YouTubeProbeWorker", autospec=False),
            patch("anki_miner.gui.widgets.youtube_tab.YouTubeQueueWorker", autospec=False),
        ):
            widget = YouTubeTab(
                config=cfg,
                processor=None,
                fetcher=MagicMock(name="Fetcher"),
                presenter=MagicMock(name="Presenter"),
                stats_service=sentinel,
            )
            qtbot.addWidget(widget)
            try:
                assert widget._processor is None
                assert widget._stats_service is sentinel
            finally:
                widget.deleteLater()

    def test_lazy_rebuild_threads_stats_service(self, qtbot, test_config: AnkiMinerConfig):
        cfg = replace(test_config, youtube_max_duration_s=7200)
        sentinel_stats = MagicMock(name="StatsService")
        with (
            patch("anki_miner.gui.widgets.youtube_playlist_flow.YouTubeProbeWorker", autospec=False),
            patch("anki_miner.gui.widgets.youtube_tab.YouTubeQueueWorker", autospec=False) as q_cls,
            patch(
                "anki_miner.gui.widgets.youtube_tab.create_episode_processor",
            ) as mock_create,
        ):
            q_cls.side_effect = lambda *a, **kw: MagicMock(name="QueueWorker")
            built_processor = MagicMock(name="LazyProcessor")
            mock_create.return_value = built_processor

            widget = YouTubeTab(
                config=cfg,
                processor=None,
                fetcher=MagicMock(name="Fetcher"),
                presenter=MagicMock(name="Presenter"),
                stats_service=sentinel_stats,
            )
            qtbot.addWidget(widget)
            try:
                # Drive _start_run via the public Mine path: add a ready item,
                # click Mine, and assert the build is deferred to the worker via a
                # factory rather than run on the GUI thread.
                widget._add_flow.add_urls(["https://youtu.be/abc"])
                item = widget._queue.all_items()[-1]
                widget._add_flow._on_probe_done(item, _make_video_info())
                widget._on_mine_clicked()

                # GUI thread did NOT build the processor — a factory was passed.
                assert mock_create.call_count == 0
                assert q_cls.call_args.kwargs["processor"] is None
                factory = q_cls.call_args.kwargs["processor_factory"]
                assert factory is not None

                # Invoking the factory (as run() would) builds via the service
                # factory, threading stats_service through.
                assert factory() is built_processor
                assert mock_create.call_count == 1
                assert mock_create.call_args.kwargs["stats_service"] is sentinel_stats
            finally:
                widget.deleteLater()

    def test_update_config_on_deferred_processor_keeps_stats_service(self, qtbot, test_config: AnkiMinerConfig):
        """update_config (lazy-drop) + _start_run must preserve stats_service (T-15).

        With the lazy-drop strategy: update_config when idle drops _processor to
        None (no eager rebuild).  The T-15 fix lives in _start_run — it always
        passes self._stats_service, never reads it from the old processor — so
        an update_config on a None processor must not lose the service reference.
        Verified here by driving _start_run after the config update.
        """
        cfg = replace(test_config, youtube_max_duration_s=7200)
        sentinel_stats = MagicMock(name="StatsService")
        with (
            patch("anki_miner.gui.widgets.youtube_playlist_flow.YouTubeProbeWorker", autospec=False),
            patch("anki_miner.gui.widgets.youtube_tab.YouTubeQueueWorker", autospec=False) as q_cls,
            patch("anki_miner.gui.widgets.youtube_tab.create_youtube_fetcher", return_value=MagicMock()),
            patch("anki_miner.gui.widgets.youtube_tab.create_episode_processor") as mock_create,
        ):
            q_cls.side_effect = lambda *a, **kw: MagicMock(name="QueueWorker")
            mock_create.return_value = MagicMock(name="RebuiltProcessor")
            widget = YouTubeTab(
                config=cfg,
                processor=None,
                fetcher=MagicMock(name="Fetcher"),
                presenter=MagicMock(name="Presenter"),
                stats_service=sentinel_stats,
            )
            qtbot.addWidget(widget)
            try:
                # Lazy drop: update_config must NOT call create_episode_processor.
                widget.update_config(replace(cfg, youtube_max_duration_s=999))
                assert mock_create.call_count == 0
                assert widget._processor is None
                assert widget._stats_service is sentinel_stats

                # The next _start_run defers the build to the worker via a
                # factory that still threads stats_service through.
                widget._add_flow.add_urls(["https://youtu.be/abc"])
                item = widget._queue.all_items()[-1]
                widget._add_flow._on_probe_done(item, _make_video_info())
                widget._on_mine_clicked()

                assert mock_create.call_count == 0
                factory = q_cls.call_args.kwargs["processor_factory"]
                assert factory is not None
                factory()
                assert mock_create.call_count == 1
                assert mock_create.call_args.kwargs["stats_service"] is sentinel_stats
            finally:
                widget.deleteLater()


class TestRunStartup:
    """The Mine button constructs the queue worker correctly."""

    def test_mine_constructs_queue_worker(self, tab):
        _add_ready_item(tab)
        queue_cls = tab._queue_worker_cls
        tab._on_mine_clicked()

        assert queue_cls.call_count == 1
        kwargs = queue_cls.call_args.kwargs
        assert kwargs["processor"] is tab._processor
        assert kwargs["config"] is tab.config
        # Curation callback gated by the (default-unchecked) review checkbox.
        assert kwargs["curation_callback"] is None
        # Worker handle set.
        assert tab.worker_thread is not None

    def test_mine_waits_for_a_probing_item(self, tab):
        first = _add_ready_item(tab, "https://youtu.be/v1")
        tab._add_flow.add_urls(["https://youtu.be/v2"])  # PROBING
        second = tab._queue.all_items()[-1]

        queue_cls = tab._queue_worker_cls
        tab._on_mine_clicked()

        # A PROBING item is still being checked: the run waits for it.
        assert queue_cls.call_count == 0
        assert tab._mine_pending

        tab._add_flow._on_probe_done(second, _make_video_info(video_id="v2"))

        assert queue_cls.call_count == 1
        assert queue_cls.call_args.kwargs["items"] == [first, second]

    def test_mine_with_no_ready_items_noop(self, tab):
        queue_cls = tab._queue_worker_cls
        tab._on_mine_clicked()
        assert queue_cls.call_count == 0
        assert tab.worker_thread is None

    def test_run_active_disables_action_buttons(self, tab):
        _add_ready_item(tab)
        tab._on_mine_clicked()

        assert not tab.mine_button.isEnabled()
        assert not tab.stop_button.isHidden()


class TestOffThreadProcessorBuild:
    """No cached processor → factory passed to worker; built processor cached back."""

    def test_no_cached_processor_passes_factory_not_prebuilt(self, qtbot, test_config):
        cfg = replace(test_config, youtube_max_duration_s=7200, youtube_cookies_from_browser=None)
        with (
            patch("anki_miner.gui.widgets.youtube_playlist_flow.YouTubeProbeWorker", autospec=False) as probe_cls,
            patch("anki_miner.gui.widgets.youtube_tab.YouTubeQueueWorker", autospec=False) as q_cls,
            patch("anki_miner.gui.widgets.youtube_tab.create_episode_processor") as mock_create,
        ):
            probe_cls.side_effect = lambda *a, **kw: MagicMock(name="ProbeWorker")
            q_cls.side_effect = lambda *a, **kw: MagicMock(name="QueueWorker")
            widget = YouTubeTab(
                config=cfg,
                processor=None,
                fetcher=MagicMock(name="Fetcher"),
                presenter=MagicMock(name="Presenter"),
            )
            qtbot.addWidget(widget)
            widget._probe_worker_cls = probe_cls  # type: ignore[attr-defined]
            try:
                _add_ready_item(widget)
                widget._on_mine_clicked()

                assert q_cls.call_args.kwargs["processor"] is None
                assert q_cls.call_args.kwargs["processor_factory"] is not None
                mock_create.assert_not_called()
            finally:
                widget.deleteLater()

    def test_cached_processor_passes_prebuilt_no_factory(self, tab):
        _add_ready_item(tab)
        queue_cls = tab._queue_worker_cls
        tab._on_mine_clicked()

        assert queue_cls.call_args.kwargs["processor"] is tab._processor
        assert queue_cls.call_args.kwargs["processor_factory"] is None

    def test_worker_finished_caches_built_processor_back(self, qtbot, test_config):
        cfg = replace(test_config, youtube_max_duration_s=7200, youtube_cookies_from_browser=None)
        with (
            patch("anki_miner.gui.widgets.youtube_playlist_flow.YouTubeProbeWorker", autospec=False) as probe_cls,
            patch("anki_miner.gui.widgets.youtube_tab.YouTubeQueueWorker", autospec=False) as q_cls,
        ):
            probe_cls.side_effect = lambda *a, **kw: MagicMock(name="ProbeWorker")
            q_cls.side_effect = lambda *a, **kw: MagicMock(name="QueueWorker")
            widget = YouTubeTab(
                config=cfg,
                processor=None,
                fetcher=MagicMock(name="Fetcher"),
                presenter=MagicMock(name="Presenter"),
            )
            qtbot.addWidget(widget)
            widget._probe_worker_cls = probe_cls  # type: ignore[attr-defined]
            try:
                _add_ready_item(widget)
                widget._on_mine_clicked()
                built = MagicMock(name="BuiltProcessor")
                widget.worker_thread.curation_processor = built  # type: ignore[union-attr]

                widget._on_worker_finished()

                assert widget._processor is built
                assert widget.worker_thread is None
            finally:
                widget.deleteLater()

    def test_worker_finished_keeps_existing_cached_processor(self, tab):
        original = tab._processor
        tab._on_worker_finished()
        assert tab._processor is original


class TestStopAll:
    """Stop All forwards to the worker's cancel()."""

    def test_stop_all_calls_worker_cancel(self, tab):
        _add_ready_item(tab)
        tab._on_mine_clicked()
        worker = tab.worker_thread

        tab._on_stop_all_clicked()

        worker.cancel.assert_called_once()  # type: ignore[union-attr]

    def test_stop_all_noop_when_no_worker(self, tab):
        # Should not raise.
        tab._on_stop_all_clicked()


class TestPerItemSignals:
    """Per-item signals update the row widgets and progress widget."""

    def test_item_started_marks_processing(self, tab):
        item_a = _add_ready_item(tab, "https://youtu.be/v1", video_id="aaa")
        _add_ready_item(tab, "https://youtu.be/v2", video_id="bbb")
        _add_ready_item(tab, "https://youtu.be/v3", video_id="ccc")
        tab._on_mine_clicked()

        tab._on_item_started(0)

        assert item_a.status == YouTubeItemStatus.PROCESSING
        # Progress widget shows "Mining 1 of 3: Sample Video" — total drawn from
        # the run snapshot, not the live queue, so it never shows "1 of 1".
        assert "Mining 1 of 3" in tab.progress_widget.status_label.text()
        assert "Sample Video" in tab.progress_widget.status_label.text()

    def test_item_progress_says_what_the_item_is_doing(self, tab):
        item = _add_ready_item(tab)
        tab._on_mine_clicked()
        tab._on_item_started(0)

        tab._on_item_progress(0, "Downloading · 42%")

        assert "Downloading · 42%" in tab.progress_widget.status_label.text()
        assert item.status == YouTubeItemStatus.PROCESSING

    def test_item_progress_never_moves_the_queue_bar(self, tab):
        """D18: the bar counts finished items; a part-done item is not one."""
        _add_ready_item(tab)
        _add_ready_item(tab, "https://youtu.be/v2")
        tab._on_mine_clicked()
        tab._on_item_started(0)

        tab._on_item_progress(0, "Downloading · 90%")

        assert tab.progress_widget.progress_bar.value() == 0

    def test_item_progress_keeps_the_queue_position_visible(self, tab):
        _add_ready_item(tab)
        _add_ready_item(tab, "https://youtu.be/v2")
        tab._on_mine_clicked()
        tab._on_item_started(1)

        tab._on_item_progress(1, "Extracting media")

        text = tab.progress_widget.status_label.text()
        assert "Mining 2 of 2" in text
        assert "Extracting media" in text

    def test_item_finished_success_marks_completed(self, tab):
        item = _add_ready_item(tab)
        tab._on_mine_clicked()
        tab._on_item_started(0)

        result = MagicMock(cards_created=5)
        tab._on_item_finished(0, result, None, 1)

        assert item.status == YouTubeItemStatus.COMPLETED
        assert item.cards_created == 5
        # Presenter is forwarded the result.
        tab._presenter.show_processing_result.assert_called_once_with(result)

    def test_item_finished_error_marks_error(self, tab):
        item = _add_ready_item(tab)
        tab._on_mine_clicked()
        tab._on_item_started(0)

        tab._on_item_finished(0, None, "FetchError: oops", 2)

        assert item.status == YouTubeItemStatus.ERROR
        assert item.error_message == "FetchError: oops"

    def test_item_finished_failed_result_marks_error(self, tab):
        """A non-raising failed ProcessingResult (error=None) routes to ERROR."""
        from anki_miner.models import ProcessingResult

        item = _add_ready_item(tab)
        tab._on_mine_clicked()
        tab._on_item_started(0)

        result = ProcessingResult(total_words_found=0, new_words_found=0, cards_created=0, errors=["anki went away"])
        tab._on_item_finished(0, result, None, 1)

        assert item.status == YouTubeItemStatus.ERROR
        assert item.error_message == "anki went away"
        tab._presenter.show_processing_result.assert_not_called()

    def test_item_finished_cancelled_result_marks_ready(self, tab):
        """A Stop-mid-mine cancelled result leaves the item re-minable (READY)."""
        from anki_miner.models import ProcessingResult
        from anki_miner.models.processing import CANCELLED_ERROR

        item = _add_ready_item(tab)
        tab._on_mine_clicked()
        tab._on_item_started(0)

        result = ProcessingResult(total_words_found=0, new_words_found=0, cards_created=0, errors=[CANCELLED_ERROR])
        tab._on_item_finished(0, result, None, 1)

        assert item.status == YouTubeItemStatus.READY
        assert item.error_message is None

    def test_item_finished_presenter_error_swallowed(self, tab):
        item = _add_ready_item(tab)
        tab._on_mine_clicked()
        tab._on_item_started(0)

        tab._presenter.show_processing_result.side_effect = RuntimeError("presenter blew up")

        # Must not propagate.
        tab._on_item_finished(0, MagicMock(cards_created=1), None, 1)
        assert item.status == YouTubeItemStatus.COMPLETED


class TestQueueFinished:
    """``queue_finished`` (success-path-only) logs the run summary.

    Worker state cleanup lives in :class:`TestWorkerFinished` because it must
    run on every exit path, not just the success path.
    """

    def test_queue_finished_summary_logged(self, tab):
        _add_ready_item(tab, "https://youtu.be/ok")
        _add_ready_item(tab, "https://youtu.be/bad")
        tab._on_mine_clicked()
        tab._on_item_started(0)
        tab._on_item_finished(0, MagicMock(cards_created=2), None, 1)
        tab._on_item_started(1)
        tab._on_item_finished(1, None, "boom", 2)
        tab._on_queue_finished()

        # Last log line should mention 1 succeeded, 1 failed.
        text = tab.log_widget.text_edit.toPlainText()
        assert "1 succeeded" in text
        assert "1 failed" in text

    def test_queue_finished_counts_current_run_only(self, tab):
        """A prior run's finished rows must not inflate the next run's summary."""
        # Prior run: two items completed, left in the queue.
        _add_ready_item(tab, "https://youtu.be/old1")
        _add_ready_item(tab, "https://youtu.be/old2")
        tab._on_mine_clicked()
        tab._on_item_started(0)
        tab._on_item_finished(0, MagicMock(cards_created=1), None, 1)
        tab._on_item_started(1)
        tab._on_item_finished(1, MagicMock(cards_created=1), None, 1)
        tab._on_queue_finished()
        tab._on_worker_finished()

        # New 1-item run.
        _add_ready_item(tab, "https://youtu.be/new")
        tab._on_mine_clicked()
        tab._on_item_started(0)
        tab._on_item_finished(0, MagicMock(cards_created=3), None, 1)
        tab._on_queue_finished()

        last_line = tab.log_widget.text_edit.toPlainText().strip().splitlines()[-1]
        assert "1 succeeded" in last_line
        assert "0 failed" in last_line

    def test_a_cancelled_queue_is_not_reported_as_done(self, tab):
        """``queue_finished`` fires on the cancel break too.

        Its counts cover only the items the loop reached, so the clean-path
        lead claimed a two-item queue finished after one.
        """
        _add_ready_item(tab, "https://youtu.be/ok")
        _add_ready_item(tab, "https://youtu.be/never")
        tab._on_mine_clicked()
        tab._on_item_started(0)
        tab._on_item_finished(0, MagicMock(cards_created=2), None, 1)
        tab._on_stop_all_clicked()
        tab._on_queue_finished()

        text = tab.log_widget.text_edit.toPlainText()
        assert "Stopped: 1 succeeded, 0 failed." in text
        assert "Queue done" not in text

    def test_a_refused_run_logs_no_summary_at_all(self, tab):
        """A pre-loop refusal emits ``error`` then ``queue_finished``.

        The refusal already said what happened; a "0 succeeded, 0 failed"
        summary on top of it only claims the queue ran.
        """
        _add_ready_item(tab)
        tab._on_mine_clicked()
        tab._on_run_error("Reimport the stale dictionary first.")
        tab._on_queue_finished()

        text = tab.log_widget.text_edit.toPlainText()
        assert "Reimport the stale dictionary first." in text
        assert "Queue done" not in text
        assert "Stopped:" not in text

    def test_queue_finished_does_not_mutate_state(self, tab):
        """``_on_queue_finished`` only logs — state cleanup is wired to ``QThread.finished``."""
        _add_ready_item(tab)
        tab._on_mine_clicked()
        worker = tab.worker_thread
        assert worker is not None
        assert tab._run_items != []

        tab._on_queue_finished()

        # No state mutation: cleanup is the job of ``_on_worker_finished``.
        assert tab.worker_thread is worker
        assert tab._run_items != []


class TestWorkerFinished:
    """``QThread.finished`` is the single cleanup signal for every run-exit path."""

    def test_worker_finished_clears_worker(self, tab):
        _add_ready_item(tab)
        tab._on_mine_clicked()
        assert tab.worker_thread is not None

        tab._on_worker_finished()

        assert tab.worker_thread is None
        assert tab._run_items == []

    def test_worker_finished_recomputes_buttons(self, tab):
        item = _add_ready_item(tab)
        tab._on_mine_clicked()
        tab._on_item_started(0)
        tab._on_item_finished(0, MagicMock(cards_created=2), None, 1)
        tab._on_queue_finished()
        tab._on_worker_finished()

        # No more READY items; Mine disabled, Stop hidden.
        assert not tab.mine_button.isEnabled()
        assert tab.stop_button.isHidden()
        # Item record preserved.
        assert item.status == YouTubeItemStatus.COMPLETED

    def test_worker_finished_restores_stop_button(self, tab):
        _add_ready_item(tab)
        tab._on_mine_clicked()
        # Simulate Stop All click mid-run.
        tab._on_stop_all_clicked()
        assert tab.stop_button.text() == "Cancelling…"
        assert not tab.stop_button.isEnabled()

        tab._on_worker_finished()

        assert tab.stop_button.text() == "Cancel"
        assert tab.stop_button.isEnabled()

    def test_worker_finished_resets_progress_after_merging(self, tab):
        """Regression: a run that ended mid-phase still lands on a clean summary."""
        _add_ready_item(tab)
        tab._on_mine_clicked()
        tab._on_item_started(0)
        # Simulate the fetcher's final emit — last signal before the mining
        # pipeline short-circuits on a zero-unknown-word run.
        tab._on_item_progress(0, "Merging")
        assert "Merging" in tab.progress_widget.status_label.text()

        tab._on_queue_finished()
        tab._on_worker_finished()

        # Success end state: bar pinned at 100% with a run summary (marquee
        # recovered to determinate).
        assert tab.progress_widget.progress_bar.maximum() == 100
        assert tab.progress_widget.progress_bar.value() == 100
        assert tab.progress_widget.status_label.text().startswith("Complete")

    def test_worker_finished_recovers_from_cancel_without_queue_finished(self, tab):
        """Mid-fetch cancel skips ``queue_finished`` — ``finished`` must still clean up."""
        _add_ready_item(tab)
        tab._on_mine_clicked()
        tab._on_item_started(0)
        tab._on_item_progress(0, "Merging")
        tab._on_stop_all_clicked()
        # Note: no _on_queue_finished — worker.run() returned early on cancel.

        tab._on_worker_finished()

        assert tab.worker_thread is None
        assert tab._run_items == []
        assert tab.stop_button.text() == "Cancel"
        assert tab.stop_button.isEnabled()
        # Frozen, not zeroed: nothing had finished, so 0 is the truth here —
        # but the bar is determinate, not still sweeping as if work continued.
        assert tab.progress_widget.progress_bar.maximum() == 100
        assert tab.progress_widget.status_label.text() == "Cancelled"

    def test_worker_finished_completion_summary_current_run_only(self, tab):
        """The completion banner counts the current run, not accumulated rows."""
        # Prior completed run leaves rows in the queue.
        _add_ready_item(tab, "https://youtu.be/old1")
        _add_ready_item(tab, "https://youtu.be/old2")
        tab._on_mine_clicked()
        tab._on_item_started(0)
        tab._on_item_finished(0, MagicMock(cards_created=1), None, 1)
        tab._on_item_started(1)
        tab._on_item_finished(1, MagicMock(cards_created=1), None, 1)
        tab._on_queue_finished()
        tab._on_worker_finished()

        # New 1-item run.
        _add_ready_item(tab, "https://youtu.be/new")
        tab._on_mine_clicked()
        tab._on_item_started(0)
        tab._on_item_finished(0, MagicMock(cards_created=3), None, 1)
        tab._on_queue_finished()
        tab._on_worker_finished()

        assert tab.progress_widget.status_label.text() == "Complete — 1 succeeded"

    def test_worker_finished_demotes_stranded_processing_item(self, tab):
        """Cancel inside the fetch handler returns with no item_finished; the
        in-flight PROCESSING row must not stay stranded — it is demoted to
        READY (re-minable) and becomes removable."""
        item = _add_ready_item(tab)
        tab._on_mine_clicked()
        tab._on_item_started(0)
        assert item.status == YouTubeItemStatus.PROCESSING
        tab._on_stop_all_clicked()
        # Worker returned early inside the YouTubeFetchError handler: no
        # item_finished, no queue_finished — only QThread.finished fires.

        tab._on_worker_finished()

        assert item.status == YouTubeItemStatus.READY
        # Now removable (remove refuses only PROCESSING rows).
        tab._on_remove_clicked(item)
        assert item not in tab._queue.all_items()


class TestRemoveAndClear:
    """Remove button and Clear button manage queue contents."""

    def test_remove_item(self, tab):
        item = _add_ready_item(tab, "https://youtu.be/v1")
        _add_ready_item(tab, "https://youtu.be/v2")
        assert len(tab._queue.all_items()) == 2

        tab._on_remove_clicked(item)

        urls = [i.url for i in tab._queue.all_items()]
        assert urls == ["https://youtu.be/v2"]
        assert tab.list_widget.count() == 1
        assert item not in tab._row_widgets

    def test_clear_removes_non_processing(self, tab):
        _add_ready_item(tab, "https://youtu.be/v1")
        _add_ready_item(tab, "https://youtu.be/v2")

        tab._on_clear_clicked()

        assert tab._queue.all_items() == []
        assert tab.list_widget.count() == 0

    def test_clear_during_run_is_a_locked_no_op(self, tab):
        """D29-A: Mine freezes the list, so Clear leaves every row where it is."""
        item1 = _add_ready_item(tab, "https://youtu.be/v1")
        item2 = _add_ready_item(tab, "https://youtu.be/v2")
        tab._on_mine_clicked()
        tab._on_item_started(0)  # item1 -> PROCESSING

        tab._on_clear_clicked()

        assert tab._queue.all_items() == [item1, item2]
        assert tab.list_widget.count() == 2

    def test_remove_during_run_is_a_locked_no_op(self, tab):
        """D29-A: neither the GUI model nor the worker is touched mid-run.

        The worker iterates its constructor snapshot, so a mid-run removal only
        ever hid the row from the user while its cards were still created. The
        list is frozen instead.
        """
        _add_ready_item(tab, "https://youtu.be/v1")
        item2 = _add_ready_item(tab, "https://youtu.be/v2")
        tab._on_mine_clicked()
        tab._on_item_started(0)
        worker = tab.worker_thread

        tab._on_remove_clicked(item2)

        worker.try_skip_item.assert_not_called()
        assert item2 in tab._queue.all_items()

    def test_remove_refused_by_worker_claim_preserves_row(self, tab):
        """The claim race is still guarded for a removal that reaches _drop_item."""
        _add_ready_item(tab, "https://youtu.be/v1")
        item2 = _add_ready_item(tab, "https://youtu.be/v2")
        tab._on_mine_clicked()
        worker = tab.worker_thread
        worker.try_skip_item.return_value = False

        tab._drop_item(item2)

        assert item2 in tab._queue.all_items()
        assert tab.list_widget.count() == 2

    def test_clear_resets_progress_widget_when_idle(self, tab):
        """Regression: clicking Clear after a stuck-bar scenario clears the bar."""
        # Simulate the post-bug screenshot state: queue idle, bar stuck on "Merging".
        _add_ready_item(tab, "https://youtu.be/v1")
        tab.progress_widget.set_indeterminate()
        tab.progress_widget.set_status("Merging")
        assert tab.worker_thread is None

        tab._on_clear_clicked()

        assert tab.progress_widget.progress_bar.maximum() == 100
        assert tab.progress_widget.progress_bar.value() == 0
        assert tab.progress_widget.status_label.text() == "Ready"

    def test_clear_during_run_does_not_reset_progress(self, tab):
        """Clearing READY items mid-run must not wipe the live progress display."""
        _add_ready_item(tab, "https://youtu.be/v1")
        _add_ready_item(tab, "https://youtu.be/v2")
        tab._on_mine_clicked()
        tab._on_item_started(0)  # item1 -> PROCESSING
        # Live progress emit for the in-flight item.
        tab._on_item_progress(0, "Downloading video · 42%")
        assert "Downloading" in tab.progress_widget.status_label.text()

        tab._on_clear_clicked()

        # The live line survives — Clear did not wipe it.
        assert "Downloading" in tab.progress_widget.status_label.text()


class TestShutdown:
    """shutdown() cancels worker + cleans up probe workers."""

    def test_shutdown_with_active_worker(self, tab):
        _add_ready_item(tab)
        tab._on_mine_clicked()
        worker = tab.worker_thread

        tab.shutdown()

        worker.cancel.assert_called_once()  # type: ignore[union-attr]
        worker.wait.assert_called()  # type: ignore[union-attr]
        assert tab.worker_thread is None

    def test_shutdown_cleans_probe_workers(self, tab):
        tab._add_flow.add_urls(["https://youtu.be/v1"])
        tab._add_flow.add_urls(["https://youtu.be/v2"])

        probes = list(tab._add_flow._probe_workers)
        assert len(probes) == 2

        tab.shutdown()

        for p in probes:
            p.quit.assert_called()
            p.wait.assert_called()
        assert tab._add_flow._probe_workers == []

    def test_shutdown_with_nothing_active(self, tab):
        # Should not raise.
        tab.shutdown()


class TestIdxSnapshotBug:
    """Regression: removing a COMPLETED row mid-run must not shift the idx mapping."""

    def test_idx_resolution_survives_completed_item_removal_during_run(self, tab):
        """Removing a COMPLETED item mid-run must not shift idx mapping for surviving items."""
        # Add three items and probe them all to READY.
        item_a = _add_ready_item(tab, "https://youtu.be/v1", video_id="aaa")
        item_b = _add_ready_item(tab, "https://youtu.be/v2", video_id="bbb")
        item_c = _add_ready_item(tab, "https://youtu.be/v3", video_id="ccc")

        tab._on_mine_clicked()

        # Simulate item 0 (A) starting and finishing.
        tab._on_item_started(0)
        assert item_a.status == YouTubeItemStatus.PROCESSING
        tab._on_item_finished(0, MagicMock(cards_created=2), None, 1)
        assert item_a.status == YouTubeItemStatus.COMPLETED

        # The queue is frozen mid-run (D29-A), so the COMPLETED row stays put
        # and the snapshot the idx signals resolve against is unchanged.
        tab._on_remove_clicked(item_a)
        assert item_a in tab._queue.all_items()
        assert tab._run_items == [item_a, item_b, item_c]

        # Worker fires item_started(1) — must land on B, not C.
        tab._on_item_started(1)
        assert item_b.status == YouTubeItemStatus.PROCESSING, (
            "item_b should be PROCESSING after item_started(1); "
            "a live-queue lookup would have resolved to item_c instead"
        )
        assert item_c.status == YouTubeItemStatus.READY

        # Worker finishes item 1 — B becomes COMPLETED; C unchanged.
        tab._on_item_finished(1, MagicMock(cards_created=1), None, 1)
        assert item_b.status == YouTubeItemStatus.COMPLETED
        assert item_c.status == YouTubeItemStatus.READY

        # Worker fires item_started(2) — must land on C.
        tab._on_item_started(2)
        assert item_c.status == YouTubeItemStatus.PROCESSING

    def test_run_items_cleared_after_worker_finished(self, tab):
        """_run_items is reset to [] when the worker thread finishes."""
        _add_ready_item(tab, "https://youtu.be/v1")
        tab._on_mine_clicked()
        assert len(tab._run_items) == 1

        tab._on_worker_finished()
        assert tab._run_items == []

    def test_mining_total_uses_snapshot_not_live_queue(self, tab):
        """'Mining X of Y' total reflects the run snapshot even if items were removed."""
        item_a = _add_ready_item(tab, "https://youtu.be/v1", video_id="aaa")
        item_b = _add_ready_item(tab, "https://youtu.be/v2", video_id="bbb")
        _add_ready_item(tab, "https://youtu.be/v3", video_id="ccc")
        tab._on_mine_clicked()

        # Simulate A finishing and its row being removed.
        tab._on_item_started(0)
        tab._on_item_finished(0, MagicMock(cards_created=1), None, 1)
        tab._on_remove_clicked(item_a)

        # Now B starts — total should still be 3 (from snapshot), not 2 (live).
        tab._on_item_started(1)
        status_text = tab.progress_widget.status_label.text()
        assert "of 3" in status_text, f"Expected 'of 3' in status text but got: {status_text!r}"
        assert item_b.status == YouTubeItemStatus.PROCESSING


class TestUpdateConfig:
    """update_config rebuilds services but never mid-run."""

    def test_update_config_idle_drops_processor_to_none(self, tab, test_config):
        """update_config when idle drops processor to None (lazy-drop, OVH-014).

        No eager rebuild — _start_run will rebuild on the next Mine.
        The old processor must be fully closed (OVH-055, Issue #30).
        """
        old_processor = tab._processor
        new_cfg = replace(test_config, youtube_max_duration_s=999)
        new_fetcher = MagicMock(name="NewFetcher")
        with (
            patch("anki_miner.gui.widgets.youtube_tab.create_youtube_fetcher", return_value=new_fetcher),
            patch("anki_miner.gui.widgets.youtube_tab.create_episode_processor") as mock_create,
        ):
            tab.update_config(new_cfg)

        assert tab.config is new_cfg
        assert tab._fetcher is new_fetcher
        # Lazy-drop: processor is None; no eager rebuild on the config-refresh path.
        assert tab._processor is None
        mock_create.assert_not_called()
        # Old processor fully closed (dict sqlite + audio Session — OVH-055).
        old_processor.close.assert_called_once()
        # The add-flow controller adopts the same snapshot + fetcher, so
        # future probes classify against the updated limits.
        assert tab._add_flow._config is new_cfg
        assert tab._add_flow._fetcher is new_fetcher

    def test_update_config_busy_sets_dirty_flag(self, tab, test_config):
        """update_config while a worker runs sets _config_dirty; processor untouched (OVH-056)."""
        _add_ready_item(tab)
        tab._on_mine_clicked()
        worker = tab.worker_thread
        # Worker is a MagicMock; configure isRunning() to return True.
        worker.isRunning.return_value = True  # type: ignore[union-attr]
        original_processor = tab._processor

        new_cfg = replace(test_config, youtube_max_duration_s=999)
        new_fetcher = MagicMock(name="NewFetcher")
        new_processor = MagicMock(name="NewProcessor")
        with (
            patch("anki_miner.gui.widgets.youtube_tab.create_youtube_fetcher", return_value=new_fetcher),
            patch("anki_miner.gui.widgets.youtube_tab.create_episode_processor", return_value=new_processor),
        ):
            tab.update_config(new_cfg)

        # Fetcher always rebuilt; processor preserved (live worker is using it).
        assert tab._fetcher is new_fetcher
        assert tab._processor is original_processor
        # Dirty flag set so _on_worker_finished can reconcile.
        assert tab._config_dirty is True
        # The running processor must NOT have been touched.
        original_processor.close.assert_not_called()

    def test_worker_finished_reconciles_dirty_config(self, tab, test_config):
        """_on_worker_finished closes+nulls processor when _config_dirty (OVH-056)."""
        _add_ready_item(tab)
        tab._on_mine_clicked()
        worker = tab.worker_thread
        worker.isRunning.return_value = True
        original_processor = tab._processor

        # Simulate config arriving mid-run.
        new_cfg = replace(test_config, youtube_max_duration_s=999)
        with patch("anki_miner.gui.widgets.youtube_tab.create_youtube_fetcher", return_value=MagicMock()):
            tab.update_config(new_cfg)

        assert tab._config_dirty is True

        # Simulate run ending.
        worker.isRunning.return_value = False
        tab._on_worker_finished()

        # Processor closed + nulled; dirty flag cleared.
        original_processor.close.assert_called_once()
        assert tab._processor is None
        assert tab._config_dirty is False


# ---------------------------------------------------------------------------
# Playlist support (Issue #70)
# ---------------------------------------------------------------------------


def _resolve_playlist(tab, url: str, pl: PlaylistInfo) -> None:
    """Helper: simulate the resolve worker emitting ``playlist_resolved``."""
    tab._add_flow._on_playlist_resolved(
        url,
        classify_youtube_url(url),
        pl,
        tab._add_flow._playlist_generation,
        tab._add_flow._config.youtube_playlist_max,
    )


class TestPlaylistAdd:
    """Playlist-shaped URLs spawn a resolve worker instead of a single probe."""

    def test_playlist_url_spawns_resolve_worker_not_single_probe(self, tab):
        tab._add_flow.add_urls([PLAYLIST_URL])

        assert tab._playlist_resolve_worker_cls.call_count == 1
        assert tab._probe_worker_cls.call_count == 0
        # No row appears until the user confirms the expansion.
        assert tab._queue.all_items() == []
        # Resolve worker constructed with the configured cap and started.
        kwargs = tab._playlist_resolve_worker_cls.call_args.kwargs
        assert kwargs["limit"] == tab.config.youtube_playlist_max
        tab._add_flow._playlist_resolve_worker.start.assert_called_once()

    def test_mixed_url_spawns_resolve_worker(self, tab):
        tab._add_flow.add_urls([MIXED_URL])

        assert tab._playlist_resolve_worker_cls.call_count == 1
        assert tab._probe_worker_cls.call_count == 0

    def test_plain_video_url_unaffected(self, tab):
        """Plain video URLs keep the existing single-probe path."""
        tab._add_flow.add_urls(["https://www.youtube.com/watch?v=abcdefghijk"])

        assert tab._playlist_resolve_worker_cls.call_count == 0
        assert tab._probe_worker_cls.call_count == 1
        assert len(tab._queue.all_items()) == 1

    def test_resolve_error_logged_and_recovers(self, tab):
        tab._add_flow.add_urls([PLAYLIST_URL])

        resolver = tab._add_flow._playlist_resolve_worker
        resolver.playlist_error.connect.call_args.args[0]("yt-dlp exploded")
        tab._add_flow._on_playlist_resolve_finished()

        assert "yt-dlp exploded" in tab.log_widget.text_edit.toPlainText()
        assert tab._add_flow._playlist_resolve_worker is None
        assert tab._queue.all_items() == []

    def test_mixed_url_queues_its_video_when_the_playlist_cannot_be_read(self, tab):
        """A Watch Later or private list still leaves the one video the link names."""
        tab.url_edit.setPlainText(MIXED_URL)
        tab._on_mine_clicked()
        resolver = tab._add_flow._playlist_resolve_worker

        resolver.playlist_error.connect.call_args.args[0]("That URL is not a playlist")
        tab._add_flow._on_playlist_resolve_finished()

        assert [item.url for item in tab._queue.all_items()] == [MIXED_URL]
        # Probed as one video, as "Just this video" is.
        assert tab._probe_worker_cls.call_args.kwargs["single_video"] is True
        assert "That URL is not a playlist" in tab.log_widget.text_edit.toPlainText()
        assert tab._mine_pending is True

    def test_a_failed_resolve_after_clear_queues_nothing(self, tab):
        tab._add_flow.add_urls([MIXED_URL])
        resolver = tab._add_flow._playlist_resolve_worker
        tab._add_flow.invalidate_pending()

        resolver.playlist_error.connect.call_args.args[0]("timed out")

        assert tab._queue.all_items() == []

    def test_resolve_finished_calls_delete_later(self, tab):
        """Y7: the finished resolve QThread is released via deleteLater() (as
        the single-video path does), so handles don't accumulate per playlist."""
        tab._add_flow.add_urls([PLAYLIST_URL])
        worker = tab._add_flow._playlist_resolve_worker
        assert worker is not None

        tab._add_flow._on_playlist_resolve_finished()

        assert tab._add_flow._playlist_resolve_worker is None
        worker.deleteLater.assert_called_once()


class TestPlaylistResolved:
    """Resolved playlists expand (optionally via the choice dialog)."""

    def test_under_cap_pure_playlist_expands_without_dialog(self, tab):
        tab._add_flow.add_urls([PLAYLIST_URL])
        pl = _make_playlist_info(n=3)

        with patch("anki_miner.gui.widgets.youtube_playlist_flow.QMessageBox") as mock_box:
            _resolve_playlist(tab, PLAYLIST_URL, pl)

        assert not mock_box.called
        assert not mock_box.method_calls

        items = tab._queue.all_items()
        assert len(items) == 3
        for item, entry in zip(items, pl.entries, strict=True):
            assert item.status == YouTubeItemStatus.PROBING
            assert item.video_id == entry.video_id
            assert item.display_title == entry.title
            assert item.url == entry.url
        # Sequential probe worker started with the entry URLs in order.
        args = tab._playlist_probe_worker_cls.call_args.args
        assert args[1] == [e.url for e in pl.entries]
        tab._add_flow._playlist_probe_worker.start.assert_called_once()

    def test_over_cap_truncates_and_passes_over_cap_flag(self, tab):
        # The add flow reads its own frozen snapshot — override it there.
        tab._add_flow._config = replace(tab._add_flow._config, youtube_playlist_max=3)
        tab._add_flow.add_urls([PLAYLIST_URL])
        pl = _make_playlist_info(n=4)  # fetcher returns cap+1 untruncated

        with patch.object(tab._add_flow, "_ask_playlist_choice", return_value="playlist") as ask:
            _resolve_playlist(tab, PLAYLIST_URL, pl)

        ask.assert_called_once()
        _, _, cap, over_cap = ask.call_args.args
        assert cap == 3
        assert over_cap is True
        # Rows truncated to the cap, in playlist order.
        items = tab._queue.all_items()
        assert [i.video_id for i in items] == [e.video_id for e in pl.entries[:3]]

    def test_resolve_uses_cap_captured_when_request_started(self, tab):
        resolve_config = replace(tab._add_flow._config, youtube_playlist_max=3)
        tab._add_flow.update_config(resolve_config, MagicMock(name="ResolveFetcher"))
        tab._add_flow.add_urls([PLAYLIST_URL])
        resolved_callback = tab._add_flow._playlist_resolve_worker.playlist_resolved.connect.call_args.args[0]

        live_config = replace(resolve_config, youtube_playlist_max=100)
        tab._add_flow.update_config(live_config, MagicMock(name="LiveFetcher"))
        pl = _make_playlist_info(n=4, total_count=500)

        with patch.object(tab._add_flow, "_ask_playlist_choice", return_value="playlist") as ask:
            resolved_callback(pl)

        assert ask.call_args.args[2:] == (3, True)
        assert [item.video_id for item in tab._queue.all_items()] == [entry.video_id for entry in pl.entries[:3]]

    def test_over_cap_by_total_count_only(self, tab):
        """total_count > cap flags over-cap even when fewer entries survived parsing."""
        # The add flow reads its own frozen snapshot — override it there.
        tab._add_flow._config = replace(tab._add_flow._config, youtube_playlist_max=3)
        tab._add_flow.add_urls([PLAYLIST_URL])
        pl = _make_playlist_info(n=2, total_count=50)

        with patch.object(tab._add_flow, "_ask_playlist_choice", return_value="cancel") as ask:
            _resolve_playlist(tab, PLAYLIST_URL, pl)

        assert ask.call_args.args[3] is True  # over_cap

    def test_over_cap_cancel_creates_zero_rows(self, tab):
        # The add flow reads its own frozen snapshot — override it there.
        tab._add_flow._config = replace(tab._add_flow._config, youtube_playlist_max=3)
        tab._add_flow.add_urls([PLAYLIST_URL])

        with patch.object(tab._add_flow, "_ask_playlist_choice", return_value="cancel"):
            _resolve_playlist(tab, PLAYLIST_URL, _make_playlist_info(n=4))

        assert tab._queue.all_items() == []
        assert tab._playlist_probe_worker_cls.call_count == 0

    def test_mixed_url_single_choice_uses_single_path(self, tab):
        tab._add_flow.add_urls([MIXED_URL])

        with patch.object(tab._add_flow, "_ask_playlist_choice", return_value="single"):
            _resolve_playlist(tab, MIXED_URL, _make_playlist_info(n=3))

        items = tab._queue.all_items()
        assert len(items) == 1
        assert items[0].url == MIXED_URL
        assert tab._probe_worker_cls.call_count == 1
        assert tab._playlist_probe_worker_cls.call_count == 0

    def test_mixed_url_playlist_choice_expands(self, tab):
        tab._add_flow.add_urls([MIXED_URL])

        with patch.object(tab._add_flow, "_ask_playlist_choice", return_value="playlist"):
            _resolve_playlist(tab, MIXED_URL, _make_playlist_info(n=3))

        assert len(tab._queue.all_items()) == 3
        assert tab._playlist_probe_worker_cls.call_count == 1

    def test_mixed_url_cancel_choice_does_nothing(self, tab):
        tab._add_flow.add_urls([MIXED_URL])

        with patch.object(tab._add_flow, "_ask_playlist_choice", return_value="cancel"):
            _resolve_playlist(tab, MIXED_URL, _make_playlist_info(n=3))

        assert tab._queue.all_items() == []
        assert tab._probe_worker_cls.call_count == 0
        assert tab._playlist_probe_worker_cls.call_count == 0

    def test_late_resolve_after_clear_ignored(self, tab):
        tab._add_flow.add_urls([PLAYLIST_URL])
        stale_generation = tab._add_flow._playlist_generation

        tab._on_clear_clicked()  # bumps the generation

        with patch.object(tab._add_flow, "_ask_playlist_choice") as ask:
            tab._add_flow._on_playlist_resolved(
                PLAYLIST_URL,
                classify_youtube_url(PLAYLIST_URL),
                _make_playlist_info(n=3),
                stale_generation,
                tab._add_flow._config.youtube_playlist_max,
            )

        ask.assert_not_called()
        assert tab._queue.all_items() == []


class TestPlaylistDedupe:
    """Expansion skips videos already queued and within-batch duplicates."""

    def test_dedupe_against_existing_queue(self, tab):
        pl = _make_playlist_info(n=3)
        # Existing READY item shares a video_id with the first playlist entry.
        _add_ready_item(tab, "https://youtu.be/preexisting", video_id=pl.entries[0].video_id)

        tab._add_flow.add_urls([PLAYLIST_URL])
        _resolve_playlist(tab, PLAYLIST_URL, pl)

        new_items = tab._queue.all_items()[1:]
        assert [i.video_id for i in new_items] == [pl.entries[1].video_id, pl.entries[2].video_id]
        assert "Skipped 1 already in the queue." in tab.log_widget.text_edit.toPlainText()

    @pytest.mark.parametrize(
        ("unavailable", "line"),
        [
            (0, "Added 2 videos from playlist 'My Playlist'."),
            (1, "Added 2 videos from playlist 'My Playlist'. 1 is private or deleted."),
            (3, "Added 2 videos from playlist 'My Playlist'. 3 are private or deleted."),
        ],
    )
    def test_the_log_counts_private_and_deleted_videos(self, tab, unavailable, line):
        tab._add_flow.add_urls([PLAYLIST_URL])
        _resolve_playlist(tab, PLAYLIST_URL, replace(_make_playlist_info(n=2), unavailable_count=unavailable))

        assert tab.log_widget.text_edit.toPlainText().rstrip().endswith(line)

    def test_dedupe_within_batch(self, tab):
        entry = _make_playlist_entry(video_id="vid00000000", title="Dup")
        other = _make_playlist_entry(video_id="vid00000001", title="Other")
        pl = PlaylistInfo(playlist_id="PLabcdefghijkl", title="P", entries=(entry, entry, other), total_count=None)

        tab._add_flow.add_urls([PLAYLIST_URL])
        _resolve_playlist(tab, PLAYLIST_URL, pl)

        assert [i.video_id for i in tab._queue.all_items()] == ["vid00000000", "vid00000001"]

    def test_bare_id_single_add_deduped_by_playlist_expansion(self, tab):
        """OVH-036: a still-PROBING bare-id single add must be recognised by the
        playlist dedup so the same video isn't fetched twice.

        Before the fix, ``item.url`` was the raw bare id (e.g. ``"dQw4w9WgXcQ"``);
        ``classify_youtube_url("dQw4w9WgXcQ")`` → host not YouTube → video_id None,
        so ``existing_ids.discard(None)`` silently dropped it and a playlist
        containing that id added a duplicate row.  After the fix, bare ids are
        normalised to ``https://www.youtube.com/watch?v=<id>`` at enqueue time so
        the item URL always classifies and the dedup fires.
        """
        # Add as a bare id — it must land in PROBING state (no probe done yet)
        # so video_id is None on the item (normal probe-not-complete state).
        bare_id = "dQw4w9WgXcQ"
        tab._add_flow.add_urls([bare_id])
        bare_item = tab._queue.all_items()[-1]
        # Still probing: video_id not yet populated by a probe result.
        assert bare_item.video_id is None
        assert bare_item.status == YouTubeItemStatus.PROBING

        # Expand a playlist that contains the same video id.
        pl = PlaylistInfo(
            playlist_id="PLtest",
            title="P",
            entries=(_make_playlist_entry(video_id=bare_id),),
            total_count=None,
        )
        tab._add_flow.add_urls([PLAYLIST_URL])
        _resolve_playlist(tab, PLAYLIST_URL, pl)

        # The bare-id item should survive; the playlist duplicate must be skipped.
        items = tab._queue.all_items()
        assert len(items) == 1, "Duplicate playlist entry must have been deduped"
        assert "Skipped 1 already in the queue." in tab.log_widget.text_edit.toPlainText()

    def test_all_duplicates_skips_probe_worker(self, tab):
        pl = _make_playlist_info(n=2)
        for entry in pl.entries:
            _add_ready_item(tab, f"https://youtu.be/{entry.video_id}", video_id=entry.video_id)

        tab._add_flow.add_urls([PLAYLIST_URL])
        _resolve_playlist(tab, PLAYLIST_URL, pl)

        assert len(tab._queue.all_items()) == 2  # only the pre-existing items
        assert tab._playlist_probe_worker_cls.call_count == 0
        assert tab._add_flow._playlist_probe_worker is None


class TestPlaylistEntryProbes:
    """Per-entry probe signals reuse the single-video classification path."""

    def _expand(self, tab, n: int = 3):
        tab._add_flow.add_urls([PLAYLIST_URL])
        pl = _make_playlist_info(n=n)
        _resolve_playlist(tab, PLAYLIST_URL, pl)
        tab._add_flow._on_playlist_resolve_finished()
        return tab._queue.all_items()

    def test_entry_probed_marks_ready_via_classification(self, tab):
        items = self._expand(tab)

        info = _make_video_info(video_id=items[0].video_id or "vid00000000")
        tab._add_flow._on_playlist_entry_probed(0, info)

        assert items[0].status == YouTubeItemStatus.READY
        assert items[0].video_info is info
        assert items[0].resolved_sub_mode == "manual_only"
        assert tab.mine_button.isEnabled()

    def test_entry_probed_no_ja_subs_transcribes_under_auto(self, tab):
        """Auto is the default source, so a caption-less entry is still mineable."""
        items = self._expand(tab)

        info = _make_video_info(has_manual_ja_subs=False, has_auto_ja_subs=False)
        tab._add_flow._on_playlist_entry_probed(1, info)

        assert items[1].status == YouTubeItemStatus.READY
        assert items[1].resolved_sub_mode == "transcribe"

    def test_entry_probed_no_ja_subs_marks_probe_error_under_captions_only(self, tab):
        items = self._expand(tab)
        tab._add_flow.set_subtitle_source("captions")

        info = _make_video_info(has_manual_ja_subs=False, has_auto_ja_subs=False)
        tab._add_flow._on_playlist_entry_probed(1, info)

        assert items[1].status == YouTubeItemStatus.PROBE_ERROR
        assert "subtitles" in (items[1].error_message or "").lower()

    def test_entry_failed_marks_probe_error_with_message(self, tab):
        items = self._expand(tab)

        tab._add_flow._on_playlist_entry_failed(2, "yt-dlp exploded")

        assert items[2].status == YouTubeItemStatus.PROBE_ERROR
        assert items[2].error_message == "yt-dlp exploded"
        assert f"Cannot mine {items[2].url}: yt-dlp exploded" in tab.log_widget.text_edit.toPlainText()

    def test_removed_row_mid_probe_skipped(self, tab):
        items = self._expand(tab)
        removed = items[0]
        tab._on_remove_clicked(removed)

        # Late signal for the removed row: no crash, no status mutation.
        tab._add_flow._on_playlist_entry_probed(0, _make_video_info())
        assert removed.status == YouTubeItemStatus.PROBING
        assert removed.video_info is None

        # Mapping unaffected for surviving rows.
        tab._add_flow._on_playlist_entry_probed(1, _make_video_info())
        assert items[1].status == YouTubeItemStatus.READY

    def test_probe_finished_clears_state(self, tab):
        self._expand(tab)
        assert tab._add_flow._playlist_probe_worker is not None
        assert tab._add_flow._playlist_probe_items != []

        tab._add_flow._on_playlist_probe_finished()

        assert tab._add_flow._playlist_probe_worker is None
        assert tab._add_flow._playlist_probe_items == []

    def test_probe_finished_calls_delete_later(self, tab):
        """Y7: the finished playlist-probe QThread is released via deleteLater()
        (as the single-video path does), so handles don't accumulate."""
        self._expand(tab)
        worker = tab._add_flow._playlist_probe_worker
        assert worker is not None

        tab._add_flow._on_playlist_probe_finished()

        assert tab._add_flow._playlist_probe_worker is None
        worker.deleteLater.assert_called_once()


class TestPlaylistClearAndShutdown:
    """Clear cancels the playlist probe; shutdown waits on both workers."""

    def test_clear_cancels_playlist_probe_worker(self, tab):
        tab._add_flow.add_urls([PLAYLIST_URL])
        _resolve_playlist(tab, PLAYLIST_URL, _make_playlist_info(n=2))
        worker = tab._add_flow._playlist_probe_worker
        assert worker is not None

        tab._on_clear_clicked()

        worker.cancel.assert_called_once()
        worker.wait.assert_not_called()  # never block the GUI thread
        assert tab._queue.all_items() == []

    def test_shutdown_cancels_and_waits_playlist_workers(self, tab):
        tab._add_flow.add_urls([PLAYLIST_URL])
        resolve_worker = tab._add_flow._playlist_resolve_worker
        # Start the probe worker directly so both are simultaneously active.
        tab._add_flow._expand_playlist(list(_make_playlist_info(n=2).entries), "P")
        probe_worker = tab._add_flow._playlist_probe_worker
        assert resolve_worker is not None and probe_worker is not None

        tab.shutdown()

        probe_worker.cancel.assert_called_once()
        probe_worker.quit.assert_called_once()
        probe_worker.wait.assert_called_once()
        resolve_worker.quit.assert_called_once()
        resolve_worker.wait.assert_called_once()
        assert tab._add_flow._playlist_probe_worker is None
        assert tab._add_flow._playlist_resolve_worker is None
        assert tab._add_flow._playlist_probe_items == []


class TestAskPlaylistChoice:
    """Dialog wording/buttons for the three resolved-playlist shapes."""

    def test_pure_playlist_under_cap_returns_playlist_without_messagebox(self, tab):
        pl = _make_playlist_info(n=3)
        with patch("anki_miner.gui.widgets.youtube_playlist_flow.QMessageBox") as mock_box:
            choice = tab._add_flow._ask_playlist_choice(classify_youtube_url(PLAYLIST_URL), pl, 100, False)
        assert choice == "playlist"
        assert not mock_box.called

    def test_pure_playlist_over_cap_offers_add_first_cap(self, tab):
        pl = _make_playlist_info(n=4, total_count=50)
        with patch("anki_miner.gui.widgets.youtube_playlist_flow.QMessageBox") as mock_box:
            instance = mock_box.return_value
            playlist_button = MagicMock(name="PlaylistButton")
            instance.addButton.return_value = playlist_button
            instance.clickedButton.return_value = playlist_button

            choice = tab._add_flow._ask_playlist_choice(classify_youtube_url(PLAYLIST_URL), pl, 3, True)

        assert choice == "playlist"
        labels = [c.args[0] for c in instance.addButton.call_args_list if isinstance(c.args[0], str)]
        assert labels == ["Add first 3"]
        assert "has 50 videos" in instance.setText.call_args.args[0]

    def test_mixed_under_cap_offers_add_all(self, tab):
        pl = _make_playlist_info(n=3)
        with patch("anki_miner.gui.widgets.youtube_playlist_flow.QMessageBox") as mock_box:
            instance = mock_box.return_value
            buttons = [MagicMock(name="SingleButton"), MagicMock(name="PlaylistButton")]
            instance.addButton.side_effect = buttons + [MagicMock(name="CancelButton")]
            instance.clickedButton.return_value = buttons[0]

            choice = tab._add_flow._ask_playlist_choice(classify_youtube_url(MIXED_URL), pl, 100, False)

        assert choice == "single"
        labels = [c.args[0] for c in instance.addButton.call_args_list if isinstance(c.args[0], str)]
        assert labels == ["Just this video", "Add all 3"]
        assert "is part of the playlist 'My Playlist' (3 videos)" in instance.setText.call_args.args[0]

    def test_mixed_over_cap_unknown_total_uses_more_than_cap(self, tab):
        pl = _make_playlist_info(n=4, total_count=None)
        with patch("anki_miner.gui.widgets.youtube_playlist_flow.QMessageBox") as mock_box:
            instance = mock_box.return_value
            instance.clickedButton.return_value = MagicMock(name="Unmatched")

            choice = tab._add_flow._ask_playlist_choice(classify_youtube_url(MIXED_URL), pl, 3, True)

        assert choice == "cancel"
        labels = [c.args[0] for c in instance.addButton.call_args_list if isinstance(c.args[0], str)]
        assert labels == ["Just this video", "Add first 3 of more than 3"]


# ---------------------------------------------------------------------------
# OVH-055 — on-rebuild discard uses close(), not release_dictionary_resources
# ---------------------------------------------------------------------------


class TestUpdateConfigClosesDiscardedProcessor:
    """OVH-055: when update_config rebuilds the processor, the discarded old
    processor must be fully closed (close(), not just release_dictionary_resources())
    so its expression-audio requests.Session is released in addition to dict handles."""

    def test_update_config_calls_close_on_discarded_processor(self, tab, test_config):
        """On idle rebuild, the old processor receives close(), not release_dictionary_resources."""
        old_processor = tab._processor  # MagicMock set by fixture

        new_cfg = replace(test_config, youtube_max_duration_s=999)
        new_processor = MagicMock(name="NewProcessor")
        with (
            patch("anki_miner.gui.widgets.youtube_tab.create_youtube_fetcher", return_value=MagicMock()),
            patch("anki_miner.gui.widgets.youtube_tab.create_episode_processor", return_value=new_processor),
        ):
            tab.update_config(new_cfg)

        old_processor.close.assert_called_once()
        old_processor.release_dictionary_resources.assert_not_called()

    def test_update_config_skips_close_when_processor_is_none(self, tab, test_config):
        """If no processor yet (startup-deferred), update_config must not raise."""
        tab._processor = None
        new_cfg = replace(test_config, youtube_max_duration_s=999)
        with (
            patch("anki_miner.gui.widgets.youtube_tab.create_youtube_fetcher", return_value=MagicMock()),
            patch("anki_miner.gui.widgets.youtube_tab.create_episode_processor", return_value=MagicMock()),
        ):
            tab.update_config(new_cfg)  # must not raise


class TestSubtitleSourceSweep:
    """Flipping the picker re-decides rows that were already probed.

    Probes run at Add time and the picker is a run-time control, so a row
    refused for having no captions must be able to recover without another
    network round trip. The reject path already stored its VideoInfo, which is
    what makes the sweep offline.
    """

    def _refused_item(self, tab, url: str = "https://youtu.be/nosubs"):
        """A caption-less row probed while the source was Captions only."""
        tab._add_flow.set_subtitle_source("captions")
        item = tab._queue.add(url)
        tab._render_new_item(item)
        tab._add_flow._on_probe_done(item, _make_video_info(has_manual_ja_subs=False, has_auto_ja_subs=False))
        return item

    def test_switching_to_transcribe_promotes_a_refused_row(self, tab):
        item = self._refused_item(tab)
        assert item.status == YouTubeItemStatus.PROBE_ERROR

        tab._add_flow.set_subtitle_source("transcribe")

        assert item.status == YouTubeItemStatus.READY
        assert item.resolved_sub_mode == "transcribe"
        assert item.video_id == item.video_info.video_id
        assert item.error_message is None

    def test_switching_back_to_captions_refuses_it_again(self, tab):
        item = self._refused_item(tab)
        tab._add_flow.set_subtitle_source("transcribe")
        assert item.status == YouTubeItemStatus.READY
        assert item.resolved_sub_mode == "transcribe"

        tab._add_flow.set_subtitle_source("captions")

        assert item.status == YouTubeItemStatus.PROBE_ERROR
        assert item.resolved_sub_mode is None
        assert item.error_message == "No Japanese subtitles available for this video."

    def test_a_captioned_row_switches_route_without_re_probing(self, tab):
        item = _add_ready_item(tab, "https://youtu.be/manual")
        assert item.resolved_sub_mode == "manual_only"

        tab._add_flow.set_subtitle_source("transcribe")

        assert item.status == YouTubeItemStatus.READY
        assert item.resolved_sub_mode == "transcribe"

    def test_the_sweep_leaves_unprobed_and_finished_rows_alone(self, tab):
        pending = tab._queue.add("https://youtu.be/pending")
        tab._render_new_item(pending)
        done = self._refused_item(tab, "https://youtu.be/done")
        done.status = YouTubeItemStatus.COMPLETED

        tab._add_flow.set_subtitle_source("transcribe")

        assert pending.status == YouTubeItemStatus.PENDING
        assert done.status == YouTubeItemStatus.COMPLETED

    def test_a_hard_gate_survives_the_sweep(self, tab):
        tab._add_flow.set_subtitle_source("captions")
        item = tab._queue.add("https://youtu.be/live")
        tab._render_new_item(item)
        tab._add_flow._on_probe_done(item, _make_video_info(is_live=True))

        tab._add_flow.set_subtitle_source("transcribe")

        assert item.status == YouTubeItemStatus.PROBE_ERROR
        assert item.error_message == "Live streams are not supported."

    def test_an_unchanged_verdict_is_logged_once(self, tab):
        """A picker flip that reaches the same refusal is not a new failure."""
        tab._add_flow.set_subtitle_source("captions")
        item = tab._queue.add("https://youtu.be/live")
        tab._render_new_item(item)
        tab._add_flow._on_probe_done(item, _make_video_info(is_live=True))

        tab._add_flow.set_subtitle_source("transcribe")
        tab._add_flow.set_subtitle_source("auto")

        assert tab.log_widget.text_edit.toPlainText().count("Live streams are not supported.") == 1

    def test_a_new_refusal_after_a_flip_is_logged(self, tab):
        item = self._refused_item(tab)
        tab._add_flow.set_subtitle_source("transcribe")

        tab._add_flow.set_subtitle_source("captions")

        text = tab.log_widget.text_edit.toPlainText()
        assert text.count(f"Cannot mine {item.url}: No Japanese subtitles available for this video.") == 2

    def test_a_failed_probe_is_not_resurrected(self, tab):
        """No VideoInfo means yt-dlp itself failed; ASR cannot fix that."""
        tab._add_flow.set_subtitle_source("captions")
        item = tab._queue.add("https://youtu.be/broken")
        tab._render_new_item(item)
        tab._add_flow._on_probe_error(item, "Probe failed: network unreachable")

        tab._add_flow.set_subtitle_source("transcribe")

        assert item.status == YouTubeItemStatus.PROBE_ERROR
        assert item.error_message == "Probe failed: network unreachable"

    def test_the_sweep_is_refused_while_a_run_is_active(self, tab):
        """The worker thread reads resolved_sub_mode off unclaimed READY rows."""
        item = self._refused_item(tab)
        tab.worker_thread = object()

        tab._add_flow.set_subtitle_source("transcribe")

        assert item.status == YouTubeItemStatus.PROBE_ERROR

    def test_a_new_probe_honours_the_current_source(self, tab):
        tab._add_flow.set_subtitle_source("transcribe")
        item = _add_ready_item(tab, "https://youtu.be/later")
        assert item.resolved_sub_mode == "transcribe"

    def test_retry_mines_a_failed_row_under_the_current_source(self, tab):
        """A picker change reaches a mining failure the moment it is retried."""
        item = _add_ready_item(tab, "https://youtu.be/failed", has_manual_ja_subs=False, has_auto_ja_subs=True)
        assert item.resolved_sub_mode == "auto_only"
        item.status = YouTubeItemStatus.ERROR
        item.error_message = "caption alignment failed"
        tab.subtitle_source_combo.setCurrentIndex(tab.subtitle_source_combo.findData("transcribe"))
        tab._list_items[item].setSelected(True)

        with patch("anki_miner.gui.widgets.youtube_tab.usable_model_installed", return_value=True):
            tab._on_retry_selected()

        assert tab._queue_worker_cls.call_count == 1
        assert [i.resolved_sub_mode for i in tab._queue_worker_cls.call_args.kwargs["items"]] == ["transcribe"]


class TestPerRunSubtitleControls:
    """The subtitle picker: session-only, read on the GUI thread."""

    def test_defaults(self, tab):
        assert tab.subtitle_source_combo.currentData() == "auto"

    def test_every_source_is_offered(self, tab):
        data = [tab.subtitle_source_combo.itemData(i) for i in range(tab.subtitle_source_combo.count())]
        assert data == ["auto", "transcribe", "captions"]

    def test_picker_change_reaches_the_add_flow(self, tab):
        tab.subtitle_source_combo.setCurrentIndex(tab.subtitle_source_combo.findData("transcribe"))
        assert tab._add_flow._subtitle_source == "transcribe"

    def test_align_defaults_off_at_the_worker(self, tab):
        queue_cls = tab._queue_worker_cls
        _add_ready_item(tab, "https://youtu.be/v1")

        tab._on_mine_clicked()

        assert queue_cls.call_args.kwargs["align_captions"] is False

    def test_controls_are_frozen_during_a_run(self, tab):
        _add_ready_item(tab, "https://youtu.be/v1")
        tab._on_mine_clicked()

        assert tab.subtitle_source_combo.isEnabled() is False

    def test_controls_are_live_again_when_the_run_ends(self, tab):
        _add_ready_item(tab, "https://youtu.be/v1")
        tab._on_mine_clicked()
        tab.worker_thread = None
        tab._recompute_buttons()

        assert tab.subtitle_source_combo.isEnabled() is True


class TestTranscriptionPreflight:
    """A run that needs local transcription is refused before any download."""

    _GATE = "anki_miner.gui.widgets.youtube_tab.usable_model_installed"

    def _transcribe_row(self, tab):
        tab._add_flow.set_subtitle_source("transcribe")
        return _add_ready_item(tab, "https://youtu.be/v1")

    def test_mine_refuses_a_transcription_run_with_no_model(self, tab):
        self._transcribe_row(tab)

        with patch(self._GATE, return_value=False):
            tab._on_mine_clicked()

        issue = tab.issue_banner().current_issue()
        assert issue is not None
        assert "not installed" in issue.summary
        assert tab._queue_worker_cls.call_count == 0

    def test_the_refusal_offers_the_settings_route(self, tab):
        self._transcribe_row(tab)

        with patch(self._GATE, return_value=False):
            tab._on_mine_clicked()

        issue = tab.issue_banner().current_issue()
        assert issue.action_id == "settings.subtitles"
        assert issue.action_text

    def test_mine_runs_when_the_model_is_installed(self, tab):
        self._transcribe_row(tab)

        with patch(self._GATE, return_value=True):
            tab._on_mine_clicked()

        assert tab._queue_worker_cls.call_count == 1
        assert tab.issue_banner().current_issue() is None

    def test_a_caption_run_is_never_gated_on_a_model(self, tab):
        """Captions need no ASR, so a missing model must not block them."""
        _add_ready_item(tab, "https://youtu.be/v1")

        with patch(self._GATE, return_value=False):
            tab._on_mine_clicked()

        assert tab._queue_worker_cls.call_count == 1

    def test_only_the_rows_this_run_mines_are_gated(self, tab):
        """A finished or failed transcribed row does not gate a caption run."""
        done = self._transcribe_row(tab)
        done.status = YouTubeItemStatus.COMPLETED
        failed = _add_ready_item(tab, "https://youtu.be/v2")
        failed.status = YouTubeItemStatus.ERROR
        tab._add_flow.set_subtitle_source("auto")
        ready = _add_ready_item(tab, "https://youtu.be/v3")
        failed.resolved_sub_mode = "transcribe"
        assert ready.resolved_sub_mode == "manual_only"

        with patch(self._GATE, return_value=False):
            tab._start_run()

        assert tab._queue_worker_cls.call_count == 1
        assert tab._queue_worker_cls.call_args.kwargs["items"] == [ready]
        assert tab.issue_banner().current_issue() is None

    def test_a_stale_refusal_is_cleared_on_the_next_run(self, tab):
        self._transcribe_row(tab)
        with patch(self._GATE, return_value=False):
            tab._on_mine_clicked()
        assert tab.issue_banner().current_issue() is not None

        with patch(self._GATE, return_value=True):
            tab._on_mine_clicked()

        assert tab.issue_banner().current_issue() is None


class TestYtdlpPreflight:
    """Video -> YouTube refuses a run it cannot make, and offers the fix."""

    def test_first_show_probes_and_banners_a_missing_ytdlp(self, tab, qtbot) -> None:
        with patch.object(YouTubeTab, "_compute_ytdlp_available", staticmethod(lambda config: False)):
            tab.show()
            qtbot.waitUntil(lambda: tab.issue_banner().current_issue() is not None, timeout=3000)
        assert tab.issue_banner().current_issue().action_id == YTDLP_DOWNLOAD_ACTION

    def test_the_banner_action_asks_the_window_for_a_download(self, tab, qtbot) -> None:
        tab._apply_probe_result(False)
        with qtbot.waitSignal(tab.ytdlp_download_requested, timeout=1000):
            tab.issue_banner().action_button.click()

    def test_mine_refuses_a_run_with_no_ytdlp(self, tab) -> None:
        _add_ready_item(tab, "https://youtu.be/v1")
        tab._apply_probe_result(False)

        tab._on_mine_clicked()

        assert tab._queue_worker_cls.call_count == 0
        assert tab.issue_banner().current_issue().action_id == YTDLP_DOWNLOAD_ACTION

    def test_mine_runs_when_yt_dlp_is_there(self, tab) -> None:
        _add_ready_item(tab, "https://youtu.be/v1")
        tab._apply_probe_result(True)

        tab._on_mine_clicked()

        assert tab._queue_worker_cls.call_count == 1

    def test_an_unprobed_tab_still_runs(self, tab) -> None:
        """Every existing caller builds the tab without showing it."""
        _add_ready_item(tab, "https://youtu.be/v1")

        tab._on_mine_clicked()

        assert tab._queue_worker_cls.call_count == 1


# ---------------------------------------------------------------------------
# Batch add: a pasted list of links
# ---------------------------------------------------------------------------


class TestSplitUrlLines:
    def test_blank_lines_skipped_and_order_kept(self):
        text = "  https://youtu.be/aaaaaaaaaaa \n\n dQw4w9WgXcQ\n--update-to=evil/fork@tag\nhttps://[\n"

        accepted, rejected = split_url_lines(text)

        assert accepted == ["https://youtu.be/aaaaaaaaaaa", "dQw4w9WgXcQ"]
        assert rejected == ["--update-to=evil/fork@tag", "https://["]


class TestAddUrls:
    def test_duplicates_in_batch_and_queue_are_skipped(self, tab):
        tab._add_flow.add_urls(["https://youtu.be/aaaaaaaaaaa"])
        tab._add_flow.add_urls(
            [
                "https://www.youtube.com/watch?v=aaaaaaaaaaa",  # same id as the queued row
                "https://youtu.be/bbbbbbbbbbb",
                "bbbbbbbbbbb",  # same id again, bare
            ]
        )

        assert [i.url for i in tab._queue.all_items()] == [
            "https://youtu.be/aaaaaaaaaaa",
            "https://youtu.be/bbbbbbbbbbb",
        ]
        assert "Skipped 2 already in the queue." in tab.log_widget.text_edit.toPlainText()

    def test_probe_count_is_capped(self, tab):
        tab._add_flow.add_urls([f"https://youtu.be/v{i:010d}" for i in range(6)])

        assert tab._probe_worker_cls.call_count == 4
        assert len(tab._add_flow._probe_backlog) == 2
        assert all(i.status is YouTubeItemStatus.PROBING for i in tab._queue.all_items())
        assert tab._add_flow.is_busy

        tab._add_flow._on_probe_finished(tab._add_flow._probe_workers[0])

        assert tab._probe_worker_cls.call_count == 5

    def test_backlogged_row_removed_from_queue_is_not_probed(self, tab):
        tab._add_flow.add_urls([f"https://youtu.be/v{i:010d}" for i in range(5)])
        tab._drop_item(tab._queue.all_items()[-1])

        tab._add_flow._on_probe_finished(tab._add_flow._probe_workers[0])

        assert tab._probe_worker_cls.call_count == 4
        assert not tab._add_flow._probe_backlog

    def test_playlists_resolve_one_after_another(self, tab):
        tab._add_flow.add_urls([PLAYLIST_URL, PLAYLIST_URL_2])
        assert tab._playlist_resolve_worker_cls.call_count == 1
        assert tab._add_flow.is_busy

        _resolve_playlist(tab, PLAYLIST_URL, _make_playlist_info(n=2))
        tab._add_flow._on_playlist_resolve_finished()
        assert tab._playlist_resolve_worker_cls.call_count == 1  # entries still probing

        tab._add_flow._on_playlist_probe_finished()

        assert tab._playlist_resolve_worker_cls.call_count == 2
        assert tab._playlist_resolve_worker_cls.call_args.args[1] == PLAYLIST_URL_2

    def test_busy_while_the_choice_dialog_is_open(self, tab):
        """The dialog's nested event loop can deliver the resolve worker's finished."""
        tab._add_flow.add_urls([MIXED_URL])
        seen: list[bool] = []

        def choose(*_args):
            tab._add_flow._on_playlist_resolve_finished()
            seen.append(tab._add_flow.is_busy)
            return "cancel"

        with patch.object(tab._add_flow, "_ask_playlist_choice", side_effect=choose):
            _resolve_playlist(tab, MIXED_URL, _make_playlist_info(n=2))

        assert seen == [True]
        assert not tab._add_flow.is_busy

    def test_clear_drops_both_backlogs(self, tab):
        videos = [f"https://youtu.be/v{i:010d}" for i in range(5)]
        tab._add_flow.add_urls([*videos, PLAYLIST_URL, PLAYLIST_URL_2])

        tab._on_clear_clicked()

        assert not tab._add_flow._probe_backlog
        assert not tab._add_flow._playlist_backlog


# ---------------------------------------------------------------------------
# Other sites: a pasted link that probes as a playlist, Share text
# ---------------------------------------------------------------------------

BILI_URL = "https://www.bilibili.com/video/BV1bK411W797"
# A video opened from a favourites list: the list, and the one video it names.
BILI_LIST_URL = "https://www.bilibili.com/list/1958703906?sid=547718&oid=687146339&bvid=BV1DU4y1r7tz"


def _bili_parts(n: int) -> PlaylistInfo:
    """What probe_link returns for a Bilibili multi-part video (URL-keyed entries)."""
    urls = [f"{BILI_URL}?p={k}" for k in range(1, n + 1)]
    entries = tuple(PlaylistEntry(video_id=u, title=u, duration_s=None, url=u) for u in urls)
    return PlaylistInfo(playlist_id="BV1bK411W797", title="物语", entries=entries, total_count=None)


class TestOtherSitePlaylists:
    """A pasted link whose probe answers with a playlist becomes its parts."""

    def test_probed_playlist_replaces_the_row_with_its_parts(self, tab):
        tab._add_flow.add_urls([BILI_URL])
        row = tab._queue.all_items()[-1]
        pl = _bili_parts(3)

        with patch("anki_miner.gui.widgets.youtube_playlist_flow.QMessageBox") as box:
            tab._add_flow._on_probe_done(row, pl)

        assert not box.called  # under the cap: no question
        items = tab._queue.all_items()
        assert row not in items
        assert row not in tab._list_items
        assert [i.url for i in items] == [e.url for e in pl.entries]
        assert all(i.status == YouTubeItemStatus.PROBING for i in items)
        assert tab._playlist_probe_worker_cls.call_args.args[1] == [e.url for e in pl.entries]

    def test_over_cap_asks_first(self, tab):
        tab._add_flow._config = replace(tab._add_flow._config, youtube_playlist_max=2)
        tab._add_flow.add_urls([BILI_URL])

        with patch.object(tab._add_flow, "_ask_playlist_choice", return_value="playlist") as ask:
            tab._add_flow._on_probe_done(tab._queue.all_items()[-1], _bili_parts(3))

        _, _, cap, over_cap = ask.call_args.args
        assert (cap, over_cap) == (2, True)
        assert len(tab._queue.all_items()) == 2

    def test_unknown_kind_under_cap_needs_no_dialog(self, tab):
        with patch("anki_miner.gui.widgets.youtube_playlist_flow.QMessageBox") as box:
            choice = tab._add_flow._ask_playlist_choice(classify_youtube_url(BILI_URL), _bili_parts(3), 100, False)
        assert choice == "playlist"
        assert not box.called

    def test_waits_while_another_playlist_is_probing(self, tab):
        tab._add_flow.add_urls([PLAYLIST_URL])
        _resolve_playlist(tab, PLAYLIST_URL, _make_playlist_info(n=2))
        tab._add_flow._on_playlist_resolve_finished()
        tab._add_flow.add_urls([BILI_URL])
        bili_row = next(i for i in tab._queue.all_items() if i.url == BILI_URL)

        tab._add_flow._on_probe_done(bili_row, _bili_parts(3))

        assert tab._playlist_probe_worker_cls.call_count == 1  # still the YouTube playlist's
        assert tab._add_flow.is_busy
        tab._add_flow._on_playlist_probe_finished()
        assert tab._playlist_probe_worker_cls.call_count == 2
        assert tab._playlist_probe_worker_cls.call_args.args[1] == [e.url for e in _bili_parts(3).entries]

    def test_row_cleared_while_probing_is_not_expanded(self, tab):
        tab._add_flow.add_urls([BILI_URL])
        row = tab._queue.all_items()[-1]
        tab._on_clear_clicked()

        tab._add_flow._on_probe_done(row, _bili_parts(3))

        assert tab._queue.all_items() == []
        assert not tab._add_flow._playlist_backlog

    def test_same_link_twice_adds_nothing_new(self, tab):
        pl = _bili_parts(3)
        tab._add_flow.add_urls([BILI_URL])
        tab._add_flow._on_probe_done(tab._queue.all_items()[-1], pl)
        tab._add_flow._on_playlist_probe_finished()

        tab._add_flow.add_urls([BILI_URL])
        second = tab._queue.all_items()[-1]
        assert second.url == BILI_URL
        tab._add_flow._on_probe_done(second, pl)

        assert [i.url for i in tab._queue.all_items()] == [e.url for e in pl.entries]

    def test_the_same_video_from_two_share_links_is_queued_once(self, tab):
        """Bilibili share links differ per share; only the probed id can tell them apart."""
        first_link = "https://www.bilibili.com/video/BV12N4y1M7rh?vd_source=aaa"
        second_link = "https://b23.tv/AbCdEf"
        tab._add_flow.add_urls([first_link, second_link])
        first, second = tab._queue.all_items()
        info = _make_video_info(video_id="BV12N4y1M7rh")

        tab._add_flow._on_probe_done(first, info)
        tab._add_flow._on_probe_done(second, info)

        assert tab._queue.all_items() == [first]
        assert second not in tab._list_items
        assert "Skipped 1 already in the queue." in tab.log_widget.text_edit.toPlainText()

    def test_a_probed_part_still_dedups_by_its_url(self, tab):
        """Once probed, a row is keyed by yt-dlp's id; its URL must still match."""
        part = f"{BILI_URL}?p=2"
        tab._add_flow.add_urls([part])
        tab._add_flow._on_probe_done(tab._queue.all_items()[-1], _make_video_info(video_id="BV1bK411W797_p2"))

        tab._add_flow.add_urls([part])

        assert len(tab._queue.all_items()) == 1

    def test_retrying_an_entry_probes_that_entry_alone(self, tab):
        """A collection entry that is itself multi-part must not expand on Retry."""
        tab._add_flow.add_urls([BILI_URL])
        tab._add_flow._on_probe_done(tab._queue.all_items()[-1], _bili_parts(2))
        entry = tab._queue.all_items()[0]
        tab._add_flow._mark_probe_error(entry, "HTTP Error 412")

        tab._add_flow.retry_probe(entry)

        assert tab._probe_worker_cls.call_args.args[1] == entry.url
        assert tab._probe_worker_cls.call_args.kwargs["single_video"] is True

    def test_retrying_a_pasted_link_may_still_expand(self, tab):
        """A pasted link whose first probe failed keeps the expanding probe on Retry."""
        tab._add_flow.add_urls([BILI_URL])
        row = tab._queue.all_items()[-1]
        tab._add_flow._on_probe_error(row, "HTTP Error 412")

        tab._add_flow.retry_probe(row)

        assert tab._probe_worker_cls.call_count == 2
        assert tab._probe_worker_cls.call_args.kwargs["single_video"] is False

    def test_list_link_naming_a_video_asks_first(self, tab):
        """A video opened from a favourites list asks, like YouTube's watch?v=…&list=…."""
        tab._add_flow.add_urls([BILI_LIST_URL])

        with patch.object(tab._add_flow, "_ask_playlist_choice", return_value="cancel") as ask:
            tab._add_flow._on_probe_done(tab._queue.all_items()[-1], _bili_parts(3))

        assert ask.call_args.args[0].kind == "video_in_playlist"
        assert tab._queue.all_items() == []

    def test_list_link_dialog_offers_just_this_video(self, tab):
        tab._add_flow.add_urls([BILI_LIST_URL])

        with patch("anki_miner.gui.widgets.youtube_playlist_flow.QMessageBox") as box:
            box.return_value.clickedButton.return_value = MagicMock(name="Unmatched")
            tab._add_flow._on_probe_done(tab._queue.all_items()[-1], _bili_parts(3))

        labels = [c.args[0] for c in box.return_value.addButton.call_args_list if isinstance(c.args[0], str)]
        assert labels == ["Just this video", "Add all 3"]

    def test_just_this_video_probes_it_without_the_list(self, tab):
        tab._add_flow.add_urls([BILI_LIST_URL])

        with patch.object(tab._add_flow, "_ask_playlist_choice", return_value="single"):
            tab._add_flow._on_probe_done(tab._queue.all_items()[-1], _bili_parts(3))

        [row] = tab._queue.all_items()
        assert row.url == BILI_LIST_URL
        assert tab._probe_worker_cls.call_args.args[1] == BILI_LIST_URL
        assert tab._probe_worker_cls.call_args.kwargs["single_video"] is True

    def test_list_link_without_a_video_expands_without_asking(self, tab):
        tab._add_flow.add_urls(["https://www.bilibili.com/list/1958703906?sid=547718"])

        with patch("anki_miner.gui.widgets.youtube_playlist_flow.QMessageBox") as box:
            tab._add_flow._on_probe_done(tab._queue.all_items()[-1], _bili_parts(3))

        assert not box.called
        assert len(tab._queue.all_items()) == 3


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        (BILI_LIST_URL, "video_in_playlist"),
        ("https://bilibili.com/medialist/play/1958703906?bvid=BV1DU4y1r7tz", "video_in_playlist"),
        ("https://www.bilibili.com/list/1958703906?sid=547718", "unknown"),
        (BILI_URL, "unknown"),
        ("https://www.bilibili.com/video/BV1DU4y1r7tz?bvid=BV1DU4y1r7tz", "unknown"),
        ("https://example.com/list/1958703906?bvid=BV1DU4y1r7tz", "unknown"),
    ],
)
def test_probed_playlist_url_info(url, kind):
    """Only a Bilibili list link that names one video is offered as video-in-playlist."""
    assert _probed_playlist_url_info(url).kind == kind


class TestShareText:
    def test_bilibili_share_text_yields_its_link(self):
        text = (
            "【物语中的人物-哔哩哔哩】 https://b23.tv/AbCdEf\n"
            "看看https://www.bilibili.com/video/BV1bK411W797?p=2。\n"
            "(see https://www.bilibili.com/video/BV12N4y1M7rh)."
        )
        accepted, rejected = split_url_lines(text)
        assert accepted == [
            "https://b23.tv/AbCdEf",
            "https://www.bilibili.com/video/BV1bK411W797?p=2",
            "https://www.bilibili.com/video/BV12N4y1M7rh",
        ]
        assert rejected == []

    def test_text_glued_after_the_link_is_cut(self):
        """Forwarded Chinese text puts punctuation straight after a link, no space."""
        accepted, rejected = split_url_lines(
            "https://b23.tv/AbCdEf，看看\nhttps://www.bilibili.com/video/BV12N4y1M7rh。\n“https://b23.tv/XyZ123”"
        )
        assert accepted == [
            "https://b23.tv/AbCdEf",
            "https://www.bilibili.com/video/BV12N4y1M7rh",
            "https://b23.tv/XyZ123",
        ]
        assert rejected == []

    def test_a_link_with_unicode_letters_in_its_path_is_kept_whole(self):
        accepted, rejected = split_url_lines("https://example.com/视频/1")
        assert accepted == ["https://example.com/视频/1"]
        assert rejected == []

    def test_two_links_on_one_line_are_refused(self):
        accepted, rejected = split_url_lines("https://b23.tv/a https://b23.tv/b")
        assert accepted == []
        assert rejected == ["https://b23.tv/a https://b23.tv/b"]


# ---------------------------------------------------------------------------
# Mine reads the link box
# ---------------------------------------------------------------------------


class TestLinkBoxMine:
    """Mine queues the box, waits for every probe, then runs over READY rows."""

    def test_mine_queues_every_line_and_waits(self, tab):
        tab.url_edit.setPlainText("https://youtu.be/aaaaaaaaaaa\n\n  https://youtu.be/bbbbbbbbbbb \n")
        assert tab.mine_button.isEnabled()

        tab._on_mine_clicked()

        assert [i.status for i in tab._queue.all_items()] == [YouTubeItemStatus.PROBING] * 2
        assert tab.url_edit.toPlainText() == ""
        assert tab._queue_worker_cls.call_count == 0
        assert tab._mine_pending
        assert not tab.mine_button.isEnabled()
        assert not tab.stop_button.isHidden()
        assert tab.queue_controls.pause_button.isHidden()

    def test_run_starts_when_the_last_probe_lands(self, tab):
        tab.url_edit.setPlainText("https://youtu.be/aaaaaaaaaaa\nhttps://youtu.be/bbbbbbbbbbb")
        tab._on_mine_clicked()
        first, second = tab._queue.all_items()

        tab._add_flow._on_probe_done(first, _make_video_info(video_id="aaaaaaaaaaa"))
        assert tab._queue_worker_cls.call_count == 0
        tab._add_flow._on_probe_error(second, "gone")

        assert tab._queue_worker_cls.call_count == 1
        assert tab._queue_worker_cls.call_args.kwargs["items"] == [first]
        assert not tab._mine_pending

    def test_nothing_mineable_raises_an_issue_and_unlocks(self, tab):
        tab.url_edit.setPlainText("https://youtu.be/aaaaaaaaaaa")
        tab._on_mine_clicked()

        tab._add_flow._on_probe_error(tab._queue.all_items()[0], "gone")

        assert tab._queue_worker_cls.call_count == 0
        assert not tab._mine_pending
        issue = tab.issue_banner().current_issue()
        assert issue is not None
        assert "None of the videos can be mined" in issue.summary
        assert tab.clear_button.isEnabled()
        assert tab.stop_button.isHidden()

    def test_a_cancelled_playlist_question_raises_no_issue(self, tab):
        tab.url_edit.setPlainText(MIXED_URL)
        tab._on_mine_clicked()

        with patch.object(tab._add_flow, "_ask_playlist_choice", return_value="cancel"):
            _resolve_playlist(tab, MIXED_URL, _make_playlist_info(n=2))
            tab._add_flow._on_playlist_resolve_finished()

        assert not tab._mine_pending
        assert tab.issue_banner().current_issue() is None

    def test_a_playlist_that_does_not_resolve_raises_an_issue(self, tab):
        tab.url_edit.setPlainText(PLAYLIST_URL)
        tab._on_mine_clicked()

        tab._add_flow._on_playlist_resolve_error(
            PLAYLIST_URL, classify_youtube_url(PLAYLIST_URL), "gone", tab._add_flow._playlist_generation
        )
        tab._add_flow._on_playlist_resolve_finished()

        assert "None of the videos can be mined" in tab.issue_banner().current_issue().summary

    def _mine_a_video_without_captions(self, tab):
        tab.subtitle_source_combo.setCurrentIndex(tab.subtitle_source_combo.findData("captions"))
        tab.url_edit.setPlainText("https://youtu.be/aaaaaaaaaaa")
        tab._on_mine_clicked()
        item = tab._queue.all_items()[0]
        info = _make_video_info(video_id="aaaaaaaaaaa", has_manual_ja_subs=False)
        tab._add_flow._on_probe_done(item, info)
        assert "None of the videos can be mined" in tab.issue_banner().current_issue().summary
        return item

    def test_the_issue_goes_once_the_row_becomes_ready(self, tab):
        item = self._mine_a_video_without_captions(tab)

        tab.subtitle_source_combo.setCurrentIndex(tab.subtitle_source_combo.findData("auto"))

        assert item.status is YouTubeItemStatus.READY
        assert tab.issue_banner().current_issue() is None

    def test_the_issue_goes_with_the_cleared_queue(self, tab):
        self._mine_a_video_without_captions(tab)

        tab.clear_button.click()

        assert tab._queue.all_items() == []
        assert tab.issue_banner().current_issue() is None

    def test_clear_leaves_another_issue_standing(self, tab):
        self._mine_a_video_without_captions(tab)
        tab._ytdlp_is_available = False
        tab._render_ytdlp_issue()

        tab.clear_button.click()

        assert tab._showing_ytdlp_issue()

    def test_one_invalid_line_refuses_the_whole_mine(self, tab):
        text = "https://youtu.be/aaaaaaaaaaa\n--config-location=/tmp/evil.conf"
        tab.url_edit.setPlainText(text)

        tab._on_mine_clicked()

        assert tab._queue.all_items() == []
        assert tab.url_edit.toPlainText() == text
        issue = tab.issue_banner().current_issue()
        assert issue is not None
        assert issue.details == "--config-location=/tmp/evil.conf"
        assert not tab._mine_pending

    def test_cancel_while_checking_keeps_rows_and_never_runs(self, tab):
        tab.url_edit.setPlainText("https://youtu.be/aaaaaaaaaaa")
        tab._on_mine_clicked()

        tab._on_stop_all_clicked()
        tab._add_flow._on_probe_done(tab._queue.all_items()[0], _make_video_info(video_id="aaaaaaaaaaa"))

        assert tab._queue_worker_cls.call_count == 0
        assert len(tab._queue.all_items()) == 1
        assert tab.stop_button.isHidden()
        assert tab.mine_button.isEnabled()

    def test_empty_box_with_ready_rows_runs_at_once(self, tab):
        _add_ready_item(tab)

        tab._on_mine_clicked()

        assert tab._queue_worker_cls.call_count == 1

    def test_a_pasted_duplicate_of_a_finished_row_starts_nothing(self, tab):
        item = _add_ready_item(tab, "https://youtu.be/aaaaaaaaaaa", video_id="aaaaaaaaaaa")
        item.status = YouTubeItemStatus.COMPLETED
        tab.url_edit.setPlainText("https://youtu.be/aaaaaaaaaaa")

        tab._on_mine_clicked()

        assert tab._queue_worker_cls.call_count == 0
        assert not tab._mine_pending
        assert "Skipped 1 already in the queue." in tab.log_widget.text_edit.toPlainText()
        assert tab.issue_banner().current_issue().summary == "Already in the queue. Clear the queue to mine it again."

        tab._on_clear_clicked()
        assert tab.issue_banner().current_issue() is None

    def test_a_playlist_of_finished_rows_says_they_are_queued(self, tab):
        info = _make_playlist_info(n=2)
        for entry in info.entries:
            item = _add_ready_item(tab, entry.url, video_id=entry.video_id)
            item.status = YouTubeItemStatus.COMPLETED
        tab.url_edit.setPlainText(PLAYLIST_URL)
        tab._on_mine_clicked()

        _resolve_playlist(tab, PLAYLIST_URL, info)
        tab._add_flow._on_playlist_resolve_finished()

        assert tab._queue_worker_cls.call_count == 0
        assert "Already in the queue" in tab.issue_banner().current_issue().summary

    def test_mine_waits_for_a_playlist_to_be_checked(self, tab):
        tab.url_edit.setPlainText(PLAYLIST_URL)
        tab._on_mine_clicked()
        _resolve_playlist(tab, PLAYLIST_URL, _make_playlist_info(n=2))
        tab._add_flow._on_playlist_resolve_finished()
        tab._add_flow._on_playlist_entry_probed(0, _make_video_info(video_id="vid00000000"))
        tab._add_flow._on_playlist_entry_probed(1, _make_video_info(video_id="vid00000001"))
        assert tab._queue_worker_cls.call_count == 0  # the entry worker has not finished

        tab._add_flow._on_playlist_probe_finished()

        assert tab._queue_worker_cls.call_count == 1
        assert len(tab._queue_worker_cls.call_args.kwargs["items"]) == 2

    def test_no_run_while_the_playlist_choice_is_open(self, tab):
        ready = _add_ready_item(tab, "https://youtu.be/ok")
        tab.url_edit.setPlainText(MIXED_URL)
        tab._on_mine_clicked()
        runs_during_dialog: list[int] = []

        def choose(*_args):
            tab._add_flow._on_playlist_resolve_finished()
            runs_during_dialog.append(tab._queue_worker_cls.call_count)
            return "cancel"

        with patch.object(tab._add_flow, "_ask_playlist_choice", side_effect=choose):
            _resolve_playlist(tab, MIXED_URL, _make_playlist_info(n=2))

        assert runs_during_dialog == [0]
        assert tab._queue_worker_cls.call_args.kwargs["items"] == [ready]

    def test_mine_button_follows_the_box(self, tab):
        assert not tab.mine_button.isEnabled()
        tab.url_edit.setPlainText("https://youtu.be/aaaaaaaaaaa")
        assert tab.mine_button.isEnabled()
        tab.url_edit.clear()
        assert not tab.mine_button.isEnabled()

    def test_ctrl_enter_in_the_box_mines(self, qtbot, tab):
        tab.show()
        qtbot.waitExposed(tab)
        tab.url_edit.setFocus()
        qtbot.waitUntil(tab.url_edit.hasFocus, timeout=1000)
        tab.url_edit.setPlainText("https://youtu.be/aaaaaaaaaaa")

        qtbot.keyClick(tab.url_edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)

        assert len(tab._queue.all_items()) == 1


class TestWaitingMineHoldsResources:
    def test_waiting_mine_refuses_a_language_or_profile_switch(self, tab):
        """BA-013: a Mine still checking its links is a run, so the switch preflight must see it as busy."""
        tab.url_edit.setPlainText("https://youtu.be/aaaaaaaaaaa")
        tab._on_mine_clicked()
        assert tab._mine_pending
        assert tab.worker_thread is None
        processor = tab._processor

        assert tab.release_dictionary_resources() is False
        assert tab._processor is processor

    def test_waiting_mine_locks_the_selection_verbs(self, tab):
        """A Mine checking its links holds the queue as a run does (D29-A)."""
        ready = _add_ready_item(tab, "https://youtu.be/aaaaaaaaaaa", video_id="aaaaaaaaaaa")
        failed = _add_ready_item(tab, "https://youtu.be/ccccccccccc", video_id="ccccccccccc")
        failed.status = YouTubeItemStatus.ERROR
        tab.url_edit.setPlainText("https://youtu.be/bbbbbbbbbbb")
        tab._on_mine_clicked()
        assert tab._mine_pending
        tab._list_items[ready].setSelected(True)
        tab._list_items[failed].setSelected(True)

        assert not tab.queue_controls.run_button.isEnabled()
        assert not tab.queue_controls.retry_button.isEnabled()

        tab._on_run_selected()
        tab._on_retry_selected()

        assert tab._queue_worker_cls.call_count == 0
