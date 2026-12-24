"""Frequency-source import orchestration (add / reimport one / reimport all).

The flow itself lives in
:class:`~anki_miner.gui.controllers.source_chain_import_flow.SourceChainImportFlow`,
shared with pitch. This module supplies only what is specific to frequency: the
root, the accepted suffixes, the worker factories, the chain entry type, the
word-based / occurrence-based disclosures, and every user-facing string.

Those strings stay here on purpose. ``lupdate`` resolves a translation context
statically, and the ``FrequencyImportFlow`` context already carries translations
in every catalog — moving a literal into the shared module would orphan all of
them.

Frequency sources are purely additive, so a freshly imported source is simply
*appended* (enabled) to the chain; the user reorders later if they care about
tie-breaks.
"""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import QCoreApplication

from anki_miner.config import AnkiMinerConfig, FreqEntry
from anki_miner.gui.controllers.source_chain_import_flow import (
    SourceChainImportFlow,
    SourceFlowLabels,
)
from anki_miner.gui.workers.import_worker import ImportWorker
from anki_miner.languages.registry import config_language
from anki_miner.services._sqlite_index import language_kwarg
from anki_miner.services.frequency import storage
from anki_miner.services.frequency.lemmatize import lemmatize_kwarg, manual_import_lemmatizer
from anki_miner.services.frequency.source_importer import FREQUENCY_SOURCE_SUFFIXES
from anki_miner.utils.i18n import tr_format


class FrequencyImportFlow(SourceChainImportFlow):
    """Drives frequency-source imports for the Settings → Frequency panel."""

    @property
    def _labels(self) -> SourceFlowLabels:
        return SourceFlowLabels(
            picker_add_caption=QCoreApplication.translate("FrequencyImportFlow", "Choose frequency source"),
            picker_reimport_caption=QCoreApplication.translate(
                "FrequencyImportFlow", "Choose frequency source to re-import"
            ),
            picker_filter_template=QCoreApplication.translate(
                "FrequencyImportFlow", "Frequency source (%1);;All Files (*)"
            ),
            scan_failed=QCoreApplication.translate(
                "FrequencyImportFlow", "Installed frequency sources could not be checked."
            ),
            resources_in_use=QCoreApplication.translate(
                "FrequencyImportFlow", "Another task is using the indexed resources — try again when it finishes."
            ),
            settings_update_failed=QCoreApplication.translate(
                "FrequencyImportFlow", "The import finished, but the settings could not be updated."
            ),
            refusal=QCoreApplication.translate(
                "FrequencyImportFlow", "Another import is still finishing. Wait for it to finish and try again."
            ),
            missing_result=QCoreApplication.translate(
                "FrequencyImportFlow", "The import stopped before it finished. Try again."
            ),
            cancel=QCoreApplication.translate("FrequencyImportFlow", "Cancel"),
            cancelling=QCoreApplication.translate("FrequencyImportFlow", "Cancelling…"),
            add_progress=QCoreApplication.translate("FrequencyImportFlow", "Importing frequency source…"),
            add_failure_summary=QCoreApplication.translate(
                "FrequencyImportFlow", "The frequency source could not be imported."
            ),
            add_already_installed=QCoreApplication.translate(
                "FrequencyImportFlow", "This frequency source is already installed."
            ),
            added_title=QCoreApplication.translate("FrequencyImportFlow", "Frequency Source Added"),
            added_body_template=QCoreApplication.translate("FrequencyImportFlow", "Imported %1 entries from '%2'."),
            picker_add_multi_caption=QCoreApplication.translate("FrequencyImportFlow", "Choose frequency sources"),
            added_batch_title=QCoreApplication.translate("FrequencyImportFlow", "Frequency Sources Added"),
            added_batch_header_template=QCoreApplication.translate(
                "FrequencyImportFlow", "Imported %1 frequency sources:"
            ),
            added_batch_done=QCoreApplication.translate("FrequencyImportFlow", "Nothing was imported."),
            reimport_progress=QCoreApplication.translate("FrequencyImportFlow", "Re-importing frequency source…"),
            reimport_failure_summary=QCoreApplication.translate(
                "FrequencyImportFlow", "The frequency source could not be re-imported."
            ),
            reimported_title=QCoreApplication.translate("FrequencyImportFlow", "Frequency Source Re-imported"),
            reimported_body_template=QCoreApplication.translate("FrequencyImportFlow", "Re-imported %1."),
            batch_progress_template=QCoreApplication.translate("FrequencyImportFlow", "Frequency source %1 of %2: %3"),
            batch_failure_summary=QCoreApplication.translate(
                "FrequencyImportFlow", "The frequency sources could not be re-imported."
            ),
            batch_title=QCoreApplication.translate("FrequencyImportFlow", "Reimport All"),
            batch_reimported_header_template=QCoreApplication.translate(
                "FrequencyImportFlow", "Reimported %1 frequency source(s):"
            ),
            batch_skipped_header=QCoreApplication.translate(
                "FrequencyImportFlow", "Skipped (no saved copy to rebuild from; use per-row Re-import…):"
            ),
            batch_failed_header=QCoreApplication.translate("FrequencyImportFlow", "Failed:"),
            batch_cancelled=QCoreApplication.translate(
                "FrequencyImportFlow", "Cancelled before remaining frequency sources."
            ),
            batch_done=QCoreApplication.translate("FrequencyImportFlow", "Nothing was re-imported."),
            nothing_title=QCoreApplication.translate("FrequencyImportFlow", "Nothing to reimport"),
            nothing_empty_chain=QCoreApplication.translate("FrequencyImportFlow", "No frequency sources in the chain."),
            nothing_skipped_header=QCoreApplication.translate(
                "FrequencyImportFlow", "Skipped (no saved copy to rebuild from; use per-row Re-import…):\n"
            ),
        )

    @property
    def _suffixes(self) -> tuple[str, ...]:
        return FREQUENCY_SOURCE_SUFFIXES

    @property
    def _trace_noun(self) -> str:
        return "frequency"

    def _dest_root(self, config: AnkiMinerConfig) -> Path:
        return config.freqs_root

    def _make_entry(self, source_id: str) -> FreqEntry:
        return FreqEntry(source_id=source_id, enabled=True)

    def _read_source_name(self, db_path: Path) -> str | None:
        try:
            stored = storage.read_meta(db_path).get("source_name")
        except Exception:  # noqa: BLE001 — corrupt metadata must not strand a saved source
            return None
        return stored if isinstance(stored, str) else None

    def _make_add_worker(self, source_file: Path, dest_root: Path) -> ImportWorker:
        # A new source is stamped with the language it is being added for; the
        # repair factory below takes no language, so a rebuild keeps the stamp
        # already on the slot instead of relabelling it. A language that declares
        # lemmatised frequency lists aggregates a hand-added list per lemma (S17),
        # keyed by card front over the installed dictionaries (SHARED-06).
        config = self._get_config()
        language = config_language(config)
        return ImportWorker.for_source(
            source_file,
            dest_root,
            overwrite=False,
            **language_kwarg(language),
            **lemmatize_kwarg(manual_import_lemmatizer(language, config.dicts_root)),
        )

    def _make_repair_worker(
        self,
        source_file: Path,
        dest_root: Path,
        *,
        source_id: str,
        source_name: str,
    ) -> ImportWorker:
        return ImportWorker.for_source_repair(
            source_file,
            dest_root,
            source_id=source_id,
            source_name=source_name,
            dicts_root=self._get_config().dicts_root,
        )

    def _extra_add_notes(self, meta: dict) -> str:
        """Disclose what the importer did to a file the user is seeing first time.

        Rows it could not parse, counts it converted to ranks, and whether the
        source turned out to be word-based — all three change what the user
        gets, so none is left silent.
        """
        notes = ""
        skipped = meta.get("skipped_malformed", 0)
        if skipped:
            notes += tr_format(
                QCoreApplication.translate("FrequencyImportFlow", " (skipped %1 malformed entries)"), f"{skipped:,}"
            )
        if meta.get("converted_to_ranks"):
            notes += QCoreApplication.translate(
                "FrequencyImportFlow", " This is an occurrence-based source; its counts were converted to ranks."
            )
        return notes + self._categorical_note(meta)

    def _extra_reimport_notes(self, meta: dict) -> str:
        """Only the word-based disclosure survives a reimport.

        Skipped-row and count-conversion counts describe a first look at a file;
        on a rebuild of an already-known source they are noise. Being word-based
        still governs whether its ranks filter, so it stays.
        """
        return self._categorical_note(meta)

    @staticmethod
    def _categorical_note(meta: dict) -> str:
        """Note for a word-based source, whose levels are excluded from rank filtering."""
        if not meta.get("is_categorical"):
            return ""
        return QCoreApplication.translate(
            "FrequencyImportFlow",
            " This is a word-based source; its level labels show on the card but don't affect "
            "frequency-rank filtering.",
        )
