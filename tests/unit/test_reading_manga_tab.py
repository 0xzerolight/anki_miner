"""Tests for the manga sub-tab of the Reading tab.

``ReadingMangaTab`` has one path field (D7-B): it takes a single
``.mokuro``/``.cbz``/``.zip`` volume or a folder, and Mine classifies it with
``detect`` (no queue). Behaviour under test:

* Mine: classify the pick into one ephemeral ``ReadingQueueItem`` per volume
  and launch them through the base.
* Empty/invalid picks are refused; a ``detect`` ``SetupError`` is surfaced
  verbatim; neither starts a run or opens the dialog.
* Buttons: pure derived state — Mine gives way to Cancel during a run.
* Per-item signals are READ-ONLY on item state (the worker owns the lifecycle):
  they drive the two progress bars + log the outcome, never write status/cards.
* Drag-drop routes through the tab: the FileSelectors and their inner
  QLineEdits have drops disabled, so a drop lands on the tab (the first manga
  file or folder fills the one field; a dropped novel earns a cross-tab hint).
* D8 (amended): ``_build_curation_context`` builds a page-image context from
  the worker's published manga ``curation_document`` and wires the definition-
  pane ``lookup_fn`` from ``curation_processor``; the media context falls back
  to ``None`` for no document / book-kind documents / image-less volumes (with
  no worker at all, both are ``None``).

``ReadingQueueWorker`` is class-level patched at the base module so its
``start()`` is a no-op and constructor kwargs can be inspected. Detection
tests start a real ``SingleCallWorker`` and join it before teardown.
"""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtCore import QMimeData, QPointF, Qt, QTimer, QUrl
from PyQt6.QtGui import QDropEvent

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import SetupError
from anki_miner.gui.widgets.reading_manga_tab import ReadingMangaTab
from anki_miner.models.mining_queue import ReadyItemStatus
from anki_miner.models.reading import (
    ImageRef,
    ReadingDocument,
    ReadingSourceRef,
    ReadingUnit,
)

_WORKER_TARGET = "anki_miner.gui.widgets._reading_mining_base.ReadingQueueWorker"
_CREATE_TARGET = "anki_miner.gui.widgets._reading_mining_base.create_episode_processor"
# Canonical detector seam remains stable if the tab changes how it imports it.
_DETECT = "anki_miner.services.reading.detector.detect"
_URLS = "anki_miner.gui.widgets.reading_manga_tab.urls_from_event"


@pytest.fixture
def tab(qtbot, tmp_path, test_config: AnkiMinerConfig):
    """Instantiate a ReadingMangaTab with the queue worker class patched.

    ``ReadingQueueWorker`` is patched at the base module where ``_launch_run``
    looks it up, so ``start()`` doesn't spawn a real QThread and constructor
    kwargs can be inspected via ``tab._queue_worker_cls``.
    """
    with patch(_WORKER_TARGET, autospec=False) as queue_cls:
        queue_cls.side_effect = lambda *a, **kw: MagicMock(name="QueueWorker")

        widget = ReadingMangaTab(
            config=test_config,
            processor=MagicMock(name="EpisodeProcessor"),
            presenter=MagicMock(name="Presenter"),
        )
        qtbot.addWidget(widget)
        widget._qtbot = qtbot  # type: ignore[attr-defined]
        widget._tmp_path = tmp_path  # type: ignore[attr-defined]
        widget._queue_worker_cls = queue_cls  # type: ignore[attr-defined]
        try:
            yield widget
        finally:
            widget.deleteLater()


def _make_ref(kind: str = "mokuro", title: str = "Series Vol.1") -> ReadingSourceRef:
    """Build a ReadingSourceRef for a single volume/book."""
    ext = {"mokuro": ".mokuro", "epub": ".epub", "txt": ".txt"}[kind]
    return ReadingSourceRef(
        kind=kind,  # type: ignore[arg-type]
        path=Path(f"/src/{title}{ext}"),
        image_root=None,
        title=title,
        volume="1" if kind == "mokuro" else None,
    )


def _series(n: int) -> list[ReadingSourceRef]:
    """Build *n* volume refs for one series."""
    return [_make_ref("mokuro", f"Series Vol.{i + 1}") for i in range(n)]


def _url(local_path: str):
    """A fake QUrl whose toLocalFile returns *local_path*."""
    u = MagicMock()
    u.toLocalFile.return_value = local_path
    return u


def _mine(tab, refs, folder: str = "series"):
    """Put a real *folder* in the one field, patch ``detect`` to return *refs*, click Mine.

    The folder must exist: Mine refuses a path that is neither a folder nor a
    manga file before detection runs (D7-B).
    """
    path = tab._tmp_path / folder
    path.mkdir(parents=True, exist_ok=True)
    tab.volume_file_selector.set_path(str(path))
    with patch(_DETECT, return_value=list(refs)):
        tab._on_mine_clicked()
        tab._qtbot.waitUntil(lambda: not tab._detection_pending)


def _volume_file(tmp_path: Path, name: str = "Vol1.cbz") -> Path:
    """A real on-disk manga file (the Volume Mine handler checks is_file())."""
    f = tmp_path / name
    f.write_bytes(b"PK")
    return f


def _mine_file(tab, file: Path, refs):
    """Select *file* in the one field, patch ``detect``, click Mine."""
    tab.volume_file_selector.set_path(str(file))
    with patch(_DETECT, return_value=list(refs)):
        tab._on_mine_clicked()
        tab._qtbot.waitUntil(lambda: not tab._detection_pending)


class TestInitialState:
    """Idle tab: Mine visible, Cancel hidden, no queue widgets."""

    def test_buttons_idle(self, tab):
        assert not tab.mine_button.isHidden()
        assert tab.mine_button.isEnabled()
        assert tab.cancel_button.isHidden()
        assert tab.worker_thread is None

    def test_review_checkbox_default_unchecked(self, tab):
        assert tab.review_words_checkbox.isChecked() is False

    def test_has_no_queue_widgets(self, tab):
        # The queue was removed: none of its machinery exists.
        for attr in (
            "list_widget",
            "add_series_button",
            "add_volumes_button",
            "process_queue_button",
            "clear_button",
            "_queue",
        ):
            assert not hasattr(tab, attr)

    def test_has_no_per_volume_bar(self, tab):
        # One hidden run-state widget; the pinned bar shows the run (D1).
        assert not hasattr(tab, "current_progress_widget")
        assert not hasattr(tab, "overall_header")

    def test_no_section_header_repeats_the_tab(self, tab):
        """A20: one card, and the sub-tab already names it."""
        from anki_miner.gui.widgets.enhanced import SectionHeader

        assert tab.findChildren(SectionHeader) == []


class TestMineVolumeFile:
    """The one field mines a single .mokuro/.cbz/.zip file (Issue #103, D7-B)."""

    def test_mine_file_routes_through_detect(self, tmp_path, tab):
        queue_cls = tab._queue_worker_cls
        cbz = _volume_file(tmp_path)
        with patch(_DETECT, return_value=[_make_ref("mokuro", "Solo Vol")]) as detect:
            tab.volume_file_selector.set_path(str(cbz))
            tab._on_mine_clicked()
            tab._qtbot.waitUntil(lambda: not tab._detection_pending)
        detect.assert_called_once_with(cbz, diagnostics=[])
        assert queue_cls.call_count == 1
        items = queue_cls.call_args.kwargs["items"]
        # Item titles carry the volume, same as the folder path (Y6).
        assert [i.title for i in items] == ["Solo Vol — 1"]
        assert tab.worker_thread is not None

    @pytest.mark.parametrize("name", ["Vol1.mokuro", "Vol1.cbz", "Vol1.zip"])
    def test_all_manga_extensions_accepted(self, tmp_path, tab, name):
        queue_cls = tab._queue_worker_cls
        _mine_file(tab, _volume_file(tmp_path, name), [_make_ref()])
        assert queue_cls.call_count == 1

    def test_start_swaps_mine_for_cancel(self, tmp_path, tab):
        _mine_file(tab, _volume_file(tmp_path), [_make_ref()])
        assert tab.mine_button.isHidden()
        assert not tab.cancel_button.isHidden()

    def test_empty_file_path_warns_no_run(self, tab):
        queue_cls = tab._queue_worker_cls
        tab._on_mine_clicked()
        assert queue_cls.call_count == 0
        assert tab.worker_thread is None
        assert "Choose a manga volume or folder first." in tab.log_widget.text_edit.toPlainText()
        assert tab.issue_banner().current_issue().summary == "Choose a manga volume or folder first."

    def test_wrong_extension_warns_no_run(self, tmp_path, tab):
        queue_cls = tab._queue_worker_cls
        stray = tmp_path / "book.epub"
        stray.write_bytes(b"PK")
        tab.volume_file_selector.set_path(str(stray))
        tab._on_mine_clicked()
        assert queue_cls.call_count == 0
        wrong_kind = "Choose a .mokuro, .cbz or .zip volume, or a manga folder."
        assert wrong_kind in tab.log_widget.text_edit.toPlainText()
        assert tab.issue_banner().current_issue().summary == wrong_kind

    def test_nonexistent_file_warns_no_run(self, tab):
        queue_cls = tab._queue_worker_cls
        tab.volume_file_selector.set_path("/src/ghost.cbz")
        tab._on_mine_clicked()
        assert queue_cls.call_count == 0

    def test_detect_error_surfaced_no_run(self, tmp_path, tab):
        queue_cls = tab._queue_worker_cls
        cbz = _volume_file(tmp_path)
        tab.volume_file_selector.set_path(str(cbz))
        with patch(_DETECT, side_effect=SetupError("No .mokuro data found")):
            tab._on_mine_clicked()
            tab._qtbot.waitUntil(lambda: not tab._detection_pending)
        assert queue_cls.call_count == 0
        assert "No .mokuro data found" in tab.log_widget.text_edit.toPlainText()

    def test_run_refused_while_worker_active(self, tmp_path, tab):
        _mine(tab, [_make_ref()])
        queue_cls = tab._queue_worker_cls
        calls_before = queue_cls.call_count
        _mine_file(tab, _volume_file(tmp_path), [_make_ref("mokuro", "Second")])
        assert queue_cls.call_count == calls_before  # no second worker


class TestMineSingleVolume:
    """A single-volume folder mines one ephemeral item; overall bar hidden."""

    def test_mine_constructs_worker_one_item(self, tab):
        queue_cls = tab._queue_worker_cls
        _mine(tab, [_make_ref("mokuro", "Solo Vol")], folder="vol")
        assert queue_cls.call_count == 1
        items = queue_cls.call_args.kwargs["items"]
        # mokuro item title carries the volume (Y6): "<series> — <volume>".
        assert [i.title for i in items] == ["Solo Vol — 1"]
        assert tab.worker_thread is not None
        tab.worker_thread.start.assert_called_once()

    def test_mokuro_item_title_includes_volume(self, tab):
        # Y6: for a mokuro ref, title is the SERIES and volume the actual
        # volume — the queue item must name the volume so per-volume progress/
        # log lines are distinguishable.
        queue_cls = tab._queue_worker_cls
        ref = ReadingSourceRef(
            kind="mokuro",
            path=Path("/src/MySeries/Vol.3.mokuro"),
            image_root=None,
            title="MySeries",
            volume="Vol.3",
        )
        _mine(tab, [ref], folder="MySeries")
        items = queue_cls.call_args.kwargs["items"]
        assert items[0].title == "MySeries — Vol.3"

    def test_mokuro_item_title_bare_without_volume(self, tab):
        # A mokuro ref lacking a volume stays labelled by its title alone.
        queue_cls = tab._queue_worker_cls
        ref = ReadingSourceRef(
            kind="mokuro",
            path=Path("/src/OneShot.mokuro"),
            image_root=None,
            title="OneShot",
            volume=None,
        )
        _mine(tab, [ref], folder="one")
        items = queue_cls.call_args.kwargs["items"]
        assert items[0].title == "OneShot"

    def test_mine_single_uses_single_bar(self, tab):
        _mine(tab, [_make_ref()])
        assert "Starting" in tab.overall_progress_widget.status_label.text()
        assert tab.overall_progress_widget.progress_bar.value() == 0

    def test_passes_prebuilt_processor_no_factory(self, tab):
        queue_cls = tab._queue_worker_cls
        _mine(tab, [_make_ref()])
        assert queue_cls.call_args.kwargs["processor"] is tab._processor
        assert queue_cls.call_args.kwargs["processor_factory"] is None

    def test_curation_callback_none_when_unchecked(self, tab):
        queue_cls = tab._queue_worker_cls
        _mine(tab, [_make_ref()])
        assert queue_cls.call_args.kwargs["curation_callback"] is None

    def test_curation_callback_bridge_when_checked(self, tab):
        queue_cls = tab._queue_worker_cls
        tab.review_words_checkbox.setChecked(True)
        _mine(tab, [_make_ref()])
        assert queue_cls.call_args.kwargs["curation_callback"] == tab._curation_bridge

    def test_ephemeral_items_not_stored(self, tab):
        _mine(tab, [_make_ref()])
        # No queue: items live only in the base run snapshot.
        assert len(tab._run_items) == 1
        assert not hasattr(tab, "_queue")

    def test_start_swaps_buttons(self, tab):
        _mine(tab, [_make_ref()])
        assert tab.mine_button.isHidden()
        assert not tab.cancel_button.isHidden()


class TestMineSeries:
    """A series folder mines every volume; overall bar shown + advanced."""

    def test_mine_constructs_worker_n_items(self, tab):
        queue_cls = tab._queue_worker_cls
        refs = _series(4)
        _mine(tab, refs)
        items = queue_cls.call_args.kwargs["items"]
        # Each mokuro volume's item title carries its volume (Y6).
        assert [i.title for i in items] == [f"{r.title} — {r.volume}" for r in refs]
        assert len(items) == 4

    def test_mine_series_seeds_composition(self, tab):
        _mine(tab, _series(3))
        assert tab._items_total == 3

    def test_item_finished_advances_composed_bar(self, tab):
        _mine(tab, _series(2))
        # Worker owns lifecycle: emulate it having completed item 0.
        tab._run_items[0].status = ReadyItemStatus.COMPLETED
        tab._on_item_finished(0, MagicMock(cards_created=3, new_words_found=3), None, 1)
        # Composed: 1 of 2 volumes done -> 50%.
        assert tab.overall_progress_widget.progress_bar.value() == 50

    def test_item_started_series_label(self, tab):
        _mine(tab, _series(3))
        tab._on_item_started(1)
        assert "Volume 2/3" in tab.overall_progress_widget.status_label.text()

    def test_item_progress_names_the_volume_without_moving_the_bar(self, tab):
        """D18: the bar counts finished volumes; volume 2 being half-done is not one."""
        _mine(tab, _series(3))
        tab._on_item_started(1)
        tab._on_item_progress(1, "Fetching definitions")
        assert tab.overall_progress_widget.progress_bar.value() == 0
        text = tab.overall_progress_widget.status_label.text()
        assert "Volume 2/3" in text and "Fetching definitions" in text

    def test_queue_finished_summary_for_series(self, tab):
        _mine(tab, _series(2))
        tab._run_items[0].status = ReadyItemStatus.COMPLETED
        tab._run_items[1].status = ReadyItemStatus.ERROR
        tab._on_queue_finished()
        text = tab.log_widget.text_edit.toPlainText()
        assert "1 succeeded" in text
        assert "1 failed" in text

    def test_a_cancelled_run_is_not_reported_as_done(self, tab):
        """``queue_finished`` fires on the cancel break too.

        Its counts cover only the volumes the loop reached, so the clean-path
        lead claimed a three-volume run finished after one.
        """
        _mine(tab, _series(3))
        tab._run_items[0].status = ReadyItemStatus.COMPLETED
        tab._on_cancel_clicked()

        tab._on_queue_finished()

        text = tab.log_widget.text_edit.toPlainText()
        assert "Stopped: 1 succeeded, 0 failed." in text
        assert "Done:" not in text

    def test_lazy_factory_when_no_processor(self, qtbot, tmp_path, test_config):
        """No cached processor → the base hands the worker a factory (off-thread)."""
        with (
            patch(_WORKER_TARGET, autospec=False) as q_cls,
            patch(_CREATE_TARGET) as mock_create,
        ):
            q_cls.side_effect = lambda *a, **kw: MagicMock(name="QueueWorker")
            built = MagicMock(name="LazyProcessor")
            mock_create.return_value = built

            widget = ReadingMangaTab(config=test_config, processor=None, presenter=MagicMock(name="Presenter"))
            qtbot.addWidget(widget)
            widget._qtbot = qtbot  # type: ignore[attr-defined]
            widget._tmp_path = tmp_path  # type: ignore[attr-defined]
            try:
                _mine(widget, [_make_ref()])
                assert q_cls.call_args.kwargs["processor"] is None
                factory = q_cls.call_args.kwargs["processor_factory"]
                assert factory is not None
                assert mock_create.call_count == 0  # deferred to the worker thread
                assert factory() is built
            finally:
                widget.deleteLater()


class TestDetectionThreading:
    def test_folder_detection_keeps_event_loop_live_and_disables_mine(self, qtbot, tmp_path, tab):
        folder = tmp_path / "series"
        folder.mkdir()
        tab.volume_file_selector.set_path(str(folder))
        queue_cls = tab._queue_worker_cls
        started = threading.Event()
        release = threading.Event()
        heartbeat_while_blocked: list[bool] = []

        def _detect(_path, *, diagnostics=None):
            started.set()
            assert release.wait(2)
            return [_make_ref()]

        QTimer.singleShot(0, lambda: heartbeat_while_blocked.append(not release.is_set()))
        fallback_release = threading.Timer(0.5, release.set)
        fallback_release.start()
        try:
            with patch(_DETECT, side_effect=_detect):
                tab._on_mine_clicked()
                qtbot.waitUntil(started.is_set)
                assert not tab.mine_button.isEnabled()
                qtbot.waitUntil(lambda: bool(heartbeat_while_blocked))
                assert heartbeat_while_blocked == [True]
                assert queue_cls.call_count == 0

                detection_worker = tab._detection_worker
                release.set()
                assert detection_worker is not None
                assert detection_worker.wait(2000)
                qtbot.waitUntil(lambda: queue_cls.call_count == 1)
        finally:
            release.set()
            fallback_release.join()

    def test_shutdown_discards_queued_detection_result(self, qtbot, tmp_path, tab):
        folder = tmp_path / "series"
        folder.mkdir()
        tab.volume_file_selector.set_path(str(folder))
        queue_cls = tab._queue_worker_cls

        with patch(_DETECT, return_value=[_make_ref()]):
            tab._on_mine_clicked()
            detection_worker = tab._detection_worker
            assert detection_worker is not None
            assert detection_worker.wait(2000)
            assert queue_cls.call_count == 0

            tab.shutdown()
            qtbot.wait(20)

        assert queue_cls.call_count == 0
        assert tab.worker_thread is None


class TestInvalidPath:
    """Invalid folder selections warn and never construct a worker."""

    def test_empty_path_warns_no_run(self, tab):
        queue_cls = tab._queue_worker_cls
        tab._on_mine_clicked()
        assert queue_cls.call_count == 0
        assert tab.worker_thread is None
        assert "folder" in tab.log_widget.text_edit.toPlainText().lower()

    def test_missing_folder_is_refused_before_detection(self, tab):
        queue_cls = tab._queue_worker_cls
        tab.volume_file_selector.set_path("/src/gone")
        with patch(_DETECT) as detect:
            tab._on_mine_clicked()
        detect.assert_not_called()
        assert queue_cls.call_count == 0
        assert not tab._detection_pending
        assert tab.issue_banner().current_issue().summary == "That file or folder no longer exists."

    def test_a_vanished_volume_is_named_as_gone(self, tmp_path, tab):
        queue_cls = tab._queue_worker_cls
        tab.volume_file_selector.set_path(str(tmp_path / "Vol1.cbz"))  # a stale history entry
        with patch(_DETECT) as detect:
            tab._on_mine_clicked()
        detect.assert_not_called()
        assert queue_cls.call_count == 0
        assert tab.issue_banner().current_issue().summary == "That file or folder no longer exists."

    def test_detect_error_surfaced_no_run(self, tmp_path, tab):
        queue_cls = tab._queue_worker_cls
        bad = tmp_path / "bad"
        bad.mkdir()
        tab.volume_file_selector.set_path(str(bad))
        with patch(_DETECT, side_effect=SetupError("no .mokuro volumes inside it")):
            tab._on_mine_clicked()
            tab._qtbot.waitUntil(lambda: not tab._detection_pending)
        assert queue_cls.call_count == 0
        assert "no .mokuro volumes" in tab.log_widget.text_edit.toPlainText()
        issue = tab.issue_banner().current_issue()
        # A16: a "no .mokuro" refusal is the no-text-layer case (T1.27).
        assert issue.summary.startswith("This manga has no text layer yet")
        assert issue.details == "no .mokuro volumes inside it"

    def test_unexpected_detect_error_surfaced_no_run(self, tmp_path, tab):
        queue_cls = tab._queue_worker_cls
        bad = tmp_path / "bad"
        bad.mkdir()
        tab.volume_file_selector.set_path(str(bad))
        with patch(_DETECT, side_effect=RuntimeError("boom")):
            tab._on_mine_clicked()
            tab._qtbot.waitUntil(lambda: not tab._detection_pending)
        assert queue_cls.call_count == 0
        assert "Could not process bad: boom" in tab.log_widget.text_edit.toPlainText()

    def test_run_refused_while_worker_active(self, tab):
        _mine(tab, [_make_ref()])
        queue_cls = tab._queue_worker_cls
        calls_before = queue_cls.call_count
        _mine(tab, [_make_ref("mokuro", "Second")], folder="second")
        assert queue_cls.call_count == calls_before  # no second worker

    def test_skipped_archive_warning_precedes_survivor_run(self, qtbot, tmp_path, tab):
        queue_cls = tab._queue_worker_cls
        ref = _make_ref("mokuro", "Survivor")
        bad = Path("/src/series/Broken.cbz")

        def _detect(_path, *, diagnostics=None):
            if diagnostics is not None:
                diagnostics.append((bad, "Invalid .mokuro JSON"))
            return [ref]

        series = tmp_path / "series"
        series.mkdir()
        tab.volume_file_selector.set_path(str(series))
        with patch(_DETECT, side_effect=_detect):
            tab._on_mine_clicked()
            qtbot.waitUntil(lambda: queue_cls.call_count == 1)

        log = tab.log_widget.text_edit.toPlainText()
        assert "Broken.cbz" in log
        assert "Invalid .mokuro JSON" in log
        assert log.index("Broken.cbz") < log.index("run starting")


class TestPerItemSignalsReadOnly:
    """Per-item signals drive the bars/log but never write item state."""

    def test_item_started_sets_bar_no_status_write(self, tab):
        _mine(tab, [_make_ref("mokuro", "Solo Vol")])
        item = tab._run_items[0]
        item.status = ReadyItemStatus.COMPLETED
        item.cards_created = 9

        tab._on_item_started(0)

        assert item.status == ReadyItemStatus.COMPLETED
        assert item.cards_created == 9
        assert "Solo Vol" in tab.overall_progress_widget.status_label.text()
        assert tab.overall_progress_widget.progress_bar.maximum() == 100

    def test_item_progress_updates_the_line_only(self, tab):
        _mine(tab, [_make_ref()])
        tab._on_item_started(0)
        tab._on_item_progress(0, "Fetching definitions")
        assert tab.overall_progress_widget.progress_bar.value() == 0
        assert "Fetching definitions" in tab.overall_progress_widget.status_label.text()

    def test_item_progress_never_starts_a_marquee(self, tab):
        """A bar that sweeps mid-run reads as a reset, and says nothing true."""
        _mine(tab, [_make_ref()])
        tab._on_item_started(0)
        tab._on_item_progress(0, "Fetching definitions")
        tab._on_item_progress(0, "Parsing")
        assert tab.overall_progress_widget.progress_bar.maximum() == 100
        assert "Parsing" in tab.overall_progress_widget.status_label.text()

    def test_item_finished_success_logs_and_forwards(self, tab):
        _mine(tab, [_make_ref("mokuro", "Solo Vol")])
        result = MagicMock(cards_created=5)
        tab._on_item_finished(0, result, None, 1)
        assert "5 cards" in tab.log_widget.text_edit.toPlainText()
        tab._presenter.show_processing_result.assert_called_once_with(result)

    def test_item_finished_does_not_write_state(self, tab):
        _mine(tab, [_make_ref()])
        item = tab._run_items[0]
        before_status = item.status
        before_cards = item.cards_created
        tab._on_item_finished(0, MagicMock(cards_created=99), None, 1)
        assert item.status == before_status
        assert item.cards_created == before_cards

    def test_item_finished_error_logged(self, tab):
        _mine(tab, [_make_ref("mokuro", "Solo Vol")])
        tab._on_item_finished(0, None, "SetupError: DRM", 1)
        assert "SetupError: DRM" in tab.log_widget.text_edit.toPlainText()
        tab._presenter.show_processing_result.assert_not_called()

    def test_item_finished_cancel_logs_info_not_success(self, tab):
        from anki_miner.models import CANCELLED_ERROR

        _mine(tab, [_make_ref("mokuro", "Solo Vol")])
        result = MagicMock(cards_created=0, errors=[CANCELLED_ERROR])
        tab._on_item_finished(0, result, None, 1)
        log = tab.log_widget.text_edit.toPlainText()
        assert "Cancelled" in log
        assert "Mined" not in log
        tab._presenter.show_processing_result.assert_not_called()

    def test_item_finished_presenter_error_swallowed(self, tab):
        _mine(tab, [_make_ref()])
        tab._presenter.show_processing_result.side_effect = RuntimeError("presenter blew up")
        tab._on_item_finished(0, MagicMock(cards_created=1), None, 1)  # must not raise

    def test_item_started_out_of_range_idx_is_noop(self, tab):
        _mine(tab, [_make_ref()])
        status_before = tab.overall_progress_widget.status_label.text()
        tab._on_item_started(99)
        assert tab.overall_progress_widget.status_label.text() == status_before

    def test_single_volume_queue_finished_is_noop(self, tab):
        _mine(tab, [_make_ref()])
        text_before = tab.log_widget.text_edit.toPlainText()
        tab._on_item_finished(0, MagicMock(cards_created=1), None, 1)
        text_after_finish = tab.log_widget.text_edit.toPlainText()
        tab._on_queue_finished()
        # Single item: queue_finished adds no summary beyond the per-item line.
        assert tab.log_widget.text_edit.toPlainText() == text_after_finish
        assert text_after_finish != text_before


class TestAfterRunCleanup:
    """The base cleanup slot restores the Cancel button and both bars."""

    def test_cleanup_cancelled_shows_cancelled(self, tab):
        _mine(tab, _series(2))
        tab._on_item_started(0)
        tab._on_cancel_clicked()
        assert tab.cancel_button.text() == "Cancelling…"

        tab._on_worker_finished()

        assert tab.cancel_button.text() == "Cancel"
        assert tab.cancel_button.isEnabled()
        assert tab.overall_progress_widget.status_label.text() == "Cancelled"
        assert tab.overall_progress_widget.progress_bar.value() == 0
        assert tab.worker_thread is None
        assert tab._run_items == []
        assert not tab.mine_button.isHidden()
        assert tab.cancel_button.isHidden()

    def test_cleanup_success_pins_summary(self, tab):
        _mine(tab, _series(2))
        tab._on_item_finished(0, MagicMock(cards_created=3, new_words_found=4), None, 1)
        tab._on_item_finished(1, MagicMock(cards_created=2, new_words_found=2), None, 1)

        tab._on_worker_finished()

        assert tab.overall_progress_widget.progress_bar.value() == 100
        assert tab.overall_progress_widget.status_label.text() == "Complete — 5 cards created"

    def test_cleanup_partial_shows_finished_with_errors(self, tab):
        """One volume mined and one failed is not a failed run (A8-27)."""
        _mine(tab, _series(2))
        tab._on_item_finished(0, MagicMock(cards_created=3, new_words_found=4), None, 1)
        tab._on_item_finished(1, None, "boom", 1)

        tab._on_worker_finished()

        assert tab.overall_progress_widget.progress_bar.value() == 0
        assert tab.overall_progress_widget.status_label.text() == "Finished with errors — see log"

    def test_cleanup_failed_shows_failed(self, tab):
        """Run-level fatal (worker.error) must not render a success summary."""
        _mine(tab, _series(2))
        tab._on_run_error("stale dicts")

        tab._on_worker_finished()

        assert tab.overall_progress_widget.progress_bar.value() == 0
        assert tab.overall_progress_widget.status_label.text() == "Failed — see log"
        assert "stale dicts" in tab.log_widget.text_edit.toPlainText()


class TestCancel:
    """Cancel forwards to worker.cancel() and releases any curation dialog."""

    def test_cancel_forwards_and_relabels(self, tab):
        _mine(tab, [_make_ref()])
        worker = tab.worker_thread
        tab._on_cancel_clicked()
        worker.cancel.assert_called_once()  # type: ignore[union-attr]
        assert not tab.cancel_button.isEnabled()
        assert tab.cancel_button.text() == "Cancelling…"

    def test_cancel_releases_active_curation_dialog(self, tab):
        _mine(tab, [_make_ref()])
        with patch.object(tab, "_cancel_active_curation_dialog") as cancel:
            tab._on_cancel_clicked()
            cancel.assert_called_once()

    def test_cancel_noop_when_no_worker(self, tab):
        tab._on_cancel_clicked()  # must not raise


def _resolve_drop_target(widget):
    """Mimic Qt's DnD target selection: the nearest ``acceptDrops()`` ancestor."""
    w = widget
    while w is not None and not w.acceptDrops():
        w = w.parentWidget()
    return w


class TestDragDrop:
    """Drops route through the tab; the selector + its input never consume them."""

    def test_selector_and_input_reject_drops(self, tab):
        assert tab.volume_file_selector.acceptDrops() is False
        assert tab.volume_file_selector.input.acceptDrops() is False
        assert tab.acceptDrops() is True

    def test_drop_on_input_field_routes_to_tab(self, tmp_path, tab):
        """A drop landing on the INPUT FIELD is delivered to the tab handler."""
        folder = tmp_path / "series"
        folder.mkdir()
        target = _resolve_drop_target(tab.volume_file_selector.input)
        assert target is tab  # skipped the input AND the FileSelector

        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(folder))])
        event = QDropEvent(
            QPointF(1.0, 1.0),
            Qt.DropAction.CopyAction,
            mime,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        target.dropEvent(event)

        assert tab.volume_file_selector.get_path() == str(folder)
        assert event.isAccepted()

    def test_drop_folder_fills_selector(self, tmp_path, tab):
        folder = tmp_path / "series"
        folder.mkdir()
        event = MagicMock()
        with patch(_URLS, return_value=[_url(str(folder))]):
            tab.dropEvent(event)
        assert tab.volume_file_selector.get_path() == str(folder)
        event.acceptProposedAction.assert_called_once()

    def test_drop_manga_file_fills_the_field(self, tab):
        event = MagicMock()
        with patch(_URLS, return_value=[_url("/src/vol.cbz")]):
            tab.dropEvent(event)
        assert tab.volume_file_selector.get_path() == "/src/vol.cbz"

    def test_the_first_manga_file_or_folder_fills_the_one_field(self, tmp_path, tab):
        folder = tmp_path / "series"
        folder.mkdir()
        event = MagicMock()
        with patch(_URLS, return_value=[_url(str(folder)), _url("/src/other.cbz")]):
            tab.dropEvent(event)
        assert tab.volume_file_selector.get_path() == str(folder)

        with patch(_URLS, return_value=[_url("/src/other.cbz"), _url(str(folder))]):
            tab.dropEvent(MagicMock())
        assert tab.volume_file_selector.get_path() == "/src/other.cbz"

    def test_drop_first_wins(self, tmp_path, tab):
        d1 = tmp_path / "a"
        d1.mkdir()
        d2 = tmp_path / "b"
        d2.mkdir()
        event = MagicMock()
        with patch(_URLS, return_value=[_url(str(d1)), _url(str(d2)), _url("/src/x.cbz"), _url("/src/y.zip")]):
            tab.dropEvent(event)
        assert tab.volume_file_selector.get_path() == str(d1)

    @pytest.mark.parametrize("name", ["/src/book.epub", "/src/book.pdf"])
    def test_drop_novel_hints_no_path(self, tab, name):
        event = MagicMock()
        with patch(_URLS, return_value=[_url(name)]):
            tab.dropEvent(event)
        assert tab.volume_file_selector.get_path() == ""
        assert "novels" in tab.log_widget.text_edit.toPlainText().lower()
        event.acceptProposedAction.assert_called_once()

    @pytest.mark.parametrize("name", ["/src/ep01.srt", "/src/ep01.smi"])
    def test_drop_subtitle_hints_no_path(self, tab, name):
        event = MagicMock()
        with patch(_URLS, return_value=[_url(name)]):
            tab.dropEvent(event)
        assert tab.volume_file_selector.get_path() == ""
        assert "Reading → Subtitle Files" in tab.log_widget.text_edit.toPlainText()
        event.acceptProposedAction.assert_called_once()

    def test_drop_none_event_is_noop(self, tab):
        tab.dropEvent(None)  # must not raise
        assert tab.volume_file_selector.get_path() == ""

    def test_drag_enter_accepts_folder_manga_novel_and_subtitle(self, tmp_path, tab):
        folder = tmp_path / "d"
        folder.mkdir()
        names = ("/src/a.mokuro", "/src/a.cbz", "/src/a.epub", "/src/a.pdf", "/src/a.srt", "/src/a.smi")
        for name in (str(folder), *names):
            event = MagicMock()
            with patch(_URLS, return_value=[_url(name)]):
                tab.dragEnterEvent(event)
            event.acceptProposedAction.assert_called_once()

    def test_drag_enter_none_event_is_noop(self, tab):
        tab.dragEnterEvent(None)  # must not raise


def _manga_document(*, kind: str = "manga", with_images: bool = True) -> ReadingDocument:
    """A two-unit manga document (units share one page image)."""
    ref = ImageRef(Path("/pages/001.png")) if with_images else None
    doc = ReadingDocument(title="Series", kind=kind, series="Series", episode="1")  # type: ignore[arg-type]
    doc.units = [
        ReadingUnit(text="ふきだし", index=0, location_label="p.1", image_ref=ref, block_box=(1, 2, 3, 4)),
        ReadingUnit(text="つづき", index=1, location_label="p.1", image_ref=ref),
    ]
    return doc


class TestCurationContext:
    """D8 (amended): manga builds a page-image context off the parked worker.

    The definition-pane ``lookup_fn`` is always wired from the worker's
    ``curation_processor`` (like novels/subtitles). The media context falls back
    to ``None`` when there is no published document, a book-kind document, or a
    volume with no page images; with no worker at all both are ``None``.
    """

    def test_build_curation_context_is_none_none_without_worker(self, tab):
        # No worker → no processor → no lookup_fn either.
        assert tab._build_curation_context() == (None, None)

    def test_manga_document_yields_page_units_context(self, tab):
        _mine(tab, [_make_ref()])
        doc = _manga_document()
        tab.worker_thread.curation_document = doc

        ctx, lookup_fn = tab._build_curation_context()

        # Definition pane wired from the worker's processor.
        assert lookup_fn is tab.worker_thread.curation_processor.offline_lookup_fn
        assert ctx is not None
        assert ctx.video_file is None
        # Every unit is mapped by index — including imageless ones, so
        # unmatched pages still show their page label in the placeholder.
        assert ctx.page_units == {0: doc.units[0], 1: doc.units[1]}

    def test_the_crop_switch_reaches_the_curator(self, tab):
        """F-11: the curator outlines the card crop only when Card Media crops manga pictures."""
        from dataclasses import replace

        _mine(tab, [_make_ref()])
        tab.worker_thread.curation_document = _manga_document()
        ctx, _lookup = tab._build_curation_context()
        assert ctx is not None and ctx.crop_manga_to_text is False

        tab.config = replace(tab.config, crop_manga_to_text=True)
        ctx, _lookup = tab._build_curation_context()
        assert ctx is not None and ctx.crop_manga_to_text is True

    def test_none_document_falls_back(self, tab):
        _mine(tab, [_make_ref()])
        tab.worker_thread.curation_document = None
        ctx, lookup_fn = tab._build_curation_context()
        assert ctx is None
        assert lookup_fn is tab.worker_thread.curation_processor.offline_lookup_fn

    def test_book_kind_falls_back(self, tab):
        _mine(tab, [_make_ref()])
        tab.worker_thread.curation_document = _manga_document(kind="book")
        ctx, lookup_fn = tab._build_curation_context()
        assert ctx is None
        assert lookup_fn is tab.worker_thread.curation_processor.offline_lookup_fn

    def test_imageless_volume_falls_back(self, tab):
        _mine(tab, [_make_ref()])
        tab.worker_thread.curation_document = _manga_document(with_images=False)
        ctx, lookup_fn = tab._build_curation_context()
        assert ctx is None
        assert lookup_fn is tab.worker_thread.curation_processor.offline_lookup_fn


class TestShutdownRelease:
    """shutdown/release smoke — inherited from the base, exercised on this tab."""

    def test_shutdown_cancels_worker(self, tab):
        _mine(tab, [_make_ref()])
        worker = tab.worker_thread
        tab.shutdown()
        worker.cancel.assert_called_once()  # type: ignore[union-attr]
        assert tab.worker_thread is None

    def test_shutdown_with_nothing_active(self, tab):
        tab.shutdown()  # must not raise

    def test_release_dictionary_resources_when_idle(self, tab):
        processor = tab._processor
        assert tab.release_dictionary_resources() is True
        processor.release_dictionary_resources.assert_called_once()
        assert tab._processor is None
