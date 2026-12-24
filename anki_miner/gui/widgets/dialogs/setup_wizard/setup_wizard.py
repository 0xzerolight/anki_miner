"""Guided first-run Setup Wizard container (Task 3).

A multi-step ``QWizard`` that DETECTS Anki state and GUIDES the user through
getting set up: the mining language (first run only), the dictionary download,
the Anki page (AnkiConnect reachability, target deck, note type and its field
mapping) and a Ready check. It is **detect-&-guide-only** — it never
creates decks or note types via AnkiConnect; the user performs every Anki-side
action while the wizard inspects, explains, links, and re-checks.

The wizard owns one working :class:`AnkiMinerConfig` (mutated only via
:meth:`update_working_config`) and a lazily-rebuilt shared :class:`AnkiService`.
``run_setup_wizard`` returns the working config, whether the close path consumes
the one-time first-run offer, and whether the user asked for the first action.

Every step re-checks live rather than trusting a result cached when the page was
built, a dictionary is required rather than optional, and no navigation button
is the dialog's default so Return stays with the input method (D26, D49).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

from PyQt6.QtCore import QEvent, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import QAbstractButton, QDialog, QPushButton, QWidget, QWizard

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.resources.styles import SPACING
from anki_miner.gui.utils.keyboard_shortcuts import primary_action_shortcut
from anki_miner.gui.utils.qt_helpers import add_min_max_buttons
from anki_miner.gui.workers.base_worker import CancellableWorker
from anki_miner.services.anki_service import AnkiService
from anki_miner.services.validation_service import ValidationService

from .pages import (
    AnkiPage,
    DonePage,
    MiningLanguagePage,
    ResourcesPage,
)

__all__ = ["SetupWizard", "SetupWizardOutcome", "run_setup_wizard"]


@dataclass(frozen=True)
class SetupWizardOutcome:
    """Working config, offer consumption, and whether to act on the setup.

    ``open_video_mining`` is the last page's real first action (D26). Only an
    accepted Finish sets it: Skip, Escape and the window close all leave setup
    in whatever state the user walked away from, and taking them to a mining
    screen would be answering a question they did not ask.

    ``config`` carries the edits of every page the user reached, whatever the
    close path was. The one exception is the mining language, which only an
    accepted Finish keeps (:meth:`MiningLanguagePage.revert_language_change`).
    """

    config: AnkiMinerConfig
    consumes_first_run_offer: bool
    open_video_mining: bool = False


class SetupWizard(QWizard):
    """Multi-step guided first-run setup wizard (detect & guide only)."""

    _close_check_requested = pyqtSignal(int)

    def __init__(
        self,
        config: AnkiMinerConfig,
        parent: QWidget | None = None,
        *,
        offer_mining_language: bool = False,
        start_page: str | None = None,
    ) -> None:
        """Build the wizard around a copy of ``config``.

        Args:
            config: The starting configuration. A copy is held as the working
                config so a zero-touch skip is a no-op.
            parent: Optional Qt parent.
            offer_mining_language: Register the mining-language step. Only the
                first-run offer asks: that is the one run that happens before
                the user has found Settings → Mining Language. A re-run from
                Tools leaves the language to that selector, whose guarded
                switch can do what a wizard mid-flow cannot.
            start_page: Open on this page instead of the first: a key of
                ``_page_ids`` ("dictionary", "anki", "ready", or "language"
                on the first run). An unknown key keeps the first page.
                System Health's AnkiConnect Fix passes "anki" (B09).
        """
        super().__init__(parent)
        self._close_check_requested.connect(
            self._finalize_close,
            Qt.ConnectionType.QueuedConnection,
        )
        # Start from a copy so a zero-touch skip returns an equivalent config.
        self._working_config = config
        # MainWindow's dict-handle release, passed to the resource download so
        # the in-place slot overwrite + supersede sweep don't hit a Windows
        # file lock (Issues #30/#32). None when the wizard has no such parent
        # (e.g. a standalone/first-run launch); the download then skips the
        # handshake, which is safe because nothing is holding handles.
        self._release_resources = getattr(parent, "release_dictionary_resources", None)
        self._anki_service: AnkiService | None = None
        # AnkiConnect URL the cached service was built for; rebuild on change.
        self._service_url: str | None = None
        self._service_note_type: str | None = None
        # A worker remains live until its native QThread.finished signal reaches
        # the GUI thread. This also orders result/error callbacks before close.
        self._workers: set[CancellableWorker] = set()
        self._worker_set_generation = 0
        self._cancelled_workers: set[CancellableWorker] = set()
        self._closing = False
        self._pending_done_result: int | None = None
        self._scheduled_close_generation: int | None = None
        self._base_done_called = False
        self._explicit_skip_requested = False

        self.setWindowTitle(self.tr("Anki Miner Setup"))
        self.setWizardStyle(QWizard.WizardStyle.ModernStyle)
        self.setOption(QWizard.WizardOption.NoBackButtonOnStartPage, True)
        # B05: one visible way out. Skip Setup is it; Escape and the title-bar
        # close still mean "ask again next launch" (see run_setup_wizard).
        self.setOption(QWizard.WizardOption.NoCancelButton, True)
        self.resize(560, 460)
        # Resizable like the app's other dialogs; Windows then shows min/max too.
        add_min_max_buttons(self)

        # Qt otherwise re-asserts Next as the default button on every completeChanged,
        # which hands Return back (D49) and filled Next on some pages only. The
        # accent comes from the role instead, the same on every page.
        self.setOption(QWizard.WizardOption.NoDefaultButton, True)
        for button_id in (QWizard.WizardButton.NextButton, QWizard.WizardButton.FinishButton):
            button = self.button(button_id)
            if button is not None:
                button.setObjectName("primary")
                # Already polished under Qt's own name, so the role needs a re-polish.
                if style := button.style():
                    style.unpolish(button)
                    style.polish(button)

        # Global "Skip Setup" escape hatch on every page.
        self.setOption(QWizard.WizardOption.HaveCustomButton1, True)
        self.setButtonText(QWizard.WizardButton.CustomButton1, self.tr("Skip Setup"))
        self.customButtonClicked.connect(self._on_custom_button)

        # The end of setup is an action, not an acknowledgement (D26). There is
        # exactly one final page, so naming the Finish button once here is the
        # whole change — no extra control, no checkbox to read back.
        self.setButtonText(QWizard.WizardButton.FinishButton, self.tr("Open Video Mining"))

        # Pages in order (D8). The mining language, when asked at all, comes
        # first: everything after it is that language's own. The dictionary
        # comes next so its download runs while the user deals with Anki. The
        # Anki page holds what used to be three pages: connection, deck, note
        # type. The theme is not asked (a fresh install starts dark).
        self.language_page = MiningLanguagePage(self) if offer_mining_language else None
        self.resources_page = ResourcesPage(self)
        self.anki_page = AnkiPage(self)
        # The former Connect, Deck and Note type pages, now sections of the Anki
        # page. The names stay so every caller that reached one keeps working.
        self.ankiconnect_page = self.anki_page.connect_section
        self.deck_page = self.anki_page.deck_section
        self.notetype_page = self.anki_page.notetype_section
        self.done_page = DonePage(self)
        #: Stable page key -> QWizard page id. "language" exists on the first run only.
        self._page_ids: dict[str, int] = {}
        if self.language_page is not None:
            self._page_ids["language"] = self.addPage(self.language_page)
        self._page_ids["dictionary"] = self.addPage(self.resources_page)
        self._page_ids["anki"] = self.addPage(self.anki_page)
        self._page_ids["ready"] = self.addPage(self.done_page)
        if start_page is not None and start_page in self._page_ids:
            self.setStartId(self._page_ids[start_page])

        # Every page here can hold Japanese text in a field, so no button may be
        # the Enter target. Re-applied on each page change because QWizard
        # re-asserts its own default button when the page turns.
        self.currentIdChanged.connect(self._drop_default_buttons)
        # B02: the wizard re-checks by itself. Coming back to its window (from
        # Anki, after creating a deck or installing the add-on) re-asks the
        # current page once focus has settled.
        self._activation_recheck = QTimer(self)
        self._activation_recheck.setSingleShot(True)
        self._activation_recheck.setInterval(300)
        self._activation_recheck.timeout.connect(self._recheck_current_page)
        self.currentIdChanged.connect(self._on_current_page_changed)
        self.currentIdChanged.connect(self._align_button_row)
        self._drop_default_buttons()
        primary_action_shortcut(self, self._activate_primary_action)

    # --- IME-safe confirmation (D49) -------------------------------------

    #: Buttons whose "default" status Qt would otherwise hand to Return.
    _NAVIGATION_BUTTONS = (
        QWizard.WizardButton.BackButton,
        QWizard.WizardButton.NextButton,
        QWizard.WizardButton.CommitButton,
        QWizard.WizardButton.FinishButton,
        QWizard.WizardButton.CancelButton,
        QWizard.WizardButton.CustomButton1,
    )

    def _drop_default_buttons(self) -> None:
        """Take Return away from the wizard's navigation buttons.

        QWizard makes Next (then Finish) the dialog's default button, so a
        Return pressed to commit kana in the deck or note-type combo advances
        the wizard mid-composition and the user never sees what they typed.
        Confirmation is ``Ctrl+Return`` / keypad ``Ctrl+Enter`` instead.
        """
        for button_id in self._NAVIGATION_BUTTONS:
            button = self.button(button_id)
            if isinstance(button, QPushButton):
                button.setAutoDefault(False)
                button.setDefault(False)

    def _align_button_row(self) -> None:
        """Give the button row the page's side margins, like EnhancedDialog's footer.

        QWizard lays the row out with the style's own margins and rebuilds it
        when its layout changes, so this runs on every page turn.
        """
        button = self.button(QWizard.WizardButton.NextButton)
        host = button.parentWidget() if button is not None else None
        grid = host.layout() if host is not None else None
        if grid is None:
            return
        for index in range(grid.count()):
            item = grid.itemAt(index)
            row = item.layout() if item is not None else None
            if row is not None and row.indexOf(button) >= 0:
                row.setContentsMargins(SPACING.lg, SPACING.sm, SPACING.lg, SPACING.md)
                row.setSpacing(SPACING.sm)

    def _primary_action_button(self) -> QAbstractButton | None:
        """The button ``Ctrl+Return`` would press: the live Finish, else Next.

        ``None`` when neither is available — a page whose checks have not passed
        is as unmovable by keyboard as it is by mouse.
        """
        for button_id in (QWizard.WizardButton.FinishButton, QWizard.WizardButton.NextButton):
            button = self.button(button_id)
            if button is not None and button.isVisible() and button.isEnabled():
                return button
        return None

    def _activate_primary_action(self) -> None:
        """Ctrl+Return advances through the live button and nothing else.

        Routed through ``click()`` rather than ``next()`` / ``accept()`` so the
        keyboard cannot reach past a gate the mouse is held behind.
        """
        button = self._primary_action_button()
        if button is not None:
            button.click()

    # --- automatic re-checks (B02) ----------------------------------------

    def changeEvent(self, a0: QEvent | None) -> None:  # noqa: N802 - Qt override
        super().changeEvent(a0)
        if a0 is not None and a0.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            # getattr: Qt can deliver change events while __init__ is still running.
            timer = getattr(self, "_activation_recheck", None)
            if timer is not None:
                timer.start()

    def _recheck_current_page(self) -> None:
        """Ask the current page again what it asked on entry (B02).

        Edits are staged first, so the check reads what is on screen. The page's
        own refresh path runs (``recheck``), never ``initializePage()``, which
        would put the config's values back over the user's picks.
        """
        if self._closing:
            return
        self._stage_current_edits()
        recheck = getattr(self.currentPage(), "recheck", None)
        if callable(recheck):
            recheck()

    def _on_current_page_changed(self, _page_id: int) -> None:
        """Tell the page it is on screen: Back re-shows a page without initializePage()."""
        shown = getattr(self.currentPage(), "on_shown", None)
        if callable(shown):
            shown()

    def is_closing(self) -> bool:
        """True once ``done()`` has started closing the wizard."""
        return self._closing

    # --- working config -------------------------------------------------

    def working_config(self) -> AnkiMinerConfig:
        """Return the current working configuration."""
        return self._working_config

    def update_working_config(self, new_config: AnkiMinerConfig) -> None:
        """Single mutation point for the working config (use ``dataclasses.replace``)."""
        self._working_config = new_config

    # --- shared AnkiService ---------------------------------------------

    def anki_service(self) -> AnkiService:
        """Return a shared :class:`AnkiService` for the current working config.

        Rebuilt lazily whenever the AnkiConnect URL or the note type changes so
        probes hit the endpoint/model currently staged in the working config.
        """
        cfg = self._working_config
        if (
            self._anki_service is None
            or self._service_url != cfg.ankiconnect_url
            or self._service_note_type != cfg.anki_note_type
        ):
            self._anki_service = AnkiService(cfg)
            self._service_url = cfg.ankiconnect_url
            self._service_note_type = cfg.anki_note_type
        return self._anki_service

    def validation_service(self) -> ValidationService:
        """Return a fresh ValidationService bound to the working config."""
        return ValidationService(self._working_config)

    # --- worker ownership ------------------------------------------------

    def register_worker(self, worker: CancellableWorker) -> None:
        """Own ``worker`` through its native finish, including during close."""
        if worker in self._workers:
            return
        try:
            worker.finished.connect(self._on_worker_finished)
        except RuntimeError:
            self._finish_close_if_ready()
            return
        self._workers.add(worker)
        self._worker_set_generation += 1
        try:
            already_finished = worker.isFinished()
        except RuntimeError:
            already_finished = True
        if already_finished:
            # The native signal may have fired before registration. Do not leave
            # an ownership entry that can never be pruned.
            self._discard_worker(worker)
            self._finish_close_if_ready()
            return
        if self._closing:
            self._cancel_worker_once(worker)

    def _on_worker_finished(self) -> None:
        """Prune the sender only after QThread's native terminal signal."""
        worker = self.sender()
        if isinstance(worker, CancellableWorker):
            self._discard_worker(worker)
            self._cancelled_workers.discard(worker)
        self._finish_close_if_ready()

    def _discard_worker(self, worker: CancellableWorker) -> None:
        if worker not in self._workers:
            return
        self._workers.remove(worker)
        self._worker_set_generation += 1

    def _cancel_worker_once(self, worker: CancellableWorker) -> None:
        if worker in self._cancelled_workers:
            return
        self._cancelled_workers.add(worker)
        try:
            worker.cancel()
        except RuntimeError:
            self._discard_worker(worker)
            self._finish_close_if_ready()

    def _disable_navigation(self) -> None:
        for button_id in (
            QWizard.WizardButton.BackButton,
            QWizard.WizardButton.NextButton,
            QWizard.WizardButton.CommitButton,
            QWizard.WizardButton.FinishButton,
            QWizard.WizardButton.CancelButton,
            QWizard.WizardButton.CustomButton1,
        ):
            button = self.button(button_id)
            if button is not None:
                button.setEnabled(False)

    def _finish_close_if_ready(self) -> None:
        if not self._closing or self._workers or self._base_done_called or self._pending_done_result is None:
            return
        generation = self._worker_set_generation
        if self._scheduled_close_generation == generation:
            return
        self._scheduled_close_generation = generation
        self._close_check_requested.emit(generation)

    def _finalize_close(self, generation: int) -> None:
        if self._scheduled_close_generation != generation:
            return
        self._scheduled_close_generation = None
        if (
            not self._closing
            or self._workers
            or self._base_done_called
            or self._pending_done_result is None
            or self._worker_set_generation != generation
        ):
            self._finish_close_if_ready()
            return
        self._base_done_called = True
        super().done(self._pending_done_result)

    def _stage_current_edits(self) -> None:
        """Keep the editor state of every page a walk-away should not lose.

        The mining language is deliberately absent: it is not editor state but
        a committed switch, made by leaving the language page forward and taken
        back again by ``done()`` on every path but an accepted Finish. A wizard
        that never registered that page has no such switch to keep or drop.
        """
        self.anki_page.stage_current_edits()

    def _on_custom_button(self, which: int) -> None:
        """Skip Setup → reject (return the partial working config).

        ``customButtonClicked`` emits the button id as a plain ``int``; compare
        against the enum member's integer value (CustomButton1 is the only custom
        button this wizard registers).
        """
        if which == cast(int, QWizard.WizardButton.CustomButton1.value):
            self._explicit_skip_requested = True
            self.reject()

    def done(self, result: int) -> None:
        """Request cancellation and close after every owned worker finishes.

        Never joins on the GUI thread. Workers that register after close starts
        join the same dynamic barrier and are cancelled immediately.
        """
        if self._closing:
            return
        self._stage_current_edits()
        # After staging, which writes language-scoped fields (the deck, the
        # note type) the revert has to overwrite. Everything the wizard is
        # walked away from is kept; only a mining language nobody confirmed
        # with Finish is not.
        if self.language_page is not None and result != QDialog.DialogCode.Accepted.value:
            self.language_page.revert_language_change()
        self.notetype_page.prepare_for_close()
        self._closing = True
        self._pending_done_result = result
        self._disable_navigation()
        self.setEnabled(False)
        for worker in tuple(self._workers):
            self._cancel_worker_once(worker)
        self._finish_close_if_ready()


def run_setup_wizard(
    parent: QWidget | None,
    config: AnkiMinerConfig,
    *,
    offer_mining_language: bool = False,
    start_page: str | None = None,
) -> SetupWizardOutcome:
    """Run the wizard and return partial config, offer consumption, first action.

    Accepted and explicit Skip consume the first-run offer. Window close, Esc,
    and other rejection paths do not. Only an accepted Finish asks to be taken
    to Video → Single. Exceptions propagate to the caller.

    Args:
        parent: Optional Qt parent for the modal.
        config: The current configuration.
        offer_mining_language: Ask which language is being mined. See
            :class:`SetupWizard`.
        start_page: Open on this page; see :class:`SetupWizard`.

    Returns:
        The wizard's typed outcome.
    """
    wizard = SetupWizard(config, parent, offer_mining_language=offer_mining_language, start_page=start_page)
    result = wizard.exec()
    accepted = result == QDialog.DialogCode.Accepted.value
    return SetupWizardOutcome(
        config=wizard.working_config(),
        consumes_first_run_offer=accepted or wizard._explicit_skip_requested,
        open_video_mining=accepted,
    )
