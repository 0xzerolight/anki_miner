"""Utilities → Volume: what the screen shows, starts and says when it is done.

The plumbing it shares with Card Backfill and Deck Filter is covered in
``test_anki_plan_tab_contract.py``, the measuring and re-encoding in
``tests/unit/test_audio_leveler.py``.
"""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

from anki_miner.exceptions import OperationCancelled, SetupError
from anki_miner.gui.widgets.volume_tab import VolumeTab
from anki_miner.gui.workers.volume_worker import VolumeApplyWorker, VolumeScanWorker
from anki_miner.services.audio_leveler import ClipChange, ClipFormat, Loudness, SkipReason, VolumePlan, VolumeResult

_TAB = "anki_miner.gui.widgets.volume_tab"
_WORKER = "anki_miner.gui.workers.volume_worker"


def _change(name: str, loudness: float, gain: float) -> ClipChange:
    return ClipChange(name, Loudness(loudness, -10.0), gain, ClipFormat("mp3", "mp3", 48000, 1, 96), "digest")


def _plan(*changes: ClipChange, **fields) -> VolumePlan:
    defaults = {"deck": None, "scanned": 5, "clips": 4, "skipped": (), "config_version": 0}
    return VolumePlan(changes=changes, **{**defaults, **fields})


@pytest.fixture
def tab(qtbot, test_config):
    widget = VolumeTab(test_config)
    qtbot.addWidget(widget)
    return widget


def _cells(tab) -> list[list[str]]:
    table = tab.preview_table
    return [[table.item(row, col).text() for col in range(table.columnCount())] for row in range(table.rowCount())]


class TestScan:
    @pytest.mark.parametrize(("index", "deck"), [(0, None), (1, "Mining")])
    def test_the_picked_deck_reaches_the_worker(self, tab, index, deck):
        tab._on_decks_fetched(["Mining"])
        tab.deck_combo.setCurrentIndex(index)

        with patch(f"{_TAB}.VolumeScanWorker") as worker:
            tab.scan_button.click()

        worker.assert_called_once_with(tab.config, deck, parent=tab)
        worker.return_value.start.assert_called_once_with()
        assert tab.status_label.text() == "Scanning…"
        assert not tab.deck_combo.isEnabled()

    def test_an_unmapped_audio_field_is_named_and_nothing_starts(self, tab):
        tab.update_config(replace(tab.config, anki_fields={**tab.config.anki_fields, "audio": ""}))

        with patch(f"{_TAB}.VolumeScanWorker") as worker:
            tab.scan_button.click()

        worker.assert_not_called()
        assert "Audio Field" in tab.issue_banner().current_issue().summary

    def test_the_preview_lists_each_clip_with_its_level_and_change(self, tab):
        tab._on_scan_finished(_plan(_change("quiet.mp3", -24.04, 8.04), _change("loud.opus", -9.0, -7.0)))

        assert _cells(tab) == [["quiet.mp3", "-24.0", "+8.0"], ["loud.opus", "-9.0", "-7.0"]]
        assert tab.summary_label.text() == "2 clip(s) will change, out of 4 checked."
        assert tab.apply_button.isEnabled()

    def test_the_numbers_sort_by_value(self, tab):
        tab._on_scan_finished(_plan(_change("a", -9.0, -7.0), _change("b", -24.0, 8.0), _change("c", -31.0, 15.0)))

        tab.preview_table.sortItems(2)

        assert [row[0] for row in _cells(tab)] == ["a", "b", "c"]

    def test_a_long_plan_says_how_much_of_it_is_listed(self, tab):
        tab._on_scan_finished(_plan(*[_change(f"{i}.mp3", -24.0, 8.0) for i in range(501)], clips=600))

        assert tab.preview_table.rowCount() == 500
        assert "Showing first 500 row(s)." in tab.summary_label.text()

    @pytest.mark.parametrize(
        ("fields", "text"),
        [
            ({}, "No clip needs a change."),
            ({"clips": 0}, "These notes have no sentence audio."),
            ({"scanned": 0, "clips": 0}, "No notes matched"),
            ({"scanned": 0, "clips": 0, "deck": "Core"}, 'in deck "Core"'),
        ],
    )
    def test_nothing_to_change_says_why_and_offers_no_apply(self, tab, fields, text):
        tab._on_scan_finished(_plan(**fields))

        assert text in tab.summary_label.text()
        assert not tab.preview_card.isHidden()
        assert tab.preview_table.isHidden()
        assert not tab.apply_button.isEnabled()

    def test_skipped_clips_are_counted_by_reason(self, tab):
        reasons = [
            SkipReason.UNMEASURABLE,
            SkipReason.UNMEASURABLE,
            SkipReason.UNSUPPORTED,
            SkipReason.MISSING,
            SkipReason.UNREADABLE,
        ]
        tab._on_scan_finished(_plan(skipped=tuple((str(i), reason) for i, reason in enumerate(reasons))))

        assert tab.summary_label.text() == (
            "No clip needs a change. 2 clip(s) skipped — too short or silent. 1 clip(s) skipped — not MP3 or Opus. "
            "1 clip(s) skipped — not in Anki's media. 1 clip(s) skipped — could not be read."
        )

    def test_picking_another_deck_drops_the_plan(self, tab):
        tab._on_decks_fetched(["Mining"])
        tab._on_scan_finished(_plan(_change("a.mp3", -24.0, 8.0)))

        tab.deck_combo.setCurrentIndex(1)

        assert tab._plan is None
        assert not tab.apply_button.isEnabled()


class TestApply:
    def test_the_held_plan_is_written_without_a_question(self, tab):
        plan = _plan(_change("a.mp3", -24.0, 8.0), config_version=tab.config.config_version)
        tab._on_scan_finished(plan)

        with patch(f"{_TAB}.VolumeApplyWorker") as worker:
            tab.apply_button.click()

        worker.assert_called_once_with(tab.config, plan, parent=tab)
        worker.return_value.start.assert_called_once_with()

    @pytest.mark.parametrize(
        ("result", "text", "failed"),
        [
            (VolumeResult(3, 0, ()), "Evened out 3 clip(s).", False),
            (
                VolumeResult(3, 2, ()),
                "Evened out 3 clip(s). 2 skipped — changed or deleted since the scan.",
                False,
            ),
            (
                VolumeResult(3, 0, ("a.mp3",)),
                "Finished with errors. Evened out 3 clip(s).",
                True,
            ),
        ],
    )
    def test_the_receipt(self, tab, result, text, failed):
        tab._on_scan_finished(_plan(_change("a.mp3", -24.0, 8.0)))

        tab._on_apply_finished(result)

        assert tab.status_label.text() == text
        assert tab._run_failed is failed
        issue = tab.issue_banner().current_issue()
        if failed:
            assert issue.summary == "1 clip(s) could not be replaced; scan again to retry."
            assert issue.details == "a.mp3"
        else:
            assert issue is None
        assert tab._plan is None  # consumed: the next step is a fresh scan


class TestWorkers:
    """``run()`` is called inline: what each worker emits, not how QThread schedules it."""

    @pytest.fixture(autouse=True)
    def _no_anki(self):
        with patch(f"{_WORKER}.AnkiService"):
            yield

    @staticmethod
    def _record(worker) -> list[tuple[str, object]]:
        seen: list[tuple[str, object]] = []
        worker.result_ready.connect(lambda result: seen.append(("result", result)))
        worker.error.connect(lambda message: seen.append(("error", message)))
        if hasattr(worker, "cancelled"):
            worker.cancelled.connect(lambda: seen.append(("cancelled", None)))
        return seen

    def test_scan_delivers_its_plan(self, qapp, test_config):
        plan = _plan()
        worker = VolumeScanWorker(test_config, "Mining")
        seen = self._record(worker)

        with patch(f"{_WORKER}.scan_volume", return_value=plan) as scan:
            worker.run()

        assert scan.call_args.args[1:] == (test_config, "Mining")
        assert seen == [("result", plan)]

    @pytest.mark.parametrize(
        ("raised", "expected"),
        [
            (OperationCancelled(), []),
            (
                SetupError("Note type 'X' is not in Anki."),
                [("error", "Volume scan failed: Note type 'X' is not in Anki.")],
            ),
        ],
    )
    def test_a_scan_that_stops_early(self, qapp, test_config, raised, expected):
        worker = VolumeScanWorker(test_config, None)
        seen = self._record(worker)

        with patch(f"{_WORKER}.scan_volume", side_effect=raised):
            worker.run()

        assert seen == expected

    def test_a_cancelled_apply_delivers_what_it_did_first(self, qapp, test_config):
        worker = VolumeApplyWorker(test_config, _plan(_change("a.mp3", -24.0, 8.0)))
        seen = self._record(worker)
        partial = VolumeResult(1, 0, ())

        def apply(*_args, **_kwargs):
            worker.cancel()
            return partial

        with patch(f"{_WORKER}.apply_volume", MagicMock(side_effect=apply)):
            worker.run()

        assert seen == [("result", partial), ("cancelled", None)]
