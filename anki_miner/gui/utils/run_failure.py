"""The banner sentence for a failed run the app can explain.

A failure reaches a mining screen as the untranslated text the service raised.
Each setup failure the user can fix is recognised by its fixed words and said
again in the user's language, with the Settings page that holds the fix.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from PyQt6.QtCore import QCoreApplication

from anki_miner.utils.i18n import tr_format

#: The start of the sentence ``services/_ankiconnect.py`` raises when
#: AnkiConnect cannot be reached.
ANKI_UNREACHABLE_MARKER = "Cannot connect to AnkiConnect"

_NO_NOTE_TYPE = "No note type is chosen yet"
_NOTE_TYPE_RE = re.compile(r"Note type '(.+)' is not in Anki")
_DECK_RE = re.compile(r"Deck '(.+)' is not in Anki")
_FIELD_MARKERS = (" not found on note type '", " mapped more than once ", " must hold the word or the sentence")
_NO_DICTIONARY = "No usable offline dictionary is installed"
#: ``resource_staleness.format_stale_family_message``: the names, then the page.
_STALE_RE = re.compile(r"('.+') needs? reimport after the app upgrade — Settings → ([^→\n]+) →")
_NO_PICTURE = "This file has no video picture"
_VIDEO_UNREADABLE = "This video file cannot be read"
_ANKI_BUSY = "Anki is busy syncing"
_ANKI_SILENT = "Anki accepted the connection but did not answer"

_STALE_PAGES = {
    "Dictionaries": "dictionaries",
    "Frequency": "frequency",
    "Pitch Accent": "pitch",
    "Word Audio": "audio",
}


@dataclass(frozen=True)
class KnownRunFailure:
    """A recognised failure: its sentence, and the Settings page that fixes it ("" for none)."""

    summary: str
    settings_page: str = ""


def known_run_failure(details: str) -> KnownRunFailure | None:
    """Recognise the raw error text of a failed run, or None for an unknown error."""
    if ANKI_UNREACHABLE_MARKER in details:
        return KnownRunFailure(
            QCoreApplication.translate("MiningTabBase", "Cannot connect to AnkiConnect. Is Anki running?")
        )
    if _ANKI_BUSY in details:
        return KnownRunFailure(
            QCoreApplication.translate("MiningTabBase", "Anki is syncing. Wait for it to finish, then try again.")
        )
    if _ANKI_SILENT in details:
        return KnownRunFailure(
            QCoreApplication.translate(
                "MiningTabBase", "Anki is busy and did not answer. Wait for it to finish, then try again."
            )
        )
    if match := _DECK_RE.search(details):
        return KnownRunFailure(
            tr_format(
                QCoreApplication.translate(
                    "MiningTabBase", "Deck '%1' is not in Anki. Pick an existing deck in Settings → Cards & Anki."
                ),
                match[1],
            ),
            "anki",
        )
    if _NO_NOTE_TYPE in details:
        return KnownRunFailure(
            QCoreApplication.translate(
                "MiningTabBase", "No note type is chosen yet. Pick one in Settings → Cards & Anki."
            ),
            "anki",
        )
    if match := _NOTE_TYPE_RE.search(details):
        return KnownRunFailure(
            tr_format(
                QCoreApplication.translate(
                    "MiningTabBase", "Note type '%1' is not in Anki. Pick one in Settings → Cards & Anki."
                ),
                match[1],
            ),
            "anki",
        )
    if any(marker in details for marker in _FIELD_MARKERS):
        return KnownRunFailure(
            QCoreApplication.translate(
                "MiningTabBase", "The card fields don't fit your note type. Fix them in Settings → Cards & Anki."
            ),
            "anki",
        )
    if _NO_PICTURE in details:
        return KnownRunFailure(QCoreApplication.translate("MiningTabBase", "This file has no video picture."))
    if _VIDEO_UNREADABLE in details:
        return KnownRunFailure(QCoreApplication.translate("MiningTabBase", "This video file cannot be read."))
    if _NO_DICTIONARY in details:
        return KnownRunFailure(
            QCoreApplication.translate(
                "MiningTabBase", "Mining needs a dictionary. Add one in Settings → Dictionaries."
            ),
            "dictionaries",
        )
    if stale := _STALE_RE.findall(details):
        return KnownRunFailure(
            tr_format(
                QCoreApplication.translate(
                    "MiningTabBase", "%1 must be reimported after the app update. In Settings, use More → Reimport All."
                ),
                ", ".join(names for names, _page in stale),
            ),
            _STALE_PAGES.get(stale[0][1].strip(), ""),
        )
    return None
