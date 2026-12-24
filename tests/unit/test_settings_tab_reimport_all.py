"""Tests for DictionaryImportFlow.reimport_all — batch reimport flow.

Covers the orchestration logic: chain iteration, per-format dispatch
(yomitan from source.zip, jmdict from config.jmdict_path), skip-on-missing
behavior for legacy dicts, sequential worker chaining, per-dict failure
isolation, cancellation, and the single end-of-batch config_changed emission.

Worker instantiation is stubbed — we drive completion callbacks directly so
no real QThread runs.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytest.importorskip("PyQt6.QtWidgets")


from anki_miner.config import AnkiMinerConfig, ChainEntry
from anki_miner.gui.widgets.settings_tab import SettingsTab
from anki_miner.services._sqlite_index import write_ownership_marker
from anki_miner.services.dictionary.storage import SCHEMA_VERSION, create_index, write_meta
from tests.fixtures.dictionary.build_yomitan_fixture import build_yomitan_zip
from tests.unit._import_flow_harness import capture_infos, capture_warnings, make_stub_worker, run_scan_sync


def _make_dict_on_disk(
    dicts_root: Path,
    dict_id: str,
    *,
    fmt: str,
    source_name: str,
    with_source_zip: bool = True,
    schema_version: int = SCHEMA_VERSION,
) -> Path:
    """Create a dict folder with index.sqlite and optional source.zip."""
    dict_dir = dicts_root / dict_id
    dict_dir.mkdir(parents=True, exist_ok=True)
    db_path = dict_dir / "index.sqlite"
    create_index(db_path)
    write_meta(
        db_path,
        {
            "schema_version": str(schema_version),
            "format": fmt,
            "source_name": source_name,
            "entry_count": "0",
        },
    )
    if with_source_zip:
        build_yomitan_zip(dict_dir / "source.zip", title=dict_id, revision="")
    return dict_dir


@pytest.fixture
def tab_for_reimport_all(test_config: AnkiMinerConfig, tmp_path: Path, qtbot):
    """SettingsTab with dicts_root + jmdict_path scoped to tmp_path."""
    cfg = replace(
        test_config,
        dicts_root=tmp_path / "dicts",
        jmdict_path=tmp_path / "JMdict_e",
    )
    (tmp_path / "dicts").mkdir(parents=True, exist_ok=True)
    widget = SettingsTab(cfg)
    widget._dict_import_flow._run_latest_scan = run_scan_sync
    qtbot.addWidget(widget)
    yield widget
    widget.deleteLater()


@pytest.fixture
def stubbed_workers(monkeypatch):
    """Replace ImportWorker.for_yomitan / .for_jmdict with capturing MagicMocks.

    Returns a dict with:
      - 'yomitan_factory', 'jmdict_factory' — the patched class methods
      - 'instances' — list of every worker instance built (in call order)

    Each instance exposes signal MagicMocks so the handler's `.connect` calls
    succeed; `start()` and `cancel()` are no-ops.
    """
    instances: list[MagicMock] = []

    def _make_instance(*args, **kwargs):
        inst = make_stub_worker(running=True, args=args, kwargs=kwargs)
        instances.append(inst)
        return inst

    yomitan_factory = MagicMock(name="for_yomitan", side_effect=_make_instance)
    jmdict_factory = MagicMock(name="for_jmdict", side_effect=_make_instance)

    monkeypatch.setattr(
        "anki_miner.gui.controllers.dictionary_import_flow.ImportWorker.for_yomitan",
        yomitan_factory,
    )
    monkeypatch.setattr(
        "anki_miner.gui.controllers.dictionary_import_flow.ImportWorker.for_jmdict",
        jmdict_factory,
    )
    return {
        "yomitan_factory": yomitan_factory,
        "jmdict_factory": jmdict_factory,
        "instances": instances,
    }


def _complete_in_flight_worker(stubbed_workers, idx: int = -1) -> None:
    """Emit the domain result, then the worker's native-finished barrier."""
    worker = stubbed_workers["instances"][idx]
    on_done = worker.import_finished.connect.call_args.args[0]
    on_done("dict_id_ignored", {"entry_count": 0})
    _emit_native_finished(worker)


def _emit_native_finished(worker: MagicMock) -> None:
    worker.isRunning.return_value = False
    for connect_call in tuple(worker.finished.connect.call_args_list):
        connect_call.args[0]()


def _fail_in_flight_worker(stubbed_workers, msg: str, idx: int = -1) -> None:
    worker = stubbed_workers["instances"][idx]
    on_failed = worker.failed.connect.call_args.args[0]
    on_failed(msg)
    _emit_native_finished(worker)


def test_reimport_all_two_yomitan(tab_for_reimport_all, monkeypatch, stubbed_workers):
    """Chain of two Yomitan dicts with source.zip — both reimported, config_changed once."""
    tab = tab_for_reimport_all
    dicts_root = tab.config.dicts_root
    _make_dict_on_disk(dicts_root, "dict-a", fmt="yomitan", source_name="Dict A")
    _make_dict_on_disk(dicts_root, "dict-b", fmt="yomitan", source_name="Dict B")
    tab.dictionary_panel.set_chain(
        (
            ChainEntry(kind="indexed", dict_id="dict-a", enabled=True),
            ChainEntry(kind="indexed", dict_id="dict-b", enabled=True),
        )
    )

    config_changed_emissions: list[object] = []
    tab.config_changed.connect(config_changed_emissions.append)
    summaries = capture_infos(monkeypatch)
    warnings = capture_warnings(monkeypatch)

    tab._dict_import_flow.reimport_all()

    # Worker 1 launched; its domain result alone must not launch worker 2.
    assert stubbed_workers["yomitan_factory"].call_count == 1, warnings
    first = stubbed_workers["instances"][0]
    first.import_finished.connect.call_args.args[0]("dict_id_ignored", {"entry_count": 0})
    assert stubbed_workers["yomitan_factory"].call_count == 1
    assert config_changed_emissions == []
    assert summaries == []
    _emit_native_finished(first)
    assert stubbed_workers["yomitan_factory"].call_count == 2
    _complete_in_flight_worker(stubbed_workers)

    # Both Yomitan workers invoked with overwrite=True, the saved source.zip,
    # and the EXISTING slot id pinned so the rebuild lands in place (not a new
    # date-named dir) — the fork-a-new-dir / stale-gate-wedge fix.
    for call in stubbed_workers["yomitan_factory"].call_args_list:
        args, kwargs = call
        assert Path(args[0]).name == "source.zip"
        assert kwargs.get("overwrite") is True
        # dict_id pins to the slot whose source.zip is being reimported.
        assert kwargs.get("dict_id") == Path(args[0]).parent.name

    assert len(config_changed_emissions) == 1
    assert summaries, "Summary dialog must be shown"
    title, body = summaries[-1]
    assert title == "Reimport All"
    assert "Reimported dictionaries (2):" in body
    assert "Dict A" in body and "Dict B" in body
    assert "Cancelled" not in body
    assert warnings == []
    for worker in stubbed_workers["instances"]:
        worker.cancel.assert_not_called()


def test_reimport_all_skips_legacy_without_source_zip(tab_for_reimport_all, monkeypatch, stubbed_workers):
    """Yomitan dict missing source.zip is listed in the summary, not reimported.
    Other Yomitan dicts in the chain still run.
    """
    tab = tab_for_reimport_all
    dicts_root = tab.config.dicts_root
    _make_dict_on_disk(dicts_root, "fresh-dict", fmt="yomitan", source_name="Fresh", with_source_zip=True)
    _make_dict_on_disk(dicts_root, "legacy-dict", fmt="yomitan", source_name="Legacy", with_source_zip=False)
    tab.dictionary_panel.set_chain(
        (
            ChainEntry(kind="indexed", dict_id="fresh-dict", enabled=True),
            ChainEntry(kind="indexed", dict_id="legacy-dict", enabled=True),
        )
    )
    summaries = capture_infos(monkeypatch)

    tab._dict_import_flow.reimport_all()
    _complete_in_flight_worker(stubbed_workers)

    # Only the fresh dict was given to a worker.
    assert stubbed_workers["yomitan_factory"].call_count == 1
    _, body = summaries[-1]
    assert "Reimported dictionaries (1):" in body
    assert "Fresh" in body
    assert "Legacy" in body
    assert "Skipped" in body


def test_reimport_all_only_ids_scopes_jobs_and_missing_sources(tab_for_reimport_all, monkeypatch, stubbed_workers):
    """Upgrade repair reimports and reports only stale IDs supplied by its scan."""
    tab = tab_for_reimport_all
    dicts_root = tab.config.dicts_root
    _make_dict_on_disk(
        dicts_root,
        "stale-saved",
        fmt="yomitan",
        source_name="Stale Saved",
        schema_version=SCHEMA_VERSION - 1,
    )
    _make_dict_on_disk(
        dicts_root,
        "stale-missing",
        fmt="yomitan",
        source_name="Stale Missing",
        with_source_zip=False,
        schema_version=SCHEMA_VERSION - 1,
    )
    _make_dict_on_disk(dicts_root, "current", fmt="yomitan", source_name="Current")
    _make_dict_on_disk(
        dicts_root,
        "disabled-stale",
        fmt="yomitan",
        source_name="Disabled Stale",
        schema_version=SCHEMA_VERSION - 1,
    )
    _make_dict_on_disk(
        dicts_root,
        "unrelated-stale",
        fmt="yomitan",
        source_name="Unrelated Stale",
        with_source_zip=False,
        schema_version=SCHEMA_VERSION - 1,
    )
    tab.dictionary_panel.set_chain(
        (
            ChainEntry(kind="indexed", dict_id="stale-saved", enabled=True),
            ChainEntry(kind="indexed", dict_id="stale-missing", enabled=True),
            ChainEntry(kind="indexed", dict_id="current", enabled=True),
            ChainEntry(kind="indexed", dict_id="disabled-stale", enabled=False),
            ChainEntry(kind="indexed", dict_id="unrelated-stale", enabled=True),
        )
    )
    summaries = capture_infos(monkeypatch)

    tab._dict_import_flow.reimport_all(only_ids=frozenset({"stale-saved", "stale-missing"}))
    _complete_in_flight_worker(stubbed_workers)

    stubbed_workers["yomitan_factory"].assert_called_once()
    args, kwargs = stubbed_workers["yomitan_factory"].call_args
    assert Path(args[0]).parent.name == "stale-saved"
    assert kwargs["dict_id"] == "stale-saved"
    _, body = summaries[-1]
    assert "Stale Saved" in body
    assert "Stale Missing" in body
    assert "Current" not in body
    assert "Disabled Stale" not in body
    assert "Unrelated Stale" not in body


def test_reimport_all_includes_jmdict(tab_for_reimport_all, monkeypatch, stubbed_workers):
    """JMdict-format dict in the chain is reimported via config.jmdict_path."""
    tab = tab_for_reimport_all
    dicts_root = tab.config.dicts_root
    _make_dict_on_disk(
        dicts_root, "jmdict-english", fmt="jmdict", source_name="JMdict (English)", with_source_zip=False
    )
    tab.config.jmdict_path.write_text("<JMdict/>", encoding="utf-8")
    tab.dictionary_panel.set_chain((ChainEntry(kind="indexed", dict_id="jmdict-english", enabled=True),))
    capture_infos(monkeypatch)

    tab._dict_import_flow.reimport_all()

    stubbed_workers["jmdict_factory"].assert_called_once()
    args, _kwargs = stubbed_workers["jmdict_factory"].call_args
    assert Path(args[0]) == tab.config.jmdict_path
    _complete_in_flight_worker(stubbed_workers)


def test_reimport_all_jmdict_skipped_when_xml_missing(tab_for_reimport_all, monkeypatch, stubbed_workers):
    """JMdict dict where jmdict_path doesn't exist is treated as legacy."""
    tab = tab_for_reimport_all
    dicts_root = tab.config.dicts_root
    _make_dict_on_disk(
        dicts_root, "jmdict-english", fmt="jmdict", source_name="JMdict (English)", with_source_zip=False
    )
    # jmdict_path intentionally NOT created.
    tab.dictionary_panel.set_chain((ChainEntry(kind="indexed", dict_id="jmdict-english", enabled=True),))
    summaries = capture_infos(monkeypatch)

    tab._dict_import_flow.reimport_all()

    stubbed_workers["jmdict_factory"].assert_not_called()
    _, body = summaries[-1]
    assert "JMdict (English)" in body
    assert "Skipped" in body or "No dictionaries with saved sources" in body


def test_reimport_all_repairs_only_owned_metadata_less_slot(
    tab_for_reimport_all,
    monkeypatch,
    stubbed_workers,
):
    tab = tab_for_reimport_all
    root = tab.config.dicts_root
    owned = root / "owned"
    owned.mkdir()
    write_ownership_marker(owned, "owned", "dictionary")
    build_yomitan_zip(owned / "source.zip", title="Owned", revision="")
    foreign = root / "foreign"
    foreign.mkdir()
    (foreign / "source.zip").write_bytes(b"PK\x03\x04")
    tab.dictionary_panel.set_chain(
        (
            ChainEntry(kind="indexed", dict_id="owned", enabled=True),
            ChainEntry(kind="indexed", dict_id="foreign", enabled=True),
        )
    )
    summaries = capture_infos(monkeypatch)

    tab._dict_import_flow.reimport_all()
    _complete_in_flight_worker(stubbed_workers)

    stubbed_workers["yomitan_factory"].assert_called_once()
    args, kwargs = stubbed_workers["yomitan_factory"].call_args
    assert args[0] == owned / "source.zip"
    assert kwargs["dict_id"] == "owned"
    assert kwargs["overwrite"] is True
    assert "foreign" in summaries[-1][1]


def test_reimport_all_skips_saved_zip_for_other_dictionary(
    tab_for_reimport_all,
    monkeypatch,
    stubbed_workers,
):
    tab = tab_for_reimport_all
    root = tab.config.dicts_root
    slot = _make_dict_on_disk(root, "expected", fmt="yomitan", source_name="Expected")
    build_yomitan_zip(slot / "source.zip", title="Other Dictionary")
    tab.dictionary_panel.set_chain((ChainEntry(kind="indexed", dict_id="expected", enabled=True),))
    summaries = capture_infos(monkeypatch)

    tab._dict_import_flow.reimport_all()

    stubbed_workers["yomitan_factory"].assert_not_called()
    assert "Expected" in summaries[-1][1]
    assert "Skipped" in summaries[-1][1]


def test_reimport_all_corrupt_saved_jmdict_zip_falls_back_to_configured_xml(
    tab_for_reimport_all,
    monkeypatch,
    stubbed_workers,
):
    tab = tab_for_reimport_all
    slot = _make_dict_on_disk(
        tab.config.dicts_root,
        "jmdict-english",
        fmt="jmdict",
        source_name="JMdict (English)",
    )
    (slot / "source.zip").write_bytes(b"PK\x03\x04")
    tab.config.jmdict_path.write_text("<JMdict/>", encoding="utf-8")
    tab.dictionary_panel.set_chain((ChainEntry(kind="indexed", dict_id="jmdict-english", enabled=True),))
    capture_infos(monkeypatch)

    tab._dict_import_flow.reimport_all()

    stubbed_workers["yomitan_factory"].assert_not_called()
    stubbed_workers["jmdict_factory"].assert_called_once()
    _complete_in_flight_worker(stubbed_workers)


def test_reimport_all_cancel_stops_chain(tab_for_reimport_all, monkeypatch, stubbed_workers):
    """Cancel after first dict completes — second dict must not be dispatched.

    Captures the on_cancel slot that the handler wires to `dlg.canceled`,
    then invokes it directly. Avoids depending on Qt signal dispatch timing
    in a headless test.
    """
    tab = tab_for_reimport_all
    dicts_root = tab.config.dicts_root
    _make_dict_on_disk(dicts_root, "dict-a", fmt="yomitan", source_name="Dict A")
    _make_dict_on_disk(dicts_root, "dict-b", fmt="yomitan", source_name="Dict B")
    tab.dictionary_panel.set_chain(
        (
            ChainEntry(kind="indexed", dict_id="dict-a", enabled=True),
            ChainEntry(kind="indexed", dict_id="dict-b", enabled=True),
        )
    )

    summaries = capture_infos(monkeypatch)

    tab._dict_import_flow.reimport_all()
    assert stubbed_workers["yomitan_factory"].call_count == 1

    from PyQt6.QtWidgets import QProgressDialog

    dlg = tab.findChild(QProgressDialog)
    assert dlg is not None, "Progress dialog must be alive while batch is in-flight"
    # Headless Qt: QProgressDialog.cancel() is a no-op without an event loop;
    # emit the signal directly to invoke on_cancel.
    dlg.canceled.emit()

    # Complete the first worker — launch_next must observe cancelled and stop.
    _complete_in_flight_worker(stubbed_workers)

    assert stubbed_workers["yomitan_factory"].call_count == 1, "Second dict must not dispatch"
    _, body = summaries[-1]
    assert "Cancelled" in body


def test_reimport_all_one_failure_continues(tab_for_reimport_all, monkeypatch, stubbed_workers):
    """A worker that fails leaves the chain running; failure surfaces in summary."""
    tab = tab_for_reimport_all
    dicts_root = tab.config.dicts_root
    _make_dict_on_disk(dicts_root, "dict-a", fmt="yomitan", source_name="Dict A")
    _make_dict_on_disk(dicts_root, "dict-b", fmt="yomitan", source_name="Dict B")
    tab.dictionary_panel.set_chain(
        (
            ChainEntry(kind="indexed", dict_id="dict-a", enabled=True),
            ChainEntry(kind="indexed", dict_id="dict-b", enabled=True),
        )
    )
    summaries = capture_infos(monkeypatch)

    tab._dict_import_flow.reimport_all()
    _fail_in_flight_worker(stubbed_workers, "boom")
    assert stubbed_workers["yomitan_factory"].call_count == 2
    _complete_in_flight_worker(stubbed_workers)

    _, body = summaries[-1]
    assert "Reimported dictionaries (1):" in body
    assert "Failed" in body
    assert "Dict A" in body and "boom" in body
    assert "Dict B" in body


def test_reimport_all_empty_chain_shows_message(tab_for_reimport_all, monkeypatch, stubbed_workers):
    """Empty chain — no workers, surface a 'nothing to reimport' message."""
    tab = tab_for_reimport_all
    tab.dictionary_panel.set_chain(())
    summaries = capture_infos(monkeypatch)

    tab._dict_import_flow.reimport_all()

    stubbed_workers["yomitan_factory"].assert_not_called()
    stubbed_workers["jmdict_factory"].assert_not_called()
    title, body = summaries[-1]
    assert title == "Nothing to reimport"
    assert "No dictionaries in the chain" in body


def test_reimport_all_release_refusal_blocks_workers(tab_for_reimport_all, monkeypatch, stubbed_workers):
    """If the release hook refuses (mining run in flight), Reimport All must
    show "Re-import blocked" and never dispatch a worker — without the guard
    the importer's rename would crash on Windows (Issue #32)."""
    tab = tab_for_reimport_all
    dicts_root = tab.config.dicts_root
    _make_dict_on_disk(dicts_root, "dict-a", fmt="yomitan", source_name="Dict A")
    tab.dictionary_panel.set_chain((ChainEntry(kind="indexed", dict_id="dict-a", enabled=True),))

    monkeypatch.setattr(tab.dictionary_panel, "request_resource_release", lambda: False)

    warnings = capture_warnings(monkeypatch)

    tab._dict_import_flow.reimport_all()

    stubbed_workers["yomitan_factory"].assert_not_called()
    stubbed_workers["jmdict_factory"].assert_not_called()
    assert any("Another task is using the indexed resources" in summary for summary, _ in warnings), warnings


def test_reimport_all_defers_reassignment_until_native_finished_without_wait(
    tab_for_reimport_all, monkeypatch, stubbed_workers
):
    """A domain result cannot replace its still-running predecessor."""
    tab = tab_for_reimport_all
    dicts_root = tab.config.dicts_root
    _make_dict_on_disk(dicts_root, "dict-a", fmt="yomitan", source_name="Dict A")
    _make_dict_on_disk(dicts_root, "dict-b", fmt="yomitan", source_name="Dict B")
    tab.dictionary_panel.set_chain(
        (
            ChainEntry(kind="indexed", dict_id="dict-a", enabled=True),
            ChainEntry(kind="indexed", dict_id="dict-b", enabled=True),
        )
    )
    capture_infos(monkeypatch)

    tab._dict_import_flow.reimport_all()
    assert stubbed_workers["yomitan_factory"].call_count == 1
    first = stubbed_workers["instances"][0]

    on_done = first.import_finished.connect.call_args.args[0]
    on_done("dict_id_ignored", {"entry_count": 0})

    assert stubbed_workers["yomitan_factory"].call_count == 1
    assert tab._dict_import_flow._active_import_worker is first
    first.wait.assert_not_called()
    first.cancel.assert_not_called()

    _emit_native_finished(first)

    assert stubbed_workers["yomitan_factory"].call_count == 2
    assert tab._dict_import_flow._active_import_worker is stubbed_workers["instances"][1]


def test_reimport_all_shutdown_while_waiting_does_not_dispatch_after_predecessor_finishes(
    tab_for_reimport_all, monkeypatch, stubbed_workers
):
    """Direct shutdown cancels the batch but leaves its predecessor for the close join."""
    tab = tab_for_reimport_all
    dicts_root = tab.config.dicts_root
    _make_dict_on_disk(dicts_root, "dict-a", fmt="yomitan", source_name="Dict A")
    tab.dictionary_panel.set_chain((ChainEntry(kind="indexed", dict_id="dict-a", enabled=True),))
    capture_infos(monkeypatch)

    predecessor = stubbed_workers["yomitan_factory"]()
    stubbed_workers["yomitan_factory"].reset_mock()
    tab._dict_import_flow._active_import_worker = predecessor

    tab._dict_import_flow.reimport_all()
    assert stubbed_workers["yomitan_factory"].call_count == 0

    tab.shutdown()

    assert predecessor in tab.iter_close_workers()
    predecessor.cancel.assert_not_called()
    _emit_native_finished(predecessor)
    assert stubbed_workers["yomitan_factory"].call_count == 0


def test_reimport_all_refresh_failure_warns_and_restores_controls(
    tab_for_reimport_all, monkeypatch, stubbed_workers, qtbot
):
    tab = tab_for_reimport_all
    dicts_root = tab.config.dicts_root
    _make_dict_on_disk(dicts_root, "dict-a", fmt="yomitan", source_name="Dict A")
    tab.dictionary_panel.set_chain((ChainEntry(kind="indexed", dict_id="dict-a", enabled=True),))
    warnings = capture_warnings(monkeypatch)
    capture_infos(monkeypatch)

    def fail_notify() -> None:
        raise RuntimeError("refresh callback failed")

    tab._dict_import_flow._notify_config_changed = fail_notify
    tab._dict_import_flow.reimport_all()
    worker = stubbed_workers["instances"][0]
    worker.import_finished.connect.call_args.args[0]("dict-a", {})

    assert warnings == []
    assert tab.dictionary_panel._reimport_btn.isEnabled() is False

    _emit_native_finished(worker)

    # The batch-finish refresh dispatches an async registry rescan that holds a
    # panel mutation token; controls re-enable once its completion callback
    # lands on the event loop, not synchronously at native finished.
    qtbot.waitUntil(lambda: tab.dictionary_panel._reimport_btn.isEnabled(), timeout=3000)
    assert len(warnings) == 1
    assert warnings[0][0] == "The import finished, but the settings could not be updated."
    assert "refresh callback failed" in warnings[0][1]


# ---------------------------------------------------------------------------
# 4.0: trigger_reimport_all — the startup migration-prompt entry point
# ---------------------------------------------------------------------------


def test_trigger_reimport_all_dispatches_both_slot_kinds(tab_for_reimport_all, monkeypatch, stubbed_workers, qtbot):
    """The prompt hook (trigger_reimport_all) drives the same reimport_all flow,
    covering BOTH a yomitan source.zip slot and the legacy JMdict slot."""
    tab = tab_for_reimport_all
    dicts_root = tab.config.dicts_root
    _make_dict_on_disk(dicts_root, "daijirin", fmt="yomitan", source_name="Daijirin", with_source_zip=True)
    _make_dict_on_disk(
        dicts_root, "jmdict-english", fmt="jmdict", source_name="JMdict (English)", with_source_zip=False
    )
    tab.config.jmdict_path.write_text("<JMdict/>", encoding="utf-8")
    tab.dictionary_panel.set_chain(
        (
            ChainEntry(kind="indexed", dict_id="daijirin", enabled=True),
            ChainEntry(kind="indexed", dict_id="jmdict-english", enabled=True),
        )
    )
    capture_infos(monkeypatch)

    tab.trigger_reimport_all()
    qtbot.waitUntil(lambda: bool(stubbed_workers["instances"]))
    # Drive both chained workers to completion so the sequence runs end to end.
    _complete_in_flight_worker(stubbed_workers, idx=0)
    _complete_in_flight_worker(stubbed_workers, idx=1)

    stubbed_workers["yomitan_factory"].assert_called_once()
    stubbed_workers["jmdict_factory"].assert_called_once()
    # Landed on the Dictionaries page.
    assert tab.pages.currentIndex() == tab._subtab_index["dictionaries"]


def test_trigger_reimport_all_chains_next_family_after_batch_releases(
    tab_for_reimport_all, monkeypatch, stubbed_workers, qtbot
):
    """The startup prompt chains families through ``on_complete``: the next
    family must start once the finished batch has released its panel tokens,
    not be refused while the 'reimport-all' and rescan tokens are still held."""
    tab = tab_for_reimport_all
    _make_dict_on_disk(tab.config.dicts_root, "dict-a", fmt="yomitan", source_name="Dict A")
    tab.dictionary_panel.set_chain((ChainEntry(kind="indexed", dict_id="dict-a", enabled=True),))
    tab.frequency_panel.set_chain(())
    tab._frequency_import_flow._run_latest_scan = run_scan_sync
    summaries = capture_infos(monkeypatch)
    events: list[str] = []

    def after_dictionary() -> None:
        events.append("dictionary")
        tab.trigger_reimport_all(kind="frequency", on_complete=lambda: events.append("frequency"))

    tab.trigger_reimport_all(frozenset({"dict-a"}), kind="dictionary", on_complete=after_dictionary)
    qtbot.waitUntil(lambda: bool(stubbed_workers["instances"]))
    _complete_in_flight_worker(stubbed_workers)
    qtbot.waitUntil(lambda: events == ["dictionary", "frequency"])

    # The frequency family ran its own scan and reported on it.
    assert [title for title, _body in summaries][0] == "Reimport All"
    assert len(summaries) == 2, summaries


def test_trigger_reimport_all_waits_for_the_first_scan_of_a_page_it_opens(
    tab_for_reimport_all, monkeypatch, stubbed_workers, qtbot
):
    """On a shown window, opening a never-visited page starts that page's first
    registry scan, whose token refused the batch the prompt had just asked for."""
    tab = tab_for_reimport_all
    _make_dict_on_disk(tab.config.dicts_root, "dict-a", fmt="yomitan", source_name="Dict A")
    tab.dictionary_panel.set_chain((ChainEntry(kind="indexed", dict_id="dict-a", enabled=True),))
    monkeypatch.setattr(tab._anki_probe, "ensure_name_lists", lambda: None)
    capture_infos(monkeypatch)
    tab.show()
    assert not tab.dictionary_panel._scanned
    done: list[str] = []

    tab.trigger_reimport_all(frozenset({"dict-a"}), kind="dictionary", on_complete=lambda: done.append("dictionary"))

    qtbot.waitUntil(lambda: bool(done or stubbed_workers["instances"]))
    stubbed_workers["yomitan_factory"].assert_called_once()
    _complete_in_flight_worker(stubbed_workers)
    qtbot.waitUntil(lambda: done == ["dictionary"])
