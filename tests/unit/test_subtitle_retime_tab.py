"""Tests for SubtitleRetimeTab.

Covers:
- alass-availability guard: Retime stays enabled either way; the cached
  verdict only feeds the failure banner's "Download alass" repair (E13).
- Single-mode pair collection: both set → [(video, sub)]; missing one → warning, [].
- Folder-mode pair collection: patched matcher → tuples + "Matched N of M" logged;
  unmatched case logs a warning.
- split-penalty spinbox default is 7

The shared ``_ToolTabBase`` contract (construction, mode toggle, Output row,
worker lifecycle, skipped-file log) is tested once in ``test_tool_tab_contract.py``.

No real alass runs: SubtitleRetimeWorker and the availability check are patched.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from anki_miner.gui.controllers.task_registry import TaskOutcome, TaskRegistry
from anki_miner.gui.widgets.subtitle_retime_tab import SubtitleRetimeTab
from anki_miner.models import TerminalOutcome
from anki_miner.services.retime_reference import ReferenceOverride
from anki_miner.services.subtitle_retimer import no_audio_reason, no_fit_reason, no_lines_reason
from anki_miner.utils.file_pairing import FilePair
from tests.unit._tool_tab_harness import FakeToolWorker as _FakeWorker
from tests.unit._tool_tab_harness import capture_slots as _capture_signal_slots
from tests.unit._tool_tab_harness import make_config as _make_config

# ---------------------------------------------------------------------------
# Common patch target constants
# ---------------------------------------------------------------------------

_AVAILABLE = "anki_miner.gui.widgets.subtitle_retime_tab.SubtitleRetimeTab._alass_available"
_COMPUTE_AVAILABLE = "anki_miner.gui.widgets.subtitle_retime_tab.SubtitleRetimeTab._compute_alass_available"
_OS_ACCESS = "anki_miner.gui.widgets._tool_tab_base.os.access"
_WORKER_CLS = "anki_miner.gui.widgets.subtitle_retime_tab.SubtitleRetimeWorker"
_FIND_PAIRS = "anki_miner.gui.widgets.subtitle_retime_tab.FilePairMatcher.find_pairs_by_episode_number"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_tab(config, qtbot):
    """Construct a SubtitleRetimeTab with alass patched available=True."""
    with patch(_COMPUTE_AVAILABLE, return_value=True):
        tab = SubtitleRetimeTab(config)
        qtbot.addWidget(tab)
        assert tab._availability_worker.wait(3000)
        qtbot.waitUntil(tab.retime_button.isEnabled, timeout=3000)
    return tab


def _assert_probe_lands_false(tab, qtbot):
    """Seed a True verdict, re-probe, and wait for the probe to overwrite it.

    ``_alass_is_available`` starts False, so asserting False after a fixed
    wait would pass whether or not the probe ever landed. Callers run this
    inside their patches so the re-probe sees them.
    """
    assert tab._availability_worker.wait(3000)
    tab._alass_is_available = True
    tab._refresh_engine_state()
    assert tab._availability_worker.wait(3000)
    qtbot.waitUntil(lambda: not tab._alass_available(), timeout=3000)


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


def test_update_config_swaps_config(qtbot, tmp_path):
    """update_config adopts the new config (re-evaluates the availability guard)."""
    import dataclasses

    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)

    new_config = dataclasses.replace(config, alass_location="/some/path")
    with patch(_AVAILABLE, return_value=True):
        tab.update_config(new_config)

    assert tab.config is new_config


# ---------------------------------------------------------------------------
# Availability guard
# ---------------------------------------------------------------------------


def test_alass_present_enables_retime(qtbot, tmp_path):
    """alass present → Retime enabled, alass cached as available."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert tab.retime_button.isEnabled()
    # The verdict lands on a queued callback; the button does not wait for it.
    qtbot.waitUntil(tab._alass_available, timeout=3000)
    assert tab._alass_available() is True


def test_alass_absent_keeps_retime_enabled(qtbot, tmp_path):
    """alass absent → Retime stays enabled (ffsubsync runs); no notice (E08)."""
    config = _make_config(tmp_path)
    with patch(_COMPUTE_AVAILABLE, return_value=False):
        tab = SubtitleRetimeTab(config)
        qtbot.addWidget(tab)
        _assert_probe_lands_false(tab, qtbot)
    assert tab.retime_button.isEnabled()


def test_alass_available_via_path_check(qtbot, tmp_path):
    """When resolve_alass returns 'alass', shutil.which determines availability."""
    config = _make_config(tmp_path)
    with (
        patch("anki_miner.gui.widgets.subtitle_retime_tab.resolve_alass", return_value="alass"),
        patch("anki_miner.gui.widgets.subtitle_retime_tab.shutil.which", return_value="/usr/bin/alass"),
    ):
        tab = SubtitleRetimeTab(config)
        assert tab._availability_worker.wait(3000)
        qtbot.waitUntil(tab.retime_button.isEnabled, timeout=3000)
    qtbot.addWidget(tab)
    assert tab.retime_button.isEnabled()


def test_alass_unavailable_via_path_check(qtbot, tmp_path):
    """resolve_alass returns 'alass' but shutil.which → None → unavailable."""
    config = _make_config(tmp_path)
    with (
        patch("anki_miner.gui.widgets.subtitle_retime_tab.resolve_alass", return_value="alass"),
        patch("anki_miner.gui.widgets.subtitle_retime_tab.shutil.which", return_value=None),
    ):
        tab = SubtitleRetimeTab(config)
        qtbot.addWidget(tab)
        assert tab._compute_alass_available(config) is False
        _assert_probe_lands_false(tab, qtbot)
    assert tab.retime_button.isEnabled()


def test_alass_resolved_path_missing_unavailable(qtbot, tmp_path):
    """resolve_alass returns an explicit path that does not exist → unavailable."""
    config = _make_config(tmp_path)
    missing = str(tmp_path / "nope" / "alass")
    with patch("anki_miner.gui.widgets.subtitle_retime_tab.resolve_alass", return_value=missing):
        tab = SubtitleRetimeTab(config)
        qtbot.addWidget(tab)
        assert tab._compute_alass_available(config) is False
        _assert_probe_lands_false(tab, qtbot)
    assert tab.retime_button.isEnabled()


def test_alass_resolved_path_exists_available(qtbot, tmp_path):
    """resolve_alass returns an explicit path that exists → available."""
    config = _make_config(tmp_path)
    binary = tmp_path / "alass"
    binary.write_bytes(b"fake")
    with patch("anki_miner.gui.widgets.subtitle_retime_tab.resolve_alass", return_value=str(binary)):
        tab = SubtitleRetimeTab(config)
        assert tab._availability_worker.wait(3000)
        qtbot.waitUntil(tab.retime_button.isEnabled, timeout=3000)
    qtbot.addWidget(tab)
    assert tab.retime_button.isEnabled()


# ---------------------------------------------------------------------------
# Single-mode pair collection
# ---------------------------------------------------------------------------


def test_single_mode_collects_pair(qtbot, tmp_path):
    """Both video + subtitle set → returns [(video, sub)]."""
    config = _make_config(tmp_path)
    video = tmp_path / "episode.mp4"
    sub = tmp_path / "episode.srt"
    video.write_bytes(b"fake")
    sub.write_text("1\n")

    tab = _make_tab(config, qtbot)
    tab.video_file_selector.set_path(str(video))
    tab.subtitle_file_selector.set_path(str(sub))

    pairs = tab._collect_single_pair()
    assert pairs == [(video, sub)]


def test_single_mode_missing_subtitle_warns(qtbot, tmp_path):
    """Missing subtitle → warning, returns []."""
    config = _make_config(tmp_path)
    video = tmp_path / "episode.mp4"
    video.write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.video_file_selector.set_path(str(video))

    pairs = tab._collect_single_pair()

    assert tab.issue_banner().current_issue() is not None
    assert pairs == []


def test_single_mode_missing_video_warns(qtbot, tmp_path):
    """Missing video → warning, returns []."""
    config = _make_config(tmp_path)
    sub = tmp_path / "episode.srt"
    sub.write_text("1\n")

    tab = _make_tab(config, qtbot)
    tab.subtitle_file_selector.set_path(str(sub))

    pairs = tab._collect_single_pair()

    assert tab.issue_banner().current_issue() is not None
    assert pairs == []


# ---------------------------------------------------------------------------
# Folder-mode pair collection
# ---------------------------------------------------------------------------


def test_folder_mode_collects_pairs_and_logs_matched(qtbot, tmp_path):
    """Folder mode: patched matcher → tuples returned + 'Matched N of M' logged."""
    config = _make_config(tmp_path)
    video_folder = tmp_path / "videos"
    sub_folder = tmp_path / "subs"
    video_folder.mkdir()
    sub_folder.mkdir()

    v1 = video_folder / "ep01.mp4"
    v2 = video_folder / "ep02.mp4"
    v1.write_bytes(b"fake")
    v2.write_bytes(b"fake")
    s1 = sub_folder / "ep01.srt"
    s2 = sub_folder / "ep02.srt"
    s1.write_text("1\n")
    s2.write_text("1\n")

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.video_folder_selector.set_path(str(video_folder))
    tab.subtitle_folder_selector.set_path(str(sub_folder))

    fake_pairs = [FilePair(v1, s1), FilePair(v2, s2)]
    result: list[list[tuple[Path, Path]]] = []
    with patch(_FIND_PAIRS, return_value=fake_pairs):
        tab._collect_folder_pairs_async(result.append)
        qtbot.waitUntil(lambda: bool(result), timeout=3000)

    assert result[0] == [(v1, s1), (v2, s2)]
    log_text = tab.log_widget.text_edit.toPlainText()
    assert "Matched 2 of 2" in log_text


def test_folder_mode_sidecars_are_not_counted_as_videos(qtbot, tmp_path):
    """macOS ``._`` sidecars in both folders neither pair nor count as unmatched."""
    config = _make_config(tmp_path)
    video_folder = tmp_path / "videos"
    sub_folder = tmp_path / "subs"
    video_folder.mkdir()
    sub_folder.mkdir()
    v1 = video_folder / "ep01.mp4"
    v1.write_bytes(b"fake")
    s1 = sub_folder / "ep01.srt"
    s1.write_text("1\n")
    (video_folder / "._ep01.mp4").write_bytes(b"\x00\x05\x16\x07")
    (sub_folder / "._ep01.srt").write_bytes(b"\x00\x05\x16\x07")

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.video_folder_selector.set_path(str(video_folder))
    tab.subtitle_folder_selector.set_path(str(sub_folder))

    result: list[list[tuple[Path, Path]]] = []
    tab._collect_folder_pairs_async(result.append)
    qtbot.waitUntil(lambda: bool(result), timeout=3000)

    assert result[0] == [(v1, s1)]
    log_text = tab.log_widget.text_edit.toPlainText()
    assert "Matched 1 of 1" in log_text
    assert "No subtitle found" not in log_text


def test_pairing_summary_survives_log_clear_on_start(qtbot, tmp_path):
    """The 'Matched N of M' line logged during collection survives the pre-run
    log clear (clear happens before _collect_pairs, not after)."""
    config = _make_config(tmp_path)
    video_folder = tmp_path / "videos"
    sub_folder = tmp_path / "subs"
    video_folder.mkdir()
    sub_folder.mkdir()

    v1 = video_folder / "ep01.mp4"
    v2 = video_folder / "ep02.mp4"
    v1.write_bytes(b"fake")
    v2.write_bytes(b"fake")
    s1 = sub_folder / "ep01.srt"
    s2 = sub_folder / "ep02.srt"
    s1.write_text("1\n")
    s2.write_text("1\n")

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.video_folder_selector.set_path(str(video_folder))
    tab.subtitle_folder_selector.set_path(str(sub_folder))

    fake_pairs = [FilePair(v1, s1), FilePair(v2, s2)]
    fake_worker = _FakeWorker()
    with (
        patch(_FIND_PAIRS, return_value=fake_pairs),
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker),
    ):
        tab.retime_button.click()
        qtbot.waitUntil(lambda: fake_worker._started, timeout=3000)

    assert fake_worker._started
    assert "Matched 2 of 2" in tab.log_widget.text_edit.toPlainText()


def test_folder_mode_unmatched_logs_warning(qtbot, tmp_path):
    """Folder mode with fewer matches than videos logs a WARNING, not an ERROR.

    An ERROR here raised the never-self-dismissing run_problem banner ("Some
    files could not be retimed.") before the run had even started, so a run
    whose every matched pair succeeded still ended showing a failure.
    """
    config = _make_config(tmp_path)
    video_folder = tmp_path / "videos"
    sub_folder = tmp_path / "subs"
    video_folder.mkdir()
    sub_folder.mkdir()

    v1 = video_folder / "ep01.mp4"
    v2 = video_folder / "ep02.mp4"
    v1.write_bytes(b"fake")
    v2.write_bytes(b"fake")
    s1 = sub_folder / "ep01.srt"
    s1.write_text("1\n")

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.video_folder_selector.set_path(str(video_folder))
    tab.subtitle_folder_selector.set_path(str(sub_folder))

    fake_pairs = [FilePair(v1, s1)]
    result: list[list[tuple[Path, Path]]] = []
    with patch(_FIND_PAIRS, return_value=fake_pairs):
        tab._collect_folder_pairs_async(result.append)
        qtbot.waitUntil(lambda: bool(result), timeout=3000)

    assert result[0] == [(v1, s1)]
    log_text = tab.log_widget.text_edit.toPlainText()
    assert "Matched 1 of 2" in log_text
    # Independent assertion against the unmatched-warning message text.
    assert "No subtitle found for: ep02.mp4." in log_text
    assert tab.issue_banner().current_issue() is None


def test_folder_mode_empty_video_folder_does_not_blame_the_subtitles(qtbot, tmp_path):
    video_folder = tmp_path / "videos"
    sub_folder = tmp_path / "subs"
    video_folder.mkdir()
    sub_folder.mkdir()
    (sub_folder / "ep01.srt").write_text("1\n")
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.video_folder_selector.set_path(str(video_folder))
    tab.subtitle_folder_selector.set_path(str(sub_folder))

    result: list[list[tuple[Path, Path]]] = []
    tab._collect_folder_pairs_async(result.append)
    qtbot.waitUntil(lambda: bool(result), timeout=3000)

    assert result == [[]]
    assert tab.issue_banner().current_issue().summary == "No videos were found in that folder."
    assert "Matched" not in tab.log_widget.text_edit.toPlainText()


def test_folder_mode_no_pairs_warns(qtbot, tmp_path):
    """Folder mode with no matched pairs → QMessageBox warning, returns []."""
    config = _make_config(tmp_path)
    video_folder = tmp_path / "videos"
    sub_folder = tmp_path / "subs"
    video_folder.mkdir()
    sub_folder.mkdir()
    (video_folder / "ep01.mp4").write_bytes(b"fake")

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.video_folder_selector.set_path(str(video_folder))
    tab.subtitle_folder_selector.set_path(str(sub_folder))

    result: list[list[tuple[Path, Path]]] = []
    with patch(_FIND_PAIRS, return_value=[]):
        tab._collect_folder_pairs_async(result.append)
        qtbot.waitUntil(lambda: tab.issue_banner().current_issue() is not None, timeout=3000)

    assert result == [[]]


def test_folder_mode_missing_video_folder_warns(qtbot, tmp_path):
    """No video folder selected → warning, returns [] — synchronously, before
    any scan is dispatched (no folder picked yet to scan). on_pairs is still
    called with [] so the caller (_on_retime) re-enables the run button."""
    config = _make_config(tmp_path)
    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()

    result: list[list[tuple[Path, Path]]] = []
    tab._collect_folder_pairs_async(result.append)

    assert tab.issue_banner().current_issue() is not None
    assert result == [[]]


def test_unreadable_video_folder_reports_issue_without_raising(qtbot, tmp_path):
    """Folder enumeration errors stay contained in the Retime screen."""
    video_folder = tmp_path / "videos"
    sub_folder = tmp_path / "subs"
    video_folder.mkdir()
    sub_folder.mkdir()
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()
    tab.video_folder_selector.set_path(str(video_folder))
    tab.subtitle_folder_selector.set_path(str(sub_folder))

    result: list[list[tuple[Path, Path]]] = []
    with patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
        tab._collect_folder_pairs_async(result.append)
        qtbot.waitUntil(lambda: bool(result), timeout=3000)

    assert result == [[]]
    assert tab.issue_banner().current_issue() is not None


# ---------------------------------------------------------------------------
# Alignment options live in Settings, not on this screen
# ---------------------------------------------------------------------------


def test_alignment_knobs_are_not_on_the_tab(qtbot, tmp_path):
    """Split penalty / frame rate / single offset moved to Settings.

    They are persisted preferences, not per-run choices; leaving a duplicate
    control here would let the two disagree.
    """
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert not hasattr(tab, "split_penalty_spinbox")
    assert not hasattr(tab, "fps_correction_checkbox")
    assert not hasattr(tab, "no_split_checkbox")


def test_tab_has_no_alignment_settings_link(qtbot, tmp_path):
    """The alignment knobs are gone entirely; no button points at them."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    assert not hasattr(tab, "alignment_settings_button")


# ---------------------------------------------------------------------------
# Folder-mode pair preview
# ---------------------------------------------------------------------------


def _folder_fixture(tmp_path):
    video_dir = tmp_path / "videos"
    video_dir.mkdir()
    sub_dir = tmp_path / "subs"
    sub_dir.mkdir()
    (video_dir / "Show - 01.mkv").touch()
    (video_dir / "Show - 02.mkv").touch()
    (video_dir / "Show - 03.mkv").touch()
    (sub_dir / "jp 01.srt").touch()
    (sub_dir / "jp 02.srt").touch()
    return video_dir, sub_dir


def test_pair_preview_lists_matches_and_unmatched(qtbot, tmp_path):
    """Folder mode shows exactly which subtitle each video will get, plus
    unmatched videos — mispairing must be visible before the run."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    video_dir, sub_dir = _folder_fixture(tmp_path)

    tab._on_folder_mode()
    tab.video_folder_selector.set_path(str(video_dir))
    tab.subtitle_folder_selector.set_path(str(sub_dir))
    qtbot.waitUntil(lambda: tab.pair_preview.count() == 3, timeout=3000)

    assert not tab.pair_preview.isHidden()
    items = [tab.pair_preview.item(i).text() for i in range(tab.pair_preview.count())]
    assert any("Show - 01.mkv" in t and "jp 01.srt" in t for t in items)
    assert any("Show - 02.mkv" in t and "jp 02.srt" in t for t in items)
    assert any("Show - 03.mkv" in t and "no matching subtitle" in t for t in items)
    assert "2" in tab.pair_preview_label.text()


def test_retime_takes_no_smi(qtbot, tmp_path):
    """Mining reads SAMI, but Retime writes its output in the input's format and pysubs2 cannot write SAMI."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    video_dir, sub_dir = _folder_fixture(tmp_path)
    (sub_dir / "jp 03.smi").touch()

    accepted, _reason = tab.subtitle_file_selector._drop_validator(sub_dir / "jp 03.smi")
    assert not accepted
    assert tab.subtitle_file_selector._drop_validator(sub_dir / "jp 01.srt")[0]

    tab._on_folder_mode()
    tab.video_folder_selector.set_path(str(video_dir))
    tab.subtitle_folder_selector.set_path(str(sub_dir))
    qtbot.waitUntil(lambda: tab.pair_preview.count() == 3, timeout=3000)
    items = [tab.pair_preview.item(i).text() for i in range(tab.pair_preview.count())]
    assert any("Show - 03.mkv" in t and "no matching subtitle" in t for t in items)


def test_pair_preview_omits_appledouble_sidecars(qtbot, tmp_path):
    """macOS ``._`` sidecars keep the video extension; they are not listed as
    unmatched videos (and do not pair)."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    video_dir, sub_dir = _folder_fixture(tmp_path)
    for folder, name in ((video_dir, "Show - 01.mkv"), (sub_dir, "jp 01.srt")):
        (folder / f"._{name}").write_bytes(b"\x00\x05\x16\x07")

    tab._on_folder_mode()
    tab.video_folder_selector.set_path(str(video_dir))
    tab.subtitle_folder_selector.set_path(str(sub_dir))
    qtbot.waitUntil(lambda: not tab.pair_preview.isHidden(), timeout=3000)

    items = [tab.pair_preview.item(i).text() for i in range(tab.pair_preview.count())]
    assert len(items) == 3
    assert not any("._" in t for t in items)


@pytest.mark.parametrize(
    ("total", "summary"),
    [
        (1, "This subtitle could not be matched to the video. It may be for another episode or cut."),
        (2, "Some files could not be retimed."),
    ],
)
def test_a_misfit_is_explained_in_the_banner(qtbot, tmp_path, total, summary):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab._total_pairs = total
    message = f"Retiming failed for ep01.mkv: {no_fit_reason()}\nffsubsync: rejected"

    tab.log_widget.append_error(message)

    issue = tab.issue_banner().current_issue()
    assert (issue.summary, issue.details) == (summary, message)


@pytest.mark.parametrize("reason", [no_audio_reason(), no_lines_reason()])
def test_a_pair_with_nothing_to_align_is_named_in_the_banner(qtbot, tmp_path, reason):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab._total_pairs = 1

    tab.log_widget.append_error(f"Retiming failed for Silent.mkv: {reason}")

    assert tab.issue_banner().current_issue().summary == reason


def test_pair_preview_clears_on_scan_error(qtbot, tmp_path):
    """A failed background scan must not leave a previous successful scan's
    pairs on screen looking current — the preview clears and hides."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    video_dir, sub_dir = _folder_fixture(tmp_path)

    tab._on_folder_mode()
    tab.video_folder_selector.set_path(str(video_dir))
    tab.subtitle_folder_selector.set_path(str(sub_dir))
    qtbot.waitUntil(lambda: tab.pair_preview.count() == 3, timeout=3000)
    assert not tab.pair_preview.isHidden()

    with patch(_FIND_PAIRS, side_effect=OSError("boom")):
        tab._refresh_pair_preview()
        qtbot.waitUntil(lambda: tab.pair_preview.isHidden(), timeout=3000)

    assert tab.pair_preview.count() == 0
    assert tab.pair_preview_label.isHidden()


def test_pair_preview_follows_a_mining_language_switch(qtbot, tmp_path):
    from dataclasses import replace

    config = replace(_make_config(tmp_path), language="ja")
    tab = _make_tab(config, qtbot)
    folder = tmp_path / "show"
    folder.mkdir()
    for name in ("EP01.mkv", "EP01.ja.srt", "EP01.ko.srt"):
        (folder / name).touch()
    tab._on_folder_mode()
    tab.video_folder_selector.set_path(str(folder))
    tab.subtitle_folder_selector.set_path(str(folder))
    qtbot.waitUntil(lambda: tab.pair_preview.count() == 1, timeout=3000)
    assert "EP01.ja.srt" in tab.pair_preview.item(0).text()

    with patch(_COMPUTE_AVAILABLE, return_value=True):
        tab.update_config(replace(config, language="ko"))
        qtbot.waitUntil(lambda: "EP01.ko.srt" in tab.pair_preview.item(0).text(), timeout=3000)


def test_pair_preview_drops_a_listing_made_for_the_old_language(qtbot, tmp_path):
    from dataclasses import replace

    config = replace(_make_config(tmp_path), language="ja")
    tab = _make_tab(config, qtbot)
    folder = tmp_path / "show"
    folder.mkdir()
    for name in ("EP01.mkv", "EP01.ja.srt", "EP01.ko.srt"):
        (folder / name).touch()
    tab._on_folder_mode()
    held: list[tuple] = []
    with (
        patch(
            "anki_miner.gui.widgets.subtitle_retime_tab.run_off_thread",
            side_effect=lambda *args, **kwargs: held.append(args),
        ),
        patch.object(tab, "_refresh_engine_state"),
    ):
        tab.video_folder_selector.set_path(str(folder))
        tab.subtitle_folder_selector.set_path(str(folder))
        tab.update_config(replace(config, language="ko"))
    assert len(held) == 2
    # The new language's listing lands first, the old one's last.
    for _owner, scan, on_done, _on_error in reversed(held):
        on_done(scan())

    assert "EP01.ko.srt" in tab.pair_preview.item(0).text()


def test_pair_preview_hidden_in_single_file_mode(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    video_dir, sub_dir = _folder_fixture(tmp_path)
    tab._on_folder_mode()
    tab.video_folder_selector.set_path(str(video_dir))
    tab.subtitle_folder_selector.set_path(str(sub_dir))
    qtbot.waitUntil(lambda: not tab.pair_preview.isHidden(), timeout=3000)

    tab._on_file_mode()
    assert tab.pair_preview.isHidden()
    assert tab.pair_preview_label.isHidden()


def test_pair_preview_hidden_until_both_folders_chosen(qtbot, tmp_path):
    tab = _make_tab(_make_config(tmp_path), qtbot)
    video_dir, _sub_dir = _folder_fixture(tmp_path)
    tab._on_folder_mode()
    tab.video_folder_selector.set_path(str(video_dir))
    assert tab.pair_preview.isHidden()


# ---------------------------------------------------------------------------
# Reference override
# ---------------------------------------------------------------------------


def test_reference_override_passed_to_worker(qtbot, tmp_path):
    """The per-run reference pick is forwarded to the worker."""
    config = _make_config(tmp_path)
    video = tmp_path / "episode.mp4"
    sub = tmp_path / "episode.srt"
    video.write_bytes(b"fake")
    sub.write_text("1\n")

    fake_worker = _FakeWorker()
    tab = _make_tab(config, qtbot)
    tab.video_file_selector.set_path(str(video))
    tab.subtitle_file_selector.set_path(str(sub))
    tab._reference_override = ReferenceOverride(kind="subtitle", index=1)

    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker) as worker_cls,
    ):
        tab.retime_button.click()

    assert worker_cls.call_count == 1
    assert worker_cls.call_args.kwargs["reference_override"] == ReferenceOverride(kind="subtitle", index=1)


# ---------------------------------------------------------------------------
# Worker lifecycle
# ---------------------------------------------------------------------------


def test_retime_starts_worker_and_disables_button(qtbot, tmp_path):
    """Clicking Retime with a valid pair starts the worker and disables Retime."""
    config = _make_config(tmp_path)
    video = tmp_path / "episode.mp4"
    sub = tmp_path / "episode.srt"
    video.write_bytes(b"fake")
    sub.write_text("1\n")

    fake_worker = _FakeWorker()
    tab = _make_tab(config, qtbot)
    tab.video_file_selector.set_path(str(video))
    tab.subtitle_file_selector.set_path(str(sub))

    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker),
    ):
        tab.retime_button.click()

    assert tab.worker_thread is fake_worker
    assert fake_worker._started
    assert not tab.retime_button.isEnabled()


def test_unwritable_output_aborts_no_worker(qtbot, tmp_path):
    """Unwritable output dir aborts before a worker is created, with its own banner.

    Not a logged ERROR: that raises the generic run_problem banner ("Some files
    could not be retimed.") about a run that never started.
    """
    config = _make_config(tmp_path)
    video = tmp_path / "episode.mp4"
    sub = tmp_path / "episode.srt"
    video.write_bytes(b"fake")
    sub.write_text("1\n")

    tab = _make_tab(config, qtbot)
    tab.video_file_selector.set_path(str(video))
    tab.subtitle_file_selector.set_path(str(sub))

    issues: list[object] = []
    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=False),
        patch(_WORKER_CLS, side_effect=AssertionError("worker must not be created")),
        patch.object(tab, "show_screen_issue", side_effect=issues.append),
    ):
        tab.retime_button.click()

    assert tab.worker_thread is None
    assert issues, "refusal must raise a ScreenIssue, not a log line"
    assert issues[0].summary == "Output folder is not writable."
    assert issues[0].summary != tab._strings.run_problem
    assert issues[0].details == str(video.parent)


def test_queue_finished_re_enables_retime(qtbot, tmp_path):
    """queue_finished re-enables the Retime button."""
    config = _make_config(tmp_path)
    video = tmp_path / "episode.mp4"
    sub = tmp_path / "episode.srt"
    video.write_bytes(b"fake")
    sub.write_text("1\n")

    fake_worker = _FakeWorker()
    slots: list = []
    orig = fake_worker.queue_finished.connect

    def _capture(slot):
        slots.append(slot)
        return orig(slot)

    fake_worker.queue_finished.connect = _capture

    tab = _make_tab(config, qtbot)
    tab.video_file_selector.set_path(str(video))
    tab.subtitle_file_selector.set_path(str(sub))

    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker),
    ):
        tab.retime_button.click()

    for slot in slots:
        slot()

    assert tab.retime_button.isEnabled()


def test_second_retime_refused_while_running(qtbot, tmp_path):
    """A second Retime while the worker is running must not start a new one."""
    config = _make_config(tmp_path)
    video = tmp_path / "episode.mp4"
    sub = tmp_path / "episode.srt"
    video.write_bytes(b"fake")
    sub.write_text("1\n")

    fake_worker = _FakeWorker()
    tab = _make_tab(config, qtbot)
    tab.video_file_selector.set_path(str(video))
    tab.subtitle_file_selector.set_path(str(sub))

    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker) as worker_cls,
    ):
        tab.retime_button.click()  # starts worker (isRunning → True)
        # Re-enable the button to simulate a premature queue_finished, then click again.
        tab.retime_button.setEnabled(True)
        tab.retime_button.click()

    assert worker_cls.call_count == 1
    assert tab.worker_thread is fake_worker


# ---------------------------------------------------------------------------
# file_skipped slot: advances progress once
# ---------------------------------------------------------------------------


def test_file_skipped_advances_progress(qtbot, tmp_path):
    """file_skipped(idx, out_path) advances the progress bar exactly once (T2)."""
    config = _make_config(tmp_path)
    video1 = tmp_path / "ep01.mp4"
    video2 = tmp_path / "ep02.mp4"
    sub1 = tmp_path / "ep01.srt"
    sub2 = tmp_path / "ep02.srt"
    for p in (video1, video2, sub1, sub2):
        p.write_bytes(b"fake")

    fake_worker = _FakeWorker()
    skipped_slots = _capture_signal_slots(fake_worker.file_skipped)

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    from anki_miner.utils.file_pairing import FilePair

    tab.video_folder_selector.set_path(str(tmp_path))
    tab.subtitle_folder_selector.set_path(str(tmp_path))

    fake_pairs = [FilePair(video1, sub1), FilePair(video2, sub2)]
    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker),
        patch(_FIND_PAIRS, return_value=fake_pairs),
    ):
        tab.retime_button.click()
        qtbot.waitUntil(lambda: fake_worker._started, timeout=3000)

    assert tab.progress_widget.progress_bar.value() == 0

    for slot in skipped_slots:
        slot(0, video1.with_suffix(".srt"), "already exists")
    assert tab.progress_widget.progress_bar.value() == 50

    for slot in skipped_slots:
        slot(1, video2.with_suffix(".srt"), "already exists")
    assert tab.progress_widget.progress_bar.value() == 100


def test_all_skipped_run_names_the_remedy(qtbot, tmp_path):
    """A run where every pair was skipped must NOT report 'Complete — N files
    processed'; the completion status names the skip count and the remedy
    (enable Overwrite / different output folder)."""
    config = _make_config(tmp_path)
    video1 = tmp_path / "ep01.mp4"
    video2 = tmp_path / "ep02.mp4"
    sub1 = tmp_path / "ep01.srt"
    sub2 = tmp_path / "ep02.srt"
    for p in (video1, video2, sub1, sub2):
        p.write_bytes(b"fake")

    fake_worker = _FakeWorker()
    skipped_slots = _capture_signal_slots(fake_worker.file_skipped)
    finished_slots = _capture_signal_slots(fake_worker.queue_finished)

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.video_folder_selector.set_path(str(tmp_path))
    tab.subtitle_folder_selector.set_path(str(tmp_path))

    fake_pairs = [FilePair(video1, sub1), FilePair(video2, sub2)]
    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker),
        patch(_FIND_PAIRS, return_value=fake_pairs),
    ):
        tab.retime_button.click()
        qtbot.waitUntil(lambda: fake_worker._started, timeout=3000)

    for slot in skipped_slots:
        slot(0, sub1, "already exists")
        slot(1, sub2, "already exists")
    for slot in finished_slots:
        slot(TerminalOutcome.SUCCESS)

    status = tab.progress_widget.status_label.text()
    assert "No files retimed" in status
    assert "2" in status
    assert "Overwrite" in status
    assert "files processed" not in status


def test_all_skipped_run_publishes_failed_outcome(qtbot, tmp_path):
    """An all-skipped run names the remedy on screen but must not report
    SUCCEEDED to the Activity drawer/pinned bar/notification (C-2): those
    global surfaces publish the failed outcome instead."""
    config = _make_config(tmp_path)
    video1 = tmp_path / "ep01.mp4"
    video2 = tmp_path / "ep02.mp4"
    sub1 = tmp_path / "ep01.srt"
    sub2 = tmp_path / "ep02.srt"
    for p in (video1, video2, sub1, sub2):
        p.write_bytes(b"fake")

    fake_worker = _FakeWorker()
    skipped_slots = _capture_signal_slots(fake_worker.file_skipped)
    finished_slots = _capture_signal_slots(fake_worker.queue_finished)

    tab = _make_tab(config, qtbot)
    registry = TaskRegistry()
    tab.bind_task_registry(registry)
    tab.folder_mode_button.click()
    tab.video_folder_selector.set_path(str(tmp_path))
    tab.subtitle_folder_selector.set_path(str(tmp_path))

    fake_pairs = [FilePair(video1, sub1), FilePair(video2, sub2)]
    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker),
        patch(_FIND_PAIRS, return_value=fake_pairs),
    ):
        tab.retime_button.click()
        qtbot.waitUntil(lambda: fake_worker._started, timeout=3000)

    for slot in skipped_slots:
        slot(0, sub1, "already exists")
        slot(1, sub2, "already exists")
    for slot in finished_slots:
        slot(TerminalOutcome.SUCCESS)

    closed = registry.snapshot("tools.retime")
    assert closed.outcome is TaskOutcome.FAILED

    registry.shutdown()


def test_cancelled_all_skipped_run_publishes_cancelled_outcome(qtbot, tmp_path):
    """A cancelled run that happened to skip everything stays CANCELLED, not
    relabelled FAILED by the all-skipped rule (cancel wins)."""
    config = _make_config(tmp_path)
    video1 = tmp_path / "ep01.mp4"
    video2 = tmp_path / "ep02.mp4"
    sub1 = tmp_path / "ep01.srt"
    sub2 = tmp_path / "ep02.srt"
    for p in (video1, video2, sub1, sub2):
        p.write_bytes(b"fake")

    fake_worker = _FakeWorker()
    skipped_slots = _capture_signal_slots(fake_worker.file_skipped)
    finished_slots = _capture_signal_slots(fake_worker.queue_finished)

    tab = _make_tab(config, qtbot)
    registry = TaskRegistry()
    tab.bind_task_registry(registry)
    tab.folder_mode_button.click()
    tab.video_folder_selector.set_path(str(tmp_path))
    tab.subtitle_folder_selector.set_path(str(tmp_path))

    fake_pairs = [FilePair(video1, sub1), FilePair(video2, sub2)]
    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker),
        patch(_FIND_PAIRS, return_value=fake_pairs),
    ):
        tab.retime_button.click()
        qtbot.waitUntil(lambda: fake_worker._started, timeout=3000)

    for slot in skipped_slots:
        slot(0, sub1, "already exists")
        slot(1, sub2, "already exists")
    tab._on_cancel()
    for slot in finished_slots:
        slot(TerminalOutcome.CANCELLED)

    closed = registry.snapshot("tools.retime")
    assert closed.outcome is TaskOutcome.CANCELLED

    registry.shutdown()


def test_partially_skipped_run_reports_both_counts(qtbot, tmp_path):
    """One retimed + one skipped → completion says '1 processed, 1 skipped'."""
    config = _make_config(tmp_path)
    video1 = tmp_path / "ep01.mp4"
    video2 = tmp_path / "ep02.mp4"
    sub1 = tmp_path / "ep01.srt"
    sub2 = tmp_path / "ep02.srt"
    for p in (video1, video2, sub1, sub2):
        p.write_bytes(b"fake")

    fake_worker = _FakeWorker()
    skipped_slots = _capture_signal_slots(fake_worker.file_skipped)
    done_slots = _capture_signal_slots(fake_worker.file_finished)
    finished_slots = _capture_signal_slots(fake_worker.queue_finished)

    tab = _make_tab(config, qtbot)
    tab.folder_mode_button.click()
    tab.video_folder_selector.set_path(str(tmp_path))
    tab.subtitle_folder_selector.set_path(str(tmp_path))

    fake_pairs = [FilePair(video1, sub1), FilePair(video2, sub2)]
    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker),
        patch(_FIND_PAIRS, return_value=fake_pairs),
    ):
        tab.retime_button.click()
        qtbot.waitUntil(lambda: fake_worker._started, timeout=3000)

    for slot in done_slots:
        slot(0, sub1, None)
    for slot in skipped_slots:
        slot(1, sub2, "already exists")
    for slot in finished_slots:
        slot(TerminalOutcome.SUCCESS)

    status = tab.progress_widget.status_label.text()
    assert "1 processed" in status
    assert "1 skipped" in status


def test_unskipped_run_keeps_original_completion_wording(qtbot, tmp_path):
    """No skips → the plain completion line, its count in the form for one (no "1 files")."""
    config = _make_config(tmp_path)
    video = tmp_path / "episode.mp4"
    sub = tmp_path / "episode.srt"
    video.write_bytes(b"fake")
    sub.write_text("1\n")

    fake_worker = _FakeWorker()
    done_slots = _capture_signal_slots(fake_worker.file_finished)
    finished_slots = _capture_signal_slots(fake_worker.queue_finished)

    tab = _make_tab(config, qtbot)
    tab.video_file_selector.set_path(str(video))
    tab.subtitle_file_selector.set_path(str(sub))

    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker),
    ):
        tab.retime_button.click()

    for slot in done_slots:
        slot(0, sub, None)
    for slot in finished_slots:
        slot(TerminalOutcome.SUCCESS)

    status = tab.progress_widget.status_label.text()
    assert status == tab._strings.complete_line(1)
    assert "1 files" not in status
    assert "skipped" not in status


def test_file_finished_still_logs_done_for_success(qtbot, tmp_path):
    """file_finished(idx, out_path, None) still logs 'Done: <name>' (success path unchanged)."""
    config = _make_config(tmp_path)
    video = tmp_path / "episode.mp4"
    sub = tmp_path / "episode.srt"
    video.write_bytes(b"fake")
    sub.write_text("1\n")
    out_srt = tmp_path / "episode.srt"

    fake_worker = _FakeWorker()
    finished_slots = _capture_signal_slots(fake_worker.file_finished)

    tab = _make_tab(config, qtbot)
    tab.video_file_selector.set_path(str(video))
    tab.subtitle_file_selector.set_path(str(sub))

    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker),
    ):
        tab.retime_button.click()

    for slot in finished_slots:
        slot(0, out_srt, None)

    log_text = tab.log_widget.text_edit.toPlainText()
    assert "Done" in log_text
    assert "episode.srt" in log_text


def test_file_note_durably_logs_engine(qtbot, tmp_path):
    """file_note(idx, line) — the engine used — lands in the Activity log and
    survives past the transient status label the next file_progress /
    file_finished overwrites (C-7/C-10)."""
    config = _make_config(tmp_path)
    video = tmp_path / "episode.mp4"
    sub = tmp_path / "episode.srt"
    video.write_bytes(b"fake")
    sub.write_text("1\n")
    out_srt = tmp_path / "episode.srt"

    fake_worker = _FakeWorker()
    note_slots = _capture_signal_slots(fake_worker.file_note)
    progress_slots = _capture_signal_slots(fake_worker.file_progress)
    finished_slots = _capture_signal_slots(fake_worker.file_finished)

    tab = _make_tab(config, qtbot)
    tab.video_file_selector.set_path(str(video))
    tab.subtitle_file_selector.set_path(str(sub))

    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=fake_worker),
    ):
        tab.retime_button.click()

    # Mirrors the real worker's emission order: notes, then the transient
    # "Done" progress flash, then file_finished.
    for slot in note_slots:
        slot(0, "Retimed with ffsubsync")
    for slot in progress_slots:
        slot(0, 100, "Done")
    for slot in finished_slots:
        slot(0, out_srt, None)

    # A later status update would blank the transient label, but the log
    # widget is append-only — the durable content must still be there.
    log_text = tab.log_widget.text_edit.toPlainText()
    assert "Retimed with ffsubsync" in log_text
    assert "Done" in log_text


# ---------------------------------------------------------------------------
# alass availability caching (probe runs once per config, not per call)
# ---------------------------------------------------------------------------


def test_alass_probe_cached_not_rerun_per_call(qtbot, tmp_path):
    """The alass PATH probe runs ONCE at construction, not on every _alass_available()."""
    config = _make_config(tmp_path)
    with (
        patch("anki_miner.gui.widgets.subtitle_retime_tab.resolve_alass", return_value="alass"),
        patch(
            "anki_miner.gui.widgets.subtitle_retime_tab.shutil.which",
            return_value="/usr/bin/alass",
        ) as which,
    ):
        tab = SubtitleRetimeTab(config)
        qtbot.addWidget(tab)
        assert tab._availability_worker.wait(3000)
        # The button no longer waits on the probe; wait for the cached bool.
        qtbot.waitUntil(tab._alass_available, timeout=3000)
        # Construction probed exactly once.
        assert which.call_count == 1
        # Repeated availability reads must NOT re-probe.
        assert tab._alass_available() is True
        assert tab._alass_available() is True
        assert which.call_count == 1


def test_update_config_recomputes_alass_cache(qtbot, tmp_path):
    """update_config recomputes the cached bool: a newly available alass re-enables Retime."""
    import dataclasses

    config = _make_config(tmp_path)
    with (
        patch("anki_miner.gui.widgets.subtitle_retime_tab.resolve_alass", return_value="alass"),
        patch("anki_miner.gui.widgets.subtitle_retime_tab.shutil.which", return_value=None) as which,
    ):
        tab = SubtitleRetimeTab(config)
        qtbot.addWidget(tab)
        assert tab._availability_worker.wait(3000)
        qtbot.wait(100)
        assert which.call_count == 1

        # alass now appears on PATH; a config refresh must flip the cached bool.
        tab.show()
        which.return_value = "/usr/bin/alass"
        tab.update_config(dataclasses.replace(config, alass_location="/x"))
        assert tab._availability_worker.wait(3000)
        qtbot.waitUntil(lambda: tab._alass_is_available, timeout=3000)
        assert which.call_count == 2
        assert tab.retime_button.isEnabled()
        assert tab._alass_is_available is True


def test_on_retime_uses_cached_availability_without_reprobe(qtbot, tmp_path):
    """The retime-button guard reads the cached bool; it does not re-probe PATH."""
    config = _make_config(tmp_path)
    with (
        patch("anki_miner.gui.widgets.subtitle_retime_tab.resolve_alass", return_value="alass"),
        patch(
            "anki_miner.gui.widgets.subtitle_retime_tab.shutil.which",
            return_value="/usr/bin/alass",
        ) as which,
    ):
        tab = SubtitleRetimeTab(config)
        qtbot.addWidget(tab)
        assert tab._availability_worker.wait(3000)
        qtbot.waitUntil(tab.retime_button.isEnabled, timeout=3000)
        assert which.call_count == 1
        # No files selected -> _on_retime bails after the (cached) guard, no re-probe.
        # Patch the no-files warning modal so it does not block under offscreen Qt.
        tab._on_retime()
        assert which.call_count == 1


# ---------------------------------------------------------------------------
# Reference probing (Change… button) — must run OFF the GUI thread
# ---------------------------------------------------------------------------

_LIST_STREAMS = "anki_miner.gui.widgets.subtitle_retime_tab.list_audio_streams"
_LIST_SUB_STREAMS = "anki_miner.gui.widgets.subtitle_retime_tab.list_reference_subtitle_streams"
_TRACKS_DIALOG = "anki_miner.gui.widgets.subtitle_retime_tab.RetimeReferenceDialog"


def _no_subtitle_streams():
    """Patch the embedded-subtitle probe away so only audio rows are offered.

    The probe shells out to ffprobe; every test in this section is about the
    picker's plumbing, not about which tracks a real file has.
    """
    return patch(_LIST_SUB_STREAMS, return_value=[])


def _audio_stream():
    from anki_miner.utils.audio_track_detector import AudioStream

    return AudioStream(
        global_index=1,
        audio_index=0,
        language_tag="jpn",
        title_tag=None,
        codec="aac",
        channels=2,
        is_default=True,
    )


def test_tracks_clicked_warns_when_no_video(qtbot, tmp_path):
    """No video selected -> warning, ffprobe never runs."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.video_file_selector.set_path("")
    with patch(_LIST_STREAMS) as mock_list, _no_subtitle_streams():
        tab._on_tracks_clicked()
    assert tab.issue_banner().current_issue() is not None
    mock_list.assert_not_called()


def test_tracks_clicked_warns_when_video_missing(qtbot, tmp_path):
    """Selected video path that is not a file -> warning, ffprobe never runs."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.video_file_selector.set_path(str(tmp_path / "nope.mkv"))
    with patch(_LIST_STREAMS) as mock_list, _no_subtitle_streams():
        tab._on_tracks_clicked()
    assert tab.issue_banner().current_issue() is not None
    mock_list.assert_not_called()


def test_late_track_probe_does_not_override_after_source_change(qtbot, tmp_path):
    """A probe result belongs only to the video selected when it started."""
    import threading

    from PyQt6.QtWidgets import QDialog

    tab = _make_tab(_make_config(tmp_path), qtbot)
    source_a = tmp_path / "a.mkv"
    source_b = tmp_path / "b.mkv"
    source_a.touch()
    source_b.touch()
    tab.video_file_selector.set_path(str(source_a))

    entered = threading.Event()
    release = threading.Event()

    def _probe(*_args, **_kwargs):
        entered.set()
        assert release.wait(3)
        return [_audio_stream()]

    dialog = MagicMock()
    dialog.exec.return_value = QDialog.DialogCode.Accepted
    dialog.selected_override.return_value = 2
    dialog_cls = MagicMock(return_value=dialog)
    dialog_cls.DialogCode = QDialog.DialogCode

    with patch(_LIST_STREAMS, side_effect=_probe), patch(_TRACKS_DIALOG, dialog_cls), _no_subtitle_streams():
        before = set(getattr(tab, "_off_thread_workers", set()))
        tab._on_tracks_clicked()
        assert entered.wait(3)
        worker = next(iter(set(tab._off_thread_workers) - before))
        tab.video_file_selector.set_path(str(source_b))
        release.set()
        assert worker.wait(3000)
        qtbot.waitUntil(tab.tracks_button.isEnabled, timeout=3000)

    dialog_cls.assert_not_called()
    assert tab._reference_override is None


def test_tracks_probe_runs_off_gui_thread(qtbot, tmp_path):
    """list_audio_streams must run on a worker thread, not the GUI thread."""
    import threading

    from PyQt6.QtWidgets import QDialog

    tab = _make_tab(_make_config(tmp_path), qtbot)
    video = tmp_path / "ep01.mkv"
    video.touch()
    tab.video_file_selector.set_path(str(video))

    probe_thread: dict = {}

    def _record(*_a, **_k):
        probe_thread["id"] = threading.get_ident()
        return [_audio_stream()]

    mock_dialog = MagicMock()
    mock_dialog.exec.return_value = QDialog.DialogCode.Rejected
    mock_class = MagicMock(return_value=mock_dialog)
    mock_class.DialogCode = QDialog.DialogCode

    with (
        patch(_LIST_STREAMS, side_effect=_record),
        patch(_TRACKS_DIALOG, mock_class),
        _no_subtitle_streams(),
    ):
        tab._on_tracks_clicked()
        # Button disabled while the probe runs off-thread.
        assert not tab.tracks_button.isEnabled()
        qtbot.waitUntil(lambda: mock_class.called, timeout=3000)

    assert probe_thread["id"] != threading.get_ident()  # probed off the GUI thread
    assert tab.tracks_button.isEnabled()  # re-enabled after success


def test_tracks_probe_empty_shows_info(qtbot, tmp_path):
    """No tracks at all -> info box, no dialog, button re-enabled."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    video = tmp_path / "ep01.mkv"
    video.touch()
    tab.video_file_selector.set_path(str(video))

    mock_class = MagicMock()
    with (
        patch(_LIST_STREAMS, return_value=[]),
        patch(_TRACKS_DIALOG, mock_class),
        _no_subtitle_streams(),
        patch("anki_miner.gui.widgets.subtitle_retime_tab.QMessageBox.information") as mock_info,
    ):
        tab._on_tracks_clicked()
        qtbot.waitUntil(lambda: mock_info.called, timeout=3000)

    mock_class.assert_not_called()
    assert tab.tracks_button.isEnabled()


def test_tracks_probe_applies_audio_override_on_accept(qtbot, tmp_path):
    """Accepting an audio row applies the override and updates the label."""
    from PyQt6.QtWidgets import QDialog

    tab = _make_tab(_make_config(tmp_path), qtbot)
    video = tmp_path / "ep01.mkv"
    video.touch()
    tab.video_file_selector.set_path(str(video))

    mock_dialog = MagicMock()
    mock_dialog.exec.return_value = QDialog.DialogCode.Accepted
    # Row 0: the only audio stream, since the subtitle probe is stubbed empty.
    mock_dialog.selected_override.return_value = 0
    mock_class = MagicMock(return_value=mock_dialog)
    mock_class.DialogCode = QDialog.DialogCode

    with (
        patch(_LIST_STREAMS, return_value=[_audio_stream()]),
        patch(_TRACKS_DIALOG, mock_class),
        _no_subtitle_streams(),
    ):
        tab._on_tracks_clicked()
        qtbot.waitUntil(lambda: mock_class.called, timeout=3000)

    assert tab._reference_override == ReferenceOverride(kind="audio", index=0)
    assert "1" in tab.reference_label.text()  # Track index + 1
    assert tab.tracks_button.isEnabled()


def test_tracks_probe_applies_subtitle_override_on_accept(qtbot, tmp_path):
    """A subtitle row maps back to a subtitle override, not an audio one."""
    from PyQt6.QtWidgets import QDialog

    from anki_miner.utils.audio_track_detector import SubtitleStream

    tab = _make_tab(_make_config(tmp_path), qtbot)
    video = tmp_path / "ep01.mkv"
    video.touch()
    tab.video_file_selector.set_path(str(video))

    sub_stream = SubtitleStream(
        index=2,
        sub_index=1,
        codec_name="ass",
        language_tag="eng",
        title="Dialogue",
        is_text=True,
    )

    mock_dialog = MagicMock()
    mock_dialog.exec.return_value = QDialog.DialogCode.Accepted
    mock_dialog.selected_override.return_value = 0  # subtitle rows come first
    mock_class = MagicMock(return_value=mock_dialog)
    mock_class.DialogCode = QDialog.DialogCode

    with (
        patch(_LIST_STREAMS, return_value=[_audio_stream()]),
        patch(_LIST_SUB_STREAMS, return_value=[sub_stream]),
        patch(_TRACKS_DIALOG, mock_class),
    ):
        tab._on_tracks_clicked()
        qtbot.waitUntil(lambda: mock_class.called, timeout=3000)

    assert tab._reference_override == ReferenceOverride(kind="subtitle", index=1)


def test_tracks_probe_error_is_handled(qtbot, tmp_path):
    """A probe failure shows a warning and re-enables the button without crashing."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    video = tmp_path / "ep01.mkv"
    video.touch()
    tab.video_file_selector.set_path(str(video))

    with (
        patch(_LIST_STREAMS, side_effect=RuntimeError("ffprobe boom")),
        patch(_TRACKS_DIALOG) as mock_class,
        _no_subtitle_streams(),
    ):
        tab._on_tracks_clicked()
        qtbot.waitUntil(lambda: tab.issue_banner().current_issue() is not None, timeout=3000)

    mock_class.assert_not_called()
    assert tab.tracks_button.isEnabled()


# ---------------------------------------------------------------------------
# Hand-off from the subtitle timing viewer (D35)
# ---------------------------------------------------------------------------


def test_set_single_inputs_prefills_both_selectors(qtbot, tmp_path):
    """The timing viewer hands over an exact pair; nothing is re-derived here."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    video = tmp_path / "ep01.mkv"
    subtitle = tmp_path / "ep01.ja.ass"

    tab.set_single_inputs(video, subtitle)

    assert tab.video_file_selector.get_path() == str(video)
    assert tab.subtitle_file_selector.get_path() == str(subtitle)


def test_set_single_inputs_forces_single_file_mode(qtbot, tmp_path):
    """A hand-off of one pair must not land in folder mode."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab.folder_mode_button.click()

    tab.set_single_inputs(tmp_path / "ep01.mkv", tmp_path / "ep01.ass")

    assert tab.file_mode_button.isChecked()
    assert not tab.video_file_selector.isHidden()
    assert tab.video_folder_selector.isHidden()


def test_set_single_inputs_resets_the_reference_override(qtbot, tmp_path):
    """A new video means the previous per-run reference pick no longer applies."""
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab._reference_override = ReferenceOverride(kind="subtitle", index=2)

    tab.set_single_inputs(tmp_path / "other.mkv", tmp_path / "other.ass")

    assert tab._reference_override is None


def test_the_four_input_labels_share_one_column(qtbot, qapp, tmp_path):
    """E04: Video File, Subtitle File and both folder rows start their fields at one x."""
    from anki_miner.gui.resources.styles.theme import Theme

    # Under the theme the labels are 93-124 px wide, so a shared 100 px
    # default would still leave the fields at four different x positions.
    previous = qapp.styleSheet()
    qapp.setStyleSheet(Theme.get_stylesheet("light"))
    try:
        tab = _make_tab(_make_config(tmp_path), qtbot)
        labels = [
            tab.video_file_selector.label,
            tab.subtitle_file_selector.label,
            tab.video_folder_selector.label,
            tab.subtitle_folder_selector.label,
        ]
        for label in labels:
            label.ensurePolished()
        widths = {label.minimumWidth() for label in labels}

        assert len(widths) == 1
        # The shared column holds the widest label, so every field starts after it.
        assert widths.pop() >= max(label.sizeHint().width() for label in labels)
    finally:
        qapp.setStyleSheet(previous)


def test_mode_flip_during_the_folder_listing_drops_the_reference_override(qtbot, tmp_path):
    """X4-006: a folder run never takes the single file's reference pick, even if the toggle moved."""
    folder = tmp_path / "videos"
    folder.mkdir()
    (folder / "ep01.mp4").write_bytes(b"fake")
    (folder / "ep01.srt").write_text("1\n")
    tab = _make_tab(_make_config(tmp_path), qtbot)
    tab._reference_override = ReferenceOverride(kind="subtitle", index=1)
    tab.folder_mode_button.click()
    tab.video_folder_selector.set_path(str(folder))
    tab.subtitle_folder_selector.set_path(str(folder))

    held: list[tuple] = []
    with (
        patch(_AVAILABLE, return_value=True),
        patch(_OS_ACCESS, return_value=True),
        patch(_WORKER_CLS, return_value=_FakeWorker()) as worker_cls,
        patch(
            "anki_miner.gui.widgets.subtitle_retime_tab.run_off_thread",
            side_effect=lambda *args, **kwargs: held.append(args),
        ),
    ):
        tab.retime_button.click()
        tab._set_mode(True)  # flipped while the folder listing is in flight
        _owner, scan, on_done, _on_error = held[0]
        on_done(scan())

    assert worker_cls.call_count == 1
    assert worker_cls.call_args.kwargs["reference_override"] is None
