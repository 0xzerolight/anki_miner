"""AnkiConnect probe workers for the Settings tab (fields / decks / styling).

Extracted from ``SettingsTab`` (T-66). Owns the short-lived AnkiConnect worker
threads — fetch note-type fields for "Fill in automatically", fetch deck list, and the card-styling write +
read-only probe — and surfaces their live handles through
:meth:`iter_close_workers` so ``MainWindow.closeEvent`` can route each through
its single join policy (the tab's ``iter_close_workers`` delegates here).

Each probe reads the note type / AnkiConnect URL straight from the panel
inputs (not the saved config) so the user can probe without first hitting
Save.
"""

import logging
from collections.abc import Callable
from dataclasses import replace

from PyQt6.QtCore import QCoreApplication
from PyQt6.QtWidgets import QWidget

from anki_miner.config import AnkiMinerConfig
from anki_miner.gui.utils.qt_helpers import widget_alive
from anki_miner.gui.utils.run_off_thread import still_running
from anki_miner.gui.widgets.base import ScreenIssue, report_screen_issue
from anki_miner.gui.widgets.panels import AnkiSettingsPanel, FilteringSettingsPanel, SentencesSettingsPanel
from anki_miner.gui.workers.base_worker import SingleCallWorker
from anki_miner.gui.workers.fetch_workers import FetchDecksWorker, FetchFieldsWorker, FetchNotetypesWorker
from anki_miner.services._ankiconnect import redact_ankiconnect_url
from anki_miner.services.anki_service import AnkiService
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.logging_ext import log_summary

logger = logging.getLogger(__name__)


class AnkiProbeController:
    """Runs the Settings tab's AnkiConnect probes in worker threads.

    Args:
        parent: Widget used as the Qt parent for dialogs and the spawned
            worker threads (the settings tab), preserving lifetime and
            modality semantics.
        anki_panel: Source of the note-type / URL inputs and target of the
            field-list + styling status feedback.
        filtering_panel: Target of the fetched deck list (excluded-decks
            picker, Issue #38).
        sentences_panel: Owner of "Bold target word in sentence", which a fill
            that recognises a note type relying on it turns on.
        get_config: Returns the tab's *current* config (it is reassigned on
            every save, so a snapshot would go stale).
    """

    def __init__(
        self,
        parent: QWidget,
        anki_panel: AnkiSettingsPanel,
        filtering_panel: FilteringSettingsPanel,
        sentences_panel: SentencesSettingsPanel,
        get_config: Callable[[], AnkiMinerConfig],
    ) -> None:
        self._parent = parent
        self._anki_panel = anki_panel
        self._filtering_panel = filtering_panel
        self._sentences_panel = sentences_panel
        self._get_config = get_config
        # Hold a reference to the fetch-fields worker across its lifetime.
        # Without this attribute, a freshly-spawned QThread can be garbage
        # collected before run() completes — Qt logs "QThread: Destroyed
        # while thread is still running" and the result signal never fires.
        self._fetch_fields_worker: SingleCallWorker | None = None
        # Same GC-safety rationale for the deck-list fetch worker.
        self._fetch_decks_worker: SingleCallWorker | None = None
        # Same again for the two name-list workers that fill the deck /
        # note-type dropdowns in the Anki panel.
        self._name_decks_worker: SingleCallWorker | None = None
        self._name_notetypes_worker: SingleCallWorker | None = None
        # Name-list workers still blocked on an address the user has since
        # replaced: held until they finish, so close still joins them.
        self._superseded_name_workers: list[SingleCallWorker] = []
        # "Did real lists come back?", NOT "did we ask?". AnkiConnect returns []
        # for an unreachable Anki as well as for an empty collection, so a latch
        # set on the attempt remembers a failure as done and the "Could not load
        # decks" line can never clear. Paired with the endpoint the lists came
        # from, so editing the AnkiConnect address invalidates them.
        self._decks_loaded = False
        self._notetypes_loaded = False
        self._names_endpoint = ""

    def iter_close_workers(self) -> tuple:
        """Live worker handles MainWindow must join on close (T-12).

        The short-lived AnkiConnect workers — fetch fields and fetch decks — are
        each a tab-parented QThread that can sit in a 15-60 s blocking request.
        They have no ``worker_thread`` attribute, so closeEvent discovers them
        (via ``SettingsTab.iter_close_workers``, which delegates here) and routes
        each through the single ``BackgroundTaskController._join_worker_for_close``
        policy (cancel + bounded grace join + laggard deferral). Returning them —
        rather than waiting here — keeps every shutdown join in one place;
        abandoning them to Qt teardown aborts with "QThread: Destroyed while
        thread is still running".
        """
        return (
            self._fetch_fields_worker,
            self._fetch_decks_worker,
            self._name_decks_worker,
            self._name_notetypes_worker,
            *self._superseded_name_workers,
        )

    def shutdown(self) -> None:
        """Cancel every running AnkiConnect worker (cancel only, no wait).

        Explicit-teardown entry point mirroring the YouTube tab. closeEvent
        does the bounded join via ``BackgroundTaskController._join_worker_for_close``; this
        is the standalone cancel for any non-close caller. ``cancel()`` is
        idempotent, so the helper re-cancelling is harmless.
        """
        for worker in self.iter_close_workers():
            if still_running(worker):
                worker.cancel()

    def _release_worker(self, attr: str, worker: SingleCallWorker) -> None:
        """Free a finished probe worker (mirrors ``background_tasks._release_worker``).

        Workers are parented to the settings tab (window lifetime), so without
        this they accumulate as live QObjects across repeated probes. Clear the
        handle only when it still points at *worker* — a fresh probe may have
        already replaced it — and schedule the QThread for deletion.
        """
        if getattr(self, attr, None) is worker:
            setattr(self, attr, None)
        if worker in self._superseded_name_workers:
            self._superseded_name_workers.remove(worker)
        worker.deleteLater()

    def _supersede_name_workers(self) -> None:
        """Step aside from name-list workers still waiting on the previous address."""
        for worker in (self._name_decks_worker, self._name_notetypes_worker):
            if worker is not None and still_running(worker):
                worker.cancel()
                self._superseded_name_workers.append(worker)
        self._name_decks_worker = None
        self._name_notetypes_worker = None

    @staticmethod
    def _alive(widget: QWidget) -> bool:
        """True unless ``widget``'s underlying C++ object has been destroyed.

        A worker's completion signal is queued cross-thread, so it can be
        delivered *after* the target panel is torn down (a tab closed mid-probe,
        or test teardown freeing the widget tree before the worker emits).
        Every worker-completion slot guards its target widget with this so a
        late signal no-ops instead of crashing the Qt event loop.

        Thin alias for :func:`widget_alive`, kept because every probe slot in
        this class reads better with it.
        """
        return widget_alive(widget)

    # === Fetch fields ===

    def fetch_fields(self) -> None:
        """Fetch the note type's field list from AnkiConnect in a worker thread.

        Reads the current note type and AnkiConnect URL straight from the panel
        inputs (not the saved config) so the user can fetch without first
        hitting Save. The button is disabled for the duration to prevent piling
        up concurrent requests. Results land on the main thread via
        :meth:`_on_fetch_fields_finished`.
        """
        # Don't stack worker threads — first request wins until it completes.
        if still_running(self._fetch_fields_worker):
            return

        note_type = self._anki_panel.get_note_type().strip()
        if not note_type:
            # "Select", not "Enter": the note type is a strict dropdown now.
            self._anki_panel.set_fill_status(
                False, QCoreApplication.translate("AnkiProbeController", "Select a note type first.")
            )
            return

        ankiconnect_url = self._anki_panel.get_ankiconnect_url().strip()
        if not ankiconnect_url:
            return
        # Patch the live config with the user's in-flight input values so the
        # service hits the URL/note type currently shown in the form, not
        # whatever was last saved to disk.
        config = self._get_config()
        probe_config = replace(
            config,
            anki_note_type=note_type,
            ankiconnect_url=ankiconnect_url,
        )

        try:
            service = AnkiService(probe_config)
        except ValueError as e:
            # Misconfigured anki_fields keys — surface, don't crash.
            # This arm writes a panel status label instead of going through
            # ``_report``, so nothing else records it. The URL and note type
            # are the two inputs that decide whether the probe could have
            # worked, and both come from the form rather than the saved config.
            log_summary(
                logger,
                "AnkiService config rejected",
                level=logging.WARNING,
                probe="fetch_fields",
                url=redact_ankiconnect_url(ankiconnect_url),
                note_type=note_type,
                error=f"{type(e).__name__}: {e}",
            )
            self._anki_panel.set_fill_status(
                False,
                tr_format(
                    QCoreApplication.translate("AnkiProbeController", "The Anki field mapping is not usable: %1"), e
                ),
            )
            return

        self._anki_panel.set_fill_status(
            None, QCoreApplication.translate("AnkiProbeController", "Reading the note type's fields…")
        )
        self._anki_panel.set_fetch_fields_button_enabled(False)

        worker = FetchFieldsWorker(service, note_type, self._parent)
        self._fetch_fields_worker = worker
        worker.finished.connect(lambda w=worker: self._release_worker("_fetch_fields_worker", w))
        worker.result_ready.connect(
            lambda names, stamp=(note_type, ankiconnect_url): self._on_fetch_fields_finished(stamp[0], names, stamp[1])
        )
        worker.error.connect(
            lambda message, stamp=(note_type, ankiconnect_url): self._on_fetch_fields_error(message, stamp[0], stamp[1])
        )
        worker.start()

    def _on_fetch_fields_finished(
        self,
        note_type: str,
        field_names: list[str],
        ankiconnect_url: str | None = None,
    ) -> None:
        """Populate the panel with the fetched field list (main-thread slot)."""
        if not self._alive(self._anki_panel):
            return
        self._anki_panel.set_fetch_fields_button_enabled(True)
        if note_type != self._anki_panel.get_note_type().strip():
            self._anki_panel.set_fill_status(None, "")
            return
        if ankiconnect_url is not None and ankiconnect_url != self._anki_panel.get_ankiconnect_url().strip():
            return
        if not field_names:
            # Empty list means AnkiConnect rejected the request or returned
            # nothing — most commonly the note type doesn't exist, or Anki
            # isn't running. Said on the fill line, under the button that
            # asked.
            self._anki_panel.set_fill_status(
                False,
                QCoreApplication.translate(
                    "AnkiProbeController", "Could not fetch fields. Is Anki running and the note type spelled right?"
                ),
            )
            return
        preset, count = self._anki_panel.fill_from_field_list(field_names)
        if preset is not None:
            if preset.bold_target_in_sentence:
                # Settings -> Sentences owns it, so a fill turns it on and never
                # off: bold is a fine choice with any note type.
                self._sentences_panel.set_bold_target_in_sentence(True)
            self._anki_panel.set_fill_status(
                True,
                tr_format(
                    QCoreApplication.translate("AnkiProbeController", "%1 recognised: %2 fields filled."),
                    preset.name,
                    str(count),
                ),
            )
            return
        # %n numerus for both counts: a Python ternary picks an English plural
        # no catalogue can adapt, and each clause carries its own count, so
        # they cannot share one source string — hence the joining template.
        status = QCoreApplication.translate(
            "AnkiProbeController", "Fetched %n field(s) and auto-mapped them", "", len(field_names)
        )
        if count:
            # Name the blanking: a silent clear reads as the panel losing their
            # work, and a row the language gate hid changes nothing on screen.
            status = tr_format(
                QCoreApplication.translate("AnkiProbeController", "%1; %2"),
                status,
                QCoreApplication.translate("AnkiProbeController", "cleared %n stale mapping(s)", "", count),
            )
        self._anki_panel.set_fill_status(True, status)

    def _on_fetch_fields_error(
        self,
        message: str,
        note_type: str | None = None,
        ankiconnect_url: str | None = None,
    ) -> None:
        """Surface an unexpected worker exception on the fill status line."""
        if not self._alive(self._anki_panel):
            return
        self._anki_panel.set_fetch_fields_button_enabled(True)
        if note_type is not None and note_type != self._anki_panel.get_note_type().strip():
            self._anki_panel.set_fill_status(None, "")
            return
        if ankiconnect_url is not None and ankiconnect_url != self._anki_panel.get_ankiconnect_url().strip():
            return
        self._anki_panel.set_fill_status(False, message)

    def _report(self, summary: str, details: str = "") -> None:
        """Report a probe failure on the Settings page that asked for it (D24).

        A modal here interrupted a user who was in the middle of editing the
        very field that would fix it. ``report_screen_issue`` walks up from the
        panel to Settings' own banner, so the failure sits beside the
        AnkiConnect address rather than on top of it.

        A worker's error signal is queued cross-thread, so it can arrive after
        the settings tab (or the panel itself) is torn down — guard both
        before handing either to ``report_screen_issue``, which would
        otherwise walk into a dead C++ widget and raise.
        """
        origin = self._anki_panel if widget_alive(self._anki_panel) else self._parent
        if not widget_alive(origin):
            return
        report_screen_issue(origin, ScreenIssue(summary=summary, details=details))

    # === Excluded decks (Issue #38) ===

    def fetch_decks(self) -> None:
        """Fetch the deck list from AnkiConnect to populate the exclude picker.

        Uses the AnkiConnect URL currently shown in the Anki panel (not the
        last-saved config) so the user can pick decks without hitting Save
        first. The picker opens when results arrive via
        :meth:`_on_fetch_decks_finished`.
        """
        if still_running(self._fetch_decks_worker):
            return

        ankiconnect_url = self._anki_panel.get_ankiconnect_url().strip()
        if not ankiconnect_url:
            return
        config = self._get_config()
        probe_config = replace(config, ankiconnect_url=ankiconnect_url)

        try:
            service = AnkiService(probe_config)
        except ValueError as e:
            self._report(
                QCoreApplication.translate(
                    "AnkiProbeController",
                    "The deck list could not be requested. Check the AnkiConnect address in Settings.",
                ),
                str(e),
            )
            return

        self._filtering_panel.set_add_deck_button_enabled(False)
        worker = FetchDecksWorker(service, self._parent)
        self._fetch_decks_worker = worker
        worker.finished.connect(lambda w=worker: self._release_worker("_fetch_decks_worker", w))
        worker.result_ready.connect(
            lambda names, endpoint=ankiconnect_url: self._on_fetch_decks_finished(names, endpoint)
        )
        worker.error.connect(lambda message, endpoint=ankiconnect_url: self._on_fetch_decks_error(message, endpoint))
        worker.start()

    def _on_fetch_decks_finished(self, deck_names: list[str], ankiconnect_url: str | None = None) -> None:
        """Hand the fetched deck list to the panel, which opens the picker."""
        if not self._alive(self._filtering_panel):
            return
        self._filtering_panel.set_add_deck_button_enabled(True)
        if ankiconnect_url is not None and ankiconnect_url != self._anki_panel.get_ankiconnect_url().strip():
            return
        if not deck_names:
            self._report(
                QCoreApplication.translate(
                    "AnkiProbeController",
                    "No decks came back. Check that Anki is running with the AnkiConnect add-on.",
                )
            )
            return
        self._filtering_panel.set_available_decks(deck_names)

    def _on_fetch_decks_error(self, message: str, ankiconnect_url: str | None = None) -> None:
        """Surface an unexpected deck-fetch worker exception."""
        if not self._alive(self._filtering_panel):
            return
        self._filtering_panel.set_add_deck_button_enabled(True)
        if ankiconnect_url is not None and ankiconnect_url != self._anki_panel.get_ankiconnect_url().strip():
            return
        self._report(
            QCoreApplication.translate(
                "AnkiProbeController",
                "The deck list could not be read from Anki.",
            ),
            message,
        )

    # === Deck / note-type dropdown lists ===

    def ensure_name_lists(self) -> None:
        """Fetch the deck / note-type lists unless they are already loaded.

        The entry point for everything that fires repeatedly — the Settings
        ``showEvent`` and a validation sweep that has just found Anki reachable.
        :meth:`refresh_name_lists` stays the unconditional one, because Refresh
        must re-ask even when the lists are good.

        A validation sweep can land after the tab is torn down, so the panel is
        guarded here rather than in the fetch below.
        """
        if not widget_alive(self._anki_panel):
            return
        endpoint = self._anki_panel.get_ankiconnect_url().strip()
        if self._decks_loaded and self._notetypes_loaded and endpoint == self._names_endpoint:
            return
        self.refresh_name_lists()

    def refresh_name_lists(self) -> None:
        """Fill the Anki panel's deck and note-type dropdowns from AnkiConnect.

        Separate from :meth:`fetch_decks`, which serves the excluded-decks
        picker and opens a dialog with its result. Both lists are fetched
        concurrently — independent AnkiConnect calls, and the user waits on
        both. Reads the URL currently shown in the panel so a probe works
        before Save.

        Every user-visible string here goes through ``QCoreApplication.translate``
        with a LITERAL context: pylupdate6 cannot resolve a non-literal context
        (e.g. a ``self._TR`` attribute) and drops the string silently, exactly
        as it does for an f-string.
        """
        ankiconnect_url = self._anki_panel.get_ankiconnect_url().strip()
        if not ankiconnect_url:
            return
        config = self._get_config()
        probe_config = replace(config, ankiconnect_url=ankiconnect_url)

        try:
            service = AnkiService(probe_config)
        except ValueError as e:
            # Two status labels, no ``_report`` and so no screen-issue record:
            # the naming probe is the one that leaves "the deck list is empty"
            # with nothing behind it.
            log_summary(
                logger,
                "AnkiService config rejected",
                level=logging.WARNING,
                probe="fetch_names",
                url=redact_ankiconnect_url(ankiconnect_url),
                note_type=probe_config.anki_note_type,
                error=f"{type(e).__name__}: {e}",
            )
            message = tr_format(
                QCoreApplication.translate("AnkiProbeController", "The Anki field mapping is not usable: %1"), e
            )
            self._anki_panel.set_deck_status(False, message)
            self._set_notetype_status(False, message)
            return

        # The endpoint these lists are about to describe. Recorded before the
        # fetches so ensure_name_lists() compares against the address actually
        # asked, not the one the panel happens to show when the answer lands.
        # A different address also drops the latches: they were earned against
        # the previous Anki, and an empty answer from this one must not inherit
        # them, or ensure_name_lists() would never ask again. Nor may a fetch
        # still waiting on that Anki stand in for this one: its answer is dropped.
        if ankiconnect_url != self._names_endpoint:
            self._supersede_name_workers()
            self._decks_loaded = False
            self._notetypes_loaded = False
        self._names_endpoint = ankiconnect_url

        if not still_running(self._name_decks_worker):
            self._anki_panel.set_deck_status(None)
            decks_worker = FetchDecksWorker(service, self._parent)
            self._name_decks_worker = decks_worker
            decks_worker.finished.connect(lambda w=decks_worker: self._release_worker("_name_decks_worker", w))
            decks_worker.result_ready.connect(
                lambda names, endpoint=ankiconnect_url: self._on_name_decks_fetched(names, endpoint)
            )
            decks_worker.error.connect(
                lambda message, endpoint=ankiconnect_url: self._on_name_decks_error(message, endpoint)
            )
            decks_worker.start()

        if not still_running(self._name_notetypes_worker):
            self._set_notetype_status(None, "")
            types_worker = FetchNotetypesWorker(service, self._parent)
            self._name_notetypes_worker = types_worker
            types_worker.finished.connect(lambda w=types_worker: self._release_worker("_name_notetypes_worker", w))
            types_worker.result_ready.connect(
                lambda names, endpoint=ankiconnect_url: self._on_name_notetypes_fetched(names, endpoint)
            )
            types_worker.error.connect(
                lambda message, endpoint=ankiconnect_url: self._on_name_notetypes_error(message, endpoint)
            )
            types_worker.start()

    def _set_notetype_status(self, exists: bool | None, message: str) -> None:
        """Forward a note-type list result to the panel's one status line.

        The field-fill result has its own line since C03/D13, so the list
        refresh no longer has to yield to an in-flight fill.
        """
        self._anki_panel.set_notetype_status(exists, message)

    def _on_name_decks_fetched(self, deck_names: object, ankiconnect_url: str | None = None) -> None:
        if not self._alive(self._anki_panel):
            return
        if ankiconnect_url is not None and ankiconnect_url != self._anki_panel.get_ankiconnect_url().strip():
            return
        names = [str(n) for n in deck_names] if isinstance(deck_names, list) else []
        if not names:
            self._anki_panel.set_deck_status(
                False,
                QCoreApplication.translate(
                    "AnkiProbeController", "Could not load decks. Is Anki running with AnkiConnect?"
                ),
            )
            return
        self._decks_loaded = True
        self._anki_panel.set_available_decks(names)
        selected = self._anki_panel.get_deck_name()
        if selected in names:
            self._anki_panel.set_deck_status(True)
        else:
            # NOT set_deck_status(True, ...): that renders a green success
            # badge for a config guaranteed to fail the next mine.
            self._anki_panel.set_deck_status(
                False,
                tr_format(
                    QCoreApplication.translate("AnkiProbeController", "Deck '%1' is not in Anki — pick one below."),
                    selected,
                ),
            )

    def _on_name_decks_error(self, message: str, ankiconnect_url: str | None = None) -> None:
        if not self._alive(self._anki_panel):
            return
        if ankiconnect_url is not None and ankiconnect_url != self._anki_panel.get_ankiconnect_url().strip():
            return
        self._anki_panel.set_deck_status(False, message)

    def _on_name_notetypes_fetched(self, model_names: object, ankiconnect_url: str | None = None) -> None:
        if not self._alive(self._anki_panel):
            return
        if ankiconnect_url is not None and ankiconnect_url != self._anki_panel.get_ankiconnect_url().strip():
            return
        names = [str(n) for n in model_names] if isinstance(model_names, list) else []
        if not names:
            self._set_notetype_status(
                False,
                QCoreApplication.translate(
                    "AnkiProbeController", "Could not load note types. Is Anki running with AnkiConnect?"
                ),
            )
            return
        self._notetypes_loaded = True
        self._anki_panel.set_available_note_types(names)
        selected = self._anki_panel.get_note_type()
        if not selected:
            # Nothing chosen yet (a fresh install): naming '' reads as a glitch.
            self._set_notetype_status(False, QCoreApplication.translate("AnkiSettingsPanel", "Select a note type…"))
        elif selected not in names:
            self._set_notetype_status(
                False,
                tr_format(
                    QCoreApplication.translate(
                        "AnkiProbeController", "Note type '%1' is not in Anki — pick one below."
                    ),
                    selected,
                ),
            )
        else:
            self._set_notetype_status(True, "")
        # Silent on success (C03): only a problem earns the status line.

    def _on_name_notetypes_error(self, message: str, ankiconnect_url: str | None = None) -> None:
        if not self._alive(self._anki_panel):
            return
        if ankiconnect_url is not None and ankiconnect_url != self._anki_panel.get_ankiconnect_url().strip():
            return
        self._set_notetype_status(False, message)
