"""A04: a failed run explains itself in the screen banner, raw text under Details."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from anki_miner.models import ProcessingResult

ANKI_DOWN = "Cannot connect to AnkiConnect. Is Anki running?"


def _issue(tab):
    banner = tab.issue_banner()
    assert banner is not None
    return banner.current_issue()


def test_single_worker_error_for_a_closed_anki(single_tab):
    single_tab._on_processing_error(ANKI_DOWN)

    issue = _issue(single_tab)
    assert issue.summary == ANKI_DOWN
    assert issue.details == ANKI_DOWN


def test_single_worker_error_for_anything_else(single_tab):
    single_tab._on_processing_error("RuntimeError: disk full")

    issue = _issue(single_tab)
    assert issue.summary == "Mining failed."
    assert issue.details == "RuntimeError: disk full"


def test_single_failed_result_raises_the_banner(single_tab):
    result = ProcessingResult(total_words_found=0, new_words_found=0, cards_created=0, errors=[ANKI_DOWN])

    single_tab._on_processing_finished(result)

    assert _issue(single_tab).summary == ANKI_DOWN


def test_single_cancelled_run_raises_no_banner(single_tab):
    single_tab._cancel_requested = True
    result = ProcessingResult(total_words_found=0, new_words_found=0, cards_created=0, errors=["cancelled"])

    single_tab._on_processing_finished(result)

    assert _issue(single_tab) is None


def test_single_failure_still_says_failed_see_log(single_tab):
    single_tab._on_processing_error("boom")
    assert single_tab.progress_widget.status_label.text() == "Failed — see log"


def test_batch_run_level_failure(batch_tab):
    batch_tab._on_queue_worker_error("stale dictionary")

    issue = _issue(batch_tab)
    assert issue.summary == "Mining failed."
    assert issue.details == "stale dictionary"


def test_deck_builder_keeps_its_own_summary_but_names_a_closed_anki(qtbot, test_config):
    from anki_miner.gui.widgets.deck_builder_tab import DeckBuilderTab

    tab = DeckBuilderTab(config=test_config, presenter=MagicMock(), progress_callback=MagicMock())
    qtbot.addWidget(tab)

    tab._on_worker_error("could not create deck")
    assert _issue(tab).summary == "The deck could not be built."

    tab._on_worker_error(ANKI_DOWN)
    assert _issue(tab).summary == ANKI_DOWN


def test_queue_run_level_failure(queue_youtube_tab):
    queue_youtube_tab._on_run_error(ANKI_DOWN)

    issue = _issue(queue_youtube_tab)
    assert issue.summary == ANKI_DOWN
    assert issue.details == ANKI_DOWN


def _service_messages():
    """Every recognised failure as the service words it today, so a reworded one fails here."""
    from anki_miner.orchestration.episode_processor import _OFFLINE_DICTIONARY_REQUIRED_MESSAGE
    from anki_miner.services._ankiconnect import _timeout_message
    from anki_miner.services.anki_note_builder import (
        field_mapping_error,
        field_target_collision_message,
        missing_fields_message,
        missing_note_type_message,
    )
    from anki_miner.services.resource_staleness import format_stale_family_message

    fields = "The card fields don't fit your note type. Fix them in Settings → Cards & Anki."
    return [
        (missing_note_type_message("", []), "No note type is chosen yet. Pick one in Settings → Cards & Anki.", "anki"),
        (
            missing_note_type_message("Lapis", []),
            "Note type 'Lapis' is not in Anki. Pick one in Settings → Cards & Anki.",
            "anki",
        ),
        (missing_fields_message("Lapis", {"Pitch"}, set()), fields, "anki"),
        (field_target_collision_message("Lapis", ["A", "A"]), fields, "anki"),
        (field_mapping_error("Lapis", ["Id"], set(), frozenset({"Word"})), fields, "anki"),
        (
            _OFFLINE_DICTIONARY_REQUIRED_MESSAGE,
            "Mining needs a dictionary. Add one in Settings → Dictionaries.",
            "dictionaries",
        ),
        (
            format_stale_family_message("frequency", ["JPDB", "BCCWJ"]),
            "'JPDB', 'BCCWJ' must be reimported after the app update. In Settings, use More → Reimport All.",
            "frequency",
        ),
        (
            format_stale_family_message("dictionary", ["JMdict"])
            + "\n"
            + format_stale_family_message("pitch", ["NHK"]),
            "'JMdict', 'NHK' must be reimported after the app update. In Settings, use More → Reimport All.",
            "dictionaries",
        ),
        (format_stale_family_message("pitch", ["NHK"]), None, "pitch"),
        (format_stale_family_message("audio", ["Forvo"]), None, "audio"),
        (
            _timeout_message("version", 30),
            "Anki is busy and did not answer. Wait for it to finish, then try again.",
            "",
        ),
    ]


def test_known_failures_are_named_with_their_settings_page():
    from anki_miner.gui.capabilities import SUBTAB_KEYS
    from anki_miner.gui.utils.run_failure import known_run_failure

    for raw, summary, page in _service_messages():
        known = known_run_failure(raw)
        assert known is not None, raw
        assert summary is None or known.summary == summary
        assert known.settings_page == page
        assert not page or page in SUBTAB_KEYS["settings"]


def test_a_missing_deck_and_a_syncing_anki_are_named(test_config, monkeypatch):
    from dataclasses import replace

    from anki_miner.exceptions import AnkiBusyError, SetupError
    from anki_miner.gui.utils.run_failure import known_run_failure
    from anki_miner.services import _ankiconnect
    from anki_miner.services.anki_service import AnkiService

    fields = dict.fromkeys(AnkiService.REQUIRED_FIELD_KEYS, "") | {"word": "Word", "sentence": "Sentence"}
    service = AnkiService(replace(test_config, anki_fields=fields, anki_deck_name="Gone"))
    monkeypatch.setattr(service, "note_type_names", lambda: [test_config.anki_note_type])
    monkeypatch.setattr(service, "ordered_note_type_field_names", lambda _name: ["Word", "Sentence"])
    monkeypatch.setattr("anki_miner.services.anki_service.post_action", lambda *_a, **_k: ["Default"])
    with pytest.raises(SetupError) as missing:
        service.verify_card_target()
    known = known_run_failure(str(missing.value))
    assert known is not None
    assert known.summary == "Deck 'Gone' is not in Anki. Pick an existing deck in Settings → Cards & Anki."
    assert known.settings_page == "anki"

    with pytest.raises(AnkiBusyError) as busy:
        _ankiconnect._raise_if_busy("addNotes", "url", 0.0, _ankiconnect._COLLECTION_BUSY_ERROR)
    known = known_run_failure(str(busy.value))
    assert known is not None
    assert known.summary == "Anki is syncing. Wait for it to finish, then try again."


def test_a_setup_failure_offers_its_settings_page(single_tab, monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(
        "anki_miner.gui.widgets._mining_tab_base.reveal_settings", lambda _origin, page: opened.append(page)
    )

    single_tab._on_processing_error("Note type 'Lapis' is not in Anki — pick one in Settings → Cards & Anki.")

    banner = single_tab.issue_banner()
    assert _issue(single_tab).action_text == "Open Settings"
    banner.action_button.click()
    assert opened == ["anki"]
