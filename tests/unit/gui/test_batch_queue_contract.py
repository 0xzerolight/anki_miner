"""Batch gets the same queue contract as the list queues (D28, D29-A, D30).

W5-T8 gave YouTube and Audio a real list — selection, shift-range, ``Ctrl+A``,
Delete, drag reorder, filter chips, a counter and a bulk action bar. Batch kept
a stack of cards in a scroll area, and ran from a snapshot while those cards
stayed editable, so removing a row did not stop it creating that series' cards.

These tests pin the contract without pinning the model: ``BatchQueue`` and its
``QueueItem`` identities are the same objects throughout, because each one
carries the episode receipts that stop a retry re-mining pairs already in Anki.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtWidgets import QListWidget

from anki_miner.gui.widgets.panels.queue_panel import QueuePanel
from anki_miner.gui.widgets.queue_item_widget import QueueItemWidget
from anki_miner.models.batch_queue import BatchQueue, QueueItemStatus


@pytest.fixture
def panel(qapp, qtbot):
    p = QueuePanel(queue=BatchQueue())
    qtbot.addWidget(p)
    yield p
    p.deleteLater()


def _add(panel, name, tmp_path, *, bound=True):
    """Add a row, giving it real folders when it should bind to a queue item."""
    widget = QueueItemWidget(display_name=name, parent=panel.list_widget)
    if bound:
        video = tmp_path / f"{name}-video"
        subs = tmp_path / f"{name}-subs"
        video.mkdir()
        subs.mkdir()
        widget.set_folders(video, subs)
    panel.register_widget(widget)
    return widget


# ---------------------------------------------------------------------------
# The list itself
# ---------------------------------------------------------------------------


def test_the_queue_is_a_selectable_reorderable_list(panel, tmp_path):
    _add(panel, "a", tmp_path)
    _add(panel, "b", tmp_path)

    assert panel.list_widget.selectionMode() is QListWidget.SelectionMode.ExtendedSelection
    assert panel.list_widget.dragDropMode() is QListWidget.DragDropMode.InternalMove
    assert panel.list_widget.count() == 2


def test_selection_actions_operate_on_the_selection_only(panel, tmp_path):
    first = _add(panel, "a", tmp_path)
    _add(panel, "b", tmp_path)

    panel.list_widget.item(0).setSelected(True)
    assert panel.selected_widgets() == [first]

    panel._remove_selected()

    assert [w.display_name for w in panel.queue_item_widgets] == ["b"]
    assert [i.display_name for i in panel.queue.get_all_items()] == ["b"]


def test_hidden_rows_are_never_reached_by_a_selection_action(panel, tmp_path):
    first = _add(panel, "keep", tmp_path)
    _add(panel, "other", tmp_path)
    panel.list_widget.item(0).setSelected(True)
    panel.list_widget.item(1).setSelected(True)

    panel._on_search_changed("keep")

    assert panel.selected_widgets() == [first]


def test_filtering_refreshes_the_selection_once(panel, tmp_path, monkeypatch):
    rows = [_add(panel, name, tmp_path) for name in ("keep", "b", "c", "d")]
    panel.list_widget.selectAll()
    calls = []
    set_selected = rows[0].set_selected
    monkeypatch.setattr(rows[0], "set_selected", lambda value: (calls.append(value), set_selected(value)))

    panel._on_search_changed("keep")

    assert calls == [True]
    assert [w.is_selected() for w in rows] == [True, False, False, False]
    # The signal is live again afterwards.
    panel.list_widget.item(0).setSelected(False)
    assert rows[0].is_selected() is False


def test_reorder_moves_the_model_not_just_the_view(panel, tmp_path):
    first = _add(panel, "a", tmp_path)
    second = _add(panel, "b", tmp_path)
    panel.list_widget.item(1).setSelected(True)

    panel._move_selection(-1)

    assert [w.display_name for w in panel.view_order()] == ["b", "a"]
    assert panel.queue.get_all_items() == [
        panel._items[id(second)],
        panel._items[id(first)],
    ]


@pytest.mark.parametrize(("row", "delta"), [(2, -1), (0, 1)], ids=["alt-up", "alt-down"])
def test_reorder_passes_the_visible_neighbour_not_a_hidden_one(panel, tmp_path, row, delta):
    """Under a search, one press moves the selection past the row shown next to it."""
    _add(panel, "keep-a", tmp_path)
    _add(panel, "other", tmp_path)
    _add(panel, "keep-c", tmp_path)
    panel._on_search_changed("keep")
    panel.list_widget.item(row).setSelected(True)

    panel._move_selection(delta)

    visible = [panel.list_widget.item(i) for i in range(panel.list_widget.count())]
    shown = [panel._widget_at(li).display_name for li in visible if not li.isHidden()]
    assert shown == ["keep-c", "keep-a"]
    assert [i.display_name for i in panel.queue.get_all_items() if i.display_name != "other"] == ["keep-c", "keep-a"]


def test_counter_reports_the_queue_not_the_view(panel, tmp_path):
    _add(panel, "a", tmp_path)
    second = _add(panel, "b", tmp_path)
    second.set_status("error")
    panel._apply_view()

    panel._on_filter_changed("failed")

    assert panel.list_widget.item(0).isHidden()
    assert "2 series" in panel.queue_controls.counter_label.text()
    assert "1 failed" in panel.queue_controls.counter_label.text()


# ---------------------------------------------------------------------------
# Identity: the model is reused, never rebuilt
# ---------------------------------------------------------------------------


def test_an_incomplete_row_stays_unbound(panel, tmp_path):
    _add(panel, "no-folders", tmp_path, bound=False)

    assert panel.queue.get_all_items() == []
    assert panel.runnable_items() == []


def test_a_bound_row_keeps_its_identity_across_runs(panel, tmp_path):
    widget = _add(panel, "a", tmp_path)
    item = panel._items[id(widget)]
    item.committed_pair_keys.add((tmp_path / "ep1.mkv", tmp_path / "ep1.ass"))

    first = panel.runnable_items()
    widget.set_status("error")
    item.status = QueueItemStatus.ERROR
    second = panel.runnable_items()

    assert first == [item]
    assert second == [item]
    # The receipts survive, which is what stops a retry duplicating cards.
    assert item.committed_pair_keys


def test_editing_the_folders_clears_that_row_s_receipts(panel, tmp_path):
    widget = _add(panel, "a", tmp_path)
    item = panel._items[id(widget)]
    item.committed_pair_keys.add((tmp_path / "ep1.mkv", tmp_path / "ep1.ass"))
    item.status = QueueItemStatus.COMPLETED

    new_video = tmp_path / "new-video"
    new_subs = tmp_path / "new-subs"
    new_video.mkdir()
    new_subs.mkdir()
    widget.set_folders(new_video, new_subs)
    panel._bind_widget(widget)

    assert panel._items[id(widget)] is item, "identity must survive an edit"
    assert item.committed_pair_keys == set()
    assert item.status is QueueItemStatus.PENDING


def test_runnable_items_prefers_the_selection_in_view_order(panel, tmp_path):
    _add(panel, "a", tmp_path)
    second = _add(panel, "b", tmp_path)
    panel.list_widget.item(1).setSelected(True)

    assert panel.runnable_items() == [panel._items[id(second)]]


# ---------------------------------------------------------------------------
# The lock (D29-A)
# ---------------------------------------------------------------------------


def test_locking_freezes_every_queue_verb(panel, tmp_path):
    widget = _add(panel, "a", tmp_path)
    panel.list_widget.item(0).setSelected(True)

    panel.set_locked(True)

    assert not panel.clear_button.isEnabled()
    assert not panel.queue_controls.remove_button.isEnabled()
    assert not panel.queue_controls.retry_button.isEnabled()
    assert panel.list_widget.dragDropMode() is QListWidget.DragDropMode.NoDragDrop
    assert panel.queue_controls.lock_label.text() == "Queue locked while processing."

    # And the verbs themselves refuse rather than merely looking disabled.
    panel._remove_selected()
    panel._move_selection(-1)
    panel.add_series(
        display_name="b",
        video_folder=tmp_path / "b-video",
        subtitle_folder=tmp_path / "b-subs",
        subtitle_offset=0.0,
    )
    assert panel.queue_item_widgets == [widget]
    assert len(panel.queue.get_all_items()) == 1


def test_unlocking_restores_the_queue(panel, tmp_path):
    _add(panel, "a", tmp_path)

    panel.set_locked(True)
    panel.set_locked(False)

    assert panel.clear_button.isEnabled()
    assert panel.list_widget.dragDropMode() is QListWidget.DragDropMode.InternalMove
    assert panel.queue_controls.lock_label.isHidden()


def test_a_click_selects_the_row_instead_of_being_swallowed(panel, tmp_path, qtbot):
    """The row covers the list item, so a press it consumes never selects (D28)."""
    from PyQt6.QtCore import QPoint, Qt

    widget = _add(panel, "a", tmp_path)
    _add(panel, "b", tmp_path)
    panel.show()
    qtbot.waitExposed(panel)

    qtbot.mouseClick(widget, Qt.MouseButton.LeftButton, pos=QPoint(4, 4))

    assert panel.selected_widgets() == [widget]


def test_double_click_edits_the_row(panel, tmp_path, monkeypatch):
    """D2: a one-line row has nothing to expand; double-click opens Edit."""
    widget = _add(panel, "a", tmp_path)
    edited: list = []
    monkeypatch.setattr(panel, "_edit_item", edited.append)

    panel.list_widget.itemDoubleClicked.emit(panel._list_items[id(widget)])

    assert edited == [widget]


def test_a_worker_that_never_starts_does_not_strand_the_lock(qtbot, test_config):
    """D29-A locks the queue before the run begins, so the failure path must unlock.

    Without the rollback the panel stays frozen against a run that never
    existed, and there is no thread whose ``finished`` could ever release it.
    """
    from unittest.mock import MagicMock, patch

    from anki_miner.gui.widgets.batch_processing_tab import BatchProcessingTab

    tab = BatchProcessingTab(test_config, MagicMock(), MagicMock())
    qtbot.addWidget(tab)
    tab._show_cancel_state()
    assert not tab.queue_panel.clear_button.isEnabled()

    with patch(
        "anki_miner.gui.workers.batch_queue_worker.BatchQueueWorkerThread",
        side_effect=RuntimeError("no anki fields"),
    ):
        tab._start_queue_worker()

    assert tab.worker_thread is None
    assert tab.queue_panel.clear_button.isEnabled()
    assert not tab._is_processing
    tab.deleteLater()


# ---------------------------------------------------------------------------
# Re-running a completed row
# ---------------------------------------------------------------------------


def test_a_selected_complete_row_is_mined_again_from_scratch(panel, tmp_path):
    widget = _add(panel, "a", tmp_path)
    item = panel._items[id(widget)]
    item.status = QueueItemStatus.COMPLETED
    item.cards_created = 12
    item.committed_pair_keys.add((tmp_path / "ep1.mkv", tmp_path / "ep1.ass"))
    widget.set_status("complete")
    widget.set_cards_created(12)
    panel.list_widget.item(0).setSelected(True)

    assert panel.runnable_items() == [item]
    # The receipts must go, or the worker skips every pair and the re-run is a
    # no-op that instantly reports Complete with 0 cards.
    assert item.committed_pair_keys == set()
    assert item.status is QueueItemStatus.PENDING
    assert item.cards_created == 0
    assert widget.get_status() == "pending"


def test_an_unselected_complete_row_is_left_alone(panel, tmp_path):
    widget = _add(panel, "done", tmp_path)
    pending = _add(panel, "todo", tmp_path)
    done_item = panel._items[id(widget)]
    done_item.status = QueueItemStatus.COMPLETED
    done_item.committed_pair_keys.add((tmp_path / "ep1.mkv", tmp_path / "ep1.ass"))
    widget.set_status("complete")

    # No selection: Mine Queue still means "mine what is not done yet".
    assert panel.runnable_items() == [panel._items[id(pending)]]
    assert done_item.status is QueueItemStatus.COMPLETED
    assert done_item.committed_pair_keys


def test_a_selected_failed_row_still_keeps_its_receipts(panel, tmp_path):
    widget = _add(panel, "a", tmp_path)
    item = panel._items[id(widget)]
    item.status = QueueItemStatus.ERROR
    item.committed_pair_keys.add((tmp_path / "ep1.mkv", tmp_path / "ep1.ass"))
    widget.set_status("error")
    panel.list_widget.item(0).setSelected(True)

    assert panel.runnable_items() == [item]
    assert item.status is QueueItemStatus.PENDING
    assert item.committed_pair_keys, "a retry must not re-mine pairs already in Anki"


def test_has_only_completed_rows_is_true_when_every_bound_row_is_done(panel, tmp_path):
    first = _add(panel, "a", tmp_path)
    second = _add(panel, "b", tmp_path)
    first.set_status("complete")
    second.set_status("complete")

    assert panel.has_only_completed_rows() is True

    second.set_status("pending")
    assert panel.has_only_completed_rows() is False


def test_has_only_completed_rows_is_false_for_an_empty_queue(panel, tmp_path):
    assert panel.has_only_completed_rows() is False
    _add(panel, "unbound", tmp_path, bound=False)
    assert panel.has_only_completed_rows() is False


# ---------------------------------------------------------------------------
# Mine Queue reads the Add Series card and the selection together
# ---------------------------------------------------------------------------


def _batch_tab(qtbot, config):
    from unittest.mock import MagicMock

    from anki_miner.gui.widgets.batch_processing_tab import BatchProcessingTab

    tab = BatchProcessingTab(config, MagicMock(), MagicMock())
    qtbot.addWidget(tab)
    return tab


def _queue_series(tab, tmp_path, name):
    video = tmp_path / f"{name}-video"
    subs = tmp_path / f"{name}-subs"
    video.mkdir()
    subs.mkdir()
    tab.video_folder_selector.set_path(str(video))
    tab.subtitle_folder_selector.set_path(str(subs))
    item = tab._add_series_from_pickers()
    assert item is not None
    return item


def _capture_run(tab, monkeypatch):
    runs: list = []
    monkeypatch.setattr(tab, "_start_queue_worker", lambda: runs.append(list(tab._run_selection)))
    return runs


def test_mine_queue_with_a_selection_still_mines_the_folded_series(qtbot, test_config, tmp_path, monkeypatch):
    """A filled Add Series card is intent even while a row is still selected."""
    tab = _batch_tab(qtbot, test_config)
    a = _queue_series(tab, tmp_path, "A")
    tab.queue_panel.set_processing_item_complete(a.id, 3)
    a.status = QueueItemStatus.COMPLETED
    tab.queue_panel.list_widget.item(0).setSelected(True)
    (tmp_path / "B-video").mkdir()
    (tmp_path / "B-subs").mkdir()
    tab.video_folder_selector.set_path(str(tmp_path / "B-video"))
    tab.subtitle_folder_selector.set_path(str(tmp_path / "B-subs"))
    runs = _capture_run(tab, monkeypatch)

    tab._process_queue()

    b = next(i for i in tab.batch_queue.get_all_items() if i is not a)
    assert len(runs) == 1
    assert b in runs[0]


def test_a_series_whose_folder_is_gone_is_skipped_not_mined(qtbot, test_config, tmp_path, monkeypatch):
    """The run matches the skip banner: a vanished folder is left out of it."""
    import shutil

    tab = _batch_tab(qtbot, test_config)
    _queue_series(tab, tmp_path, "A")
    b = _queue_series(tab, tmp_path, "B")
    shutil.rmtree(tmp_path / "A-video")
    runs = _capture_run(tab, monkeypatch)

    tab._process_queue()

    assert runs == [[b]]
    issue = tab.issue_banner().current_issue()
    assert issue is not None
    assert "A-video" in issue.summary and "skipped" in issue.summary


def test_retry_selected_mines_the_failed_rows_it_reset(qtbot, test_config, tmp_path, monkeypatch):
    """The button says "and mine them again": only the failed rows run, finished ones stay finished."""
    tab = _batch_tab(qtbot, test_config)
    failed = _queue_series(tab, tmp_path, "failed")
    done = _queue_series(tab, tmp_path, "done")
    panel = tab.queue_panel
    failed.status = QueueItemStatus.ERROR
    panel.set_item_status(failed.id, "error")
    done.status = QueueItemStatus.COMPLETED
    panel.set_item_status(done.id, "complete")
    runs = _capture_run(tab, monkeypatch)
    panel.list_widget.selectAll()

    panel.queue_controls.retry_button.click()

    assert runs == [[failed]]
    assert done.status is QueueItemStatus.COMPLETED
