"""AnkiProbeController.refresh_name_lists feeds the deck / note-type combos.

Uses a REAL AnkiSettingsPanel rather than a MagicMock: the point of these
tests is that a combo keeps its selection, which a mock cannot demonstrate.
The result slots are driven directly — starting a real QThread would hit
AnkiConnect and trip the socket tripwire in tests/conftest.py.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.controllers.anki_probe_controller import AnkiProbeController
from anki_miner.gui.widgets.panels.anki_settings_panel import AnkiSettingsPanel

#: What an empty AnkiConnect URL box means (X1-006).
DEFAULT_URL = "http://127.0.0.1:8765"


@pytest.fixture
def wired(qtbot, test_config: AnkiMinerConfig):
    panel = AnkiSettingsPanel()
    qtbot.addWidget(panel)
    panel.set_deck_name("JP::Mining")
    panel.set_note_type("Lapis")
    panel.set_ankiconnect_url(test_config.ankiconnect_url)
    ctrl = AnkiProbeController(panel, panel, MagicMock(), MagicMock(), lambda: test_config)
    return ctrl, panel


def test_fetched_decks_populate_the_real_combo(wired):
    ctrl, panel = wired
    ctrl._on_name_decks_fetched(["Default", "JP::Mining"])
    assert panel.get_deck_name() == "JP::Mining"
    assert panel.deck_combo.count() == 2
    assert panel.anki_status.text() == ""


def test_deck_absent_from_anki_reports_failure(wired):
    """A deck Anki does not have must NOT show a green success badge."""
    ctrl, panel = wired
    ctrl._on_name_decks_fetched(["Default"])
    assert panel.get_deck_name() == "JP::Mining"
    assert "JP::Mining" in panel.anki_status.text()
    assert not panel.anki_status.isHidden()


def test_empty_deck_fetch_does_not_clear_the_selection(wired):
    ctrl, panel = wired
    ctrl._on_name_decks_fetched([])
    assert panel.get_deck_name() == "JP::Mining"
    assert "Could not load decks" in panel.anki_status.text()


def test_fetched_note_types_populate_the_real_combo(wired):
    ctrl, panel = wired
    ctrl._on_name_notetypes_fetched(["Lapis", "Basic"])
    assert panel.get_note_type() == "Lapis"
    assert panel.notetype_combo.count() == 2


def test_list_refresh_reports_a_missing_note_type(wired):
    ctrl, panel = wired
    ctrl._on_name_notetypes_fetched(["Basic", "Other"])
    assert "Lapis" in panel.anki_status.text()


def test_a_later_list_that_has_the_note_type_clears_the_problem(wired):
    ctrl, panel = wired
    ctrl._on_name_notetypes_fetched(["Basic", "Other"])
    assert "Lapis" in panel.anki_status.text()

    ctrl._on_name_notetypes_fetched(["Lapis", "Basic"])

    assert panel.anki_status.text() == ""
    assert panel.anki_status.isHidden()


def test_probing_twice_releases_the_first_deck_worker(wired, monkeypatch):
    """A second probe must not accumulate live QThreads (worker-release sweep).

    Every probe worker here is parented to the settings tab (window lifetime),
    so without an explicit ``deleteLater()`` on ``finished`` it is never
    garbage collected -- each probe piles up one more live QObject for the
    rest of the session. Simulates the first worker's native ``finished``
    firing, then asserts the controller released it (deleteLater + cleared
    attribute) before the second probe starts.
    """
    ctrl, panel = wired
    worker_one = MagicMock()
    worker_two = MagicMock()
    factory = MagicMock(side_effect=[worker_one, worker_two])
    monkeypatch.setattr(
        "anki_miner.gui.controllers.anki_probe_controller.FetchDecksWorker",
        factory,
    )

    ctrl.fetch_decks()
    assert ctrl._fetch_decks_worker is worker_one
    on_finished = worker_one.finished.connect.call_args.args[0]
    on_finished()  # simulate the QThread actually exiting

    worker_one.deleteLater.assert_called_once()
    assert ctrl._fetch_decks_worker is None

    ctrl.fetch_decks()
    assert ctrl._fetch_decks_worker is worker_two
    worker_two.deleteLater.assert_not_called()


def test_close_workers_include_the_name_list_workers(wired, monkeypatch):
    ctrl, _ = wired
    started: list[object] = []
    monkeypatch.setattr(
        "anki_miner.gui.workers.base_worker.SingleCallWorker.start",
        lambda self: started.append(self),
    )
    ctrl.refresh_name_lists()
    workers = ctrl.iter_close_workers()
    assert len(workers) == 4
    assert sum(w is not None for w in workers) == 2
    assert len(started) == 2


def test_field_probe_drops_result_and_error_after_endpoint_changes(wired, monkeypatch):
    ctrl, panel = wired
    panel.set_ankiconnect_url("http://127.0.0.1:8765")
    populate = MagicMock()
    monkeypatch.setattr(panel, "fill_from_field_list", populate)
    worker = MagicMock()
    worker.isRunning.return_value = False
    monkeypatch.setattr(
        "anki_miner.gui.controllers.anki_probe_controller.FetchFieldsWorker",
        MagicMock(return_value=worker),
    )

    ctrl.fetch_fields()
    on_result = worker.result_ready.connect.call_args.args[0]
    on_error = worker.error.connect.call_args.args[0]
    panel.set_ankiconnect_url("http://127.0.0.1:9999")

    on_result(["Expression", "Sentence"])
    on_error("Error from old endpoint")

    populate.assert_not_called()
    assert panel.anki_status.text() == ""
    assert panel.fill_status.text() == ""


def test_excluded_deck_probe_drops_late_callbacks_after_endpoint_clears(wired, monkeypatch):
    """Clearing a custom address goes back to the default one: a different Anki."""
    ctrl, panel = wired
    panel.set_ankiconnect_url("http://127.0.0.1:9999")
    filtering_panel = ctrl._filtering_panel
    worker = MagicMock()
    worker.isRunning.return_value = False
    monkeypatch.setattr(
        "anki_miner.gui.controllers.anki_probe_controller.FetchDecksWorker",
        MagicMock(return_value=worker),
    )
    report = MagicMock()
    monkeypatch.setattr(ctrl, "_report", report)

    ctrl.fetch_decks()
    on_result = worker.result_ready.connect.call_args.args[0]
    on_error = worker.error.connect.call_args.args[0]
    panel.set_ankiconnect_url("")

    on_result(["Deck from A"])
    on_error("Error from A")

    filtering_panel.set_available_decks.assert_not_called()
    assert filtering_panel.set_add_deck_button_enabled.call_args.args == (True,)
    report.assert_not_called()


def test_clearing_the_default_address_keeps_the_excluded_deck_answer(wired, monkeypatch):
    """An empty box means the default address, so the endpoint did not change."""
    ctrl, panel = wired
    panel.set_ankiconnect_url(DEFAULT_URL)
    worker = MagicMock()
    monkeypatch.setattr(
        "anki_miner.gui.controllers.anki_probe_controller.FetchDecksWorker",
        MagicMock(return_value=worker),
    )

    ctrl.fetch_decks()
    panel.set_ankiconnect_url("")
    worker.result_ready.connect.call_args.args[0](["Default"])

    ctrl._filtering_panel.set_available_decks.assert_called_once_with(["Default"])


def test_name_list_probes_drop_late_callbacks_after_endpoint_changes(wired, monkeypatch):
    ctrl, panel = wired
    decks_worker = MagicMock()
    notetypes_worker = MagicMock()
    monkeypatch.setattr(
        "anki_miner.gui.controllers.anki_probe_controller.FetchDecksWorker",
        MagicMock(return_value=decks_worker),
    )
    monkeypatch.setattr(
        "anki_miner.gui.controllers.anki_probe_controller.FetchNotetypesWorker",
        MagicMock(return_value=notetypes_worker),
    )

    ctrl.refresh_name_lists()
    on_decks_result = decks_worker.result_ready.connect.call_args.args[0]
    on_decks_error = decks_worker.error.connect.call_args.args[0]
    on_notetypes_result = notetypes_worker.result_ready.connect.call_args.args[0]
    on_notetypes_error = notetypes_worker.error.connect.call_args.args[0]
    panel.set_ankiconnect_url("http://127.0.0.1:9999")
    panel.set_available_decks(["Current"])
    panel.set_deck_name("Current")
    panel.set_available_note_types(["CurrentType"])
    panel.set_note_type("CurrentType")
    panel.set_deck_status(False, "Current endpoint deck problem")
    panel.set_notetype_status(False, "Current endpoint note-type problem")

    on_decks_result(["Deck from A"])
    on_decks_error("Deck error from A")
    on_notetypes_result(["Type from A"])
    on_notetypes_error("Note-type error from A")

    assert panel.deck_combo.findText("Deck from A") == -1
    assert panel.notetype_combo.findText("Type from A") == -1
    assert panel.anki_status.text() == "Current endpoint deck problem"
    assert panel._status_parts["notetype"] == "Current endpoint note-type problem"


def test_blank_endpoint_probes_fields_at_the_default_address(wired, monkeypatch):
    ctrl, panel = wired
    panel.set_ankiconnect_url("")
    worker_factory = MagicMock()
    monkeypatch.setattr(
        "anki_miner.gui.controllers.anki_probe_controller.FetchFieldsWorker",
        worker_factory,
    )

    ctrl.fetch_fields()

    worker_factory.assert_called_once()
    assert worker_factory.call_args.args[0].config.ankiconnect_url == DEFAULT_URL


def test_blank_endpoint_probes_excluded_decks_at_the_default_address(wired, monkeypatch):
    ctrl, panel = wired
    panel.set_ankiconnect_url("")
    worker_factory = MagicMock()
    monkeypatch.setattr(
        "anki_miner.gui.controllers.anki_probe_controller.FetchDecksWorker",
        worker_factory,
    )

    ctrl.fetch_decks()

    worker_factory.assert_called_once()
    assert worker_factory.call_args.args[0].config.ankiconnect_url == DEFAULT_URL


def _record_starts(monkeypatch) -> list[object]:
    """Build real probe workers but never start them (no socket, no QThread)."""
    started: list[object] = []
    monkeypatch.setattr(
        "anki_miner.gui.workers.base_worker.SingleCallWorker.start",
        lambda self: started.append(self),
    )
    return started


def test_ensure_name_lists_retries_until_the_lists_arrive(wired, monkeypatch):
    """A fetch that failed because Anki was closed must be asked again.

    The regression: the latch was set on the ATTEMPT, and an unreachable Anki
    answers with an empty list, so the failure was remembered as "done" and
    "Could not load decks" could never clear.
    """
    ctrl, _panel = wired
    started = _record_starts(monkeypatch)

    ctrl.ensure_name_lists()
    assert len(started) == 2  # decks + note types

    # Anki was closed: both answers come back empty, so nothing is latched.
    ctrl._on_name_decks_fetched([])
    ctrl._on_name_notetypes_fetched([])
    ctrl.ensure_name_lists()
    assert len(started) == 4

    ctrl._on_name_decks_fetched(["Default", "JP::Mining"])
    ctrl._on_name_notetypes_fetched(["Lapis"])
    ctrl.ensure_name_lists()
    assert len(started) == 4  # both lists are real now: stop asking


def test_ensure_name_lists_refetches_after_the_endpoint_changes(wired, monkeypatch):
    ctrl, panel = wired
    started = _record_starts(monkeypatch)

    ctrl.ensure_name_lists()
    ctrl._on_name_decks_fetched(["Default", "JP::Mining"])
    ctrl._on_name_notetypes_fetched(["Lapis"])
    ctrl.ensure_name_lists()
    assert len(started) == 2

    panel.set_ankiconnect_url("http://127.0.0.1:9999")
    ctrl.ensure_name_lists()
    assert len(started) == 4  # different Anki, different lists


def test_ensure_name_lists_keeps_asking_a_new_endpoint_that_answers_empty(wired, monkeypatch):
    """Latches earned against endpoint A must not survive a switch to B.

    The regression: B answered empty (Anki closed, wrong port), both flags
    stayed True from A, the stamp already said B — so the ensure guard held
    for B forever and "Could not load decks" could never clear.
    """
    ctrl, panel = wired
    started = _record_starts(monkeypatch)

    ctrl.ensure_name_lists()
    ctrl._on_name_decks_fetched(["Default", "JP::Mining"])
    ctrl._on_name_notetypes_fetched(["Lapis"])
    assert len(started) == 2

    panel.set_ankiconnect_url("http://127.0.0.1:9999")
    ctrl.ensure_name_lists()
    assert len(started) == 4
    ctrl._on_name_decks_fetched([])
    ctrl._on_name_notetypes_fetched([])

    ctrl.ensure_name_lists()
    assert len(started) == 6  # nothing is latched for the new Anki yet


def test_ensure_name_lists_goes_through_refresh_name_lists(wired, monkeypatch):
    """The Refresh buttons' unconditional path stays the single fetch site."""
    ctrl, _panel = wired
    calls: list[int] = []
    monkeypatch.setattr(ctrl, "refresh_name_lists", lambda: calls.append(1))
    ctrl.ensure_name_lists()
    assert calls == [1]


def test_blank_endpoint_probes_name_lists_at_the_default_address(wired, monkeypatch):
    ctrl, panel = wired
    panel.set_ankiconnect_url("")
    decks_factory = MagicMock()
    notetypes_factory = MagicMock()
    monkeypatch.setattr(
        "anki_miner.gui.controllers.anki_probe_controller.FetchDecksWorker",
        decks_factory,
    )
    monkeypatch.setattr(
        "anki_miner.gui.controllers.anki_probe_controller.FetchNotetypesWorker",
        notetypes_factory,
    )

    ctrl.refresh_name_lists()

    for factory in (decks_factory, notetypes_factory):
        factory.assert_called_once()
        assert factory.call_args.args[0].config.ankiconnect_url == DEFAULT_URL


def test_new_endpoint_is_asked_while_the_old_one_is_still_waiting(wired, monkeypatch):
    """Correcting the address must not wait on, or be swallowed by, the old fetch."""
    ctrl, panel = wired
    built: list[MagicMock] = []

    def make_worker(*_args):
        worker = MagicMock()
        worker.isRunning.return_value = True
        built.append(worker)
        return worker

    for name in ("FetchDecksWorker", "FetchNotetypesWorker"):
        monkeypatch.setattr(f"anki_miner.gui.controllers.anki_probe_controller.{name}", make_worker)

    ctrl.refresh_name_lists()
    old = list(built)
    ctrl.refresh_name_lists()
    assert built == old  # same address: the running fetch is the answer

    panel.set_ankiconnect_url("http://127.0.0.1:9999")
    ctrl.refresh_name_lists()

    new = built[len(old) :]
    assert len(new) == 2
    new[0].result_ready.connect.call_args.args[0](["Default", "JP::Mining"])
    assert panel.deck_combo.count() == 2

    # The old threads still block in their request, so close must join them too.
    assert set(old) <= set(ctrl.iter_close_workers())
    for worker in old:
        worker.finished.connect.call_args.args[0]()
        worker.deleteLater.assert_called_once()
    assert not set(old) & set(ctrl.iter_close_workers())
    assert set(new) <= set(ctrl.iter_close_workers())


@pytest.mark.parametrize("outcome", ["result", "error"])
def test_changing_the_note_type_clears_the_reading_fields_line(wired, monkeypatch, outcome):
    """The dropped answer must not leave a progress line with no work behind it."""
    ctrl, panel = wired
    worker = MagicMock()
    worker.isRunning.return_value = False
    monkeypatch.setattr(
        "anki_miner.gui.controllers.anki_probe_controller.FetchFieldsWorker",
        MagicMock(return_value=worker),
    )
    ctrl.fetch_fields()
    assert "Reading" in panel.fill_status.text()

    panel.set_note_type("Basic")
    if outcome == "result":
        worker.result_ready.connect.call_args.args[0](["Expression"])
    else:
        worker.error.connect.call_args.args[0]("boom")

    assert panel.fill_status.text() == ""
