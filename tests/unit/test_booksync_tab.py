"""BookSyncTab (Utilities → Audiobook Sync).

Same harness as tests/unit/test_subtitle_creation_tab.py: engine probe and
worker class patched at the tab's import site; no ffmpeg, no ASR. The shared
``_ToolTabBase`` contract (mode toggle, Output row, worker lifecycle) is tested
once in ``test_tool_tab_contract.py``.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from anki_miner.exceptions import SetupError
from anki_miner.gui.widgets.booksync_tab import BookSyncTab
from anki_miner.models import TerminalOutcome
from tests.unit._tool_tab_harness import make_config as _make_config

_ENGINE_AVAILABLE = "anki_miner.services.asr._engine.available"
_USABLE_MODEL = "anki_miner.gui.widgets.booksync_tab.usable_model_installed"
_OS_ACCESS = "anki_miner.gui.widgets._tool_tab_base.os.access"
_WORKER_CLS = "anki_miner.gui.widgets.booksync_tab.BookSyncWorker"


class _FakeWorker:
    instances: list[_FakeWorker] = []

    def __init__(self, *args, **kwargs):
        self.args, self.kwargs = args, kwargs
        for name in (
            "file_started",
            "file_progress",
            "file_finished",
            "file_skipped",
            "queue_finished",
            "error",
            "book_report",
            "gpu_fallback",
            "finished",
        ):
            setattr(self, name, MagicMock())
        self.deleteLater = MagicMock()
        self._started = False
        self._cancelled = False
        _FakeWorker.instances.append(self)

    def start(self):
        self._started = True

    def cancel(self):
        self._cancelled = True

    def isRunning(self):
        return self._started and not self._cancelled

    def wait(self, *a):
        return True


def _make_tab(config, qtbot) -> BookSyncTab:
    with patch(_ENGINE_AVAILABLE, return_value=True):
        tab = BookSyncTab(config)
        assert tab._availability_worker.wait(3000)
        qtbot.waitUntil(tab.sync_button.isEnabled, timeout=3000)
    qtbot.addWidget(tab)
    return tab


def _inputs(tmp_path: Path, *, folder: bool = False) -> tuple[Path, Path]:
    book = tmp_path / "neko.epub"
    book.write_bytes(b"PK")
    if folder:
        audio_dir = tmp_path / "audio"
        audio_dir.mkdir()
        for name in ("10.mp3", "2.mp3", "1.mp3", "notes.txt", "._1.mp3"):
            (audio_dir / name).write_bytes(b"x")
        return audio_dir, book
    audio = tmp_path / "neko.m4b"
    audio.write_bytes(b"x")
    return audio, book


@pytest.fixture(autouse=True)
def _reset_fake_worker():
    _FakeWorker.instances.clear()


def test_construction_and_identity(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab.TASK_ID == "tools.booksync"
    assert tab.TASK_OWNER.subtab == "booksync"
    assert tab.OUTPUT_HISTORY_KEY == "tools.booksync.output"
    assert tab.file_selector._history_key == "tools.booksync.inputs"
    assert tab.book_selector._history_key == "tools.booksync.inputs"
    assert not tab.folder_selector.isVisibleTo(tab)


def test_engine_unavailable_disables_sync_and_shows_notice(qtbot, tmp_path):
    with patch(_ENGINE_AVAILABLE, return_value=False):
        tab = BookSyncTab(_make_config(tmp_path))
        qtbot.addWidget(tab)
        assert tab._availability_worker.wait(3000)
        qtbot.waitUntil(lambda: not tab.engine_notice_label.isHidden(), timeout=3000)
    assert not tab.sync_button.isEnabled()


def test_sync_refuses_without_a_book(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    audio, _ = _inputs(tmp_path)
    tab.file_selector.set_path(str(audio))
    with patch(_WORKER_CLS, _FakeWorker):
        tab._on_sync()
    assert _FakeWorker.instances == []
    assert tab.issue_banner().current_issue() is not None


def test_sync_refuses_a_non_book_file(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    audio, _ = _inputs(tmp_path)
    tab.file_selector.set_path(str(audio))
    wrong = tmp_path / "x.srt"
    wrong.write_text("1", encoding="utf-8")
    tab.book_selector.set_path(str(wrong))
    with patch(_WORKER_CLS, _FakeWorker):
        tab._on_sync()
    assert _FakeWorker.instances == []
    assert tab.issue_banner().current_issue() is not None


def test_single_file_starts_worker_with_audio_book_and_options(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    audio, book = _inputs(tmp_path)
    tab.file_selector.set_path(str(audio))
    tab.book_selector.set_path(str(book))
    tab.overwrite_checkbox.setChecked(True)
    with (
        patch(_WORKER_CLS, _FakeWorker),
        patch(_USABLE_MODEL, return_value=True),
        patch(_ENGINE_AVAILABLE, return_value=True),
    ):
        tab._on_sync()
    worker = _FakeWorker.instances[0]
    assert worker.args[1] == [audio] and worker.args[2] == book
    assert worker.kwargs == {"output_dir": None, "overwrite": True}
    assert worker._started and tab.worker_thread is worker
    assert not tab.sync_button.isEnabled() and not tab.cancel_button.isHidden()
    assert tab._item_total() == 1


def test_a_book_that_will_not_open_is_named_in_the_banner(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab._total_files = 1
    tab.worker_thread = MagicMock(fatal_exception=SetupError("'X.epub' is DRM-protected and cannot be mined."))

    tab._on_run_error("'X.epub' is DRM-protected and cannot be mined.")

    issue = tab.issue_banner().current_issue()
    assert issue.summary == "The book could not be opened."
    assert issue.details == "'X.epub' is DRM-protected and cannot be mined."
    tab.worker_thread = None


def test_folder_mode_natural_sorts_and_filters(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    audio_dir, book = _inputs(tmp_path, folder=True)
    tab._on_folder_mode()
    tab.folder_selector.set_path(str(audio_dir))
    tab.book_selector.set_path(str(book))
    with (
        patch(_WORKER_CLS, _FakeWorker),
        patch(_USABLE_MODEL, return_value=True),
        patch(_ENGINE_AVAILABLE, return_value=True),
    ):
        tab._on_sync()
        qtbot.waitUntil(lambda: bool(_FakeWorker.instances), timeout=3000)
    worker = _FakeWorker.instances[0]
    assert [p.name for p in worker.args[1]] == ["1.mp3", "2.mp3", "10.mp3"]
    assert tab._item_total() == 3


def test_model_not_ready_shows_banner_and_does_not_start(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    audio, book = _inputs(tmp_path)
    tab.file_selector.set_path(str(audio))
    tab.book_selector.set_path(str(book))
    with (
        patch(_WORKER_CLS, _FakeWorker),
        patch(_USABLE_MODEL, return_value=False),
        patch(_ENGINE_AVAILABLE, return_value=True),
    ):
        tab._on_sync()
    assert _FakeWorker.instances == []
    assert tab.sync_button.isEnabled()
    issue = tab.issue_banner().current_issue()
    assert issue is not None and issue.action_text == "Open Transcription Settings"


def test_unwritable_output_aborts(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    audio, book = _inputs(tmp_path)
    tab.file_selector.set_path(str(audio))
    tab.book_selector.set_path(str(book))
    with (
        patch(_WORKER_CLS, _FakeWorker),
        patch(_OS_ACCESS, return_value=False),
        patch(_ENGINE_AVAILABLE, return_value=True),
    ):
        tab._on_sync()
    assert _FakeWorker.instances == []
    assert tab.sync_button.isEnabled()


def test_queue_finished_reenables_and_reports(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    audio, book = _inputs(tmp_path)
    tab.file_selector.set_path(str(audio))
    tab.book_selector.set_path(str(book))
    with (
        patch(_WORKER_CLS, _FakeWorker),
        patch(_USABLE_MODEL, return_value=True),
        patch(_ENGINE_AVAILABLE, return_value=True),
    ):
        tab._on_sync()
    tab._on_file_started(0)
    tab._on_file_progress(0, 50, "Transcribing: 50%")
    tab._on_file_finished(0, tmp_path / "neko.srt", None)
    tab._on_queue_finished(TerminalOutcome.SUCCESS)
    assert tab.sync_button.isEnabled() and tab.cancel_button.isHidden()
    assert "neko.srt" in tab.log_widget.text_edit.toPlainText()


def test_cancel_forwards_to_worker(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    audio, book = _inputs(tmp_path)
    tab.file_selector.set_path(str(audio))
    tab.book_selector.set_path(str(book))
    with (
        patch(_WORKER_CLS, _FakeWorker),
        patch(_USABLE_MODEL, return_value=True),
        patch(_ENGINE_AVAILABLE, return_value=True),
    ):
        tab._on_sync()
    tab._on_cancel()
    assert _FakeWorker.instances[0]._cancelled
    assert not tab.cancel_button.isEnabled()


def test_update_config_adopts_new_model(qtbot, tmp_path):
    import dataclasses

    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)
    with patch(_ENGINE_AVAILABLE, return_value=True):
        tab.update_config(dataclasses.replace(config, asr_model="small"))
        assert tab._availability_worker.wait(3000)
    assert tab.config.asr_model == "small"


# --- WP-27 shelf folders --------------------------------------------------------


def _shelf(tmp_path: Path) -> Path:
    shelf = tmp_path / "shelf"
    for name, files in (
        ("Vol 10", ("01.mp3",)),
        ("Vol 2", ("02.mp3", "01.mp3", "notes.txt")),
        ("Covers", ("front.jpg",)),
        ("Vol 3", ("01.mp3",)),
    ):
        folder = shelf / name
        folder.mkdir(parents=True)
        for f in files:
            (folder / f).write_bytes(b"x")
        if name.startswith("Vol") and name != "Vol 3":
            (folder / f"{name}.epub").write_bytes(b"PK")
    return shelf


def _start_folder_run(tab, qtbot, folder: Path, *, book: Path | None = None) -> None:
    tab._on_folder_mode()
    tab.folder_selector.set_path(str(folder))
    if book is not None:
        tab.book_selector.set_path(str(book))
    with (
        patch(_WORKER_CLS, _FakeWorker),
        patch(_USABLE_MODEL, return_value=True),
        patch(_ENGINE_AVAILABLE, return_value=True),
    ):
        tab._on_sync()
        qtbot.waitUntil(
            lambda: bool(_FakeWorker.instances) or tab.issue_banner().current_issue() is not None, timeout=3000
        )


def test_a_shelf_folder_queues_every_book_in_name_order_without_a_picked_book(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)

    _start_folder_run(tab, qtbot, _shelf(tmp_path))

    worker = _FakeWorker.instances[0]
    books = worker.kwargs["books"]
    assert [job.book.name for job in books] == ["Vol 2.epub", "Vol 10.epub"]
    assert [p.name for p in books[0].audio_files] == ["01.mp3", "02.mp3"]
    assert worker.kwargs["output_dir"] is None and worker.kwargs["overwrite"] is False
    assert tab._item_total() == 3
    log = tab.log_widget.text_edit.toPlainText()
    assert "Covers" in log and "Vol 3" in log  # the folders that are not books are named


def test_a_folder_of_audio_still_needs_the_picked_book(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    audio_dir, _book = _inputs(tmp_path, folder=True)

    _start_folder_run(tab, qtbot, audio_dir)

    assert _FakeWorker.instances == []
    assert tab.issue_banner().current_issue() is not None
    assert tab.sync_button.isEnabled()


def test_a_folder_with_neither_audio_nor_books_says_why(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    empty = tmp_path / "empty"
    (empty / "Covers").mkdir(parents=True)
    (empty / "Covers" / "front.jpg").write_bytes(b"x")

    _start_folder_run(tab, qtbot, empty)

    issue = tab.issue_banner().current_issue()
    assert _FakeWorker.instances == []
    assert issue is not None and "Covers" in issue.details
    assert tab.sync_button.isEnabled()


def test_the_report_line_shows_under_the_book_after_the_run(qtbot, tmp_path):
    from anki_miner.services.book_sync.report import BookSyncReport

    tab = _make_tab(_make_config(tmp_path), qtbot)
    audio, book = _inputs(tmp_path)
    tab.file_selector.set_path(str(audio))
    tab.book_selector.set_path(str(book))
    with (
        patch(_WORKER_CLS, _FakeWorker),
        patch(_USABLE_MODEL, return_value=True),
        patch(_ENGINE_AVAILABLE, return_value=True),
    ):
        tab._on_sync()
    assert not tab.report_label.isVisibleTo(tab)

    tab._on_book_report(BookSyncReport("neko.epub", 95, 100, 100.0, 80.0))
    tab._on_queue_finished(TerminalOutcome.SUCCESS)

    assert tab.report_label.isVisibleTo(tab)
    assert tab.report_label.text() == "neko.epub: sentences 95%, audio 80% — grade B"
    assert "grade B" in tab.log_widget.text_edit.toPlainText()
    tab._on_worker_finished()  # the thread exits

    with (
        patch(_WORKER_CLS, _FakeWorker),
        patch(_USABLE_MODEL, return_value=True),
        patch(_ENGINE_AVAILABLE, return_value=True),
    ):
        tab._on_sync()  # the next run clears the old report
    assert not tab.report_label.isVisibleTo(tab) and tab.report_label.text() == ""


def test_a_dropped_graphics_card_is_logged(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)

    tab._on_gpu_fallback()

    assert "Transcribing on the processor, which is slower." in tab.log_widget.text_edit.toPlainText()
    assert tab.issue_banner().current_issue() is None


def test_every_run_listens_for_book_reports(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)

    _start_folder_run(tab, qtbot, _shelf(tmp_path))

    _FakeWorker.instances[0].book_report.connect.assert_called_once_with(tab._on_book_report)
