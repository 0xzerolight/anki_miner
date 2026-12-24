"""The ``_ToolTabBase`` contract, tested once across the tool tabs that share it.

Generate, Retime, Condense and Audiobook Sync (and Download, which has no mode
toggle or Overwrite box) each used to carry its own copy of these tests and of
a fake worker. Each tab's own file now keeps only what is specific to that
tool. Every translated string stays in its tab: these tests compare against the
tab's own ``_strings``, never a wording. Readability and Manga OCR have neither
an Output row nor a mode toggle, so they join only the run-lifecycle and probe
tests (``_RUN_TABS``, ``_PROBED_TABS``); Manga OCR's run starts behind an
off-thread volume scan, which ``_start_single_run`` waits out. Tracks has an
Output row but no mode toggle, so it joins ``_ALL_TABS`` beside Download. Video
OCR has both and joins ``_MODE_TABS``; its single-file fill also sets the region,
without which Read Subtitles stops at a screen issue.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtCore import QTranslator

from anki_miner.gui.controllers.task_registry import TaskRegistry
from anki_miner.gui.utils.run_off_thread import still_running
from anki_miner.gui.widgets.booksync_tab import BookSyncTab
from anki_miner.gui.widgets.condense_tab import CondenseTab
from anki_miner.gui.widgets.download_tab import DownloadTab
from anki_miner.gui.widgets.mokuro_tab import MokuroTab
from anki_miner.gui.widgets.readability_tab import ReadabilityTab
from anki_miner.gui.widgets.subtitle_creation_tab import SubtitleCreationTab
from anki_miner.gui.widgets.subtitle_retime_tab import SubtitleRetimeTab
from anki_miner.gui.widgets.tracks_tab import TracksTab
from anki_miner.gui.widgets.video_ocr_tab import VideoOcrTab
from anki_miner.models import TerminalOutcome
from anki_miner.services.track_extractor import InputProbe, MediaTracks, TrackRef
from anki_miner.services.video_ocr.region import Region
from anki_miner.utils.audio_track_detector import SubtitleStream
from tests.unit._tool_tab_harness import OS_ACCESS, FakeToolWorker, capture_slots, make_config

_ENGINE_AVAILABLE = "anki_miner.services.asr._engine.available"
_PICK_DIRECTORY = "anki_miner.gui.widgets._tool_tab_base.file_dialogs.pick_directory"


def _fill_creation(tab, tmp_path: Path) -> None:
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"fake")
    tab.file_selector.set_path(str(video))


def _fill_retime(tab, tmp_path: Path) -> None:
    video = tmp_path / "episode.mp4"
    sub = tmp_path / "episode.srt"
    video.write_bytes(b"fake")
    sub.write_text("1\n")
    tab.video_file_selector.set_path(str(video))
    tab.subtitle_file_selector.set_path(str(sub))


def _fill_condense(tab, tmp_path: Path) -> None:
    media = tmp_path / "episode.mkv"
    media.write_bytes(b"fake")
    tab.media_file_selector.set_path(str(media))


def _fill_booksync(tab, tmp_path: Path) -> None:
    book = tmp_path / "neko.epub"
    audio = tmp_path / "neko.m4b"
    book.write_bytes(b"PK")
    audio.write_bytes(b"x")
    tab.file_selector.set_path(str(audio))
    tab.book_selector.set_path(str(book))


def _fill_download(tab, tmp_path: Path) -> None:
    tab.url_input.setPlainText("https://example.com/watch?v=1")


def _fill_tracks(tab, tmp_path: Path) -> None:
    video = tmp_path / "episode.mkv"
    video.write_bytes(b"video")
    tab.input_selector.set_path(str(video))
    tab._apply_input_probe(
        InputProbe(
            source=video,
            videos=(video,),
            tracks=MediaTracks(subtitles=(SubtitleStream(2, 0, "ass", "jpn", None, True),)),
            preselected=(TrackRef("subtitle", 0),),
        )
    )


def _fill_video_ocr(tab, tmp_path: Path) -> None:
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"fake")
    tab.file_selector.set_path(str(video))
    tab._set_region(Region(0.1, 0.8, 0.8, 0.15))


def _fill_readability(tab, tmp_path: Path) -> None:
    sub = tmp_path / "episode.srt"
    sub.write_text("1\n00:00:00,000 --> 00:00:01,000\n猫\n", encoding="utf-8")
    tab.input_selector.set_path(str(sub))


def _fill_mokuro(tab, tmp_path: Path) -> None:
    volume = tmp_path / "series" / "vol1"
    volume.mkdir(parents=True, exist_ok=True)
    (volume / "p.jpg").write_bytes(b"x")
    tab.folder_selector.set_path(str(tmp_path / "series"))


@dataclass(frozen=True)
class _Spec:
    """How to build one tool tab and start one single-file run on it."""

    tab_cls: type
    #: Attribute name of the tab's primary action button.
    primary: str
    #: Patch target of the worker class the tab constructs.
    worker_cls: str
    #: ``(target, return_value)`` patches active while the tab is constructed;
    #: the first one is the engine probe.
    construct_patches: tuple[tuple[str, object], ...]
    #: ``(target, return_value)`` patches active while the primary is clicked.
    run_patches: tuple[tuple[str, object], ...]
    #: Fill the single-file inputs for one valid run.
    fill_single: Callable[[Any, Path], None]
    #: Shown in single-file mode and hidden in folder mode; ``folder_widgets`` the reverse.
    single_widgets: tuple[str, ...] = ()
    folder_widgets: tuple[str, ...] = ()


_CREATION = _Spec(
    tab_cls=SubtitleCreationTab,
    primary="generate_button",
    worker_cls="anki_miner.gui.widgets.subtitle_creation_tab.SubtitleGenWorker",
    construct_patches=((_ENGINE_AVAILABLE, True),),
    run_patches=((_ENGINE_AVAILABLE, True), ("anki_miner.services.asr.model_manager.is_downloaded", True)),
    fill_single=_fill_creation,
    single_widgets=("file_selector",),
    folder_widgets=("folder_selector",),
)
_RETIME = _Spec(
    tab_cls=SubtitleRetimeTab,
    primary="retime_button",
    worker_cls="anki_miner.gui.widgets.subtitle_retime_tab.SubtitleRetimeWorker",
    construct_patches=(
        ("anki_miner.gui.widgets.subtitle_retime_tab.SubtitleRetimeTab._compute_alass_available", True),
    ),
    run_patches=(("anki_miner.gui.widgets.subtitle_retime_tab.SubtitleRetimeTab._alass_available", True),),
    fill_single=_fill_retime,
    single_widgets=("video_file_selector", "subtitle_file_selector", "track_row_widget"),
    folder_widgets=("video_folder_selector", "subtitle_folder_selector"),
)
_CONDENSE = _Spec(
    tab_cls=CondenseTab,
    primary="condense_button",
    worker_cls="anki_miner.gui.widgets.condense_tab.CondenseWorker",
    construct_patches=(("anki_miner.gui.widgets.condense_tab.CondenseTab._compute_ffmpeg_available", True),),
    run_patches=(("anki_miner.gui.widgets.condense_tab.CondenseTab._ffmpeg_available", True),),
    fill_single=_fill_condense,
    single_widgets=(
        "media_file_selector",
        "subtitle_file_selector",
        "media_row",
    ),
    folder_widgets=("media_folder_selector", "subtitle_folder_selector", "subtitle_folder_hint", "merge_row_widget"),
)
_BOOKSYNC = _Spec(
    tab_cls=BookSyncTab,
    primary="sync_button",
    worker_cls="anki_miner.gui.widgets.booksync_tab.BookSyncWorker",
    construct_patches=((_ENGINE_AVAILABLE, True),),
    run_patches=((_ENGINE_AVAILABLE, True), ("anki_miner.gui.widgets.booksync_tab.usable_model_installed", True)),
    fill_single=_fill_booksync,
    single_widgets=("file_selector",),
    folder_widgets=("folder_selector",),
)
_DOWNLOAD = _Spec(
    tab_cls=DownloadTab,
    primary="download_button",
    worker_cls="anki_miner.gui.widgets.download_tab.DownloadWorker",
    construct_patches=(("anki_miner.gui.widgets.download_tab.DownloadTab._compute_ytdlp_available", True),),
    run_patches=(("anki_miner.gui.widgets.download_tab.DownloadTab._ytdlp_ready", True),),
    fill_single=_fill_download,
)
_READABILITY = _Spec(
    tab_cls=ReadabilityTab,
    primary="check_button",
    worker_cls="anki_miner.gui.widgets.readability_tab.ReadabilityWorker",
    construct_patches=(("anki_miner.gui.widgets.readability_tab.ReadabilityTab._compute_engine_available", True),),
    run_patches=(),
    fill_single=_fill_readability,
)
_TRACKS = _Spec(
    tab_cls=TracksTab,
    primary="extract_button",
    worker_cls="anki_miner.gui.widgets.tracks_tab.TrackExtractWorker",
    construct_patches=(("anki_miner.gui.widgets.tracks_tab.TracksTab._compute_ffmpeg_available", True),),
    run_patches=(),
    fill_single=_fill_tracks,
)
_VIDEO_OCR = _Spec(
    tab_cls=VideoOcrTab,
    primary="ocr_button",
    worker_cls="anki_miner.gui.widgets.video_ocr_tab.VideoOcrWorker",
    construct_patches=(("anki_miner.gui.widgets.video_ocr_tab.VideoOcrTab._compute_engine_available", True),),
    run_patches=(),
    fill_single=_fill_video_ocr,
    single_widgets=("file_selector",),
    folder_widgets=("folder_selector",),
)
_MOKURO = _Spec(
    tab_cls=MokuroTab,
    primary="run_button",
    worker_cls="anki_miner.gui.widgets.mokuro_tab.MokuroWorker",
    construct_patches=(("anki_miner.gui.widgets.mokuro_tab.MokuroTab._compute_mokuro_available", True),),
    run_patches=(("anki_miner.gui.widgets.mokuro_tab.MokuroTab._mokuro_ready", True),),
    fill_single=_fill_mokuro,
)

#: Tabs with a Single File / Folder toggle and an Overwrite box.
_MODE_TABS = [_CREATION, _RETIME, _CONDENSE, _BOOKSYNC, _VIDEO_OCR]
#: Tabs with an Output row whose run is one queue worker started from the primary.
_ALL_TABS = [*_MODE_TABS, _DOWNLOAD, _TRACKS]
#: Tabs whose run is one queue worker started from the primary, Output row or not.
_RUN_TABS = [*_ALL_TABS, _READABILITY, _MOKURO]
#: Tabs whose engine probe is the base template (Retime keeps its own).
_PROBED_TABS = [_CREATION, _CONDENSE, _BOOKSYNC, _DOWNLOAD, _READABILITY, _TRACKS, _VIDEO_OCR, _MOKURO]


def _spec_id(spec: _Spec) -> str:
    return spec.tab_cls.__name__


def _patched(targets: tuple[tuple[str, object], ...]) -> contextlib.ExitStack:
    stack = contextlib.ExitStack()
    for target, value in targets:
        stack.enter_context(patch(target, return_value=value))
    return stack


def _make_tab(spec: _Spec, qtbot, tmp_path: Path):
    """Construct the tab with its engine probe answering "available", and wait for it."""
    with _patched(spec.construct_patches):
        tab = spec.tab_cls(make_config(tmp_path))
        qtbot.addWidget(tab)
        assert tab._availability_worker.wait(3000)
        qtbot.waitUntil(getattr(tab, spec.primary).isEnabled, timeout=3000)
    return tab


def _start_single_run(spec: _Spec, tab, tmp_path: Path, worker: FakeToolWorker, qtbot) -> MagicMock:
    """Fill the single-file inputs, click the primary; return the worker-class mock."""
    spec.fill_single(tab, tmp_path)
    with (
        _patched(spec.run_patches),
        patch(OS_ACCESS, return_value=True),
        patch(spec.worker_cls, return_value=worker) as worker_cls,
    ):
        getattr(tab, spec.primary).click()
        # Manga OCR starts behind an off-thread volume scan; the rest start at once.
        qtbot.waitUntil(lambda: worker._started, timeout=3000)
    return worker_cls


def _assert_mode(tab, spec: _Spec, *, single: bool) -> None:
    assert tab.file_mode_button.isChecked() is single
    assert tab.folder_mode_button.isChecked() is not single
    for name in spec.single_widgets:
        assert getattr(tab, name).isHidden() is not single, name
    for name in spec.folder_widgets:
        assert getattr(tab, name).isHidden() is single, name


# ---------------------------------------------------------------------------
# Construction + engine probe
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("spec", _RUN_TABS, ids=_spec_id)
def test_construction_leaves_the_tab_idle_and_ready(spec, qtbot, tmp_path):
    tab = _make_tab(spec, qtbot, tmp_path)
    assert tab.worker_thread is None
    assert tab._primary_button is getattr(tab, spec.primary)
    assert tab.cancel_button.isHidden()


@pytest.mark.parametrize("spec", _PROBED_TABS, ids=_spec_id)
def test_a_failed_engine_probe_warns_under_the_tabs_own_logger(spec, qtbot, tmp_path, caplog):
    """The template logs through the subclass's module logger, and the tool stays off."""
    probe_target = spec.construct_patches[0][0]

    def _failed() -> list[logging.LogRecord]:
        return [r for r in caplog.records if "availability probe failed" in r.getMessage()]

    with caplog.at_level(logging.WARNING), patch(probe_target, side_effect=RuntimeError("boom")):
        tab = spec.tab_cls(make_config(tmp_path))
        qtbot.addWidget(tab)
        assert tab._availability_worker.wait(3000)
        qtbot.waitUntil(lambda: bool(_failed()), timeout=3000)

    [record] = _failed()
    assert record.name == spec.tab_cls.__module__
    assert record.getMessage() == f"{spec.tab_cls._PROBE_NAME} availability probe failed: boom"
    assert not getattr(tab, spec.primary).isEnabled()


# ---------------------------------------------------------------------------
# Single File / Folder mode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("spec", _MODE_TABS, ids=_spec_id)
def test_single_file_mode_is_the_default(spec, qtbot, tmp_path):
    _assert_mode(_make_tab(spec, qtbot, tmp_path), spec, single=True)


@pytest.mark.parametrize("spec", _MODE_TABS, ids=_spec_id)
def test_mode_toggle_switches_to_folder_and_back(spec, qtbot, tmp_path):
    tab = _make_tab(spec, qtbot, tmp_path)
    tab.folder_mode_button.click()
    _assert_mode(tab, spec, single=False)
    tab.file_mode_button.click()
    _assert_mode(tab, spec, single=True)


@pytest.mark.parametrize("spec", _MODE_TABS, ids=_spec_id)
def test_mode_buttons_and_overwrite_explain_themselves(spec, qtbot, tmp_path):
    tab = _make_tab(spec, qtbot, tmp_path)
    assert tab.file_mode_button.toolTip().strip()
    assert tab.folder_mode_button.toolTip().strip()
    assert tab.overwrite_checkbox.toolTip().strip()


@pytest.mark.parametrize("spec", _MODE_TABS, ids=_spec_id)
def test_folder_mode_failed_collection_leaves_primary_enabled(spec, qtbot, tmp_path):
    """No folder picked: the click disables the primary before the off-thread
    scan, so the collector's synchronous bail must still hand it back."""
    tab = _make_tab(spec, qtbot, tmp_path)
    spec.fill_single(tab, tmp_path)  # Audiobook Sync refuses without a book first
    tab.folder_mode_button.click()

    getattr(tab, spec.primary).click()

    assert getattr(tab, spec.primary).isEnabled()
    assert tab.issue_banner().current_issue() is not None


# ---------------------------------------------------------------------------
# Output row
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("spec", _ALL_TABS, ids=_spec_id)
def test_output_row_starts_on_the_tools_default(spec, qtbot, tmp_path):
    tab = _make_tab(spec, qtbot, tmp_path)
    # A value, not helper copy: it has its own body-size style.
    assert tab.output_location_label.objectName() == "output-location-value"
    assert tab.output_location_label.text() == tab._strings.output_default
    assert tab.clear_output_button.isHidden()


@pytest.mark.parametrize("spec", _ALL_TABS, ids=_spec_id)
def test_choose_folder_then_reset(spec, qtbot, tmp_path):
    tab = _make_tab(spec, qtbot, tmp_path)
    out = tmp_path / "out"
    out.mkdir()

    with patch(_PICK_DIRECTORY, side_effect=lambda *a, on_done, **k: on_done(str(out))):
        tab.choose_output_button.click()

    assert tab._custom_output_dir == out
    assert tab.output_location_label.text().startswith(str(out))
    assert not tab.clear_output_button.isHidden()

    tab.clear_output_button.click()

    assert tab._custom_output_dir is None
    assert tab.output_location_label.text() == tab._strings.output_default
    assert tab.clear_output_button.isHidden()


@pytest.mark.parametrize("spec", _ALL_TABS, ids=_spec_id)
def test_a_folder_under_home_reads_from_tilde_and_hovers_in_full(spec, qtbot, tmp_path, monkeypatch):
    """L3: a picked folder showed as "/home/<user>/…"; the value starts at ~ now, the tooltip has it all."""
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    tab = _make_tab(spec, qtbot, tmp_path)
    out = tmp_path / "Videos" / "out"
    out.mkdir(parents=True)

    with patch(_PICK_DIRECTORY, side_effect=lambda *a, on_done, **k: on_done(str(out))):
        tab.choose_output_button.click()

    assert tab.output_location_label.text().startswith("~/Videos/out")
    assert str(tmp_path) not in tab.output_location_label.text()
    assert tab.output_location_label.toolTip() == str(out)

    tab.clear_output_button.click()

    assert tab.output_location_label.toolTip() == tab._strings.output_default_path


def test_downloads_default_folder_reads_from_tilde(qtbot, tmp_path, monkeypatch):
    """L3: Download's default showed the whole /home/<user>/Downloads path."""
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    downloads = tmp_path / "Downloads"
    with patch("anki_miner.gui.widgets.download_tab.QStandardPaths.writableLocation", return_value=str(downloads)):
        tab = _make_tab(_DOWNLOAD, qtbot, tmp_path)

    assert tab.output_location_label.text() == "~/Downloads"
    assert tab.output_location_label.toolTip() == str(downloads)


# ---------------------------------------------------------------------------
# Worker lifecycle + close contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("spec", _RUN_TABS, ids=_spec_id)
def test_iter_close_workers_empty_when_idle(spec, qtbot, tmp_path):
    assert list(_make_tab(spec, qtbot, tmp_path).iter_close_workers()) == []


@pytest.mark.parametrize("spec", _RUN_TABS, ids=_spec_id)
def test_a_started_run_owns_its_worker(spec, qtbot, tmp_path):
    tab = _make_tab(spec, qtbot, tmp_path)
    worker = FakeToolWorker()

    worker_cls = _start_single_run(spec, tab, tmp_path, worker, qtbot)

    assert worker_cls.call_count == 1
    assert tab.worker_thread is worker
    assert worker._started
    assert worker in list(tab.iter_close_workers())
    assert not getattr(tab, spec.primary).isEnabled()
    assert not tab.cancel_button.isHidden()


@pytest.mark.parametrize("spec", _RUN_TABS, ids=_spec_id)
def test_worker_released_on_thread_finished(spec, qtbot, tmp_path):
    """Native QThread.finished clears the handle and schedules deleteLater (M9)."""
    tab = _make_tab(spec, qtbot, tmp_path)
    worker = FakeToolWorker()
    finished = capture_slots(worker.finished)
    _start_single_run(spec, tab, tmp_path, worker, qtbot)

    for slot in finished:
        slot()

    assert tab.worker_thread is None
    worker.deleteLater.assert_called_once()


@pytest.mark.parametrize("spec", _RUN_TABS, ids=_spec_id)
def test_file_skipped_logs_skipped_not_done(spec, qtbot, tmp_path):
    """file_skipped(idx, out_path, reason) logs 'Skipped: <name> — <reason>', not 'Done' (T1)."""
    tab = _make_tab(spec, qtbot, tmp_path)
    worker = FakeToolWorker()
    skipped = capture_slots(worker.file_skipped)
    _start_single_run(spec, tab, tmp_path, worker, qtbot)

    for slot in skipped:
        slot(0, tmp_path / "episode.out", "already exists")

    log_text = tab.log_widget.text_edit.toPlainText()
    assert "Skipped" in log_text
    assert "episode.out" in log_text
    assert "already exists" in log_text
    assert "Done" not in log_text


def test_retime_says_where_and_how_it_writes_in_the_output_value(qtbot, tmp_path):
    """E08: the bottom helper is folded into the Output value; no top alass notice."""
    tab = _make_tab(_RETIME, qtbot, tmp_path)

    assert tab.output_location_label.text() == "Next to source video, as name_retimed.srt"
    assert not hasattr(tab, "engine_notice_label")


def test_retime_keeps_its_naming_rule_with_a_custom_folder(qtbot, tmp_path):
    """B4.4: a chosen folder still says how Retime names the file."""
    tab = _make_tab(_RETIME, qtbot, tmp_path)
    out = tmp_path / "out"
    out.mkdir()

    with patch(_PICK_DIRECTORY, side_effect=lambda *a, on_done, **k: on_done(str(out))):
        tab.choose_output_button.click()

    assert tab.output_location_label.text() == f"{out}, as name_retimed.srt"


@pytest.mark.parametrize(
    ("spec", "sentence"),
    [
        (_CREATION, "Generated .srt files are saved next to each source file unless you choose a folder."),
        (_BOOKSYNC, "Each .srt is saved next to its audio file unless you choose a folder."),
    ],
    ids=["Generate", "AudiobookSync"],
)
def test_the_output_hint_moves_into_the_choose_folder_tooltip(spec, sentence, qtbot, tmp_path):
    from PyQt6.QtWidgets import QLabel

    tab = _make_tab(spec, qtbot, tmp_path)

    assert tab.choose_output_button.toolTip() == sentence
    assert [label for label in tab.findChildren(QLabel) if label.text() == sentence] == []


@pytest.mark.parametrize("spec", _RUN_TABS, ids=_spec_id)
def test_the_in_page_progress_card_is_hidden(spec, qtbot, tmp_path):
    """D1: the pinned bar is the one live readout; the in-page card went."""
    tab = _make_tab(spec, qtbot, tmp_path)

    assert not tab.progress_widget.isVisibleTo(tab)


@pytest.mark.parametrize(
    ("outcome", "line"),
    [
        (TerminalOutcome.FAILED, "failed"),
        (TerminalOutcome.PARTIAL, "partial"),
        (TerminalOutcome.CANCELLED, "cancelled"),
    ],
    ids=["failed", "partial", "cancelled"],
)
@pytest.mark.parametrize("spec", _RUN_TABS, ids=_spec_id)
def test_an_unfinished_run_keeps_its_result_in_the_pinned_bar(spec, outcome, line, qtbot, tmp_path):
    """D1: a tool has no receipt, so the bar keeps its last line until the next run.

    D1-A: a cancelled or partial run shows the tab's plain line, with no count.
    """
    tab = _make_tab(spec, qtbot, tmp_path)
    worker = FakeToolWorker()
    finished = capture_slots(worker.queue_finished)
    _start_single_run(spec, tab, tmp_path, worker, qtbot)

    for slot in finished:
        slot(outcome)

    assert tab.action_bar.stage_label.full_text == getattr(tab._strings, line)


@pytest.mark.parametrize("spec", _RUN_TABS, ids=_spec_id)
def test_a_finished_run_states_its_completion_in_the_pinned_bar(spec, qtbot, tmp_path):
    tab = _make_tab(spec, qtbot, tmp_path)
    worker = FakeToolWorker()
    finished = capture_slots(worker.queue_finished)
    _start_single_run(spec, tab, tmp_path, worker, qtbot)

    for slot in finished:
        slot(TerminalOutcome.SUCCESS)

    assert tab.action_bar.stage_label.full_text == tab._strings.complete_line(1)


@pytest.mark.parametrize("spec", _RUN_TABS, ids=_spec_id)
def test_a_refused_run_drops_the_last_result(spec, qtbot, tmp_path):
    """The banner's refusal must not stand above the line of the run before."""
    tab = _make_tab(spec, qtbot, tmp_path)
    tab.action_bar.set_last_result("Complete")
    assert tab.action_bar.stage_label.full_text == "Complete"

    with _patched(spec.run_patches):
        getattr(tab, spec.primary).click()  # nothing chosen: refused

    assert tab.issue_banner().current_issue() is not None
    assert tab.action_bar.stage_label.full_text == ""


class _NumerusRecorder(QTranslator):
    """Passes every string through untouched and records the count tr() was given."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, str, int]] = []

    def translate(self, context, source_text, disambiguation=None, n=-1):  # noqa: N802 - Qt override
        self.calls.append((context, source_text, n))
        return source_text

    def isEmpty(self) -> bool:  # noqa: N802 - Qt override
        return False


@pytest.mark.parametrize("spec", _RUN_TABS, ids=_spec_id)
def test_a_one_file_run_hands_its_count_to_the_plural_rule(spec, qtbot, tmp_path, qapp):
    """P1/P2: Generate, Retime, Condense and Video OCR said "Complete — 1 files processed".

    The count now reaches tr() as Qt's %n, so the catalog picks the form for one
    (English: "1 file") instead of a sentence written for many.
    """
    tab = _make_tab(spec, qtbot, tmp_path)
    worker = FakeToolWorker()
    finished = capture_slots(worker.queue_finished)
    _start_single_run(spec, tab, tmp_path, worker, qtbot)
    recorder = _NumerusRecorder()
    qapp.installTranslator(recorder)
    try:
        for slot in finished:
            slot(TerminalOutcome.SUCCESS)
    finally:
        qapp.removeTranslator(recorder)

    line = tab.action_bar.stage_label.full_text
    counted = [source for context, source, n in recorder.calls if context == spec.tab_cls.__name__ and n == 1]
    assert [source.replace("%n", "1") for source in counted if "%n" in source] == [line]
    assert "1 files" not in line


# ---------------------------------------------------------------------------
# BA-017: a folder scan in flight owns the disabled primary
# ---------------------------------------------------------------------------


def test_probe_landing_mid_folder_scan_keeps_generate_disabled(qtbot, tmp_path):
    """BA-017: a config refresh's availability verdict must not re-arm Generate while
    its folder scan is still listing; a second click would start a second worker."""
    tab = _make_tab(_CREATION, qtbot, tmp_path)
    tab.folder_mode_button.click()
    tab.folder_selector.set_path(str(tmp_path))
    held: list[tuple] = []
    with patch(
        "anki_miner.gui.widgets._tool_tab_base.run_off_thread",
        side_effect=lambda *args, **kwargs: held.append(args),
    ):
        tab.generate_button.click()
    assert len(held) == 1  # the folder scan is still in flight
    assert not tab.generate_button.isEnabled()

    tab._apply_probe_result(True)  # the refreshed availability probe lands

    assert not tab.generate_button.isEnabled()


def test_config_refresh_mid_folder_scan_keeps_retime_disabled(qtbot, tmp_path):
    """BA-017: Retime's own synchronous engine refresh must not re-arm Retime mid-scan."""
    tab = _make_tab(_RETIME, qtbot, tmp_path)
    tab.folder_mode_button.click()
    tab.video_folder_selector.set_path(str(tmp_path))
    tab.subtitle_folder_selector.set_path(str(tmp_path))
    held: list[tuple] = []
    with patch(
        "anki_miner.gui.widgets.subtitle_retime_tab.run_off_thread",
        side_effect=lambda *args, **kwargs: held.append(args),
    ):
        tab.retime_button.click()
    assert len(held) == 1
    assert not tab.retime_button.isEnabled()

    with _patched(_RETIME.construct_patches):
        tab.update_config(tab.config)
        assert tab._availability_worker.wait(3000)

    assert not tab.retime_button.isEnabled()


def test_probe_landing_mid_pair_scan_keeps_condense_disabled(qtbot, tmp_path):
    """BA-017: Condense's two-folder pairing scan holds the primary like the one-folder scan."""
    tab = _make_tab(_CONDENSE, qtbot, tmp_path)
    tab.folder_mode_button.click()
    tab.media_folder_selector.set_path(str(tmp_path))
    tab.subtitle_folder_selector.set_path(str(tmp_path))
    held: list[tuple] = []
    with patch(
        "anki_miner.gui.widgets.condense_tab.run_off_thread",
        side_effect=lambda *args, **kwargs: held.append(args),
    ):
        tab.condense_button.click()
    assert len(held) == 1
    assert not tab.condense_button.isEnabled()

    tab._apply_probe_result(True)

    assert not tab.condense_button.isEnabled()

    _, _scan, _apply, _on_error = held[0]
    _on_error("boom")
    assert tab._folder_scan_pending is False


# ---------------------------------------------------------------------------
# X4-002: a run in flight owns the disabled primary
# ---------------------------------------------------------------------------


class _RunningWorker:
    """Stands in for a live run's QThread."""

    def isRunning(self) -> bool:  # noqa: N802 - Qt name
        return True


@pytest.mark.parametrize("spec", _RUN_TABS, ids=_spec_id)
def test_config_refresh_mid_run_keeps_the_primary_disabled(spec, qtbot, tmp_path):
    """X4-002: a config refresh mid-run must not re-arm the run button beside Cancel."""
    tab = _make_tab(spec, qtbot, tmp_path)
    primary = getattr(tab, spec.primary)
    primary.setEnabled(False)
    tab.worker_thread = _RunningWorker()
    try:
        with _patched(spec.construct_patches):
            tab.update_config(tab.config)
            qtbot.waitUntil(lambda: not still_running(tab._availability_worker), timeout=3000)
            qtbot.wait(100)  # the probe verdict is queued to the GUI thread
        assert not primary.isEnabled()
    finally:
        tab.worker_thread = None


# ---------------------------------------------------------------------------
# A hidden tool checks its engine when it is next shown
# ---------------------------------------------------------------------------


#: The tools that put the check off while hidden.
_DEFERRED_TABS = [_CREATION, _RETIME, _CONDENSE, _TRACKS, _BOOKSYNC, _READABILITY]


def _counted_checks(tab) -> list[object]:
    checks: list[object] = []
    tab._run_availability_scan = lambda *args: checks.append(args)
    return checks


def _refresh(tab) -> None:
    tab.update_config(replace(tab.config, use_whitelist=not tab.config.use_whitelist))


@pytest.mark.parametrize("spec", _DEFERRED_TABS, ids=_spec_id)
def test_config_refresh_while_hidden_checks_the_engine_at_the_next_show(spec, qtbot, tmp_path):
    """Several changes while hidden cost one check, and none is lost."""
    tab = _make_tab(spec, qtbot, tmp_path)
    checks = _counted_checks(tab)

    _refresh(tab)
    _refresh(tab)
    assert checks == []

    tab.show()
    assert len(checks) == 1

    tab.hide()
    tab.show()
    assert len(checks) == 1

    _refresh(tab)
    assert len(checks) == 2


@pytest.mark.parametrize("spec", [_CREATION, _RETIME], ids=_spec_id)
def test_an_in_app_install_is_noticed_at_the_next_show(spec, qtbot, tmp_path):
    """The speech engine and alass installs re-send an unchanged config."""
    tab = _make_tab(spec, qtbot, tmp_path)
    checks = _counted_checks(tab)
    tab.update_config(tab.config)
    tab.show()
    assert len(checks) == 1


@pytest.mark.parametrize("spec", _DEFERRED_TABS, ids=_spec_id)
def test_a_hidden_tool_mid_run_checks_its_engine_at_once(spec, qtbot, tmp_path):
    """A problem the run reports picks its repair from the current verdict."""
    tab = _make_tab(spec, qtbot, tmp_path)
    checks = _counted_checks(tab)
    tab.worker_thread = _RunningWorker()
    try:
        _refresh(tab)
        assert len(checks) == 1
    finally:
        tab.worker_thread = None


# ---------------------------------------------------------------------------
# The bar counts finished files, in whatever order they finish
# ---------------------------------------------------------------------------

#: The tools that run several files at once, and the attribute their run total lives in.
_PARALLEL_TABS = [
    pytest.param(spec, total_attr, id=spec.tab_cls.__name__)
    for spec, total_attr in ((_CONDENSE, "_total_files"), (_RETIME, "_total_pairs"), (_TRACKS, "_total_files"))
]


@pytest.fixture
def counted_run(qtbot, tmp_path):
    """Start a three-file run on a tab bound to a registry; return (tab, registry, bar percents, composed)."""
    registry = TaskRegistry()
    tabs = []

    def start(spec: _Spec, total_attr: str):
        tab = spec.tab_cls(make_config(tmp_path), suppress_optional_startup=True)
        qtbot.addWidget(tab)
        tab.bind_task_registry(registry)
        tabs.append(tab)
        setattr(tab, total_attr, 3)
        tab._begin_tool_run(3)
        percents: list[int] = []
        composed: list[tuple[int, int]] = []
        real_set_percent, real_set_composed = tab.progress_widget.set_percent, tab.progress_widget.set_composed

        def set_percent(percent, status=None):
            percents.append(percent)
            real_set_percent(percent, status)

        def set_composed(done, total, status=None):
            composed.append((done, total))
            real_set_composed(done, total, status)

        tab.progress_widget.set_percent = set_percent
        tab.progress_widget.set_composed = set_composed
        return tab, (lambda: registry.snapshot(tab.TASK_ID)), percents, composed

    yield start
    for tab in tabs:
        tab.deleteLater()
    registry.shutdown()


@pytest.mark.parametrize(("spec", "total_attr"), _PARALLEL_TABS)
def test_finishes_out_of_order_still_count_up(spec, total_attr, counted_run):
    tab, snapshot, percents, composed = counted_run(spec, total_attr)

    seen = []
    for idx in (2, 0, 1):
        tab._on_file_finished(idx, None, None)
        seen.append(snapshot().current)

    assert percents == [33, 66, 100]
    assert seen == [1, 2, 3]


@pytest.mark.parametrize(("spec", "total_attr"), _PARALLEL_TABS)
def test_progress_of_a_later_file_shows_the_files_finished_so_far(spec, total_attr, counted_run):
    """File 2 reports while files 0 and 1 are still running and file 3 is done: one of three finished."""
    tab, snapshot, percents, composed = counted_run(spec, total_attr)

    tab._on_file_finished(1, None, None)
    tab._on_file_progress(2, 40, "Working")

    assert composed == [(1, 3)]
    assert snapshot().current == 1


@pytest.mark.parametrize(("spec", "total_attr"), _PARALLEL_TABS)
def test_a_one_at_a_time_run_shows_the_values_it_always_did(spec, total_attr, counted_run, tmp_path):
    """Finished, skipped, error in queue order: the bar and the count read as idx + 1 did."""
    tab, snapshot, percents, composed = counted_run(spec, total_attr)

    counts = []
    tab._on_file_progress(0, 50, "Working")
    counts.append(snapshot().current)
    tab._on_file_finished(0, tmp_path / "a.out", None)
    counts.append(snapshot().current)
    tab._on_file_progress(1, 100, "already exists")
    counts.append(snapshot().current)
    tab._on_file_skipped(1, tmp_path / "b.out", "already exists")
    counts.append(snapshot().current)
    tab._on_file_progress(2, 10, "Working")
    counts.append(snapshot().current)
    tab._on_file_finished(2, None, "boom")
    counts.append(snapshot().current)

    # idx for a progress line, idx + 1 for a finished or skipped file: what the slots read before.
    assert composed == [(0, 3), (1, 3), (2, 3)]
    assert percents == [0, 33, 33, 66, 66, 100]  # set_composed draws through set_percent
    assert counts == [0, 1, 1, 2, 2, 3]
    assert tab._run_skipped == 1


def test_a_long_file_list_is_capped():
    files = [Path(f"/v/ep{i:02}.mkv") for i in range(12)]

    names, more = CondenseTab._capped_names(files)

    assert names.split(", ") == [f"ep{i:02}.mkv" for i in range(10)]
    assert more == 2
    assert CondenseTab._capped_names(files[:1]) == ("ep00.mkv", 0)


@pytest.mark.parametrize(("spec", "total_attr"), _PARALLEL_TABS)
def test_a_new_run_counts_from_zero(spec, total_attr, counted_run):
    tab, snapshot, percents, composed = counted_run(spec, total_attr)
    for idx in range(3):
        tab._on_file_finished(idx, None, None)

    tab._begin_tool_run(3)
    tab._on_file_finished(0, None, None)

    assert snapshot().current == 1
    assert percents[-1] == 33
