"""Tests for the subtitles sub-tab of the Reading tab.

``ReadingSubtitlesTab`` mines the listed subtitle files sequentially over the
shared ``_ReadingMiningTabBase`` lifecycle — one row-backed ``ReadingQueueItem``
per file, composed into a single whole-run progress bar (the manga pattern).
Behaviour under test:

* File-list management: Add (deduped), Remove Selected, Clear; drops append
  ALL dropped subtitle files; manga/novel drops earn a cross-tab hint.
* Start: each new listed file is classified by ``detect`` into one row-backed item;
  the whole list launches as one run.
* Per-item signals are READ-ONLY on item state (the worker owns the lifecycle):
  they compose the whole-run bar + log outcomes, never write status.
* Cleanup restores the Cancel button and the progress bar on every exit path.
* Curation context has no media (``None``) but wires the definition-pane
  ``lookup_fn`` from the worker's ``curation_processor``.

Qt threads are never started — ``ReadingQueueWorker`` is class-level patched at
the base module so ``start()`` is a no-op and constructor kwargs can be
inspected.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtCore import Qt

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import SetupError
from anki_miner.gui.utils import queue_state_store
from anki_miner.gui.utils.queue_state_store import QueueItemSnapshot, QueueSnapshot
from anki_miner.gui.widgets.reading_subtitles_tab import ReadingSubtitlesTab
from anki_miner.models.mining_queue import ReadyItemStatus
from anki_miner.models.reading import ReadingSourceRef
from anki_miner.models.reading_queue import ReadingQueueItem

_WORKER_TARGET = "anki_miner.gui.widgets._reading_mining_base.ReadingQueueWorker"
_DETECT = "anki_miner.gui.widgets._reading_mining_base.detector.detect"
_URLS = "anki_miner.gui.widgets.reading_subtitles_tab.urls_from_event"


@pytest.fixture
def tab(qtbot, test_config: AnkiMinerConfig):
    """Instantiate a ReadingSubtitlesTab with the queue worker class patched."""
    with patch(_WORKER_TARGET, autospec=False) as queue_cls:
        queue_cls.side_effect = lambda *a, **kw: MagicMock(name="QueueWorker")

        widget = ReadingSubtitlesTab(
            config=test_config,
            processor=MagicMock(name="EpisodeProcessor"),
            presenter=MagicMock(name="Presenter"),
        )
        qtbot.addWidget(widget)
        widget._queue_worker_cls = queue_cls  # type: ignore[attr-defined]
        try:
            yield widget
        finally:
            widget.deleteLater()


def _make_ref(title: str = "Ep01") -> ReadingSourceRef:
    return ReadingSourceRef(
        kind="subtitle",
        path=Path(f"/src/{title}.srt"),
        image_root=None,
        title=title,
        volume=None,
    )


def _url(local_path: str):
    """A fake QUrl whose toLocalFile returns *local_path*."""
    u = MagicMock()
    u.toLocalFile.return_value = local_path
    return u


def _sub_file(tmp_path: Path, name: str = "Ep01.srt") -> Path:
    sub = tmp_path / name
    sub.write_text("dummy", encoding="utf-8")
    return sub


def _mine(tab, paths: list[Path]):
    """List *paths*, patch ``detect`` to one subtitle ref per path, click Mine."""
    tab._add_paths(paths)
    with patch(_DETECT, side_effect=lambda p: [_make_ref(Path(p).stem)]):
        tab._on_mine_clicked()


class TestInitialState:
    """Idle tab: Mine visible, Cancel hidden, empty list."""

    def test_buttons_idle(self, tab):
        assert not tab.mine_button.isHidden()
        assert tab.cancel_button.isHidden()
        assert tab.worker_thread is None

    def test_review_checkbox_default_unchecked(self, tab):
        assert tab.review_words_checkbox.isChecked() is False

    def test_list_starts_empty(self, tab):
        assert tab.file_list.count() == 0
        assert tab.mine_button.isEnabled()

    def test_no_section_header_repeats_the_tab(self, tab):
        """A20: the sub-tab already says "Subtitle Files"; the card has no heading."""
        from anki_miner.gui.widgets.enhanced import SectionHeader

        assert tab.findChildren(SectionHeader) == []


class TestFileList:
    """Add/Remove/Clear list management with dedupe."""

    def test_add_paths_appends_in_order(self, tab, tmp_path):
        a, b = _sub_file(tmp_path, "a.srt"), _sub_file(tmp_path, "b.ass")
        tab._add_paths([a, b])
        assert tab.listed_paths() == [a, b]

    def test_add_paths_dedupes(self, tab, tmp_path):
        a = _sub_file(tmp_path, "a.srt")
        tab._add_paths([a])
        tab._add_paths([a, a])
        assert tab.listed_paths() == [a]

    def test_remove_selected(self, tab, tmp_path):
        a, b = _sub_file(tmp_path, "a.srt"), _sub_file(tmp_path, "b.srt")
        tab._add_paths([a, b])
        tab.file_list.setCurrentRow(0)
        tab._on_remove_selected_clicked()
        assert tab.listed_paths() == [b]

    def test_clear(self, tab, tmp_path):
        tab._add_paths([_sub_file(tmp_path, "a.srt")])
        tab._on_clear_clicked()
        assert tab.listed_paths() == []


class TestMidRunSkip:
    """Mid-run Remove/Clear route dropped rows to the worker's skip channel."""

    def test_remove_and_clear_enabled_mid_run(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path, "Ep01.srt")])
        assert tab.worker_thread is not None
        assert tab.remove_selected_button.isEnabled()
        assert tab.clear_button.isEnabled()

    def test_remove_during_run_skips_item_in_worker(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path, "Ep01.srt"), _sub_file(tmp_path, "Ep02.srt")])
        worker = tab.worker_thread
        tab._on_item_started(0)  # Ep01 in flight
        item2 = tab._run_items[1]

        tab.file_list.setCurrentRow(1)
        tab._on_remove_selected_clicked()

        worker.try_skip_item.assert_called_once_with(item2)
        assert [p.name for p in tab.listed_paths()] == ["Ep01.srt"]

    def test_remove_leaves_in_flight_row_in_place(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path, "Ep01.srt")])
        worker = tab.worker_thread
        tab._run_items[0].status = tab._status_processing
        tab._on_item_started(0)  # Ep01 in flight

        tab.file_list.setCurrentRow(0)
        tab._on_remove_selected_clicked()

        assert [p.name for p in tab.listed_paths()] == ["Ep01.srt"]
        worker.try_skip_item.assert_not_called()

    @pytest.mark.parametrize("status", [ReadyItemStatus.COMPLETED, ReadyItemStatus.ERROR])
    @pytest.mark.parametrize("clear", [False, True])
    def test_a_finished_row_is_removable_mid_run(self, tab, tmp_path, status, clear):
        _mine(tab, [_sub_file(tmp_path, "Ep01.srt"), _sub_file(tmp_path, "Ep02.srt")])
        # Like the real worker, which never releases a claim.
        tab.worker_thread.try_skip_item.return_value = False
        item1, item2 = tab._run_items
        item1.status = status
        item2.status = tab._status_processing

        if clear:
            tab._on_clear_clicked()
        else:
            tab.file_list.setCurrentRow(0)
            tab._on_remove_selected_clicked()

        assert [p.name for p in tab.listed_paths()] == ["Ep02.srt"]

    def test_clear_during_run_preserves_in_flight_and_skips_rest(self, tab, tmp_path):
        _mine(
            tab,
            [
                _sub_file(tmp_path, "Ep01.srt"),
                _sub_file(tmp_path, "Ep02.srt"),
                _sub_file(tmp_path, "Ep03.srt"),
            ],
        )
        worker = tab.worker_thread
        tab._run_items[0].status = tab._status_processing
        tab._on_item_started(0)  # Ep01 in flight
        item2, item3 = tab._run_items[1], tab._run_items[2]

        tab._on_clear_clicked()

        assert [p.name for p in tab.listed_paths()] == ["Ep01.srt"]
        skipped = {c.args[0] for c in worker.try_skip_item.call_args_list}
        assert skipped == {item2, item3}

    def test_clear_refused_by_worker_claim_preserves_row(self, tab, tmp_path):
        """A claim won after Clear's status read, so refused skip keeps the row."""
        _mine(tab, [_sub_file(tmp_path, "Ep01.srt"), _sub_file(tmp_path, "Ep02.srt")])
        worker = tab.worker_thread
        item1, item2 = tab._run_items
        worker.try_skip_item.side_effect = lambda item: item is item2
        assert tab._running_item is None

        tab._on_clear_clicked()

        assert [p.name for p in tab.listed_paths()] == ["Ep01.srt"]
        assert [c.args[0] for c in worker.try_skip_item.call_args_list] == [item2, item1]


class TestDragDrop:
    """Tab-level drops: subtitles append (all of them), other kinds hint."""

    def test_drop_appends_all_subtitle_files(self, tab, tmp_path):
        a, b = _sub_file(tmp_path, "a.srt"), _sub_file(tmp_path, "b.vtt")
        event = MagicMock()
        with patch(_URLS, return_value=[_url(str(a)), _url(str(b))]):
            tab.dropEvent(event)
        assert tab.listed_paths() == [a, b]
        event.acceptProposedAction.assert_called_once()

    def test_drop_takes_lrc_lyrics(self, tab, tmp_path):
        song = _sub_file(tmp_path, "song.lrc")
        event = MagicMock()
        with patch(_URLS, return_value=[_url(str(song))]):
            tab.dropEvent(event)
        assert tab.listed_paths() == [song]
        assert ".lrc" in tab.add_files_button.toolTip()

    def test_drop_dedupes_against_list(self, tab, tmp_path):
        a = _sub_file(tmp_path, "a.srt")
        tab._add_paths([a])
        event = MagicMock()
        with patch(_URLS, return_value=[_url(str(a))]):
            tab.dropEvent(event)
        assert tab.listed_paths() == [a]

    def test_manga_drop_hints(self, tab, tmp_path):
        vol = tmp_path / "vol1.mokuro"
        event = MagicMock()
        with patch(_URLS, return_value=[_url(str(vol))]):
            tab.dropEvent(event)
        assert tab.listed_paths() == []
        assert tab.issue_banner().current_issue().summary == "Manga is mined in the Manga tab."

    @pytest.mark.parametrize("name", ["book.epub", "book.pdf"])
    def test_novel_drop_hints(self, tab, tmp_path, name):
        book = tmp_path / name
        event = MagicMock()
        with patch(_URLS, return_value=[_url(str(book))]):
            tab.dropEvent(event)
        assert tab.listed_paths() == []
        assert tab.issue_banner().current_issue().summary == "Novels are mined in the Novels tab."

    def test_drag_enter_accepts_subtitle(self, tab, tmp_path):
        event = MagicMock()
        with patch(_URLS, return_value=[_url(str(tmp_path / "a.srt"))]):
            tab.dragEnterEvent(event)
        event.acceptProposedAction.assert_called_once()

    @pytest.mark.parametrize("name", ["book.epub", "book.pdf"])
    def test_drag_enter_accepts_foreign_kinds_for_hinting(self, tab, tmp_path, name):
        event = MagicMock()
        with patch(_URLS, return_value=[_url(str(tmp_path / name))]):
            tab.dragEnterEvent(event)
        event.acceptProposedAction.assert_called_once()

    def test_drag_enter_ignores_unrelated(self, tab, tmp_path):
        event = MagicMock()
        with patch(_URLS, return_value=[_url(str(tmp_path / "movie.mp4"))]):
            tab.dragEnterEvent(event)
        event.acceptProposedAction.assert_not_called()

    def test_list_widget_drops_disabled(self, tab):
        # QListWidget must not swallow drops before the tab handler sees them.
        assert tab.file_list.acceptDrops() is False


class TestStartRun:
    """The listed files launch as one sequential run of row-backed items."""

    def test_mine_builds_one_item_per_file(self, tab, tmp_path):
        queue_cls = tab._queue_worker_cls
        _mine(tab, [_sub_file(tmp_path, "Ep01.srt"), _sub_file(tmp_path, "Ep02.srt")])

        assert queue_cls.call_count == 1
        items = queue_cls.call_args.kwargs["items"]
        assert [i.title for i in items] == ["Ep01", "Ep02"]
        assert all(i.kind == "subtitle" for i in items)
        assert tab.worker_thread is not None
        tab.worker_thread.start.assert_called_once()

    def test_empty_list_warns_no_run(self, tab):
        queue_cls = tab._queue_worker_cls
        tab._on_mine_clicked()
        queue_cls.assert_not_called()
        assert "at least one" in tab.log_widget.text_edit.toPlainText()

    def test_missing_file_warns_no_run(self, tab, tmp_path):
        queue_cls = tab._queue_worker_cls
        tab._add_paths([tmp_path / "ghost.srt"])
        tab._on_mine_clicked()
        queue_cls.assert_not_called()
        assert "no longer exists" in tab.log_widget.text_edit.toPlainText()
        issue = tab.issue_banner().current_issue()
        assert issue.summary == "A listed file no longer exists."
        assert issue.details == str(tmp_path / "ghost.srt")

    def test_detect_error_surfaced_no_run(self, tab, tmp_path):
        queue_cls = tab._queue_worker_cls
        tab._add_paths([_sub_file(tmp_path)])
        with patch(_DETECT, side_effect=SetupError("No subtitle cues found in 'Ep01.srt'")):
            tab._on_mine_clicked()
        queue_cls.assert_not_called()
        assert "No subtitle cues" in tab.log_widget.text_edit.toPlainText()

    def test_run_refused_while_worker_active(self, tab, tmp_path):
        queue_cls = tab._queue_worker_cls
        _mine(tab, [_sub_file(tmp_path)])
        assert queue_cls.call_count == 1
        _mine(tab, [_sub_file(tmp_path, "Ep02.srt")])
        assert queue_cls.call_count == 1  # second click refused

    def test_curation_callback_gated_on_checkbox(self, tab, tmp_path):
        queue_cls = tab._queue_worker_cls
        tab.review_words_checkbox.setChecked(True)
        _mine(tab, [_sub_file(tmp_path)])
        assert queue_cls.call_args.kwargs["curation_callback"] == tab._curation_bridge

    def test_start_resets_bar_and_swaps_buttons(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path)])
        assert tab.mine_button.isHidden()
        assert not tab.cancel_button.isHidden()
        assert not tab.add_files_button.isEnabled()
        assert "Starting" in tab.overall_progress_widget.status_label.text()


class TestQueueRecovery:
    def test_snapshot_preserves_live_item_outcomes(self, tab, tmp_path):
        processing_path = _sub_file(tmp_path, "processing.srt")
        failed_path = _sub_file(tmp_path, "failed.srt")
        tab._add_paths([processing_path, failed_path])
        processing = ReadingQueueItem(
            source=ReadingSourceRef(kind="subtitle", path=processing_path, title="processing"),
            title="processing",
            kind="subtitle",
            status=ReadyItemStatus.PROCESSING,
            cards_created=2,
        )
        failed = ReadingQueueItem(
            source=ReadingSourceRef(kind="subtitle", path=failed_path, title="failed"),
            title="failed",
            kind="subtitle",
            status=ReadyItemStatus.ERROR,
            cards_created=3,
            error_message="Anki unavailable",
        )
        tab.file_list.item(0).setData(Qt.ItemDataRole.UserRole, processing)
        tab.file_list.item(1).setData(Qt.ItemDataRole.UserRole, failed)

        snapshot = tab.queue_snapshot()

        assert [row.status for row in snapshot.items] == [
            queue_state_store.STATUS_INTERRUPTED,
            queue_state_store.STATUS_ERROR,
        ]
        assert snapshot.items[0].result_count == 2
        assert snapshot.items[1].result_count == 3
        assert snapshot.items[1].error == "Anki unavailable"

    def test_restore_holds_interrupted_item_until_the_next_mine(self, tab, tmp_path):
        interrupted_path = _sub_file(tmp_path, "interrupted.srt")
        ready_path = _sub_file(tmp_path, "ready.srt")
        interrupted_ref = ReadingSourceRef(kind="subtitle", path=interrupted_path, title="interrupted")
        ready_ref = ReadingSourceRef(kind="subtitle", path=ready_path, title="ready")
        interrupted_source = queue_state_store.reading_source(interrupted_ref)
        ready_source = queue_state_store.reading_source(ready_ref)
        assert interrupted_source is not None
        assert ready_source is not None
        snapshot = QueueSnapshot(
            key=tab.QUEUE_STATE_KEY,
            items=(
                QueueItemSnapshot(
                    item_id="interrupted",
                    source=interrupted_source,
                    status=queue_state_store.STATUS_INTERRUPTED,
                    result_count=2,
                ),
                QueueItemSnapshot(
                    item_id="ready",
                    source=ready_source,
                    status=queue_state_store.STATUS_READY,
                ),
            ),
        )

        tab._launch_run = MagicMock(return_value=False)

        assert tab.restore_queue_snapshot(snapshot) == 2

        # Restore never starts a run by itself; the row waits, marked interrupted.
        tab._launch_run.assert_not_called()
        interrupted = tab.file_list.item(0).data(Qt.ItemDataRole.UserRole)
        assert interrupted.status is ReadyItemStatus.ERROR
        assert interrupted.cards_created == 2
        assert interrupted.error_message == "Interrupted when Anki Miner closed"

        launched: list[ReadingQueueItem] = []
        tab._detect_or_report = MagicMock(
            side_effect=lambda path: [ReadingSourceRef(kind="subtitle", path=path, title=path.stem)]
        )
        tab._launch_run = MagicMock(side_effect=lambda items: launched.extend(items) or False)

        tab._on_mine_clicked()

        # D16-C: an explicit Mine runs the interrupted row again, in list order.
        assert [item.title for item in launched] == ["interrupted", "ready"]
        assert launched[0] is interrupted
        assert interrupted.status is ReadyItemStatus.READY
        assert interrupted.error_message is None

    def test_mine_refuses_only_when_every_row_is_completed(self, tab, tmp_path):
        sources = []
        for name in ("one", "two"):
            source = queue_state_store.reading_source(
                ReadingSourceRef(kind="subtitle", path=_sub_file(tmp_path, f"{name}.srt"), title=name)
            )
            assert source is not None
            sources.append(source)
        snapshot = QueueSnapshot(
            key=tab.QUEUE_STATE_KEY,
            items=tuple(
                QueueItemSnapshot(item_id=str(i), source=source, status=queue_state_store.STATUS_COMPLETED)
                for i, source in enumerate(sources)
            ),
        )

        assert tab.restore_queue_snapshot(snapshot) == 2
        tab._launch_run = MagicMock()

        # A04: Mine stays offered; the click explains why nothing runs.
        assert tab.mine_button.isEnabled()
        tab.mine_button.click()
        tab._launch_run.assert_not_called()
        assert tab.issue_banner().current_issue().summary == (
            "Every listed file has been mined. Add more files, or Clear the list."
        )

    def test_mine_reruns_interrupted_row_and_skips_completed_one(self, tab, tmp_path):
        completed_path = _sub_file(tmp_path, "completed.srt")
        interrupted_path = _sub_file(tmp_path, "interrupted.srt")
        completed_source = queue_state_store.reading_source(
            ReadingSourceRef(kind="subtitle", path=completed_path, title="completed")
        )
        interrupted_source = queue_state_store.reading_source(
            ReadingSourceRef(kind="subtitle", path=interrupted_path, title="interrupted")
        )
        assert completed_source is not None
        assert interrupted_source is not None
        snapshot = QueueSnapshot(
            key=tab.QUEUE_STATE_KEY,
            items=(
                QueueItemSnapshot(
                    item_id="completed",
                    source=completed_source,
                    status=queue_state_store.STATUS_COMPLETED,
                ),
                QueueItemSnapshot(
                    item_id="interrupted",
                    source=interrupted_source,
                    status=queue_state_store.STATUS_INTERRUPTED,
                ),
            ),
        )

        assert tab.restore_queue_snapshot(snapshot) == 2
        launched: list[ReadingQueueItem] = []
        tab._launch_run = MagicMock(side_effect=lambda items: launched.extend(items) or False)

        tab.mine_button.click()

        assert [item.title for item in launched] == ["interrupted"]
        assert tab.file_list.item(0).data(Qt.ItemDataRole.UserRole).status is ReadyItemStatus.COMPLETED
        assert tab.issue_banner().current_issue() is None

    def test_a_mined_file_that_is_gone_does_not_block_new_ones(self, tab, tmp_path):
        queue_cls = tab._queue_worker_cls
        done_path = _sub_file(tmp_path, "done.srt")
        _mine(tab, [done_path])
        queue_cls.call_args.kwargs["items"][0].status = ReadyItemStatus.COMPLETED
        tab._on_worker_finished()
        done_path.unlink()

        _mine(tab, [_sub_file(tmp_path, "new.srt")])

        assert tab.issue_banner().current_issue() is None
        assert [item.title for item in queue_cls.call_args.kwargs["items"]] == ["new"]

    def test_mine_reruns_a_row_that_failed_this_session(self, tab, tmp_path):
        queue_cls = tab._queue_worker_cls
        failed_path = _sub_file(tmp_path, "failed.srt")
        done_path = _sub_file(tmp_path, "done.srt")
        _mine(tab, [failed_path, done_path])
        failed, done = queue_cls.call_args.kwargs["items"]
        # The worker records the outcomes on the row-backed items, then the run ends.
        failed.status = ReadyItemStatus.ERROR
        failed.error_message = "AnkiConnect is not reachable"
        failed.cards_created = 1
        done.status = ReadyItemStatus.COMPLETED
        done.cards_created = 4
        tab._on_worker_finished()
        assert tab.worker_thread is None

        with patch(_DETECT) as detect:
            tab._on_mine_clicked()
        detect.assert_not_called()  # rows keep their item; nothing is re-detected

        assert queue_cls.call_count == 2
        assert queue_cls.call_args.kwargs["items"] == [failed]
        assert failed.status is ReadyItemStatus.READY
        assert failed.error_message is None
        assert done.status is ReadyItemStatus.COMPLETED
        assert tab.file_list.item(0).data(Qt.ItemDataRole.UserRole) is failed

    def test_re_adding_a_listed_errored_path_adds_no_row(self, tab, tmp_path):
        path = _sub_file(tmp_path, "failed.srt")
        _mine(tab, [path])
        item = tab._queue_worker_cls.call_args.kwargs["items"][0]
        item.status = ReadyItemStatus.ERROR
        item.error_message = "AnkiConnect is not reachable"
        tab._on_worker_finished()

        tab._add_paths([path])

        assert tab.listed_paths() == [path]
        assert tab.file_list.item(0).data(Qt.ItemDataRole.UserRole) is item


class TestItemSlots:
    """Per-item slots are READ-ONLY on item state and compose the run bar."""

    def test_item_started_multi_file_status(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path, "Ep01.srt"), _sub_file(tmp_path, "Ep02.srt")])
        tab._on_item_started(0)
        assert "1/2" in tab.overall_progress_widget.status_label.text()
        assert "Ep01" in tab.overall_progress_widget.status_label.text()

    def test_item_started_single_file_plain_title(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path, "Ep01.srt")])
        tab._on_item_started(0)
        status = tab.overall_progress_widget.status_label.text()
        assert "Ep01" in status
        assert "1/1" not in status

    def test_item_progress_names_the_file_without_moving_the_bar(self, tab, tmp_path):
        """D18: the bar counts finished files; a half-done file is not one."""
        _mine(tab, [_sub_file(tmp_path, "Ep01.srt"), _sub_file(tmp_path, "Ep02.srt")])
        tab._on_item_started(1)
        tab._on_item_progress(1, "Definitions")
        assert tab.overall_progress_widget.progress_bar.value() == 0
        assert "Definitions" in tab.overall_progress_widget.status_label.text()

    def test_item_progress_never_starts_a_marquee(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path)])
        tab._on_item_started(0)
        tab._on_item_progress(0, "Working")
        tab._on_item_progress(0, "Still working")
        assert tab.overall_progress_widget.progress_bar.maximum() == 100
        assert "Still working" in tab.overall_progress_widget.status_label.text()

    def test_item_finished_success_logs_and_forwards(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path)])
        result = MagicMock(cards_created=7)
        tab._on_item_finished(0, result, None, 1)
        assert "7 cards" in tab.log_widget.text_edit.toPlainText()
        tab._presenter.show_processing_result.assert_called_once_with(result)

    def test_item_finished_error_logged(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path)])
        tab._on_item_finished(0, None, "boom", 1)
        assert "boom" in tab.log_widget.text_edit.toPlainText()

    def test_view_details_names_the_file_behind_each_error(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path, "Ep01.srt"), _sub_file(tmp_path, "Ep02.srt")])
        tab._on_item_finished(0, None, "boom", 1)
        tab._on_item_finished(1, None, "bang", 1)
        tab._on_worker_finished()
        assert tab._receipt_widget.receipt.aggregate_result().errors == ["Ep01: boom", "Ep02: bang"]

    def test_item_finished_cancel_logs_info_not_success(self, tab, tmp_path):
        from anki_miner.models import CANCELLED_ERROR

        _mine(tab, [_sub_file(tmp_path)])
        result = MagicMock(cards_created=0, errors=[CANCELLED_ERROR])
        tab._on_item_finished(0, result, None, 1)
        log = tab.log_widget.text_edit.toPlainText()
        assert "Cancelled" in log
        assert "Mined" not in log
        tab._presenter.show_processing_result.assert_not_called()

    def test_item_finished_does_not_write_state(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path)])
        item = tab._run_items[0]
        status_before = item.status
        tab._on_item_finished(0, MagicMock(cards_created=1), None, 1)
        assert item.status is status_before  # slot never writes item state

    def test_out_of_range_idx_is_noop(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path)])
        tab._on_item_started(99)
        tab._on_item_finished(99, None, "x", 1)  # must not raise

    def test_queue_finished_logs_only_for_multi(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path)])
        tab._on_queue_finished()
        assert "Finished" not in tab.log_widget.text_edit.toPlainText()

        tab._on_worker_finished()  # release the run
        tab._on_clear_clicked()  # the list persists across runs — start fresh
        _mine(tab, [_sub_file(tmp_path, "a.srt"), _sub_file(tmp_path, "b.srt")])
        tab._run_items[0].status = ReadyItemStatus.COMPLETED
        tab._run_items[1].status = ReadyItemStatus.ERROR
        tab._on_queue_finished()
        assert "Done: 1 succeeded, 1 failed." in tab.log_widget.text_edit.toPlainText()

    def test_queue_finished_does_not_count_untouched_items(self, tab, tmp_path):
        _mine(
            tab,
            [
                _sub_file(tmp_path, "a.srt"),
                _sub_file(tmp_path, "b.srt"),
                _sub_file(tmp_path, "c.srt"),
            ],
        )
        tab._run_items[0].status = ReadyItemStatus.COMPLETED

        tab._on_queue_finished()

        log = tab.log_widget.text_edit.toPlainText()
        assert "Done: 1 succeeded, 0 failed." in log
        assert "Finished 3 subtitle files" not in log

    def test_a_cancelled_run_is_not_reported_as_done(self, tab, tmp_path):
        """``queue_finished`` fires on the cancel break too.

        Its counts cover only the files the loop reached, so the clean-path
        lead claimed a three-file run finished after one.
        """
        _mine(
            tab,
            [
                _sub_file(tmp_path, "a.srt"),
                _sub_file(tmp_path, "b.srt"),
                _sub_file(tmp_path, "c.srt"),
            ],
        )
        tab._run_items[0].status = ReadyItemStatus.COMPLETED
        tab._on_cancel_clicked()

        tab._on_queue_finished()

        log = tab.log_widget.text_edit.toPlainText()
        assert "Stopped: 1 succeeded, 0 failed." in log
        assert "Done:" not in log


class TestCleanup:
    """Cleanup restores buttons/bar on every run-exit path."""

    def test_cleanup_restores_buttons_and_bar(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path)])
        tab._on_worker_finished()
        assert not tab.mine_button.isHidden()
        assert tab.cancel_button.isHidden()
        assert tab.add_files_button.isEnabled()

    def test_cancel_disables_button_and_cancels_worker(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path)])
        worker = tab.worker_thread
        tab._on_cancel_clicked()
        worker.cancel.assert_called_once()
        assert not tab.cancel_button.isEnabled()


class TestCurationContext:
    """Subtitle curation has no media context but wires the definition pane."""

    def test_build_curation_context_wires_lookup_fn(self, tab, tmp_path):
        _mine(tab, [_sub_file(tmp_path)])
        ctx, lookup_fn = tab._build_curation_context()
        assert ctx is None
        assert lookup_fn is tab.worker_thread.curation_processor.offline_lookup_fn
