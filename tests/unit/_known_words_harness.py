"""Run the Known Words dialog's database jobs inline, so a test reads the table right away."""

from __future__ import annotations

from anki_miner.gui.widgets.dialogs import known_words_dialog
from anki_miner.gui.widgets.dialogs.known_words_dialog import KnownWordsManagerDialog


def run_db_jobs_inline(monkeypatch) -> None:
    """Database jobs run at once; the import parse and the export keep the module's dispatcher."""
    run_db_job = KnownWordsManagerDialog._run_db_job

    def inline(self, *args) -> None:
        dispatcher = known_words_dialog.run_off_thread
        known_words_dialog.run_off_thread = lambda _parent, work, done, _failed: done(work())
        try:
            run_db_job(self, *args)
        finally:
            known_words_dialog.run_off_thread = dispatcher

    monkeypatch.setattr(KnownWordsManagerDialog, "_run_db_job", inline)
