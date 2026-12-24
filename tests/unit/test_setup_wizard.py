"""Tests for the guided first-run Setup Wizard (Task 3).

Detect-&-guide-only wizard: it inspects Anki state and guides the user, but
NEVER creates decks or note types via AnkiConnect. All AnkiConnect access is
monkeypatched here — no real network/Anki.
"""

from __future__ import annotations

import threading
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.workers.base_worker import CancellableWorker


class _StubbornWorker(CancellableWorker):
    """Real worker that records cancellation but exits only when released."""

    def __init__(self, release: threading.Event, parent=None) -> None:
        super().__init__(parent)
        self.release = release
        self.entered = threading.Event()
        self.cancel_calls = 0
        self.wait_calls = 0

    def cancel(self) -> None:
        self.cancel_calls += 1
        super().cancel()

    def run(self) -> None:
        self.entered.set()
        self.release.wait(10.0)

    def wait(self, msecs: int) -> bool:
        self.wait_calls += 1
        return super().wait(msecs)


class _FakeValidation:
    """A ValidationService stand-in with no network and a call log.

    The wizard's live re-checks are the feature under test (D26), so every page
    that re-checks needs a seam that answers instantly and records *which*
    questions were actually asked — the dependent checks being skipped is as
    much of the contract as their answers.
    """

    def __init__(self, **answers: bool | None) -> None:
        # Frequency and pitch default to None: unconfigured is their resting
        # state, and the page must render that as optional, not as broken.
        self.answers = {
            "ankiconnect": True,
            "deck": True,
            "note_type": True,
            "fields": True,
            "dictionary": True,
            "frequency": None,
            "pitch": None,
            **answers,
        }
        self.calls: list[str] = []
        self.raises: Exception | None = None

    def _answer(self, name: str) -> tuple[bool, str]:
        self.calls.append(name)
        if self.raises is not None:
            raise self.raises
        ok = self.answers[name]
        return ok, f"{name} ok" if ok else f"{name} is not ready"

    def check_ankiconnect(self):
        return self._answer("ankiconnect")

    def check_deck_exists(self):
        return self._answer("deck")

    def check_note_type_exists(self):
        return self._answer("note_type")

    def check_field_names(self):
        return self._answer("fields")

    def check_offline_dictionary(self):
        return self._answer("dictionary")

    def _optional_answer(self, name: str) -> tuple[bool | None, str]:
        self.calls.append(name)
        if self.raises is not None:
            raise self.raises
        ok = self.answers[name]
        if ok is None:
            return None, ""
        return ok, f"{name} ok" if ok else f"{name} is not ready"

    def check_resource_readiness(self):
        # Routes the dictionary leg through the public wrapper the real service
        # uses, so the call log still records exactly one "dictionary" per probe.
        from anki_miner.services.validation_service import ResourceReadiness

        return ResourceReadiness(
            dictionary=self.check_offline_dictionary(),
            frequency=self._optional_answer("frequency"),
            pitch=self._optional_answer("pitch"),
        )


def _wizard_with_validation(qtbot, monkeypatch, config, fake):
    """A wizard whose every live check goes to ``fake`` instead of Anki."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    monkeypatch.setattr(SetupWizard, "validation_service", lambda self: fake)
    wiz = SetupWizard(config)
    qtbot.addWidget(wiz)
    return wiz


def _run_page_check(qtbot, page, label, placeholder_prefix="Checking"):
    """Enter ``page`` and wait for its off-thread check to land in ``label``."""
    page.initializePage()
    qtbot.waitUntil(lambda: not label.text().startswith(placeholder_prefix), timeout=5000)


@pytest.fixture
def wiz_config(test_config):
    """A config with a fresh-install-ish AnkiConnect URL for the wizard."""
    return replace(test_config, ankiconnect_url="http://127.0.0.1:8765")


@pytest.fixture(autouse=True)
def _offline_anki_service(monkeypatch):
    """Reaching AnkiConnect now fetches the deck and note-type lists (D8).

    Every test that lands a successful connection result would otherwise send
    those fetches to a real AnkiConnect. A test that cares stubs its own
    service on the instance, which wins over this class-level default.
    """
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    fake = MagicMock()
    fake.get_deck_names.return_value = []
    fake.get_model_names.return_value = []
    fake.get_note_type_fields.return_value = []
    monkeypatch.setattr(SetupWizard, "anki_service", lambda self: fake)


def _join_workers(qtbot, wiz):
    """Wait for every worker the wizard started, so no queued result outlives the test.

    The pages' list-fetch workers are joined too: a test that replaces
    ``wiz.register_worker`` with a MagicMock keeps them out of ``wiz._workers``,
    yet a True connection result still starts real FetchDecksWorker /
    FetchNotetypesWorker threads (AnkiPage._on_reachability_changed).
    """
    from PyQt6.QtCore import QThread  # noqa: PLC0415

    workers = list(wiz._workers)
    for extra in (
        getattr(wiz.deck_page, "_worker", None),
        getattr(wiz.notetype_page, "_notetypes_worker", None),
        getattr(wiz.notetype_page, "_fields_worker", None),
    ):
        if extra is not None and extra not in workers:
            workers.append(extra)
    for worker in workers:
        # A test may have swapped a worker class for a MagicMock; only real threads are joined.
        if isinstance(worker, QThread):
            assert worker.wait(3000)
    qtbot.wait(20)


# ---------------------------------------------------------------------------
# Package surface
# ---------------------------------------------------------------------------


def test_package_exports_setup_wizard_and_runner():
    from anki_miner.gui.widgets.dialogs.setup_wizard import (  # noqa: PLC0415
        SetupWizard,
        run_setup_wizard,
    )

    assert callable(run_setup_wizard)
    assert SetupWizard is not None


# ---------------------------------------------------------------------------
# SetupWizard container
# ---------------------------------------------------------------------------


def test_wizard_starts_with_copy_of_config(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    assert wiz.working_config().ankiconnect_url == wiz_config.ankiconnect_url


def test_wizard_update_working_config_replaces(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    new = replace(wiz_config, anki_deck_name="Mining Deck")
    wiz.update_working_config(new)
    assert wiz.working_config().anki_deck_name == "Mining Deck"


def test_wizard_has_skip_setup_button_wired_to_reject(qtbot, wiz_config):
    from PyQt6.QtWidgets import QWizard  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    btn = wiz.button(QWizard.WizardButton.CustomButton1)
    assert btn is not None
    assert btn.text() == "Skip Setup"


def test_the_wizard_has_no_theme_step(qtbot, wiz_config):
    """D8: the look is not a setup question; Settings → General and the header keep the gallery."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    wiz = SetupWizard(wiz_config, offer_mining_language=True)
    qtbot.addWidget(wiz)

    assert not hasattr(wiz, "theme_page")
    assert not hasattr(pages_mod, "ThemePage")
    assert wiz.page(wiz.pageIds()[0]) is wiz.language_page


def test_the_wizard_has_four_pages_in_d8_order(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config, offer_mining_language=True)
    qtbot.addWidget(wiz)

    pages = [wiz.page(page_id) for page_id in wiz.pageIds()]
    assert pages == [wiz.language_page, wiz.resources_page, wiz.anki_page, wiz.done_page]
    assert wiz._page_ids == {"language": 0, "dictionary": 1, "anki": 2, "ready": 3}


def test_the_anki_page_hosts_the_three_former_pages(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)

    assert wiz.ankiconnect_page is wiz.anki_page.connect_section
    assert wiz.deck_page is wiz.anki_page.deck_section
    assert wiz.notetype_page is wiz.anki_page.notetype_section
    for section in wiz.anki_page.sections():
        assert wiz.anki_page.isAncestorOf(section)


def test_the_anki_page_is_complete_only_when_every_section_is(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    monkeypatch.setattr(type(wiz.ankiconnect_page), "isComplete", lambda self: True)
    monkeypatch.setattr(type(wiz.deck_page), "isComplete", lambda self: True)
    monkeypatch.setattr(type(wiz.notetype_page), "isComplete", lambda self: False)
    assert wiz.anki_page.isComplete() is False

    monkeypatch.setattr(type(wiz.notetype_page), "isComplete", lambda self: True)
    assert wiz.anki_page.isComplete() is True


def test_a_section_change_reaches_the_wizard_page(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)

    with qtbot.waitSignal(wiz.anki_page.completeChanged, timeout=1000):
        wiz.deck_page.completeChanged.emit()


def test_the_pickers_show_once_anki_answers_and_fetch_both_lists(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    _stub_anki_service(monkeypatch, wiz, decks=["Default"], notetypes=["Basic"])
    page = wiz.anki_page
    assert not page.pickers.isVisibleTo(page)

    wiz.ankiconnect_page._on_recheck_result((True, "ok"))

    assert page.pickers.isVisibleTo(page)
    qtbot.waitUntil(lambda: wiz.deck_page._fetched_decks == ["Default"], timeout=3000)
    qtbot.waitUntil(lambda: wiz.notetype_page._fetched_note_types == ["Basic"], timeout=3000)
    _join_workers(qtbot, wiz)

    wiz.ankiconnect_page._on_recheck_result((False, "down"))
    assert not page.pickers.isVisibleTo(page)


def test_the_wizard_grows_to_fit_the_pickers_when_they_appear(qtbot, wiz_config, monkeypatch):
    """QWizard fits itself to a page only on entry; the Anki page grows after that."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    monkeypatch.setattr(pages_mod.ResourcesPage, "initializePage", lambda _self: None)
    monkeypatch.setattr(pages_mod.AnkiConnectPage, "initializePage", lambda _self: None)
    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    _stub_anki_service(monkeypatch, wiz, decks=["Default"], notetypes=["Basic"])
    wiz.show()
    qtbot.waitExposed(wiz)
    wiz.next()
    page = wiz.anki_page
    assert wiz.currentPage() is page
    layout = page.layout()

    wiz.ankiconnect_page._on_recheck_result((True, "ok"))

    qtbot.waitUntil(lambda: page.height() >= layout.totalHeightForWidth(page.width()), timeout=3000)
    _join_workers(qtbot, wiz)


@pytest.mark.parametrize(("offer_language", "expected"), [(False, 3), (True, 4)])
def test_wizard_adds_the_pages_its_caller_asked_for(qtbot, wiz_config, offer_language, expected):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config, offer_mining_language=offer_language)
    qtbot.addWidget(wiz)
    assert len(wiz.pageIds()) == expected


def test_the_wizard_shows_one_way_out(qtbot, wiz_config, monkeypatch):
    """B05: Skip Setup is the one visible exit; Esc and the title-bar close still work."""
    from PyQt6.QtWidgets import QWizard  # noqa: PLC0415

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation())
    wiz.show()
    qtbot.waitExposed(wiz)

    assert wiz.testOption(QWizard.WizardOption.NoCancelButton)
    cancel = wiz.button(QWizard.WizardButton.CancelButton)
    assert cancel is None or not cancel.isVisible()
    skip = wiz.button(QWizard.WizardButton.CustomButton1)
    assert skip is not None and skip.isVisible()
    qtbot.waitUntil(lambda: not wiz.resources_page.dictionary_label.text().startswith("Checking"), timeout=5000)


def test_the_wizard_has_min_and_max_buttons(qtbot, wiz_config):
    from PyQt6.QtCore import Qt  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)

    assert wiz.windowFlags() & Qt.WindowType.WindowMaximizeButtonHint
    assert wiz.windowFlags() & Qt.WindowType.WindowMinimizeButtonHint


def test_every_page_draws_the_dialog_header(qtbot, wiz_config):
    """B08: the same heading2 / dialog-subtitle pair as the app's other dialogs."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config, offer_mining_language=True)
    qtbot.addWidget(wiz)

    for page_id in wiz.pageIds():
        page = wiz.page(page_id)
        assert page.title() == ""
        assert page.subTitle() == ""
        assert page.title_label.objectName() == "heading2"
        assert page.title_label.text()
        assert page.subtitle_label.objectName() == "dialog-subtitle"


def test_wizard_done_defers_close_without_blocking_for_stubborn_worker(qtbot, wiz_config):
    from PyQt6.QtCore import QTimer  # noqa: PLC0415
    from PyQt6.QtWidgets import QDialog, QWizard  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    release = threading.Event()
    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    worker = _StubbornWorker(release, wiz)
    wiz.register_worker(worker)
    worker.start()
    finished: list[int] = []
    wiz.finished.connect(finished.append)
    close_returned = threading.Event()

    try:
        qtbot.waitUntil(worker.entered.is_set, timeout=3000)

        def request_close() -> None:
            wiz.done(QDialog.DialogCode.Rejected.value)
            close_returned.set()

        QTimer.singleShot(0, request_close)
        qtbot.waitUntil(close_returned.is_set, timeout=1000)

        assert worker.isRunning()
        assert worker.wait_calls == 0
        assert finished == []
        assert worker.cancel_calls == 1
        for button_id in (
            QWizard.WizardButton.BackButton,
            QWizard.WizardButton.NextButton,
            QWizard.WizardButton.CommitButton,
            QWizard.WizardButton.FinishButton,
            QWizard.WizardButton.CancelButton,
            QWizard.WizardButton.CustomButton1,
        ):
            assert not wiz.button(button_id).isEnabled()

        release.set()
        qtbot.waitUntil(lambda: finished == [QDialog.DialogCode.Rejected.value], timeout=3000)
    finally:
        release.set()
        assert worker.wait(3000)


def test_wizard_closes_only_after_all_workers_finish(qtbot, wiz_config):
    from PyQt6.QtWidgets import QDialog  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    releases = [threading.Event(), threading.Event()]
    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    workers = [_StubbornWorker(release, wiz) for release in releases]
    for worker in workers:
        wiz.register_worker(worker)
        worker.start()
    finished: list[int] = []
    wiz.finished.connect(finished.append)

    try:
        for worker in workers:
            qtbot.waitUntil(worker.entered.is_set, timeout=3000)
        wiz.done(QDialog.DialogCode.Accepted.value)
        assert [worker.cancel_calls for worker in workers] == [1, 1]

        releases[0].set()
        assert workers[0].wait(3000)
        qtbot.wait(50)
        assert finished == []

        releases[1].set()
        qtbot.waitUntil(lambda: finished == [QDialog.DialogCode.Accepted.value], timeout=3000)
    finally:
        for release in releases:
            release.set()
        for worker in workers:
            assert worker.wait(3000)


def test_wizard_tracks_worker_registered_while_closing(qtbot, wiz_config):
    from PyQt6.QtWidgets import QDialog  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    first_release = threading.Event()
    late_release = threading.Event()
    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    first = _StubbornWorker(first_release, wiz)
    late = _StubbornWorker(late_release, wiz)
    wiz.register_worker(first)
    first.start()
    finished: list[int] = []
    wiz.finished.connect(finished.append)

    try:
        qtbot.waitUntil(first.entered.is_set, timeout=3000)
        wiz.done(QDialog.DialogCode.Rejected.value)

        wiz.register_worker(late)
        late.start()
        qtbot.waitUntil(late.entered.is_set, timeout=3000)
        assert late.cancel_calls == 1

        first_release.set()
        assert first.wait(3000)
        qtbot.wait(50)
        assert finished == []

        late_release.set()
        qtbot.waitUntil(lambda: finished == [QDialog.DialogCode.Rejected.value], timeout=3000)
    finally:
        first_release.set()
        late_release.set()
        assert first.wait(3000)
        assert late.wait(3000)


def test_wizard_waits_for_worker_registered_by_later_finished_slot(qtbot, wiz_config):
    from PyQt6.QtCore import QObject, pyqtSlot  # noqa: PLC0415
    from PyQt6.QtWidgets import QDialog  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    first_release = threading.Event()
    successor_release = threading.Event()
    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    first = _StubbornWorker(first_release, wiz)
    successor = _StubbornWorker(successor_release, wiz)

    class _SuccessorRegistrar(QObject):
        @pyqtSlot()
        def register_and_start(self) -> None:
            wiz.register_worker(successor)
            successor.start()

    registrar = _SuccessorRegistrar(wiz)
    wiz.register_worker(first)
    first.finished.connect(registrar.register_and_start)
    first.start()
    finished: list[int] = []
    wiz.finished.connect(finished.append)

    try:
        qtbot.waitUntil(first.entered.is_set, timeout=3000)
        wiz.done(QDialog.DialogCode.Rejected.value)

        first_release.set()
        qtbot.waitUntil(successor.entered.is_set, timeout=3000)

        assert finished == []
        assert successor.cancel_calls == 1

        successor_release.set()
        qtbot.waitUntil(lambda: finished == [QDialog.DialogCode.Rejected.value], timeout=3000)
    finally:
        first_release.set()
        successor_release.set()
        assert first.wait(3000)
        assert successor.wait(3000)


def test_wizard_close_survives_empty_worker_set_generation_change(qtbot, wiz_config):
    from PyQt6.QtWidgets import QDialog  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    release = threading.Event()
    release.set()
    already_finished = _StubbornWorker(release)
    already_finished.start()
    assert already_finished.wait(3000)

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    finished: list[int] = []
    wiz.finished.connect(finished.append)

    wiz.done(QDialog.DialogCode.Rejected.value)
    stale_generation = wiz._worker_set_generation
    wiz.register_worker(already_finished)
    fresh_generation = wiz._worker_set_generation

    assert finished == []
    assert fresh_generation != stale_generation
    wiz._finalize_close(stale_generation)
    assert finished == []
    qtbot.waitUntil(lambda: finished == [QDialog.DialogCode.Rejected.value], timeout=3000)
    qtbot.wait(10)
    assert finished == [QDialog.DialogCode.Rejected.value]


def test_complete_changed_cannot_reenable_navigation_while_closing(qtbot, wiz_config, monkeypatch):
    from PyQt6.QtWidgets import QDialog, QWizard  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    release = threading.Event()
    # The dictionary page opens the wizard (D8); stand its probe down and let
    # it report complete, so only the close can hold Next off.
    monkeypatch.setattr(pages_mod.ResourcesPage, "initializePage", lambda _self: None)
    monkeypatch.setattr(pages_mod.ResourcesPage, "isComplete", lambda _self: True)
    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    wiz.show()
    worker = _StubbornWorker(release, wiz)
    wiz.register_worker(worker)
    worker.start()
    page = wiz.resources_page

    try:
        qtbot.waitUntil(worker.entered.is_set, timeout=3000)
        page.completeChanged.emit()
        qtbot.wait(0)
        assert wiz.button(QWizard.WizardButton.NextButton).isEnabled()

        wiz.done(QDialog.DialogCode.Rejected.value)
        page.completeChanged.emit()
        qtbot.wait(0)

        for button_id in (
            QWizard.WizardButton.BackButton,
            QWizard.WizardButton.NextButton,
            QWizard.WizardButton.CommitButton,
            QWizard.WizardButton.FinishButton,
            QWizard.WizardButton.CancelButton,
            QWizard.WizardButton.CustomButton1,
        ):
            assert not wiz.button(button_id).isEnabled()
    finally:
        release.set()
        assert worker.wait(3000)


def test_wizard_prunes_worker_that_finished_before_registration(qtbot, wiz_config):
    from PyQt6.QtWidgets import QDialog  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    release = threading.Event()
    release.set()
    worker = _StubbornWorker(release)
    worker.start()
    assert worker.wait(3000)

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    finished: list[int] = []
    wiz.finished.connect(finished.append)
    wiz.register_worker(worker)
    wiz.done(QDialog.DialogCode.Rejected.value)

    qtbot.waitUntil(lambda: finished == [QDialog.DialogCode.Rejected.value], timeout=3000)
    assert worker.cancel_calls == 0


def test_repeated_escape_while_closing_keeps_first_result_and_cancels_once(qtbot, wiz_config, monkeypatch):
    from PyQt6.QtCore import Qt  # noqa: PLC0415
    from PyQt6.QtWidgets import QDialog  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    release = threading.Event()
    # AnkiConnectPage's initializePage starts a real AnkiConnect probe once
    # the wizard reaches it (tripwire); patched out even though it is not the
    # start page.
    monkeypatch.setattr(pages_mod.AnkiConnectPage, "initializePage", lambda _self: None)
    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    wiz.show()
    worker = _StubbornWorker(release, wiz)
    wiz.register_worker(worker)
    worker.start()
    finished: list[int] = []
    wiz.finished.connect(finished.append)

    try:
        qtbot.waitUntil(worker.entered.is_set, timeout=3000)
        qtbot.keyClick(wiz, Qt.Key.Key_Escape)
        qtbot.keyClick(wiz, Qt.Key.Key_Escape)
        wiz.done(QDialog.DialogCode.Accepted.value)

        assert finished == []
        assert worker.cancel_calls == 1
        release.set()
        qtbot.waitUntil(lambda: finished == [QDialog.DialogCode.Rejected.value], timeout=3000)
        wiz.done(QDialog.DialogCode.Accepted.value)
        assert finished == [QDialog.DialogCode.Rejected.value]
    finally:
        release.set()
        assert worker.wait(3000)


def test_the_wizard_can_open_on_its_anki_page(qtbot, wiz_config, monkeypatch):
    """B09: System Health's AnkiConnect Fix lands on the install steps, not on page one."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    monkeypatch.setattr(SetupWizard, "validation_service", lambda self: _FakeValidation(ankiconnect=False))
    wiz = SetupWizard(wiz_config, start_page="anki")
    qtbot.addWidget(wiz)

    assert wiz.startId() == wiz._page_ids["anki"]
    wiz.show()
    qtbot.waitExposed(wiz)
    assert wiz.currentPage() is wiz.anki_page
    qtbot.waitUntil(lambda: wiz.ankiconnect_page._has_result, timeout=5000)
    _join_workers(qtbot, wiz)


def test_an_unknown_start_page_keeps_the_first_page(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config, start_page="nowhere")
    qtbot.addWidget(wiz)

    assert wiz.startId() == wiz.pageIds()[0]


def test_run_setup_wizard_passes_the_start_page(qtbot, wiz_config, monkeypatch):
    from PyQt6.QtWidgets import QDialog  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import run_setup_wizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import setup_wizard as sw_mod  # noqa: PLC0415

    seen: dict[str, int] = {}

    def fake_exec(self):
        qtbot.addWidget(self)
        seen["start"] = self.startId()
        seen["anki"] = self._page_ids["anki"]
        return QDialog.DialogCode.Rejected.value

    monkeypatch.setattr(sw_mod.SetupWizard, "exec", fake_exec)

    run_setup_wizard(None, wiz_config, start_page="anki")

    assert seen["start"] == seen["anki"]


# ---------------------------------------------------------------------------
# AnkiConnectPage
# ---------------------------------------------------------------------------


def test_ankiconnect_page_complete_only_after_successful_recheck(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page

    # Initially not reachable → page incomplete.
    page._reachable = False
    assert page.isComplete() is False

    # Simulate a successful recheck result landing on the main thread.
    page._on_recheck_result((True, "AnkiConnect v6 is running"))
    assert page._reachable is True
    assert page.isComplete() is True

    # And a failure flips it back.
    page._on_recheck_result((False, "Cannot connect to Anki"))
    assert page.isComplete() is False
    assert pages_mod is not None
    _join_workers(qtbot, wiz)


def test_ankiconnect_page_url_edit_invalidates_success(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page
    page._on_recheck_result((True, "AnkiConnect v6 is running"))
    assert page.isComplete() is True

    with qtbot.waitSignal(page.completeChanged, timeout=1000):
        page.url_input.setText("http://127.0.0.1:9999")

    assert page.isComplete() is False
    assert page.result_label.text() == ""
    _join_workers(qtbot, wiz)


def test_ankiconnect_page_drops_recheck_callbacks_for_changed_url(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page
    worker = MagicMock()
    worker.isRunning.return_value = False
    monkeypatch.setattr(pages_mod, "SingleCallWorker", MagicMock(return_value=worker))
    monkeypatch.setattr(wiz, "register_worker", MagicMock())

    page.recheck()
    on_result = worker.result_ready.connect.call_args.args[0]
    on_error = worker.error.connect.call_args.args[0]
    page.url_input.setText("http://127.0.0.1:9999")

    on_result((True, "Old endpoint succeeded"))
    on_error("Old endpoint failed")

    assert page.isComplete() is False
    assert page.result_label.text() == ""


def test_ankiconnect_page_exact_new_endpoint_can_restore_completion(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page
    worker_a = MagicMock()
    worker_a.isRunning.return_value = False
    worker_b = MagicMock()
    worker_b.isRunning.return_value = False
    monkeypatch.setattr(pages_mod, "SingleCallWorker", MagicMock(side_effect=[worker_a, worker_b]))
    monkeypatch.setattr(wiz, "register_worker", MagicMock())

    page.recheck()
    on_a_result = worker_a.result_ready.connect.call_args.args[0]
    on_a_result((True, "A ok"))
    assert page.isComplete() is True

    endpoint_b = "http://127.0.0.1:9999"
    page.url_input.setText(endpoint_b)
    assert page.isComplete() is False
    page.recheck()
    on_b_result = worker_b.result_ready.connect.call_args.args[0]
    on_b_result((True, "B ok"))

    assert page._active_recheck_url == endpoint_b
    assert wiz.working_config().ankiconnect_url == endpoint_b
    assert page.isComplete() is True
    assert page.result_label.text() == "Connected to Anki."
    assert page.result_label.toolTip() == "B ok"
    _join_workers(qtbot, wiz)


def test_ankiconnect_page_blank_url_does_not_probe_previous_endpoint(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page
    worker_factory = MagicMock()
    monkeypatch.setattr(pages_mod, "SingleCallWorker", worker_factory)
    monkeypatch.setattr(wiz, "register_worker", MagicMock())

    page.url_input.clear()
    page.recheck()

    worker_factory.assert_not_called()
    assert wiz.working_config().ankiconnect_url == ""
    assert page.isComplete() is False


def test_a_blank_url_on_entry_shows_the_address_field(qtbot, wiz_config):
    """B2.3b: with no URL the steps and the link hide, so the field itself must show."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(replace(wiz_config, ankiconnect_url=""))
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page

    page.initializePage()

    assert page.result_label.text() == "Enter an AnkiConnect URL."
    assert page.url_row.isVisibleTo(page)
    assert not page.address_link.isVisibleTo(page)


def test_ankiconnect_page_writes_url_to_working_config(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page
    page.url_input.setText("http://localhost:9999")
    page._write_url_to_config()
    assert wiz.working_config().ankiconnect_url == "http://localhost:9999"


def test_ankiconnect_page_recheck_uses_check_ankiconnect(qtbot, wiz_config, monkeypatch):
    """Recheck must run ValidationService.check_ankiconnect off-thread, not raw network."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import setup_wizard as sw_mod  # noqa: PLC0415

    calls = {}

    class _FakeValidation:
        def __init__(self, cfg):
            calls["cfg"] = cfg

        def check_ankiconnect(self):
            calls["checked"] = True
            return (True, "ok")

    monkeypatch.setattr(sw_mod, "ValidationService", _FakeValidation)

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page
    # Run the work callable synchronously (the worker just wraps it).
    result = page._recheck_work()
    assert result == (True, "ok")
    assert calls["checked"] is True


def test_connected_is_one_line(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page

    page._on_recheck_result((True, "AnkiConnect v6 is running"))

    assert page.result_label.text() == "Connected to Anki."
    assert page.result_label.toolTip() == "AnkiConnect v6 is running"
    assert not page.steps.isVisibleTo(page)
    assert not page.address_link.isVisibleTo(page)
    assert not hasattr(page, "badge")
    assert not hasattr(page, "recheck_button")
    _join_workers(qtbot, wiz)


def test_not_connected_shows_three_numbered_steps(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    monkeypatch.setattr(pages_mod, "anki_launch_command", lambda: None)
    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page

    page._on_recheck_result((False, "Cannot connect to AnkiConnect at http://127.0.0.1:8765"))

    assert page.result_label.text() == "Anki Miner can't reach Anki yet. Do this once:"
    assert page.result_label.toolTip().startswith("Cannot connect")
    assert page.steps.isVisibleTo(page)
    assert page.step1_label.text() == "1. Open Anki."
    assert not page.open_anki_button.isVisibleTo(page)
    assert page.step2_label.text().startswith(
        "2. In Anki choose Tools → Add-ons → Get Add-ons…, paste the code 2055492159, and click OK."
    )
    assert 'href="copy"' in page.step2_label.text()
    assert page.step3_label.text() == "3. Restart Anki. This page connects by itself."
    assert page.address_link.isVisibleTo(page)
    assert not page.url_row.isVisibleTo(page)


def test_copy_puts_the_addon_code_on_the_clipboard(qtbot, wiz_config):
    from PyQt6.QtGui import QGuiApplication  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page

    page.step2_label.linkActivated.emit("copy")

    clipboard = QGuiApplication.clipboard()
    assert clipboard is not None and clipboard.text() == "2055492159"
    assert "Copied" in page.step2_label.text()


def test_the_address_field_hides_behind_a_link(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page
    page._on_recheck_result((False, "down"))

    page.address_link.linkActivated.emit("address")

    assert page.url_row.isVisibleTo(page)
    assert not page.address_link.isVisibleTo(page)


def test_an_installed_anki_makes_step_one_a_button(qtbot, wiz_config, monkeypatch):
    """D11: Anki in its standard place can be started from the wizard."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    launched: list[list[str]] = []
    monkeypatch.setattr(pages_mod, "anki_launch_command", lambda: ["/usr/bin/anki"])
    monkeypatch.setattr(pages_mod, "launch_anki", lambda command: launched.append(command) or True)
    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page
    page._on_recheck_result((False, "down"))

    assert page.step1_label.text() == "1."
    assert page.open_anki_button.isVisibleTo(page)
    page.open_anki_button.click()

    assert launched == [["/usr/bin/anki"]]
    assert not page.open_anki_button.isEnabled()
    assert page.open_anki_button.text() == "Starting Anki…"


def test_open_anki_comes_back_when_anki_never_answers(qtbot, wiz_config, monkeypatch):
    """B2.3a: Anki started but AnkiConnect is missing; the button must not stay "Starting Anki…"."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    monkeypatch.setattr(pages_mod, "anki_launch_command", lambda: ["/usr/bin/anki"])
    monkeypatch.setattr(pages_mod, "launch_anki", lambda command: True)
    monkeypatch.setattr(pages_mod, "_ANKI_START_GRACE_MS", 10)
    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page
    page._on_recheck_result((False, "down"))

    page.open_anki_button.click()
    assert page.open_anki_button.text() == "Starting Anki…"
    page._on_recheck_result((False, "still down"))

    qtbot.waitUntil(page.open_anki_button.isEnabled, timeout=2000)
    assert page.open_anki_button.text() == "Open Anki"


def test_an_anki_that_does_not_start_falls_back_to_text(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    monkeypatch.setattr(pages_mod, "anki_launch_command", lambda: ["/usr/bin/anki"])
    monkeypatch.setattr(pages_mod, "launch_anki", lambda command: False)
    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.ankiconnect_page
    page._on_recheck_result((False, "down"))

    page.open_anki_button.click()

    assert not page.open_anki_button.isVisibleTo(page)
    assert page.step1_label.text() == "1. Anki did not start. Open it yourself."


# ---------------------------------------------------------------------------
# DeckPage
# ---------------------------------------------------------------------------


def _stub_anki_service(monkeypatch, wiz, *, decks=(), notetypes=()):
    """Replace the wizard's shared AnkiService with a hermetic mock.

    ``initializePage`` on the deck / note-type pages fires a worker that calls
    ``AnkiService.get_deck_names`` / ``get_model_names`` against real
    AnkiConnect; stubbing keeps these tests off the network.
    """
    fake = MagicMock()
    fake.get_deck_names.return_value = list(decks)
    fake.get_model_names.return_value = list(notetypes)
    monkeypatch.setattr(wiz, "anki_service", lambda: fake)
    return fake


def test_deck_page_preselects_config_deck(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    cfg = replace(wiz_config, anki_deck_name="My Mining Deck")
    wiz = SetupWizard(cfg)
    qtbot.addWidget(wiz)
    _stub_anki_service(monkeypatch, wiz, decks=["Default", "My Mining Deck"])
    page = wiz.deck_page
    page.initializePage()
    assert page.current_deck() == "My Mining Deck"


def test_deck_page_writes_deck_to_config(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.deck_page
    page.select_deck("Fresh Deck")
    page._write_deck_to_config()
    assert wiz.working_config().anki_deck_name == "Fresh Deck"


def test_deck_page_signals_completeness_after_the_fetch(qtbot, wiz_config):
    """Without this emit QWizard never re-queries isComplete and Next stays disabled."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(replace(wiz_config, anki_deck_name="Existing"))
    qtbot.addWidget(wiz)
    page = wiz.deck_page
    with qtbot.waitSignal(page.completeChanged, timeout=1000):
        page._on_decks_fetched(["Default", "Existing"])
    assert page.isComplete() is True


def test_deck_page_blocks_a_deck_anki_does_not_have(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.deck_page
    page._on_decks_fetched(["Default", "Existing"])
    page.select_deck("Brand New Deck")
    assert page.isComplete() is False
    page.select_deck("Existing")
    assert page.isComplete() is True


def test_deck_page_unknown_deck_tells_user_to_create_it_in_anki(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.deck_page
    page._on_decks_fetched(["Default", "Existing"])
    page.select_deck("Brand New Deck")
    page._update_deck_hint()
    hint = page.deck_hint.text().lower()
    assert "created automatically" not in hint
    assert "anki" in hint


# ---------------------------------------------------------------------------
# NoteTypePage
# ---------------------------------------------------------------------------


def _set_notetype_page_state(page, *, selected, models, field_names):
    page.select_note_type(selected, notify=False)
    page._fetched_note_types = list(models)
    page._field_names = [] if field_names is None else list(field_names)
    page._field_names_note_type = None if field_names is None else selected


@pytest.mark.parametrize(
    ("models", "field_names", "word_field", "source_field", "card_type", "marker_field", "expected"),
    [
        pytest.param(["Basic"], ["Expression"], "Expression", "", "", "", False, id="model-missing"),
        pytest.param(["Lapis"], None, "Expression", "", "", "", False, id="fields-unfetched"),
        pytest.param(["Lapis"], ["Expression"], "", "", "", "", False, id="word-unmapped"),
        pytest.param(
            ["Lapis"],
            ["Expression"],
            "Expression",
            "MissingSource",
            "",
            "",
            False,
            id="optional-mapping-invalid",
        ),
        pytest.param(
            ["Lapis"],
            ["Expression"],
            "Expression",
            "",
            "click",
            "MissingMarker",
            False,
            id="active-marker-invalid",
        ),
        pytest.param(["Lapis"], ["Expression"], "Expression", "", "", "", True, id="valid"),
    ],
)
def test_notetype_page_completeness_matrix(
    qtbot,
    wiz_config,
    models,
    field_names,
    word_field,
    source_field,
    card_type,
    marker_field,
    expected,
):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    mappings = dict.fromkeys(AnkiMinerConfig().anki_fields, "")
    mappings["word"] = word_field
    mappings["source"] = source_field
    markers = dict(wiz_config.card_type_marker_fields)
    if card_type:
        markers[card_type] = marker_field
    cfg = replace(
        wiz_config,
        anki_note_type="Lapis",
        anki_fields=mappings,
        card_type=card_type,
        card_type_marker_fields=markers,
    )
    wiz = SetupWizard(cfg)
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    _set_notetype_page_state(page, selected="Lapis", models=models, field_names=field_names)

    assert page.isComplete() is expected


def test_notetype_page_preselects_config_note_type(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    cfg = replace(wiz_config, anki_note_type="Lapis")
    wiz = SetupWizard(cfg)
    qtbot.addWidget(wiz)
    _stub_anki_service(monkeypatch, wiz, notetypes=["Basic", "Lapis"])
    page = wiz.notetype_page
    page.initializePage()
    qtbot.waitUntil(lambda: page._field_names_note_type == "Lapis", timeout=3000)
    assert page.current_note_type() == "Lapis"


def test_picking_a_note_type_fills_its_fields_without_a_button(qtbot, wiz_config):
    """D8: the fields fill themselves the moment they arrive; there is no Auto-Map button."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(replace(wiz_config, anki_note_type="Mining"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    assert not hasattr(page, "auto_map_button")

    page.select_note_type("Mining")
    page._on_fields_fetched("Mining", ["Word", "Sentence", "Picture"])

    fields = wiz.working_config().anki_fields
    assert fields["word"] == "Word"
    assert fields["sentence"] == "Sentence"
    assert fields["picture"] == "Picture"
    assert page.mapping_summary.text() == "Fields filled automatically: 3."
    assert page.warning_label.text() == ""


def test_a_sentence_first_note_type_completes(qtbot, wiz_config):
    """The word may sit in any field while the sentence fills the first one."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(replace(wiz_config, anki_note_type="Mining"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page.select_note_type("Mining")
    page._fetched_note_types = ["Mining"]

    page._on_fields_fetched("Mining", ["Sentence", "Picture", "Word"])

    assert wiz.working_config().anki_fields["word"] == "Word"
    assert wiz.working_config().anki_fields["sentence"] == "Sentence"
    assert page.isComplete() is True
    assert page.warning_label.text() == ""


def test_a_first_field_neither_word_nor_sentence_blocks_next_and_says_why(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(replace(wiz_config, anki_note_type="Mining"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    # Selected before the list is "known", so no field fetch reaches AnkiConnect.
    page.select_note_type("Mining")
    page._fetched_note_types = ["Mining"]

    page._on_fields_fetched("Mining", ["Notes", "Word", "Sentence"])

    assert wiz.working_config().anki_fields["word"] == "Word"
    assert page.isComplete() is False
    assert page.warning_label.text() == (
        "The first field, “Notes”, must hold the word or the sentence: Anki refuses cards with it empty. "
        "Change the order of the fields in Anki, or pick another note type."
    )


def test_an_empty_word_mapping_shows_no_field_warning(qtbot, wiz_config):
    """B01: picking Basic used to say "Word field '' must map to the first field 'Front'"."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(replace(wiz_config, anki_note_type="Basic"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page.select_note_type("Basic")

    page._on_fields_fetched("Basic", ["Front", "Back"])

    # WB I1: with no field named for it, the word goes in the first field.
    assert wiz.working_config().anki_fields["word"] == "Front"
    assert page.warning_label.text() == ""
    assert page.mapping_summary.text() == "Fields filled automatically: 1."


def test_a_basic_note_type_opens_next_for_a_first_run_spanish_user(qtbot, wiz_config):
    """WB I1: a fresh Anki holds only Basic. The word goes in its first field and
    Next opens, so the user never needs Skip Setup (which reverts the language
    they picked and cancels the dictionary download)."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.languages.switching import switch_language  # noqa: PLC0415

    wiz = SetupWizard(replace(switch_language(wiz_config, "es"), anki_note_type="Basic"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page.select_note_type("Basic", notify=False)
    page._fetched_note_types = ["Basic"]
    page._notetypes_loaded = True

    page._on_fields_fetched("Basic", ["Front", "Back"])

    fields = wiz.working_config().anki_fields
    assert fields["word"] == "Front"
    assert {key for key, value in fields.items() if value} == {"word"}
    assert page.isComplete() is True


def test_the_first_field_fallback_never_takes_a_field_already_mapped(qtbot, wiz_config):
    """A first field the keyword pass gave to another key keeps that key."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(replace(wiz_config, anki_note_type="Mining"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page.select_note_type("Mining", notify=False)
    page._fetched_note_types = ["Mining"]

    page._on_fields_fetched("Mining", ["Sentence", "Back"])

    fields = wiz.working_config().anki_fields
    assert fields["sentence"] == "Sentence"
    assert fields["word"] == ""


def test_notetype_page_fetch_stages_fields(qtbot, wiz_config):
    """Filling the fields on fetch stages the mapped anki_fields (plain dict) into the working config."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page.select_note_type("Lapis")
    page._on_fields_fetched("Lapis", ["Expression", "Sentence", "MainDefinition", "Picture", "SentenceAudio"])

    cfg = wiz.working_config()
    assert cfg.anki_note_type == "Lapis"
    assert cfg.anki_fields["word"] == "Expression"
    assert cfg.anki_fields["sentence"] == "Sentence"
    assert cfg.anki_fields["definition"] == "MainDefinition"
    # anki_fields is a plain dict at stage time, re-wrapped to MappingProxy by config.
    import types as _types  # noqa: PLC0415

    assert isinstance(cfg.anki_fields, _types.MappingProxyType)


def test_field_fetch_latest_selection_runs_after_stale_fetch(qtbot, wiz_config, monkeypatch):
    """Selecting B while A is in flight must fetch and apply B after A finishes."""
    import threading

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    entered_a = threading.Event()
    release_a = threading.Event()
    calls: list[str] = []

    def get_fields(note_type: str) -> list[str]:
        calls.append(note_type)
        if note_type == "Type A":
            entered_a.set()
            release_a.wait(3.0)
            return ["AWord", "ASentence"]
        return ["BWord", "BSentence"]

    service = MagicMock()
    service.get_note_type_fields.side_effect = get_fields
    monkeypatch.setattr(wiz, "anki_service", lambda: service)

    try:
        page.select_note_type("Type A")
        page._on_notetypes_fetched(["Type A", "Type B"])
        qtbot.waitUntil(entered_a.is_set, timeout=3000)

        page.select_note_type("Type B")
        release_a.set()

        qtbot.waitUntil(lambda: page._field_names_note_type == "Type B", timeout=3000)
        assert calls == ["Type A", "Type B"]
        assert page._field_names == ["BWord", "BSentence"]
        assert wiz.working_config().anki_note_type == "Type B"
    finally:
        release_a.set()
        qtbot.wait(100)
        for worker in list(wiz._workers):
            worker.wait(5000)


def test_field_fetch_generation_rejects_stale_same_model_result(qtbot, wiz_config, monkeypatch):
    """A generation-1 A result must not satisfy a later A selection."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page._fetched_note_types = ["Type A", "Type B"]
    first_worker = MagicMock()
    latest_worker = MagicMock()
    workers = iter((first_worker, latest_worker))
    factory = MagicMock(side_effect=lambda *_args: next(workers))
    monkeypatch.setattr(pages_mod, "FetchFieldsWorker", factory)

    page.select_note_type("Type A")
    page.select_note_type("Type B")
    page.select_note_type("Type A")

    first_worker.result_ready.connect.call_args.args[0](["StaleAField"])
    assert page._field_names_note_type is None

    first_worker.finished.connect.call_args.args[0]()
    assert factory.call_count == 2
    assert factory.call_args.args[1] == "Type A"

    latest_worker.result_ready.connect.call_args.args[0](["FreshAField"])
    assert page._field_names_note_type == "Type A"
    assert page._field_names == ["FreshAField"]
    latest_worker.finished.connect.call_args.args[0]()


def test_notetype_page_emits_complete_changed_for_field_fetch_transitions(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    mappings = dict.fromkeys(AnkiMinerConfig().anki_fields, "")
    mappings["word"] = "Expression"
    cfg = replace(wiz_config, anki_note_type="Lapis", anki_fields=mappings)
    wiz = SetupWizard(cfg)
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page._fetched_note_types = ["Lapis", "Basic"]
    result_worker = MagicMock()
    error_worker = MagicMock()
    workers = iter((result_worker, error_worker))
    monkeypatch.setattr(pages_mod, "FetchFieldsWorker", lambda *_args: next(workers))
    changed = MagicMock()
    page.completeChanged.connect(changed)

    page.select_note_type("Lapis")
    assert changed.call_count == 2  # selection + fetch start

    changed.reset_mock()
    on_result = result_worker.result_ready.connect.call_args.args[0]
    on_result(["Expression"])
    assert changed.call_count == 1
    on_finished = result_worker.finished.connect.call_args.args[0]
    on_finished()

    changed.reset_mock()
    page.select_note_type("Basic")
    assert changed.call_count == 2  # selection + fetch start
    changed.reset_mock()
    on_error = error_worker.error.connect.call_args.args[0]
    on_error("fetch failed")
    assert changed.call_count == 1
    error_worker.finished.connect.call_args.args[0]()


def test_notetype_page_field_result_emits_for_sanitize_and_result(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    mappings = dict.fromkeys(AnkiMinerConfig().anki_fields, "")
    mappings["word"] = "OldExpression"
    cfg = replace(wiz_config, anki_note_type="Lapis", anki_fields=mappings)
    wiz = SetupWizard(cfg)
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page.select_note_type("Lapis", notify=False)
    changed = MagicMock()
    page.completeChanged.connect(changed)

    page._on_fields_fetched("Lapis", ["Expression"])

    assert wiz.working_config().anki_fields["word"] == "Expression"
    assert changed.call_count == 2  # sanitize + fetch result


def test_notetype_page_emits_complete_changed_for_model_fetch_transitions(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    worker = MagicMock()
    monkeypatch.setattr(pages_mod, "FetchNotetypesWorker", lambda *_args: worker)
    changed = MagicMock()
    page.completeChanged.connect(changed)

    page.refresh()
    assert changed.call_count == 1

    changed.reset_mock()
    worker.result_ready.connect.call_args.args[0]([])
    # The page was never shown, so the combo was empty: the configured note type
    # becomes a new selection (one emit) on top of the result's own emit.
    assert changed.call_count == 2

    changed.reset_mock()
    worker.error.connect.call_args.args[0]("fetch failed")
    assert changed.call_count == 1


def test_list_refresh_with_the_same_selection_keeps_the_known_fields(qtbot, wiz_config, monkeypatch):
    """B02 re-checks refresh the list on every focus; Next must not flicker off."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    wiz = SetupWizard(replace(wiz_config, anki_note_type="Mining"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    monkeypatch.setattr(pages_mod, "FetchFieldsWorker", MagicMock())
    # As initializePage does: a user-visible selection records the desired note type.
    page.select_note_type("Mining")
    page._fetched_note_types = ["Mining"]
    page._notetypes_loaded = True
    page._on_fields_fetched("Mining", ["Word", "Sentence", "Back"])
    assert page.isComplete()
    generation = page._fields_generation
    states: list[bool] = []
    page.completeChanged.connect(lambda: states.append(page.isComplete()))

    page._on_notetypes_fetched(["Mining", "Basic"])

    assert page.current_note_type() == "Mining"
    assert page._field_names == ["Word", "Sentence", "Back"]
    assert page._fields_generation == generation
    assert page.isComplete()
    assert states and all(states)


def test_model_fetch_result_records_programmatic_selection(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    wiz = SetupWizard(replace(wiz_config, anki_note_type="Lapis"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    worker = MagicMock()
    factory = MagicMock(return_value=worker)
    monkeypatch.setattr(pages_mod, "FetchFieldsWorker", factory)

    page._on_notetypes_fetched(["Lapis"])

    assert page._desired_note_type == "Lapis"
    factory.assert_called_once()


def test_wizard_close_does_not_launch_pending_field_fetch(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    wiz = SetupWizard(replace(wiz_config, anki_note_type="Type A"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page._fetched_note_types = ["Type A", "Type B"]
    worker = MagicMock()
    worker.isRunning.return_value = True
    factory = MagicMock(return_value=worker)
    monkeypatch.setattr(pages_mod, "FetchFieldsWorker", factory)

    page.select_note_type("Type A")
    page.select_note_type("Type B")
    on_finished = worker.finished.connect.call_args.args[0]
    wiz.done(0)
    on_finished()

    factory.assert_called_once()


def test_auto_map_uses_sanitized_base_and_preserves_valid_manual_fields(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    seeded = dict.fromkeys(AnkiMinerConfig().anki_fields, "")
    seeded.update(
        word="ManualWord",
        sentence="OldSentence",
        definition="ManualDefinition",
        source="MissingSource",
    )
    markers = dict(wiz_config.card_type_marker_fields)
    markers.update(click="MissingMarker", sentence="InactiveMarker")
    cfg = replace(
        wiz_config,
        anki_note_type="Lapis",
        anki_fields=seeded,
        card_type="click",
        card_type_marker_fields=markers,
    )

    wiz = SetupWizard(cfg)
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page.select_note_type("Lapis")
    page._on_fields_fetched(
        "Lapis",
        ["Expression", "ManualWord", "Sentence", "ManualDefinition", "PitchGraph", "PitchText"],
    )

    result = wiz.working_config()
    fields = result.anki_fields
    assert fields["word"] == "ManualWord"
    assert fields["sentence"] == "Sentence"
    assert fields["definition"] == "ManualDefinition"
    assert fields["pitch_graph"] == "PitchGraph"
    assert fields["pitch_text"] == "PitchText"
    assert fields["source"] == ""
    assert set(AnkiMinerConfig().anki_fields) <= set(fields)
    assert result.card_type_marker_fields["click"] == ""
    assert result.card_type_marker_fields["sentence"] == "InactiveMarker"


def _auto_map(qtbot, config, field_names):
    """Fetch ``field_names`` for a note type, which fills its fields; return (config, page)."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(replace(config, anki_note_type="Mining"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page.select_note_type("Mining")
    page._on_fields_fetched("Mining", field_names)
    return wiz.working_config(), page


_ZH_NOTE_TYPE = ["Hanzi", "Pinyin", "MeasureWord", "Traditional", "Meaning", "Sentence"]


def test_auto_map_fills_the_chosen_languages_own_card_fields(qtbot, wiz_config):
    """A learner who never opens Settings still leaves with the zh rows mapped."""
    from anki_miner.languages.switching import switch_language  # noqa: PLC0415

    config, page = _auto_map(qtbot, switch_language(wiz_config, "zh"), _ZH_NOTE_TYPE)

    fields = config.anki_fields
    assert fields["word"] == "Hanzi"
    assert fields["expression_pinyin"] == "Pinyin"
    assert fields["measure_word"] == "MeasureWord"
    assert fields["expression_traditional"] == "Traditional"
    assert page.mapping_summary.text() == "Fields filled automatically: 6."


def test_auto_map_never_seeds_another_languages_keys(qtbot, wiz_config):
    """The same note type under Japanese: the zh keys stay off the mapping."""
    config, page = _auto_map(qtbot, wiz_config, _ZH_NOTE_TYPE)

    fields = config.anki_fields
    assert fields["word"] == "Hanzi"
    for key in ("expression_pinyin", "measure_word", "expression_traditional"):
        assert not fields.get(key, "")
    assert page.mapping_summary.text() == "Fields filled automatically: 3."


def test_notetype_page_unsuitable_fieldlist_shows_guidance(qtbot, wiz_config):
    """A note type without a word and a sentence field gets the D10 guidance."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(replace(wiz_config, anki_note_type="Basic"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page.select_note_type("Basic", notify=False)
    page._fetched_note_types = ["Basic"]
    page._notetypes_loaded = True

    page._on_fields_fetched("Basic", ["Front", "Back"])

    assert page.guidance_label.isVisibleTo(page)
    assert "Any note type works once its fields are mapped" in page.guidance_label.text()


def test_the_combos_are_real_lists(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)

    assert not wiz.deck_page.deck_combo.isEditable()
    assert not wiz.notetype_page.notetype_combo.isEditable()


def test_a_deck_anki_lacks_is_listed_and_explained(qtbot, wiz_config):
    """B06: the missing name is said plainly, at normal text size."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(replace(wiz_config, anki_deck_name="Anki Miner"))
    qtbot.addWidget(wiz)
    page = wiz.deck_page

    page._on_decks_fetched(["Default"])

    assert page.deck_combo.currentText() == "Anki Miner (not in Anki yet)"
    assert page.current_deck() == "Anki Miner"
    assert page.isComplete() is False
    assert page.deck_hint.objectName() == ""
    assert page.deck_hint.text() == (
        "Anki doesn't have a deck called “Anki Miner” yet. In Anki, click Create Deck at the bottom of the "
        "main window and name it Anki Miner, or pick one of your decks above. This page updates when you come back."
    )

    page.select_deck("Default")

    assert page.isComplete() is True
    assert page.deck_hint.text() == ""


@pytest.mark.parametrize(
    ("language", "note_type"),
    [
        pytest.param("ja", "", id="ja-nothing-chosen"),
        # zh nothing-chosen is test_other_languages_get_the_any_note_type_guidance.
        # An upgrade keeps a saved Lapis that this Anki lacks: the same help.
        pytest.param("ja", "Lapis", id="ja-missing-lapis"),
    ],
)
def test_missing_note_type_guidance_links_anki_miner_note(qtbot, wiz_config, language, note_type):
    """B01 for every language: what any note type needs, and where to get Anki Miner Note."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415
    from anki_miner.languages.switching import switch_language  # noqa: PLC0415

    wiz = SetupWizard(replace(switch_language(wiz_config, language), anki_note_type=note_type))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page.select_note_type(note_type, notify=False)

    page._on_notetypes_fetched(["Basic"])

    assert page.current_note_type() == note_type
    assert page.isComplete() is False
    text = page.guidance_label.text()
    assert page.guidance_label.isVisibleTo(page)
    assert "Any note type works once its fields are mapped" in text
    assert f'href="{pages_mod.ANKI_MINER_NOTE_RELEASES_URL}"' in text
    assert f'href="{pages_mod.NOTE_TYPE_HELP_URL}"' in text
    assert "File → Import" in text
    assert "Lapis" not in text


def test_other_languages_get_the_any_note_type_guidance(qtbot, wiz_config):
    """D10 = B: no shipped note type; any note type works once its fields are mapped."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415
    from anki_miner.languages.switching import switch_language  # noqa: PLC0415

    wiz = SetupWizard(switch_language(wiz_config, "zh"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page

    page._on_notetypes_fetched(["Basic"])

    assert page.current_note_type() == ""
    assert page.isComplete() is False
    text = page.guidance_label.text()
    assert page.guidance_label.isVisibleTo(page)
    assert "Any note type works once its fields are mapped" in text
    assert f'href="{pages_mod.ANKI_MINER_NOTE_RELEASES_URL}"' in text
    assert "File → Import" in text
    assert "Lapis" not in text
    # The keyword pass is the wizard's only mapper: say what it recognises and
    # the manual route for any other naming, without telling the user to build
    # or rename a note type (owner's D10 note).
    assert "first field" not in text
    assert "Word, Sentence" in text
    assert "name its" not in text
    assert "add a field" not in text
    # WB I1: Skip Setup reverts the picked language and cancels the download,
    # so the guidance never sends anyone there.
    assert "Skip Setup" not in text
    assert "Settings → Cards & Anki after setup" in text
    assert f'href="{pages_mod.NOTE_TYPE_HELP_URL}"' in text
    assert ".apkg" not in text


def test_the_field_names_the_guidance_gives_open_next(qtbot, wiz_config):
    """Following the guidance on a fresh Anki (Word first, plus Sentence) must complete the page."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.languages.switching import switch_language  # noqa: PLC0415

    wiz = SetupWizard(replace(switch_language(wiz_config, "zh"), anki_note_type="Mining"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page.select_note_type("Mining", notify=False)
    page._fetched_note_types = ["Basic", "Mining"]
    page._notetypes_loaded = True

    page._on_fields_fetched("Mining", ["Word", "Sentence", "Back"])

    assert wiz.working_config().anki_fields["word"] == "Word"
    assert wiz.working_config().anki_fields["sentence"] == "Sentence"
    assert page.isComplete() is True
    assert not page.guidance_label.isVisibleTo(page)


def test_the_guidance_links_open_in_the_browser(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    opened = MagicMock()
    monkeypatch.setattr(pages_mod, "_open_url", opened)
    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.notetype_page

    page.guidance_label.linkActivated.emit(pages_mod.ANKI_MINER_NOTE_RELEASES_URL)
    page.guidance_label.linkActivated.emit(pages_mod.NOTE_TYPE_HELP_URL)
    # Allow-listed: any other link (the old Lapis one included) stays shut.
    page.guidance_label.linkActivated.emit("https://github.com/donkuri/lapis/releases/latest")

    assert [call.args[0] for call in opened.call_args_list] == [
        pages_mod.ANKI_MINER_NOTE_RELEASES_URL,
        pages_mod.NOTE_TYPE_HELP_URL,
    ]


def test_notetype_page_suitable_fieldlist_hides_guidance(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page.select_note_type("Lapis")
    page._on_fields_fetched("Lapis", ["Expression", "Sentence", "MainDefinition"])
    assert not page.guidance_label.isVisibleTo(page)


@pytest.mark.parametrize("language", ["ja", "zh"])
def test_a_usable_anki_miner_note_shows_no_guidance(qtbot, wiz_config, language):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.languages.switching import switch_language  # noqa: PLC0415
    from tests.unit.amn_fields import AMN_FIELDS  # noqa: PLC0415

    wiz = SetupWizard(replace(switch_language(wiz_config, language), anki_note_type="Anki Miner Note"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    _set_notetype_page_state(page, selected="Anki Miner Note", models=["Basic", "Anki Miner Note"], field_names=None)
    page._notetypes_loaded = True

    page._on_fields_fetched("Anki Miner Note", AMN_FIELDS)

    assert page.isComplete() is True
    assert not page.guidance_label.isVisibleTo(page)
    assert page.guidance_label.text() == ""


def test_notetype_page_empty_fieldlist_shows_unreachable_guidance(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page.select_note_type("Ghost")
    mappings_before = dict(wiz.working_config().anki_fields)
    markers_before = dict(wiz.working_config().card_type_marker_fields)
    page._on_fields_fetched("Ghost", [])
    assert page.guidance_label.isVisibleTo(page)
    assert wiz.working_config().anki_fields == mappings_before
    assert wiz.working_config().card_type_marker_fields == markers_before


# ---------------------------------------------------------------------------
# ResourcesPage
# ---------------------------------------------------------------------------


def test_resources_help_link_opens_the_active_languages_section(qtbot, wiz_config, monkeypatch):
    """Read at click time: the wizard's language step runs after this page is built."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    wiz = SetupWizard(wiz_config, offer_mining_language=True)
    qtbot.addWidget(wiz)
    opened = MagicMock()
    monkeypatch.setattr(pages_mod, "_open_url", opened)
    link = wiz.resources_page.help_link

    link.linkActivated.emit(pages_mod.RESOURCES_HELP_URL)
    opened.assert_called_once_with(f"{pages_mod.RESOURCES_HELP_URL}#japanese")

    assert wiz.language_page is not None
    wiz.language_page.language_combo.setCurrentIndex(wiz.language_page.language_combo.findData("zh"))
    assert wiz.language_page.validatePage() is True  # Next commits the pick
    link.linkActivated.emit(pages_mod.RESOURCES_HELP_URL)
    assert opened.call_args.args == (f"{pages_mod.RESOURCES_HELP_URL}#chinese",)


@pytest.mark.parametrize(
    ("state", "expected_status"),
    [
        pytest.param("success", "Resources installed.", id="success"),
        pytest.param("partial", "Dictionary installed. Could not install Frequency.", id="partial"),
        pytest.param("cancelled", "Download cancelled. No resources were installed.", id="cancelled"),
        pytest.param(
            "cancelled-partial",
            "Download cancelled. Some resources were installed.",
            id="cancelled-partial",
        ),
        pytest.param(
            "failed",
            "The dictionary was not installed. No internet connection. Press Download to try again.",
            id="failed",
        ),
        pytest.param(
            "failed-extra",
            "Could not install Frequency. network failed. Press Download to try again.",
            id="failed-extra",
        ),
    ],
)
def test_resources_page_reports_download_outcome(qtbot, wiz_config, monkeypatch, state, expected_status):
    """The page now reports through the session's completion signal."""
    from anki_miner.gui.widgets.dialogs.resource_download_dialog import ResourceDownloadOutcome  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.workers.resource_download_worker import (  # noqa: PLC0415
        ResourceDownloadResult,
        ResourceDownloadSummary,
    )

    success = ResourceDownloadResult("dict", "dict", "Dictionary", "u", True, "10 entries", dict_id="dict")
    failure = ResourceDownloadResult("freq", "freq", "Frequency", "u", False, "network failed")
    no_dictionary = ResourceDownloadResult("dict", "dict", "Dictionary", "u", False, "No internet connection.")
    results = {
        "success": [success],
        "partial": [success, failure],
        "cancelled": [],
        "cancelled-partial": [success],
        "failed": [failure, no_dictionary],
        "failed-extra": [failure],
    }[state]
    summary = ResourceDownloadSummary(results=results)
    summary.cancelled = state.startswith("cancelled")
    summary.requested_count = 3 if summary.cancelled else len(results)
    updated = replace(wiz_config, anki_deck_name="Resources outcome applied")
    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)

    wiz.resources_page._on_download_finished(
        ResourceDownloadOutcome(config=updated, summary=summary, activated=bool(summary.succeeded))
    )

    assert wiz.resources_page.status_label.text() == expected_status
    assert wiz.resources_page.download_button.isEnabled()


def test_resources_page_activator_reads_the_live_working_config(qtbot, wiz_config, monkeypatch):
    """Activation must fold into whatever the wizard holds NOW, not a stale copy."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.workers.resource_download_worker import (  # noqa: PLC0415
        ResourceDownloadResult,
        ResourceDownloadSummary,
    )

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    seen = []
    monkeypatch.setattr(
        "anki_miner.gui.utils.resource_setup.apply_download_summary",
        lambda config, _summary: seen.append(config) or replace(config, anki_deck_name="Applied"),
    )
    # Simulates a later page edit landing while the download was still running.
    wiz.update_working_config(replace(wiz_config, anki_note_type="Edited mid-download"))

    summary = ResourceDownloadSummary(
        results=[ResourceDownloadResult("dict", "dict", "Dictionary", "u", True, "10 entries", dict_id="dict")]
    )
    returned = wiz.resources_page._activate_resources(summary)

    assert seen[0].anki_note_type == "Edited mid-download"
    assert returned is not None
    assert wiz.working_config().anki_deck_name == "Applied"


def test_resources_page_activator_stands_down_when_a_walk_away_reverts_the_language(qtbot, wiz_config, monkeypatch):
    """A zh download landing after Escape must not fold zh's slots into ja's chains.

    ``done`` reverts the language before it cancels the workers, so the config
    the summary would be applied to is the one the user never left.
    """
    from PyQt6.QtWidgets import QDialog  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.workers.resource_download_worker import (  # noqa: PLC0415
        ResourceDownloadResult,
        ResourceDownloadSummary,
    )

    wiz = SetupWizard(wiz_config, offer_mining_language=True)
    qtbot.addWidget(wiz)
    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: MagicMock())
    page = wiz.language_page
    assert page is not None
    page.language_combo.setCurrentIndex(page.language_combo.findData("zh"))
    assert page.validatePage()
    wiz.resources_page._on_download_clicked()  # started while zh is the working language
    assert wiz.resources_page._download_running
    wiz.done(QDialog.DialogCode.Rejected.value)
    reverted = wiz.working_config()
    assert reverted.language == "ja"
    summary = ResourceDownloadSummary(
        results=[ResourceDownloadResult("dict", "dict", "Dictionary", "u", True, "10 entries", dict_id="dict")]
    )

    assert wiz.resources_page._activate_resources(summary) is None
    assert wiz.working_config() == reverted
    _join_workers(qtbot, wiz)


@pytest.mark.parametrize("offer_mining_language", [False, True], ids=["tools-rerun", "first-run"])
def test_resources_page_activator_keeps_finished_imports_after_a_skip_mid_download(
    qtbot, wiz_config, monkeypatch, offer_mining_language
):
    """Skip Setup mid-download switches on what finished, like the page's Cancel (G5-002).

    The language never changed, so the imports belong to the config the wizard returns.
    """
    from PyQt6.QtWidgets import QDialog  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.workers.resource_download_worker import (  # noqa: PLC0415
        ResourceDownloadResult,
        ResourceDownloadSummary,
    )

    wiz = SetupWizard(wiz_config, offer_mining_language=offer_mining_language)
    qtbot.addWidget(wiz)
    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: MagicMock())
    wiz.resources_page._on_download_clicked()
    assert wiz.resources_page._download_running
    wiz.done(QDialog.DialogCode.Rejected.value)
    summary = ResourceDownloadSummary(
        results=[
            ResourceDownloadResult("jpdb", "freq", "JPDB", "u", True, "10 entries", source_id="jpdb"),
            ResourceDownloadResult("kanjium", "pitch", "Kanjium", "u", True, "10 entries", source_id="kanjium"),
        ],
        cancelled=True,
    )

    returned = wiz.resources_page._activate_resources(summary)

    assert returned is not None
    assert returned == wiz.working_config()
    assert [e.source_id for e in returned.frequency_chain if e.enabled][:1] == ["jpdb"]
    assert [e.source_id for e in returned.pitch_chain if e.enabled][:1] == ["kanjium"]
    _join_workers(qtbot, wiz)


def test_resources_page_activator_still_applies_on_an_accepted_close(qtbot, wiz_config):
    """Finish keeps what it confirmed, so a late arrival still belongs to it."""
    from PyQt6.QtWidgets import QDialog  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.workers.resource_download_worker import (  # noqa: PLC0415
        ResourceDownloadResult,
        ResourceDownloadSummary,
    )

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    wiz.done(QDialog.DialogCode.Accepted.value)
    summary = ResourceDownloadSummary(
        results=[ResourceDownloadResult("dict", "dict", "Dictionary", "u", True, "10 entries", dict_id="dict")]
    )

    assert wiz.resources_page._activate_resources(summary) is not None


def test_resources_page_activator_ignores_a_summary_with_no_successes(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.workers.resource_download_worker import ResourceDownloadSummary  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)

    assert wiz.resources_page._activate_resources(ResourceDownloadSummary()) is None
    assert wiz.working_config() == wiz_config


def test_resources_page_reports_imported_but_not_active(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.resource_download_dialog import ResourceDownloadOutcome  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.workers.resource_download_worker import (  # noqa: PLC0415
        ResourceDownloadResult,
        ResourceDownloadSummary,
    )

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    summary = ResourceDownloadSummary(
        results=[ResourceDownloadResult("dict", "dict", "Dictionary", "u", True, "10 entries", dict_id="dict")]
    )

    wiz.resources_page._on_download_finished(
        ResourceDownloadOutcome(config=wiz_config, summary=summary, activated=False)
    )

    assert wiz.resources_page.status_label.text() == "Imported, but not switched on. Press Download to try again."


def test_resources_page_hands_worker_ownership_to_the_wizard(qtbot, wiz_config, monkeypatch):
    """The wizard's close path is what stops a run outliving the wizard."""
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    captured = {}

    def fake_start(parent, config, **kwargs):
        captured.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(dialog_mod, "start_resource_download", fake_start)

    wiz.resources_page._on_download_clicked()

    assert captured["adopt_worker"] == wiz.register_worker
    assert captured["activate"] == wiz.resources_page._activate_resources
    assert captured["show_window"] is False
    assert not wiz.resources_page.download_button.isEnabled()


def test_resources_page_refuses_a_second_concurrent_run(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    starts = []
    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: starts.append(1) or MagicMock())

    wiz.resources_page._on_download_clicked()
    wiz.resources_page._on_download_clicked()

    assert len(starts) == 1


def test_resources_page_keeps_the_session_alive_for_retry_setup(qtbot, wiz_config, monkeypatch):
    """A started run is what opens Next (isComplete), so the session outlives the run's end."""
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.resource_download_dialog import ResourceDownloadOutcome  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.workers.resource_download_worker import (  # noqa: PLC0415
        ResourceDownloadResult,
        ResourceDownloadSummary,
    )

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    session = MagicMock()
    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: session)

    wiz.resources_page._on_download_clicked()
    summary = ResourceDownloadSummary(
        results=[ResourceDownloadResult("dict", "dict", "Dictionary", "u", True, "10 entries", dict_id="dict")]
    )
    wiz.resources_page._on_download_finished(
        ResourceDownloadOutcome(config=wiz_config, summary=summary, activated=False)
    )

    assert wiz.resources_page._session is session
    assert wiz.resources_page.download_button.isEnabled()

    # A later ending emits again; the page must follow it.
    wiz.resources_page._on_download_finished(
        ResourceDownloadOutcome(config=wiz_config, summary=summary, activated=True)
    )
    assert wiz.resources_page.status_label.text() == "Resources installed."


def test_resources_page_clears_stale_status_when_download_does_not_start(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *_args, **_kwargs: None)
    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    wiz.resources_page.status_label.setText("Resources installed.")

    wiz.resources_page._on_download_clicked()

    assert wiz.resources_page.status_label.text() == ""
    assert wiz.resources_page.download_button.isEnabled()


def test_a_refused_download_says_why_on_both_pages(qtbot, wiz_config):
    """Mining or the prewarm holds the indexed resources: the refusal must be readable."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    wiz._release_resources = lambda: False
    page = wiz.resources_page
    done = wiz.done_page
    done._results = {"ankiconnect": True, "deck": True, "note_type": True, "fields": True, "dictionary": False}

    page._on_download_clicked()

    refusal = "Another task is using the indexed resources"
    assert refusal in page.status_label.text()
    assert not page.status_label.isHidden()
    assert refusal in done.summary_label.text()
    assert 'href="download"' in done.summary_label.text()
    assert page.download_button.isEnabled()


# ---------------------------------------------------------------------------
# ResourcesPage: the dictionary is required (D26)
# ---------------------------------------------------------------------------


def test_resources_page_blocks_next_without_a_usable_dictionary(qtbot, wiz_config, monkeypatch):
    """Setup used to be completable in a state guaranteed to fail the first mine."""
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(dictionary=False))
    page = wiz.resources_page

    _run_page_check(qtbot, page, page.dictionary_label)

    assert page.isComplete() is False
    assert page.dictionary_label.text() == "Dictionary: not downloaded yet (required)"


def test_resources_page_completes_once_a_dictionary_can_answer(qtbot, wiz_config, monkeypatch):
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation())
    page = wiz.resources_page

    _run_page_check(qtbot, page, page.dictionary_label)

    assert page.isComplete() is True
    assert "dictionary ok" in page.dictionary_label.text()


def test_resources_page_reprobes_after_a_download_rather_than_believing_the_summary(qtbot, wiz_config, monkeypatch):
    """ "The dictionary imported" is not the same claim as "the chain can use it"."""
    from anki_miner.gui.widgets.dialogs.resource_download_dialog import ResourceDownloadOutcome  # noqa: PLC0415
    from anki_miner.gui.workers.resource_download_worker import (  # noqa: PLC0415
        ResourceDownloadResult,
        ResourceDownloadSummary,
    )

    fake = _FakeValidation(dictionary=False)
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, fake)
    page = wiz.resources_page
    _run_page_check(qtbot, page, page.dictionary_label)
    assert page.isComplete() is False

    fake.answers["dictionary"] = True
    summary = ResourceDownloadSummary(
        results=[ResourceDownloadResult("dict", "dict", "Dictionary", "u", True, "10 entries", dict_id="dict")]
    )
    page._on_download_finished(ResourceDownloadOutcome(config=wiz_config, summary=summary, activated=True))
    qtbot.waitUntil(page.isComplete, timeout=5000)

    assert fake.calls.count("dictionary") == 2


def test_resources_probe_joins_the_wizards_close_barrier(qtbot, wiz_config, monkeypatch):
    """A probe started here must not outlive the wizard that started it."""
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation())
    registered: list[object] = []
    monkeypatch.setattr(wiz, "register_worker", registered.append)

    wiz.resources_page.initializePage()

    assert registered == [wiz.resources_page._live_check]


def test_resources_page_drops_a_superseded_probes_answer(qtbot, wiz_config, monkeypatch):
    """Worker identity is the generation counter — an older probe's answer is dropped."""
    from anki_miner.services.validation_service import ResourceReadiness  # noqa: PLC0415

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation())
    page = wiz.resources_page
    _run_page_check(qtbot, page, page.dictionary_label)
    stale = page._live_check

    # A newer probe has taken over, so the old worker is no longer the sender
    # this page is waiting on.
    page._live_check = None
    monkeypatch.setattr(page, "sender", lambda: stale)
    page.dictionary_label.setText("newer answer")
    page._on_readiness_result(
        ResourceReadiness(dictionary=(False, "stale answer"), frequency=(None, ""), pitch=(None, ""))
    )

    assert page.dictionary_label.text() == "newer answer"


# ---------------------------------------------------------------------------
# ResourcesPage: frequency and pitch are reported, never required
# ---------------------------------------------------------------------------


def test_resources_page_reports_frequency_and_pitch_alongside_the_dictionary(qtbot, wiz_config, monkeypatch):
    """All three families land; the page used to show evidence for only one."""
    fake = _FakeValidation(frequency=True, pitch=True)
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, fake)
    page = wiz.resources_page

    _run_page_check(qtbot, page, page.dictionary_label)

    assert "frequency ok" in page.frequency_label.text()
    assert "pitch ok" in page.pitch_label.text()


def test_readiness_nouns_come_from_the_shared_table(qtbot, wiz_config, monkeypatch):
    """The readiness line must render the ``SetupWizard``-context noun the
    checkbox label already uses, not a second ``ResourcesPage``-context copy
    that a translator could translate differently and let the two drift.
    """
    from PyQt6.QtCore import QCoreApplication, QTranslator  # noqa: PLC0415
    from PyQt6.QtWidgets import QApplication  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard.pages import _RESOURCE_KIND_NOUNS  # noqa: PLC0415

    class _ContextAwareTranslator(QTranslator):
        def translate(self, context, source, disambiguation=None, n=-1):  # noqa: N802
            if source == "Frequency":
                return f"{context}-noun"
            return source

    app = QApplication.instance()
    assert app is not None
    translator = _ContextAwareTranslator()
    app.installTranslator(translator)
    try:
        fake = _FakeValidation(frequency=True, pitch=True)
        wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, fake)
        page = wiz.resources_page

        _run_page_check(qtbot, page, page.dictionary_label)

        expected = QCoreApplication.translate("SetupWizard", _RESOURCE_KIND_NOUNS["freq"])
        assert expected == "SetupWizard-noun"
        assert expected in page.frequency_label.text()
        assert "ResourcesPage-noun" not in page.frequency_label.text()
    finally:
        app.removeTranslator(translator)


def test_resources_page_calls_unconfigured_optional_resources_optional_not_broken(qtbot, wiz_config, monkeypatch):
    """None means nothing configured — a resting state, never a problem."""
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation())
    page = wiz.resources_page

    _run_page_check(qtbot, page, page.dictionary_label)

    assert "not set up" in page.frequency_label.text()
    assert "not set up" in page.pitch_label.text()


def test_resources_page_surfaces_a_broken_optional_resource_verbatim(qtbot, wiz_config, monkeypatch):
    """A stale index silently costs the card its rank — say so."""
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(frequency=False))
    page = wiz.resources_page

    _run_page_check(qtbot, page, page.dictionary_label)

    assert "frequency is not ready" in page.frequency_label.text()


def test_optional_resources_never_gate_next(qtbot, wiz_config, monkeypatch):
    """Only the dictionary is required (D26); freq and pitch stay informational."""
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(frequency=False, pitch=False))
    page = wiz.resources_page

    _run_page_check(qtbot, page, page.dictionary_label)

    assert page.isComplete() is True


def test_a_probe_error_clears_every_family_line(qtbot, wiz_config, monkeypatch):
    """One failed probe answered all three questions; none may keep a stale answer."""
    fake = _FakeValidation()
    fake.raises = RuntimeError("disk gone")
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, fake)
    page = wiz.resources_page

    page.initializePage()
    qtbot.waitUntil(lambda: not page.dictionary_label.text().startswith("Checking"), timeout=5000)

    assert page.isComplete() is False
    assert "disk gone" in page.dictionary_label.text()
    assert page.frequency_label.text() == ""
    assert page.pitch_label.text() == ""


# ---------------------------------------------------------------------------
# ResourcesPage: one Download button, and keep going while it runs (D9)
# ---------------------------------------------------------------------------


def test_the_dictionary_page_names_what_it_downloads_without_a_checklist(qtbot, wiz_config, monkeypatch):
    from anki_miner.services.resource_catalog import RECOMMENDED_DEFAULT_SET  # noqa: PLC0415

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation())
    page = wiz.resources_page

    assert not hasattr(page, "resource_checks")
    assert page.title_label.text() == "Get a Dictionary"
    assert page.contents_label.text() == (
        "Downloads JMdict (dictionary), JPDB v2.2 Kana Frequency and Jiten Frequency (word frequency) "
        "and Kanjium Pitch Accent (pitch accent)."
    )
    assert "CC BY-SA 4.0" in page.contents_label.toolTip()
    assert page.download_button.text() == "Download"
    assert page.selected_specs() == list(RECOMMENDED_DEFAULT_SET)


def test_the_downloads_sentence_takes_every_joiner_from_the_catalogue(qtbot, wiz_config, monkeypatch):
    """P-B2.4: a CJK catalogue can join with 、 and 和; no Latin comma is hard-coded."""
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation())
    page = wiz.resources_page
    zh = {"%1, %2": "%1、%2", "%1 and %2": "%1和%2", "%1 (%2)": "%1（%2）", "Downloads %1.": "下载%1。"}
    monkeypatch.setattr(page, "tr", lambda text, *args: zh.get(text, text))

    assert page._and_list(["A", "B", "C", "D"]) == "A、B、C和D"
    assert ", " not in page._contents_sentence(page.selected_specs())


def test_download_fetches_the_whole_catalogue_without_a_window(qtbot, wiz_config, monkeypatch):
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation())
    seen: dict[str, object] = {}
    monkeypatch.setattr(
        "anki_miner.gui.widgets.dialogs.resource_download_dialog.start_resource_download",
        lambda *a, **kw: seen.update(kw) or None,
    )

    wiz.resources_page._on_download_clicked()

    assert [spec.id for spec in seen["specs"]] == ["jmdict-english", "jpdb-freq", "jiten", "kanjium-pitch"]
    assert seen["show_window"] is False


def test_a_started_download_opens_next_and_can_be_cancelled(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(dictionary=False))
    page = wiz.resources_page
    _run_page_check(qtbot, page, page.dictionary_label)
    assert page.isComplete() is False
    session = MagicMock()
    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: session)

    page._on_download_clicked()

    assert page.isComplete() is True
    assert 'href="cancel"' in page.status_label.text()
    page.activate_link("cancel")
    session.cancel.assert_called_once_with()


def test_an_empty_download_status_takes_no_space(qtbot, wiz_config, monkeypatch):
    """B2.4a: no gap under Download until there is something to say."""
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(dictionary=False))
    page = wiz.resources_page
    assert not page.status_label.isVisibleTo(page)

    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: MagicMock())
    page._on_download_clicked()
    assert page.status_label.isVisibleTo(page)
    page._on_download_finished(None)  # "stopped before it finished" is still something to say
    assert page.status_label.isVisibleTo(page)
    qtbot.waitUntil(lambda: not page.dictionary_label.text().startswith("Checking"), timeout=5000)


def test_download_progress_comes_from_the_task_registry(qtbot, wiz_config, monkeypatch):
    from PyQt6.QtWidgets import QWidget  # noqa: PLC0415

    from anki_miner.gui.capabilities import CapabilityTarget  # noqa: PLC0415
    from anki_miner.gui.controllers.task_registry import TaskOutcome, TaskRegistry, TaskSpec  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    registry = TaskRegistry()
    parent = QWidget()
    qtbot.addWidget(parent)
    parent.task_registry = registry  # type: ignore[attr-defined]
    monkeypatch.setattr(SetupWizard, "validation_service", lambda self: _FakeValidation(dictionary=False))
    wiz = SetupWizard(wiz_config, parent)
    session = MagicMock()
    session.task_id = "resource-download"
    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: session)
    page = wiz.resources_page

    page._on_download_clicked()
    handle = registry.start(
        TaskSpec(
            task_id="resource-download",
            title="Recommended resources",
            owner=CapabilityTarget("settings", "dictionaries"),
        )
    )
    handle.stage(index=1, total=4, name="JMdict")

    qtbot.waitUntil(lambda: "JMdict (1 of 4)" in page.status_label.text(), timeout=3000)
    assert "JMdict (1 of 4)" in page.ready_page_dictionary_line()
    handle.finish(TaskOutcome.SUCCEEDED)
    registry.shutdown()


def test_another_tasks_progress_never_reaches_the_download_line(qtbot, wiz_config, monkeypatch):
    """B2.4b: the registry broadcasts every task; only this run's lines are drawn."""
    from PyQt6.QtWidgets import QWidget  # noqa: PLC0415

    from anki_miner.gui.capabilities import CapabilityTarget  # noqa: PLC0415
    from anki_miner.gui.controllers.task_registry import TaskOutcome, TaskRegistry, TaskSpec  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    registry = TaskRegistry()
    parent = QWidget()
    qtbot.addWidget(parent)
    parent.task_registry = registry  # type: ignore[attr-defined]
    monkeypatch.setattr(SetupWizard, "validation_service", lambda self: _FakeValidation(dictionary=False))
    wiz = SetupWizard(wiz_config, parent)
    session = MagicMock()
    session.task_id = "resource-download"
    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: session)
    page = wiz.resources_page
    page._on_download_clicked()
    starting = page.status_label.text()
    broadcast: list[str] = []
    registry.snapshot_changed.connect(broadcast.append)

    other = registry.start(TaskSpec(task_id="queue.video", title="Video", owner=CapabilityTarget("video", "local")))
    other.stage(index=1, total=3, name="Episode 01")
    qtbot.waitUntil(lambda: "queue.video" in broadcast, timeout=3000)

    assert starting.startswith("Downloading: Starting…")
    assert page.status_label.text() == starting
    assert "Episode 01" not in page.ready_page_dictionary_line()

    own = registry.start(
        TaskSpec(task_id="resource-download", title="Recommended resources", owner=CapabilityTarget("settings", "x"))
    )
    own.stage(index=1, total=4, name="JMdict")
    qtbot.waitUntil(lambda: "JMdict (1 of 4)" in page.status_label.text(), timeout=3000)
    other.finish(TaskOutcome.SUCCEEDED)
    own.finish(TaskOutcome.SUCCEEDED)
    registry.shutdown()


def test_a_language_change_drops_the_finished_runs_line(qtbot, wiz_config, monkeypatch):
    """B2.4b: a finished run for the outgoing language describes nothing on screen now."""
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.resource_download_dialog import ResourceDownloadOutcome  # noqa: PLC0415
    from anki_miner.gui.workers.resource_download_worker import (  # noqa: PLC0415
        ResourceDownloadResult,
        ResourceDownloadSummary,
    )
    from anki_miner.languages.switching import switch_language  # noqa: PLC0415

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(dictionary=False))
    page = wiz.resources_page
    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: MagicMock())
    page._on_download_clicked()
    failure = ResourceDownloadResult("dict", "dict", "Dictionary", "u", False, "network failed")
    page._on_download_finished(
        ResourceDownloadOutcome(config=wiz_config, summary=ResourceDownloadSummary(results=[failure]))
    )
    assert page.status_label.text().startswith("The dictionary was not installed.")
    assert page.ready_page_dictionary_line().startswith("Dictionary: download failed.")
    qtbot.waitUntil(lambda: not page.dictionary_label.text().startswith("Checking"), timeout=5000)

    wiz.update_working_config(switch_language(wiz.working_config(), "zh"))
    page.initializePage()

    assert page.status_label.text() == ""
    assert page.status_label.toolTip() == ""
    assert page._session is None
    assert page.ready_page_dictionary_line().startswith("Dictionary: not downloaded yet")
    qtbot.waitUntil(lambda: not page.dictionary_label.text().startswith("Checking"), timeout=5000)


def test_a_fresh_install_reads_not_downloaded_yet(qtbot, wiz_config, monkeypatch):
    """B11: the wizard's own line, not the service's repair sentence."""
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(dictionary=False))
    page = wiz.resources_page

    _run_page_check(qtbot, page, page.dictionary_label)

    assert page.dictionary_label.text() == "Dictionary: not downloaded yet (required)"


def test_a_hand_added_dictionary_keeps_the_service_message(qtbot, wiz_config, monkeypatch):
    from anki_miner.config import ChainEntry  # noqa: PLC0415

    cfg = replace(wiz_config, dictionary_chain=(ChainEntry(kind="indexed", dict_id="mine", enabled=True),))
    wiz = _wizard_with_validation(qtbot, monkeypatch, cfg, _FakeValidation(dictionary=False))
    page = wiz.resources_page

    _run_page_check(qtbot, page, page.dictionary_label)

    assert page.dictionary_label.text() == "dictionary is not ready"


def test_a_failed_download_offers_retry_on_the_ready_line(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.resource_download_dialog import ResourceDownloadOutcome  # noqa: PLC0415
    from anki_miner.gui.workers.resource_download_worker import (  # noqa: PLC0415
        ResourceDownloadResult,
        ResourceDownloadSummary,
    )

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(dictionary=False))
    page = wiz.resources_page
    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: MagicMock())
    page._on_download_clicked()
    failure = ResourceDownloadResult("dict", "dict", "Dictionary", "u", False, "network failed")
    finished: list[bool] = []
    page.download_finished.connect(lambda: finished.append(True))

    page._on_download_finished(
        ResourceDownloadOutcome(config=wiz_config, summary=ResourceDownloadSummary(results=[failure]))
    )

    assert finished == [True]
    line = page.ready_page_dictionary_line()
    assert line.startswith("Dictionary: download failed.")
    assert 'href="download"' in line
    assert "network failed" in page.status_label.toolTip()
    qtbot.waitUntil(lambda: not page.dictionary_label.text().startswith("Checking"), timeout=5000)


def test_an_import_that_was_not_switched_on_points_at_download(qtbot, wiz_config, monkeypatch):
    """No window, so no "Retry setup" button: the status line names the one that exists."""
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.resource_download_dialog import ResourceDownloadOutcome  # noqa: PLC0415
    from anki_miner.gui.workers.resource_download_worker import (  # noqa: PLC0415
        ResourceDownloadResult,
        ResourceDownloadSummary,
    )

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(dictionary=False))
    page = wiz.resources_page
    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: MagicMock())
    page._on_download_clicked()
    imported = ResourceDownloadResult("jmdict-english", "dict", "JMdict", "u", True, "imported")

    page._on_download_finished(
        ResourceDownloadOutcome(config=wiz_config, summary=ResourceDownloadSummary(results=[imported]), activated=False)
    )

    assert page.status_label.text() == "Imported, but not switched on. Press Download to try again."
    assert "Retry setup" not in page.status_label.text()
    assert page.download_running() is False
    qtbot.waitUntil(lambda: not page.dictionary_label.text().startswith("Checking"), timeout=5000)


# ---------------------------------------------------------------------------
# DonePage
# ---------------------------------------------------------------------------


def test_done_page_rechecks_everything_instead_of_trusting_the_earlier_pages(qtbot, wiz_config, monkeypatch):
    """The old summary read a flag set minutes and one Anki restart ago."""

    cfg = replace(wiz_config, anki_deck_name="Mining", anki_note_type="Lapis")
    wiz = _wizard_with_validation(qtbot, monkeypatch, cfg, _FakeValidation())
    # The stale source of truth the page used to believe.
    wiz.ankiconnect_page._reachable = True
    page = wiz.done_page

    _run_page_check(qtbot, page, page.summary_label)

    text = page.summary_label.text()
    assert text.startswith("You're ready. Pick a video and its subtitle file, then press Mine Episode.")
    assert "Press F1 any time for the Usage Guide." in text
    assert page.isComplete() is True


def test_done_page_keeps_finish_disabled_when_anki_went_away(qtbot, wiz_config, monkeypatch):

    fake = _FakeValidation(ankiconnect=False)
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, fake)
    wiz.ankiconnect_page._reachable = True
    page = wiz.done_page

    _run_page_check(qtbot, page, page.summary_label)

    assert page.isComplete() is False
    assert "Anki isn't reachable. Open Anki." in page.summary_label.text()
    # Nothing downstream was even asked: a deck query against a closed Anki
    # spends its ten-second timeout to learn nothing.
    assert fake.calls == ["dictionary", "ankiconnect"]


def test_done_page_recheck_reruns_failed_sweep_and_updates_in_place(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415

    fake = _FakeValidation(ankiconnect=False)
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, fake)
    opened = MagicMock()
    monkeypatch.setattr(pages_mod, "_open_url", opened)
    page = wiz.done_page
    _run_page_check(qtbot, page, page.summary_label)
    assert page._live_check is not None
    assert page._live_check.wait(3000)
    assert page.isComplete() is False

    fake.answers["ankiconnect"] = True
    fake.calls.clear()
    release_recheck = threading.Event()
    check_dictionary = fake.check_offline_dictionary

    def blocked_dictionary_check():
        release_recheck.wait(3.0)
        return check_dictionary()

    fake.check_offline_dictionary = blocked_dictionary_check  # type: ignore[method-assign]
    try:
        page.recheck()
        qtbot.waitUntil(lambda: page._live_check is not None and page._live_check.isRunning(), timeout=3000)
        release_recheck.set()
        qtbot.waitUntil(page.isComplete, timeout=3000)
    finally:
        release_recheck.set()
        if page._live_check is not None:
            assert page._live_check.wait(3000)

    assert fake.calls == ["dictionary", "ankiconnect", "deck", "note_type", "fields"]
    assert page.summary_label.text().startswith("You're ready.")
    opened.assert_not_called()


def test_done_page_back_next_reentry_supersedes_blocked_old_config_sweep(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    old_validation = _FakeValidation()
    new_validation = _FakeValidation(ankiconnect=False)
    old_release = threading.Event()
    old_entered = threading.Event()
    check_old_dictionary = old_validation.check_offline_dictionary

    def blocked_old_dictionary_check():
        old_entered.set()
        old_release.wait(3.0)
        return check_old_dictionary()

    old_validation.check_offline_dictionary = blocked_old_dictionary_check  # type: ignore[method-assign]
    old_config = replace(wiz_config, anki_deck_name="Old Deck")
    wiz = SetupWizard(old_config)
    qtbot.addWidget(wiz)
    snapshots: list[str] = []

    def validation_service():
        deck_name = wiz.working_config().anki_deck_name
        snapshots.append(deck_name)
        return old_validation if deck_name == "Old Deck" else new_validation

    monkeypatch.setattr(wiz, "validation_service", validation_service)
    page = wiz.done_page
    old_worker = None
    try:
        page.initializePage()
        qtbot.waitUntil(old_entered.is_set, timeout=3000)
        old_worker = page._live_check
        assert old_worker is not None

        wiz.update_working_config(replace(old_config, anki_deck_name="New Deck"))
        page.initializePage()  # Back followed by Next re-enters the page here.

        assert page._live_check is not old_worker
        assert old_worker.is_cancelled is True
        qtbot.waitUntil(lambda: "Anki isn't reachable" in page.summary_label.text(), timeout=3000)
        assert page.isComplete() is False

        old_release.set()
        assert old_worker.wait(3000)
        qtbot.wait(50)
        assert "Anki isn't reachable" in page.summary_label.text()
        assert page.isComplete() is False
        assert snapshots == ["Old Deck", "New Deck"]
    finally:
        old_release.set()
        workers = {old_worker, page._live_check}
        for worker in workers:
            if worker is not None:
                assert worker.wait(3000)


def test_done_page_keeps_finish_disabled_without_a_usable_dictionary(qtbot, wiz_config, monkeypatch):

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(dictionary=False))
    page = wiz.done_page

    _run_page_check(qtbot, page, page.summary_label)

    assert page.isComplete() is False


def test_done_page_never_gates_finish_on_an_optional_tool(qtbot, wiz_config, monkeypatch):
    """yt-dlp, alass and ffprobe mine no cards, so they block no Finish."""
    from anki_miner.gui.widgets.dialogs.setup_wizard.pages import _FINAL_CHECKS  # noqa: PLC0415

    assert set(_FINAL_CHECKS) == {"ankiconnect", "deck", "note_type", "fields", "dictionary"}


def test_done_page_reports_a_failed_sweep_rather_than_claiming_readiness(qtbot, wiz_config, monkeypatch):

    fake = _FakeValidation()
    fake.raises = RuntimeError("Anki exploded")
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, fake)
    page = wiz.done_page

    _run_page_check(qtbot, page, page.summary_label)

    assert "Anki exploded" in page.summary_label.text()
    assert page.isComplete() is False


def test_the_ready_page_lists_only_what_is_missing(qtbot, wiz_config, monkeypatch):
    cfg = replace(wiz_config, anki_deck_name="Mining")
    wiz = _wizard_with_validation(qtbot, monkeypatch, cfg, _FakeValidation(deck=False, dictionary=False))
    page = wiz.done_page

    _run_page_check(qtbot, page, page.summary_label)

    text = page.summary_label.text()
    assert text.startswith("Before you can mine:")
    assert "Anki has no deck called “Mining”. Go back to the Anki step and pick one." in text
    assert "note type" not in text
    assert "Dictionary: not downloaded yet (required)" in text
    assert 'href="download"' in text
    assert "You're ready" not in text
    assert page.isComplete() is False


def test_the_ready_page_shows_a_running_download(qtbot, wiz_config, monkeypatch):
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(dictionary=False))
    wiz.resources_page._download_running = True
    wiz.resources_page._progress_text = "JMdict (1 of 4) · Elapsed 00:03"
    page = wiz.done_page

    _run_page_check(qtbot, page, page.summary_label)

    assert "Downloads: still running — JMdict (1 of 4) · Elapsed 00:03" in page.summary_label.text()
    wiz.resources_page._download_running = False


def test_finish_waits_for_the_rest_of_a_running_download(qtbot, wiz_config, monkeypatch):
    """JMdict lands first; Finish would close the wizard and cancel JPDB, Jiten and Kanjium."""
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation())
    page = wiz.done_page
    _run_page_check(qtbot, page, page.summary_label)
    assert page.isComplete() is True

    wiz.resources_page._download_running = True
    wiz.resources_page._progress_text = "Jiten Frequency (3 of 4) · Elapsed 00:09"
    wiz.resources_page.download_state_changed.emit()

    assert page.isComplete() is False
    text = page.summary_label.text()
    assert text.startswith("Before you can mine:")
    assert "Downloads: still running — Jiten Frequency (3 of 4) · Elapsed 00:09" in text
    assert "You're ready" not in text

    wiz.resources_page._download_running = False
    wiz.resources_page.download_finished.emit()

    assert page.isComplete() is True
    assert page.summary_label.text().startswith("You're ready.")


def test_the_ready_page_download_link_starts_the_download(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(dictionary=False))
    session = MagicMock()
    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: session)

    wiz.done_page.summary_label.linkActivated.emit("download")

    assert wiz.resources_page._session is session


def test_the_ready_page_rechecks_when_the_download_ends(qtbot, wiz_config, monkeypatch):
    fake = _FakeValidation(dictionary=False)
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, fake)
    page = wiz.done_page
    _run_page_check(qtbot, page, page.summary_label)
    # The label lands before the entry sweep's thread has fully ended; while it
    # still runs, _start_sweep is a no-op, so wait it out first.
    assert page._live_check is not None and page._live_check.wait(3000)
    assert page.isComplete() is False
    # Walking there with wiz.next() would stop at the Dictionary page (nothing
    # downloaded) and loop forever; stand in for "the Ready page is showing".
    monkeypatch.setattr(wiz, "currentPage", lambda: page)

    fake.answers["dictionary"] = True
    wiz.resources_page.download_finished.emit()

    qtbot.waitUntil(page.isComplete, timeout=5000)
    assert page.summary_label.text().startswith("You're ready.")
    _join_workers(qtbot, wiz)


def test_done_page_is_final(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    assert wiz.done_page.isFinalPage() is True


# ---------------------------------------------------------------------------
# Automatic re-checks (B02)
# ---------------------------------------------------------------------------


def test_the_refresh_and_recheck_buttons_are_gone(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)

    assert not hasattr(wiz.deck_page, "refresh_button")
    assert not hasattr(wiz.notetype_page, "refresh_button")
    assert not hasattr(wiz.done_page, "recheck_button")
    assert not hasattr(wiz.ankiconnect_page, "recheck_button")


def test_coming_back_to_the_wizard_rechecks_the_current_page(qtbot, wiz_config, monkeypatch):
    from PyQt6.QtCore import QEvent  # noqa: PLC0415

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation())
    calls: list[str] = []
    monkeypatch.setattr(type(wiz.resources_page), "recheck", lambda self: calls.append("recheck"))
    staged: list[bool] = []
    monkeypatch.setattr(wiz, "_stage_current_edits", lambda: staged.append(True))
    wiz.show()
    qtbot.waitExposed(wiz)
    qtbot.waitUntil(lambda: not wiz.resources_page.dictionary_label.text().startswith("Checking"), timeout=5000)
    qtbot.wait(400)  # let any activation from show() run its own re-check first
    calls.clear()
    staged.clear()
    monkeypatch.setattr(wiz, "isActiveWindow", lambda: True)

    wiz.changeEvent(QEvent(QEvent.Type.ActivationChange))

    qtbot.waitUntil(lambda: calls == ["recheck"], timeout=2000)
    assert staged == [True]


def test_a_focus_recheck_while_ready_never_turns_next_off(qtbot, wiz_config, monkeypatch):
    """B2.3c: re-checking keeps the last readiness until the new answer lands."""
    fake = _FakeValidation()
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, fake)
    page = wiz.resources_page
    _run_page_check(qtbot, page, page.dictionary_label)
    assert page._live_check is not None and page._live_check.wait(3000)
    assert page.isComplete() is True
    states: list[bool] = []
    page.completeChanged.connect(lambda: states.append(page.isComplete()))
    label = page.dictionary_label.text()

    page.recheck()
    assert page.dictionary_label.text() == label  # no "Checking…" flash either
    qtbot.waitUntil(lambda: fake.calls.count("dictionary") == 2, timeout=5000)
    assert page._live_check is not None and page._live_check.wait(3000)
    qtbot.waitUntil(lambda: bool(states), timeout=3000)

    assert False not in states
    assert page.isComplete() is True


def test_a_focus_recheck_on_the_ready_page_keeps_finish_on(qtbot, wiz_config, monkeypatch):
    """B2.3c (Ready page): the sweep re-runs behind the last verdict."""
    fake = _FakeValidation()
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, fake)
    page = wiz.done_page
    _run_page_check(qtbot, page, page.summary_label)
    assert page._live_check is not None and page._live_check.wait(3000)
    assert page.isComplete() is True
    states: list[bool] = []
    page.completeChanged.connect(lambda: states.append(page.isComplete()))
    fake.calls.clear()

    page.recheck()
    assert page.summary_label.text().startswith("You're ready.")
    qtbot.waitUntil(lambda: "fields" in fake.calls, timeout=5000)
    assert page._live_check is not None and page._live_check.wait(3000)
    qtbot.waitUntil(lambda: bool(states), timeout=3000)

    assert False not in states
    assert page.isComplete() is True


def test_the_dictionary_recheck_waits_while_the_download_runs(qtbot, wiz_config, monkeypatch):
    """B2.3d: a focus re-check during the wizard's own download asks nothing."""
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415

    fake = _FakeValidation(dictionary=False)
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, fake)
    page = wiz.resources_page
    _run_page_check(qtbot, page, page.dictionary_label)
    assert page._live_check is not None and page._live_check.wait(3000)
    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: MagicMock())
    page._on_download_clicked()
    probe = page._live_check

    page.recheck()

    assert page._live_check is probe
    assert fake.calls.count("dictionary") == 1


def test_back_to_the_anki_page_restarts_the_poll(qtbot, wiz_config, monkeypatch):
    """B2.3d: Back re-shows the page without initializePage(); on_shown restarts the poll."""
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(ankiconnect=False))
    wiz.show()
    qtbot.waitExposed(wiz)
    while wiz.currentPage() is not wiz.anki_page:
        wiz.next()
    qtbot.waitUntil(lambda: wiz.ankiconnect_page._has_result, timeout=5000)
    wiz.next()
    wiz.anki_page._on_poll()  # the first tick off the page stops it
    assert not wiz.anki_page._poll.isActive()

    wiz.back()

    assert wiz.currentPage() is wiz.anki_page
    assert wiz.anki_page._poll.isActive()
    qtbot.waitUntil(lambda: not wiz.done_page.summary_label.text().startswith("Checking"), timeout=5000)
    _join_workers(qtbot, wiz)


def test_a_closing_wizard_rechecks_nothing(qtbot, wiz_config, monkeypatch):
    from PyQt6.QtWidgets import QDialog  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    calls: list[int] = []
    monkeypatch.setattr(type(wiz.resources_page), "recheck", lambda self: calls.append(1))
    wiz.done(QDialog.DialogCode.Rejected.value)

    wiz._recheck_current_page()

    assert wiz.is_closing() is True
    assert calls == []


def test_the_anki_page_polls_while_anki_is_unreachable(qtbot, wiz_config, monkeypatch):
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(ankiconnect=False))
    wiz.show()
    qtbot.waitExposed(wiz)
    while wiz.currentPage() is not wiz.anki_page:
        wiz.next()
    qtbot.waitUntil(lambda: wiz.ankiconnect_page._has_result, timeout=5000)

    assert wiz.anki_page._poll.isActive()
    assert wiz.anki_page._poll.interval() == 3000

    wiz.ankiconnect_page._on_recheck_result((True, "ok"))
    assert not wiz.anki_page._poll.isActive()
    _join_workers(qtbot, wiz)


def test_leaving_the_anki_page_stops_the_poll(qtbot, wiz_config, monkeypatch):
    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation(ankiconnect=False))
    wiz.show()
    qtbot.waitExposed(wiz)
    while wiz.currentPage() is not wiz.anki_page:
        wiz.next()
    qtbot.waitUntil(lambda: wiz.ankiconnect_page._has_result, timeout=5000)
    wiz.next()
    assert wiz.currentPage() is wiz.done_page

    wiz.anki_page._on_poll()

    assert not wiz.anki_page._poll.isActive()
    qtbot.waitUntil(lambda: not wiz.done_page.summary_label.text().startswith("Checking"), timeout=5000)
    _join_workers(qtbot, wiz)


# ---------------------------------------------------------------------------
# IME safety (D49)
# ---------------------------------------------------------------------------


def test_no_wizard_button_claims_return(qtbot, wiz_config, monkeypatch):
    """Every page here can hold Japanese, so nothing may fire on bare Enter."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation())
    wiz.show()
    qtbot.waitExposed(wiz)

    for button_id in SetupWizard._NAVIGATION_BUTTONS:
        button = wiz.button(button_id)
        assert button is not None
        assert button.isDefault() is False, button_id
        assert button.autoDefault() is False, button_id


def test_return_in_a_text_field_does_not_advance_the_wizard(qtbot, wiz_config, monkeypatch):
    """The kana-commit collision: Enter used to mean Next."""
    from PyQt6.QtCore import Qt  # noqa: PLC0415

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation())
    wiz.show()
    qtbot.waitExposed(wiz)
    # Advance to the page whose field is under test, however many steps come
    # before it, so the field is actually the visible/focusable one: a Return
    # landing on an off-page field proves nothing.
    while wiz.currentPage() is not wiz.anki_page:
        before = wiz.currentId()
        wiz.next()
        assert wiz.currentId() != before, "the wizard stopped short of the Anki page"
    page_id = wiz.currentId()
    wiz.ankiconnect_page.address_link.linkActivated.emit("address")
    field = wiz.ankiconnect_page.url_input
    assert field.isVisible() is True
    field.setFocus()

    qtbot.keyClick(field, Qt.Key.Key_Return)

    assert wiz.currentId() == page_id
    # That page owns an off-thread probe; let it land before teardown.
    qtbot.waitUntil(lambda: not wiz.ankiconnect_page.result_label.text().startswith("Checking"), timeout=5000)
    _join_workers(qtbot, wiz)


def test_ctrl_return_resolves_to_the_live_navigation_button(qtbot, wiz_config, monkeypatch):
    from PyQt6.QtWidgets import QWizard  # noqa: PLC0415

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation())
    wiz.show()
    qtbot.waitExposed(wiz)
    next_button = wiz.button(QWizard.WizardButton.NextButton)
    assert next_button is not None
    next_button.setEnabled(True)

    # Finish is not on this page, so Next is what Ctrl+Return presses.
    assert wiz._primary_action_button() is next_button


def test_ctrl_return_cannot_move_a_page_whose_checks_have_not_passed(qtbot, wiz_config, monkeypatch):
    """Keyboard confirmation is exactly as blocked as the mouse is."""
    from PyQt6.QtWidgets import QWizard  # noqa: PLC0415

    wiz = _wizard_with_validation(qtbot, monkeypatch, wiz_config, _FakeValidation())
    wiz.show()
    qtbot.waitExposed(wiz)
    page_id = wiz.currentId()
    for button_id in (QWizard.WizardButton.NextButton, QWizard.WizardButton.FinishButton):
        button = wiz.button(button_id)
        assert button is not None
        button.setEnabled(False)

    assert wiz._primary_action_button() is None

    wiz._activate_primary_action()

    assert wiz.currentId() == page_id


# ---------------------------------------------------------------------------
# run_setup_wizard return contract
# ---------------------------------------------------------------------------


def test_finish_button_offers_a_real_first_action(qtbot, wiz_config):
    from PyQt6.QtWidgets import QWizard  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)

    assert wiz.buttonText(QWizard.WizardButton.FinishButton) == "Open Video Mining"


@pytest.mark.parametrize(
    ("action", "expected_consumes"),
    [
        pytest.param("accept", True, id="accept"),
        pytest.param("skip", True, id="explicit-skip"),
        pytest.param("x", False, id="window-close"),
        pytest.param("escape", False, id="escape"),
    ],
)
def test_run_setup_wizard_outcome_matrix(qtbot, wiz_config, monkeypatch, action, expected_consumes):
    """Every close path returns partial config and the correct consumption bit."""
    from PyQt6.QtWidgets import QDialog, QWizard  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizardOutcome, run_setup_wizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import setup_wizard as sw_mod  # noqa: PLC0415

    def fake_exec(self):
        qtbot.addWidget(self)
        self.update_working_config(replace(self.working_config(), anki_deck_name="Touched"))
        if action == "accept":
            self.accept()
            return QDialog.DialogCode.Accepted.value
        if action == "skip":
            self.customButtonClicked.emit(QWizard.WizardButton.CustomButton1.value)
        elif action == "x":
            self.close()
        else:
            self.reject()
        return QDialog.DialogCode.Rejected.value

    monkeypatch.setattr(sw_mod.SetupWizard, "exec", fake_exec)

    outcome = run_setup_wizard(None, wiz_config)
    assert isinstance(outcome, SetupWizardOutcome)
    assert outcome.config.anki_deck_name == "Touched"
    assert outcome.consumes_first_run_offer is expected_consumes
    # Only an accepted Finish asks to be taken anywhere: Skip, Escape and the
    # window close all mean "not now", including for the first action.
    assert outcome.open_video_mining is (action == "accept")


@pytest.mark.parametrize("action", ["skip", "x", "escape"])
def test_close_stages_typed_editor_values(qtbot, wiz_config, action, monkeypatch):
    from PyQt6.QtCore import Qt  # noqa: PLC0415
    from PyQt6.QtWidgets import QDialog, QWizard  # noqa: PLC0415

    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(wiz_config)
    qtbot.addWidget(wiz)
    finished: list[int] = []
    wiz.finished.connect(finished.append)
    anki_service = MagicMock()
    validation_service = MagicMock()
    wiz.anki_service = anki_service  # type: ignore[method-assign]
    wiz.validation_service = validation_service  # type: ignore[method-assign]
    wiz.ankiconnect_page.url_input.setText(" http://localhost:9999 ")
    wiz.deck_page.select_deck(" Typed Deck ")
    wiz.notetype_page.select_note_type(" Typed Note Type ", notify=False)

    if action == "skip":
        wiz.customButtonClicked.emit(QWizard.WizardButton.CustomButton1.value)
    elif action == "x":
        monkeypatch.setattr(type(wiz.ankiconnect_page), "initializePage", lambda _self: None)
        monkeypatch.setattr(type(wiz.resources_page), "initializePage", lambda _self: None)
        wiz.show()
        qtbot.wait(0)
        wiz.close()
    else:
        qtbot.keyClick(wiz, Qt.Key.Key_Escape)

    config = wiz.working_config()
    assert config.ankiconnect_url == "http://localhost:9999"
    assert config.anki_deck_name == "Typed Deck"
    assert config.anki_note_type == "Typed Note Type"
    anki_service.assert_not_called()
    validation_service.assert_not_called()
    qtbot.waitUntil(lambda: finished == [QDialog.DialogCode.Rejected.value], timeout=3000)


def test_run_setup_wizard_propagates_exception(qtbot, wiz_config, monkeypatch):
    from anki_miner.gui.widgets.dialogs.setup_wizard import run_setup_wizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import setup_wizard as sw_mod  # noqa: PLC0415

    def fake_exec(self):
        qtbot.addWidget(self)
        raise RuntimeError("wizard exploded")

    monkeypatch.setattr(sw_mod.SetupWizard, "exec", fake_exec)

    with pytest.raises(RuntimeError, match="wizard exploded"):
        run_setup_wizard(None, wiz_config)


# ---------------------------------------------------------------------------
# NoteTypePage — note-type presets
# ---------------------------------------------------------------------------

_LAPIS_FIELDS = [
    "Expression",
    "ExpressionFurigana",
    "ExpressionReading",
    "ExpressionAudio",
    "SelectionText",
    "MainDefinition",
    "DefinitionPicture",
    "Sentence",
    "SentenceFurigana",
    "SentenceAudio",
    "Picture",
    "Glossary",
    "Hint",
    "IsWordAndSentenceCard",
    "IsClickCard",
    "IsSentenceCard",
    "IsAudioCard",
    "PitchPosition",
    "PitchCategories",
    "Frequency",
    "FreqSort",
    "MiscInfo",
]
_SENREN_FIELDS = [
    "word",
    "reading",
    "sentence",
    "sentenceFurigana",
    "sentenceTranslation",
    "sentenceCard",
    "audioCard",
    "notes",
    "selectionText",
    "definition",
    "wordAudio",
    "sentenceAudio",
    "picture",
    "glossary",
    "hint",
    "pitchAccents",
    "pitchPositions",
    "pitchCategories",
    "frequencies",
    "freqSort",
    "miscInfo",
    "dictionaryPreference",
]


def test_notetype_page_applies_a_recognized_preset_on_fetch(qtbot, wiz_config):
    """A Lapis field list maps itself — no Auto-Map press, and no field check."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(replace(wiz_config, anki_note_type="Lapis"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    _set_notetype_page_state(page, selected="Lapis", models=["Lapis"], field_names=None)

    page._on_fields_fetched("Lapis", _LAPIS_FIELDS)

    config = wiz.working_config()
    assert config.anki_fields["word"] == "Expression"
    assert config.anki_fields["pitch_category"] == "PitchCategories"
    assert config.anki_fields["source"] == "MiscInfo"
    assert config.pitch_category_format == "romaji"
    assert "Lapis" in page.mapping_summary.text()
    assert page.isComplete()
    assert page.mapping_summary.text() == "Lapis recognised: 15 fields filled."


def test_the_wizard_fills_through_the_shared_helper(qtbot, wiz_config, monkeypatch):
    """D13: Settings and the wizard map a note type with one helper."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as pages_mod  # noqa: PLC0415
    from anki_miner.services import note_presets  # noqa: PLC0415

    calls: list[tuple[list[str], bool]] = []

    def spy(field_names, *, capabilities, extra_specs=()):
        calls.append((list(field_names), "note_presets" in capabilities))
        return note_presets.fill_note_type_fields(field_names, capabilities=capabilities, extra_specs=extra_specs)

    monkeypatch.setattr(pages_mod, "fill_note_type_fields", spy)
    wiz = SetupWizard(replace(wiz_config, anki_note_type="Lapis"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page.select_note_type("Lapis", notify=False)

    page._on_fields_fetched("Lapis", _LAPIS_FIELDS)

    assert calls == [(_LAPIS_FIELDS, True)]
    assert wiz.working_config().anki_fields["pitch_category"] == "PitchCategories"
    assert page.mapping_summary.text() == "Lapis recognised: 15 fields filled."
    assert not hasattr(pages_mod, "auto_map_fields")


def test_notetype_page_preset_clears_an_unsupported_card_type(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    cfg = replace(wiz_config, anki_note_type="Senren", card_type="click")
    wiz = SetupWizard(cfg)
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    _set_notetype_page_state(page, selected="Senren", models=["Senren"], field_names=None)

    page._on_fields_fetched("Senren", _SENREN_FIELDS)

    config = wiz.working_config()
    # Senren has no click card, so the staged selection cannot survive.
    assert config.card_type == ""
    assert config.card_type_marker_fields["sentence"] == "sentenceCard"
    assert config.card_type_marker_fields["click"] == ""
    assert config.anki_fields["pitch_text"] == "pitchAccents"


def test_notetype_page_leaves_an_unknown_note_type_to_the_keyword_map(qtbot, wiz_config):
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    wiz = SetupWizard(replace(wiz_config, anki_note_type="MyNoteType"))
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    _set_notetype_page_state(page, selected="MyNoteType", models=["MyNoteType"], field_names=None)

    page._on_fields_fetched("MyNoteType", ["Word", "Sentence", "Picture"])

    config = wiz.working_config()
    # No preset matched, so nothing outside the field map was touched.
    assert config.pitch_category_format == "jp"
    assert config.anki_fields["pitch_category"] == ""


def test_notetype_page_applies_anki_miner_note_in_chinese(qtbot, wiz_config):
    """Anki Miner Note is recognised in every language: its own Pinyin field, the
    Language field and bold target words (its cards cue the word with <b>)."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.languages.switching import switch_language  # noqa: PLC0415
    from tests.unit.amn_fields import AMN_FIELDS  # noqa: PLC0415

    zh = replace(switch_language(wiz_config, "zh"), anki_note_type="Anki Miner Note", bold_target_in_sentence=False)
    wiz = SetupWizard(zh)
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    _set_notetype_page_state(page, selected="Anki Miner Note", models=["Anki Miner Note"], field_names=None)

    page._on_fields_fetched("Anki Miner Note", AMN_FIELDS)

    config = wiz.working_config()
    assert config.anki_fields["expression_pinyin"] == "Pinyin"
    assert config.anki_fields["language"] == "Language"
    assert config.bold_target_in_sentence is True
    # zh leaves the preset's furigana and pitch fields unmapped: it hides those rows.
    assert config.anki_fields["expression_furigana"] == ""
    assert config.anki_fields["pitch_category"] == ""
    # 13 from the preset plus Pinyin, Traditional and MeasureWord.
    assert page.mapping_summary.text() == "Anki Miner Note recognised: 16 fields filled."


def test_rerun_keeps_a_working_custom_mapping_on_the_same_note_type(qtbot):
    """A Tools / System Health re-run that re-fetches the note type it opened
    with leaves a complete, customised mapping alone (no preset re-applied)."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    base = AnkiMinerConfig()
    fields = dict(base.anki_fields)
    fields.update({"expression_audio": "", "source": "", "definition": "Glossary", "glossary": ""})
    config = replace(
        base,
        ankiconnect_url="http://127.0.0.1:8765",
        anki_note_type="Lapis",
        anki_fields=fields,
        pitch_category_format="jp",
        first_run_setup_done=True,
    )
    wiz = SetupWizard(config, start_page="anki")
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    page._on_notetypes_fetched(["Basic", "Lapis"])

    page._on_fields_fetched("Lapis", _LAPIS_FIELDS)

    after = wiz.working_config()
    assert after.anki_fields["expression_audio"] == ""
    assert after.anki_fields["source"] == ""
    assert after.anki_fields["definition"] == "Glossary"
    assert after.pitch_category_format == "jp"


def test_rerun_fills_a_note_type_the_user_picks_in_the_wizard(qtbot, monkeypatch):
    """Picking another note type in a re-run takes its preset, even when the
    old mapping's word field happens to share the new type's first field name."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    base = AnkiMinerConfig()
    fields = dict.fromkeys(base.anki_fields, "")
    fields.update({"word": "Expression", "definition": "Meaning", "reading": "Reading"})
    config = replace(
        base,
        ankiconnect_url="http://127.0.0.1:8765",
        anki_note_type="MyType",
        anki_fields=fields,
        first_run_setup_done=True,
    )
    wiz = SetupWizard(config, start_page="anki")
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    monkeypatch.setattr(page, "_fetch_fields", lambda *a, **kw: None)
    page._on_notetypes_fetched(["MyType", "Lapis"])
    page.select_note_type("Lapis")

    page._on_fields_fetched("Lapis", _LAPIS_FIELDS)

    after = wiz.working_config()
    assert after.anki_note_type == "Lapis"
    assert after.anki_fields["definition"] == "MainDefinition"
    assert after.anki_fields["sentence"] == "Sentence"


def test_rerun_restores_the_opened_note_types_mapping_after_a_look_at_another(qtbot, monkeypatch):
    """Lapis -> Basic -> Lapis on a re-run ends on the user's own Lapis mapping, not the preset."""
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415

    base = AnkiMinerConfig()
    fields = dict(base.anki_fields)
    fields.update({"expression_audio": "", "source": "", "definition": "Glossary", "glossary": ""})
    config = replace(
        base,
        ankiconnect_url="http://127.0.0.1:8765",
        anki_note_type="Lapis",
        anki_fields=fields,
        pitch_category_format="jp",
        first_run_setup_done=True,
    )
    wiz = SetupWizard(config, start_page="anki")
    qtbot.addWidget(wiz)
    page = wiz.notetype_page
    monkeypatch.setattr(page, "_fetch_fields", lambda *a, **kw: None)
    page._on_notetypes_fetched(["Basic", "Lapis"])
    page._on_fields_fetched("Lapis", _LAPIS_FIELDS)
    opened = wiz.working_config()

    page.select_note_type("Basic")
    page._on_fields_fetched("Basic", ["Front", "Back"])
    assert wiz.working_config().anki_fields["word"] == "Front"
    page.select_note_type("Lapis")

    # Closing before Lapis's fields arrive persists this config too.
    assert wiz.working_config() == opened
    page._on_fields_fetched("Lapis", _LAPIS_FIELDS)
    assert wiz.working_config() == opened
    assert page.isComplete()
    # Basic's "Fields filled automatically" line does not describe this mapping.
    assert page.mapping_summary.text() == ""


def test_resources_page_activator_stands_down_after_an_in_wizard_language_change(qtbot, wiz_config, monkeypatch):
    """A Japanese download finishing after Back -> Chinese -> Next must not fill zh's chains."""
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.workers.resource_download_worker import (  # noqa: PLC0415
        ResourceDownloadResult,
        ResourceDownloadSummary,
    )

    wiz = SetupWizard(wiz_config, offer_mining_language=True)
    qtbot.addWidget(wiz)
    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: MagicMock())
    wiz.resources_page._on_download_clicked()  # started while ja is the working language

    page = wiz.language_page
    assert page is not None
    page.language_combo.setCurrentIndex(page.language_combo.findData("zh"))
    assert page.validatePage()
    switched = wiz.working_config()
    assert switched.language == "zh"
    summary = ResourceDownloadSummary(
        results=[
            ResourceDownloadResult(
                "jmdict-english", "dict", "JMdict", "u", True, "10 entries", dict_id="jmdict-english"
            )
        ]
    )

    assert wiz.resources_page._activate_resources(summary) is None
    assert wiz.working_config() == switched


@pytest.mark.parametrize("pack_ok", [True, False])
def test_resources_download_waits_for_the_language_pack_still_downloading(qtbot, wiz_config, monkeypatch, pack_ok):
    """A lemmatised frequency list needs the language's engine, which the pack delivers (G5-003)."""
    from PyQt6.QtCore import QObject, pyqtSignal  # noqa: PLC0415
    from PyQt6.QtWidgets import QWidget  # noqa: PLC0415

    from anki_miner.gui.utils.language_choices import MiningLanguageChoice  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs import resource_download_dialog as dialog_mod  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import SetupWizard  # noqa: PLC0415
    from anki_miner.gui.widgets.dialogs.setup_wizard import pages as wizard_pages  # noqa: PLC0415

    class _PackWorker(QObject):
        status = pyqtSignal(str)
        result_ready = pyqtSignal(bool, str)

        def isRunning(self) -> bool:  # noqa: N802 - mirrors QThread
            return True

    class _Tasks:
        def __init__(self) -> None:
            self.language_pack_workers: dict[str, _PackWorker] = {}

        def start_language_pack_download(self, code, root, on_status, on_finished) -> None:
            worker = _PackWorker()
            self.language_pack_workers[code] = worker
            worker.status.connect(on_status)
            worker.result_ready.connect(on_finished)

    choices = (
        MiningLanguageChoice("ja", "日本語", "Japanese"),
        MiningLanguageChoice("de", "Deutsch", "German", True, 70),
    )
    monkeypatch.setattr(wizard_pages, "mining_language_choices", lambda: choices)
    monkeypatch.setattr(wizard_pages, "ensure_language_packs_on_syspath", lambda: None)
    monkeypatch.setattr(SetupWizard, "validation_service", lambda self: _FakeValidation(dictionary=False))
    starts: list[object] = []
    monkeypatch.setattr(dialog_mod, "start_resource_download", lambda *a, **kw: starts.append(a[1]) or MagicMock())
    parent = QWidget()
    qtbot.addWidget(parent)
    tasks = _Tasks()
    parent.background_tasks = tasks  # type: ignore[attr-defined]
    wiz = SetupWizard(wiz_config, parent, offer_mining_language=True)
    language_page = wiz.language_page
    assert language_page is not None
    language_page.language_combo.setCurrentIndex(language_page.language_combo.findData("de"))
    assert language_page.validatePage() is True
    page = wiz.resources_page
    _run_page_check(qtbot, page, page.dictionary_label)
    assert language_page.pack_ready() is False

    page.download_button.click()

    assert starts == []
    assert page.isComplete() is True  # the request counts as started: Next opens
    assert not page.download_button.isEnabled()

    tasks.language_pack_workers["de"].result_ready.emit(pack_ok, "done" if pack_ok else "network down")

    if pack_ok:
        assert len(starts) == 1
        assert page.download_running() is True
    else:
        assert starts == []
        assert page.isComplete() is False
        assert page.download_button.isEnabled()
    _join_workers(qtbot, wiz)
