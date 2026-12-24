"""Tests for the Settings tab's debounced auto-save (replaces the Save button).

Covers: edit-signal wiring (incl. nested FileSelector line edits), debounce
coalescing, the loading guard, per-field validation (invalid field keeps its
last-good value while the rest commits), pitch selector re-sync, and the
close-time flush that must never spin the modal zip import.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import replace
from pathlib import Path

import pytest
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QMessageBox

from anki_miner.config import AnkiMinerConfig, ChainEntry, FreqEntry
from anki_miner.gui.utils.config_commit import ConfigCommitError, ConfigCommitResult
from anki_miner.gui.widgets.settings_tab import SettingsTab
from anki_miner.gui.workers.import_worker import ImportWorker
from anki_miner.services.dictionary.registry import DictionaryRegistry


@pytest.fixture
def tab(test_config: AnkiMinerConfig, qtbot):
    """SettingsTab with a long debounce so tests control commit timing.

    Debounce-behavior tests shorten the interval themselves; everything else
    drives ``commit_settings()`` directly and must never see a timer fire.
    """
    widget = SettingsTab(test_config)
    qtbot.addWidget(widget)
    widget._debounce_timer.setInterval(60_000)
    yield widget
    widget.shutdown()
    for w in widget.iter_close_workers():
        if w is not None:
            w.wait(3000)
    qtbot.wait(10)
    with contextlib.suppress(RuntimeError):
        widget.deleteLater()


@pytest.fixture
def no_modals(monkeypatch):
    """Fail the test if any QMessageBox modal fires during a commit."""

    def _boom(*args, **kwargs):  # pragma: no cover - failure path
        raise AssertionError("modal QMessageBox during auto-save commit")

    monkeypatch.setattr(QMessageBox, "warning", _boom)
    monkeypatch.setattr(QMessageBox, "question", _boom)
    monkeypatch.setattr(QMessageBox, "information", _boom)


class TestDebounceWiring:
    def test_construction_leaves_debounce_idle(self, tab):
        assert not tab._debounce_timer.isActive()

    def test_line_edit_arms_debounce(self, tab):
        # Deliberately a QLineEdit: the deck row is a QComboBox now, so this
        # test would no longer cover the QLineEdit branch of _wire_edit_signals.
        tab.anki_panel.anki_tags_input.setText("new-tag")
        assert tab._debounce_timer.isActive()

    def test_combo_arms_debounce(self, tab):
        tab.anki_panel.set_deck_name("NewDeck")
        assert tab._debounce_timer.isActive()

    def test_checkbox_arms_debounce(self, tab):
        box = tab.ui_panel.check_for_updates_checkbox
        box.setChecked(not box.isChecked())
        assert tab._debounce_timer.isActive()

    def test_sentences_panel_checkbox_arms_debounce(self, tab):
        # Sentences panel joined _wire_edit_signals' explicit tuple in T9;
        # this pins that it wasn't left out.
        box = tab.sentences_panel.bold_target_in_sentence_checkbox
        box.setChecked(not box.isChecked())
        assert tab._debounce_timer.isActive()

    def test_mining_language_combo_does_not_arm_debounce(self, tab):
        # T10: the language selector proposes a guarded switch that commits
        # its own config; only its two variant combos join the Save
        # round-trip (see TestMiningLanguageVariantAutosave below).
        combo = tab.mining_language_panel.mining_language_combo
        combo.setCurrentIndex(1 if combo.currentIndex() == 0 else 0)
        assert not tab._debounce_timer.isActive()

    def test_nested_file_selector_arms_debounce(self, tab, tmp_path):
        # Filtering panel's blacklist FileSelector only exposes edits through
        # its nested QLineEdit — recursion in the wiring is load-bearing.
        tab.filtering_panel.blacklist_selector.set_path(str(tmp_path / "b.txt"))
        assert tab._debounce_timer.isActive()

    def test_dicts_root_selector_arms_debounce(self, tab, tmp_path):
        tab.dictionary_panel.dicts_root_selector.set_path(str(tmp_path))
        assert tab._debounce_timer.isActive()

    def test_reload_from_update_config_does_not_arm(self, tab, test_config):
        tab.update_config(replace(test_config, anki_deck_name="External"))
        assert not tab._debounce_timer.isActive()

    def test_debounced_edit_commits(self, tab, qtbot):
        tab._debounce_timer.setInterval(0)
        with qtbot.waitSignal(tab.config_changed, timeout=3000) as blocker:
            tab.anki_panel.set_deck_name("Debounced")
        assert blocker.args[0].anki_deck_name == "Debounced"

    def test_burst_coalesces_to_single_commit(self, tab, qtbot):
        received: list[AnkiMinerConfig] = []
        tab.config_changed.connect(received.append)
        tab._debounce_timer.setInterval(50)
        for value in ("A", "AB", "ABC"):
            tab.anki_panel.set_deck_name(value)
        qtbot.waitUntil(lambda: bool(received), timeout=3000)
        qtbot.wait(200)
        assert len(received) == 1
        assert received[0].anki_deck_name == "ABC"

    def test_debounce_retries_while_panel_mutation_token_is_active(self, tab, qtbot):
        received: list[AnkiMinerConfig] = []
        timeout_count: list[None] = []
        tab.config_changed.connect(received.append)
        tab._debounce_timer.timeout.connect(lambda: timeout_count.append(None))
        tab._debounce_timer.setInterval(20)
        token = tab.dictionary_panel.hold_mutation("scan")
        tab.anki_panel.set_deck_name("WaitForToken")

        qtbot.waitUntil(lambda: bool(timeout_count), timeout=3000)

        assert received == []
        assert tab._debounce_timer.isActive()

        with qtbot.waitSignal(tab.config_changed, timeout=3000) as blocker:
            tab.dictionary_panel.release(token)
        assert blocker.args[0].anki_deck_name == "WaitForToken"


class TestMiningLanguageVariantAutosave:
    """T10: the two variant combos on the Mining Language panel join the Save
    round-trip; the language selector combo itself must not (pinned above,
    ``test_mining_language_combo_does_not_arm_debounce``).
    """

    def test_character_set_change_arms_debounce_and_commits(self, tab, qtbot):
        tab.update_config(replace(tab.config, language="zh"))
        combo = tab.mining_language_panel.script_variant_combo

        combo.setCurrentIndex(combo.findData("traditional"))

        assert tab._debounce_timer.isActive()
        with qtbot.waitSignal(tab.config_changed, timeout=3000) as blocker:
            tab.commit_settings()
        assert blocker.args[0].script_variant == "traditional"

    def test_regional_variety_change_arms_debounce_and_commits(self, tab, qtbot):
        tab.update_config(replace(tab.config, language="pt"))
        combo = tab.mining_language_panel.regional_variant_combo

        combo.setCurrentIndex(combo.findData("pt"))

        assert tab._debounce_timer.isActive()
        with qtbot.waitSignal(tab.config_changed, timeout=3000) as blocker:
            tab.commit_settings()
        assert blocker.args[0].script_variant == "pt"


class TestCommitSelfEcho:
    def test_debounced_commit_adopts_echo_without_reloading_panels(self, tab):
        tab.config_changed.connect(tab.update_config)
        tab.anki_panel.anki_tags_input.setText("saved-tag")
        load_calls: list[None] = []
        original = tab._load_config

        def spy_load():
            load_calls.append(None)
            original()

        tab._load_config = spy_load

        tab.commit_settings()

        assert load_calls == []
        assert tab.config.anki_tags == "saved-tag"

    def test_dicts_root_commit_self_echo_syncs_panel_registry(self, tab, tmp_path, no_modals, monkeypatch):
        scan_roots: list[Path] = []
        monkeypatch.setattr(DictionaryRegistry, "load", lambda registry: scan_roots.append(registry._root))
        tab.config_changed.connect(tab.update_config)
        new_root = tmp_path / "new_dicts"
        new_root.mkdir()
        tab.dictionary_panel.dicts_root_selector.set_path(str(new_root))

        tab.commit_settings()

        assert tab.config.dicts_root == new_root
        assert tab.dictionary_panel._dicts_root == new_root
        tab.dictionary_panel._build_view()
        assert scan_roots == [new_root]

    @pytest.mark.parametrize("persisted", [False, True], ids=["pre-save", "post-save"])
    def test_dicts_root_commit_failure_keeps_all_consumers_on_durable_root(
        self, tab, tmp_path, no_modals, monkeypatch, qtbot, persisted
    ):
        scan_roots: list[Path] = []
        import_roots: list[Path] = []
        monkeypatch.setattr(DictionaryRegistry, "load", lambda registry: scan_roots.append(registry._root))
        old_root = tab.config.dicts_root

        def commit_then_fail(config):
            if persisted:
                tab.update_config(replace(config, config_version=config.config_version + 1))
                result = ConfigCommitResult.post_save_failure(RuntimeError("refresh failed"))
            else:
                result = ConfigCommitResult.pre_save_failure(OSError("disk full"))
            raise ConfigCommitError(result)

        tab._commit_config = commit_then_fail
        new_root = tmp_path / "new_dicts"
        new_root.mkdir()
        tab.dictionary_panel.dicts_root_selector.set_path(str(new_root))

        assert tab.commit_pending_settings_for_mutation() is False
        expected_root = new_root if persisted else old_root
        assert tab.config.dicts_root == expected_root
        assert tab.dictionary_panel.get_dicts_root() == new_root
        assert tab.dictionary_panel._dicts_root == expected_root

        tab.dictionary_panel._build_view()
        tab.dictionary_panel.refresh_registry()
        qtbot.waitUntil(lambda: len(scan_roots) == 2, timeout=3000)
        assert scan_roots == [expected_root, expected_root]

        def probe_import(_zip_path: Path, dest_root: Path, **_kwargs):
            import_roots.append(dest_root)
            raise RuntimeError("import probe")

        # Add builds its worker through for_dictionary_file (Yomitan, StarDict or CSV/TSV).
        monkeypatch.setattr(ImportWorker, "for_dictionary_file", staticmethod(probe_import))
        # Add is a batch now: a worker that cannot even be constructed is that
        # item's failure, reported as a banner, not an exception out of the slot.
        issues: list[tuple[str, str]] = []
        monkeypatch.setattr(
            tab._dict_import_flow,
            "_report_import_issue",
            lambda summary, details="": issues.append((summary, details)),
        )
        tab._dict_import_flow._add_dict_picked("trace", 0.0, [str(tmp_path / "dict.zip")])
        # The batch runner defers each job through QTimer.singleShot(0, …).
        qtbot.waitUntil(lambda: bool(issues), timeout=3000)
        assert import_roots == [expected_root]
        assert "import probe" in issues[0][1]

        entry = ChainEntry(kind="indexed", dict_id="test-dict")
        assert tab.dictionary_panel._entry_disk_dir(entry) == expected_root / "test-dict"

    def test_zoom_commit_preserves_pending_panel_edit(self, tab):
        tab.config_changed.connect(tab.update_config)
        tab.anki_panel.anki_tags_input.setText("pending-tag")

        tab._on_zoom_changed(1.25)

        assert tab.anki_panel.get_anki_tags() == "pending-tag"
        assert tab.config.ui_zoom == 1.25
        assert tab.config.anki_tags != "pending-tag"
        assert tab._settings_dirty is True


class TestPerFieldValidation:
    def test_invalid_regex_keeps_last_good_and_commits_rest(self, tab, test_config, no_modals):
        received: list[AnkiMinerConfig] = []
        tab.config_changed.connect(received.append)
        tab.sentences_panel.use_subtitle_regex_checkbox.setChecked(True)
        tab.sentences_panel.subtitle_regex_edit.setText("[")
        tab.anki_panel.set_deck_name("StillSaves")

        tab.commit_settings()

        assert len(received) == 1
        committed = received[0]
        assert committed.anki_deck_name == "StillSaves"
        assert committed.subtitle_regex_filter == test_config.subtitle_regex_filter
        assert committed.use_subtitle_regex_filter == test_config.use_subtitle_regex_filter
        assert "⚠" in tab.save_status_label.text()

    def test_invalid_regex_is_rejected_when_filter_is_disabled(self, tab, test_config, no_modals):
        received: list[AnkiMinerConfig] = []
        tab.config_changed.connect(received.append)
        tab.sentences_panel.set_subtitle_regex_filter("(")
        tab.sentences_panel.set_subtitle_regex_replacement("NEW")
        tab.sentences_panel.set_use_subtitle_regex_filter(False)

        tab.commit_settings()

        assert len(received) == 1
        committed = received[0]
        assert committed.subtitle_regex_filter == test_config.subtitle_regex_filter
        assert committed.subtitle_regex_replacement == test_config.subtitle_regex_replacement
        assert committed.use_subtitle_regex_filter == test_config.use_subtitle_regex_filter
        assert "⚠" in tab.save_status_label.text()

    @pytest.mark.parametrize(
        ("pattern", "replacement"),
        [
            ("(", ""),
            (r"(a+)+$", ""),
            (r"^(a|aa)+$", ""),
            ("a" * 513, ""),
            ("a", "x" * 513),
            (r"(a)", r"\2"),
        ],
        ids=(
            "invalid",
            "catastrophic",
            "overlapping-alternation",
            "long-pattern",
            "long-replacement",
            "bad-backreference",
        ),
    )
    def test_invalid_or_catastrophic_regex_filter_rejected_at_commit(
        self, tab, test_config, no_modals, pattern, replacement
    ):
        received: list[AnkiMinerConfig] = []
        tab.config_changed.connect(received.append)
        tab.sentences_panel.set_subtitle_regex_filter(pattern)
        tab.sentences_panel.set_subtitle_regex_replacement(replacement)
        tab.sentences_panel.set_use_subtitle_regex_filter(True)

        tab.commit_settings()

        assert len(received) == 1
        committed = received[0]
        assert committed.subtitle_regex_filter == test_config.subtitle_regex_filter
        assert committed.subtitle_regex_replacement == test_config.subtitle_regex_replacement
        assert committed.use_subtitle_regex_filter == test_config.use_subtitle_regex_filter
        assert "⚠" in tab.save_status_label.text()

    def test_warning_is_sticky_until_next_valid_commit(self, tab, no_modals, qtbot):
        tab.sentences_panel.use_subtitle_regex_checkbox.setChecked(True)
        tab.sentences_panel.subtitle_regex_edit.setText("[")
        tab.commit_settings()
        assert "⚠" in tab.save_status_label.text()
        assert not tab._save_status_timer.isActive()

        tab.sentences_panel.subtitle_regex_edit.setText(r"\d+")
        tab.commit_settings()
        assert "✓" in tab.save_status_label.text()

    def test_valid_commit_flashes_saved(self, tab, no_modals):
        tab.anki_panel.set_deck_name("FlashDeck")
        tab.commit_settings()
        assert "✓" in tab.save_status_label.text()

    def test_invalid_dicts_root_keeps_last_good_and_commits_rest(self, tab, test_config, no_modals):
        received: list[AnkiMinerConfig] = []
        tab.config_changed.connect(received.append)
        tab.dictionary_panel.dicts_root_selector.set_path("/nonexistent/nowhere")
        tab.anki_panel.set_deck_name("RootDeck")

        tab.commit_settings()

        assert len(received) == 1
        assert received[0].anki_deck_name == "RootDeck"
        assert received[0].dicts_root == test_config.dicts_root
        assert "⚠" in tab.save_status_label.text()

    def test_missing_cookies_file_keeps_last_good_and_commits_rest(self, tab, test_config, no_modals):
        received: list[AnkiMinerConfig] = []
        tab.config_changed.connect(received.append)
        tab.youtube_panel.set_cookies_file(Path("/nonexistent/cookies.txt"))
        tab.anki_panel.set_deck_name("CookieDeck")

        tab.commit_settings()

        assert len(received) == 1
        assert received[0].anki_deck_name == "CookieDeck"
        assert received[0].youtube_cookies_file == test_config.youtube_cookies_file
        assert "⚠" in tab.save_status_label.text()

    def test_valid_dicts_root_change_commits_and_syncs_panel(self, tab, tmp_path, no_modals):
        received: list[AnkiMinerConfig] = []
        tab.config_changed.connect(received.append)
        new_root = tmp_path / "new_dicts"
        new_root.mkdir()
        tab.dictionary_panel.dicts_root_selector.set_path(str(new_root))

        tab.commit_settings()

        assert received[-1].dicts_root == new_root


class TestFlushAndShutdown:
    def test_flush_commits_pending_edit_exactly_once(self, tab, no_modals):
        received: list[AnkiMinerConfig] = []
        tab.config_changed.connect(received.append)
        tab.anki_panel.set_deck_name("Flushed")
        assert tab._debounce_timer.isActive()

        tab.flush_pending_settings()

        assert len(received) == 1
        assert received[0].anki_deck_name == "Flushed"
        assert not tab._debounce_timer.isActive()

        tab.flush_pending_settings()
        assert len(received) == 1

    def test_shutdown_stops_armed_timer(self, tab):
        tab.anki_panel.set_deck_name("Pending")
        assert tab._debounce_timer.isActive()
        tab.shutdown()
        assert not tab._debounce_timer.isActive()


def _build_tab(config: AnkiMinerConfig, qtbot, commit) -> SettingsTab:
    """A SettingsTab committing through ``commit``, wired as app.main wires it."""
    widget = SettingsTab(config, commit_config=commit)
    qtbot.addWidget(widget)
    widget.config_changed.connect(commit)
    return widget


def _teardown_tab(widget: SettingsTab, qtbot) -> None:
    widget.shutdown()
    for w in widget.iter_close_workers():
        if w is not None:
            w.wait(3000)
    qtbot.wait(10)
    with contextlib.suppress(RuntimeError):
        widget.deleteLater()


def test_debounced_save_failure_stays_dirty_and_retries(test_config, qtbot, tmp_path):
    """S2-001: a failed debounced save is not shown as saved and is re-tried."""
    attempts: list[AnkiMinerConfig] = []
    widget: SettingsTab | None = None

    def failing_commit(config: AnkiMinerConfig) -> None:
        attempts.append(config)
        assert widget is not None
        # The retry re-arms with this interval, so the test sees one attempt.
        widget._debounce_timer.setInterval(60_000)
        raise ConfigCommitError(ConfigCommitResult.pre_save_failure(OSError(28, "No space left on device")))

    widget = _build_tab(test_config, qtbot, failing_commit)
    try:
        widget._debounce_timer.setInterval(60_000)
        widget.anki_panel.set_deck_name("Unsaved")
        new_root = tmp_path / "new_dicts"
        new_root.mkdir()
        widget.dictionary_panel.dicts_root_selector.set_path(str(new_root))
        widget._debounce_timer.setInterval(0)
        widget._debounce_timer.start()

        qtbot.waitUntil(lambda: bool(attempts), timeout=3000)

        assert attempts[-1].anki_deck_name == "Unsaved"
        assert widget.save_status_label.text() != "✓ Saved"
        assert widget._settings_dirty is True
        assert widget._debounce_timer.isActive()
        assert widget.dictionary_panel._dicts_root == test_config.dicts_root
    finally:
        _teardown_tab(widget, qtbot)


def test_a_failing_autosave_streak_is_shown_and_logged_once_until_a_save_succeeds(test_config, qtbot, caplog):
    """A save that keeps failing shows one issue and one log line, both gone after a good save."""
    failing = [True]
    widget: SettingsTab | None = None

    def commit(config: AnkiMinerConfig) -> None:
        assert widget is not None
        widget._debounce_timer.setInterval(60_000)
        if failing[0]:
            raise ConfigCommitError(ConfigCommitResult.pre_save_failure(PermissionError(13, "Permission denied")))

    widget = _build_tab(test_config, qtbot, commit)
    try:
        widget._debounce_timer.setInterval(60_000)
        widget.anki_panel.set_deck_name("Unsaved")
        with caplog.at_level(logging.WARNING, logger="anki_miner.gui.widgets.settings_tab"):
            for _ in range(3):
                widget._on_debounce_timeout()
        failures = [r for r in caplog.records if r.getMessage().startswith("Settings auto-save failed")]
        assert len(failures) == 1
        issue = widget.issue_banner().current_issue()
        assert issue is not None and "Permission denied" in issue.details
        assert widget.save_status_label.text() != "✓ Saved"
        assert widget._settings_dirty is True
        assert widget._debounce_timer.isActive()

        failing[0] = False
        widget._on_debounce_timeout()

        assert widget.issue_banner().current_issue() is None
        assert widget.save_status_label.text() == "✓ Saved"
        assert widget._settings_dirty is False
    finally:
        _teardown_tab(widget, qtbot)


def test_close_flush_during_chain_mutation_saves_other_edits(test_config, qtbot, tmp_path):
    """S2-002: the close flush persists edits made while a panel mutation runs."""
    committed: list[AnkiMinerConfig] = []
    widget = _build_tab(test_config, qtbot, committed.append)
    try:
        widget._debounce_timer.setInterval(60_000)
        token = widget.dictionary_panel.hold_mutation("resource-download")
        widget.anki_panel.set_deck_name("EditedDuringDownload")
        new_root = tmp_path / "new_dicts"
        new_root.mkdir()
        widget.dictionary_panel.dicts_root_selector.set_path(str(new_root))

        widget.flush_pending_settings()
        widget.shutdown()

        assert committed, "close flush committed nothing"
        saved = committed[-1]
        assert saved.anki_deck_name == "EditedDuringDownload"
        assert saved.dicts_root == test_config.dicts_root
        assert saved.dictionary_chain == test_config.dictionary_chain
        assert saved.frequency_chain == test_config.frequency_chain
        assert saved.expression_audio_chain == test_config.expression_audio_chain
        assert saved.pitch_chain == test_config.pitch_chain
        widget.dictionary_panel.release(token)
    finally:
        _teardown_tab(widget, qtbot)


class TestCommitRetainsSaveSemantics:
    def test_reenabling_update_checks_clears_skipped_version(self, tab, test_config, no_modals):
        tab.update_config(replace(test_config, check_for_updates=False, skipped_update_version="9.9.9"))
        received: list[AnkiMinerConfig] = []
        tab.config_changed.connect(received.append)
        tab.ui_panel.check_for_updates_checkbox.setChecked(True)
        tab.commit_settings()
        assert received[-1].check_for_updates is True
        assert received[-1].skipped_update_version == ""

    def test_loaded_app_section_values_survive_an_unrelated_commit(self, tab, test_config, no_modals):
        """Regression net for a silently-deleted UISettingsPanel.load_from_config.

        Without that load, the checkbox would keep the value it showed before
        the reload and win an unrelated commit, clobbering the user's saved
        check_for_updates=False — with the suite otherwise green, since
        nothing else exercises this load path end to end.
        """
        tab.update_config(replace(test_config, check_for_updates=False))
        received: list[AnkiMinerConfig] = []
        tab.config_changed.connect(received.append)

        tab.commit_settings()

        assert received[-1].check_for_updates is False


class TestManualControlsRemoved:
    """Auto-save replaces the Save button; the destructive Reset button dies
    with it. Neither widget nor their Ctrl+S/Ctrl+R shortcuts may remain."""

    def test_save_and_reset_buttons_gone(self, tab):
        assert not hasattr(tab, "save_button")
        assert not hasattr(tab, "reset_button")

    def test_ctrl_s_and_ctrl_r_shortcuts_gone(self, tab):
        from PyQt6.QtGui import QShortcut

        sequences = {s.key().toString() for s in tab.findChildren(QShortcut)}
        assert "Ctrl+S" not in sequences
        assert "Ctrl+R" not in sequences


def test_clicking_a_partial_names_box_arms_the_autosave(tab, test_config):
    """Partly checked -> checked emits no toggled(), so checkStateChanged must arm it (D15 item 2)."""
    tab.update_config(replace(test_config, excluded_wordsets=("surnames",)))
    tab._settings_dirty = False
    tab.filtering_panel.names_checkbox.click()
    assert tab._settings_dirty


def test_clicking_a_partial_cleanup_box_arms_the_autosave(tab, test_config):
    """Partly checked -> checked emits no toggled(); the pieces the click adds reach textChanged."""
    from PyQt6.QtCore import Qt  # noqa: PLC0415

    tab.update_config(replace(test_config, use_subtitle_regex_filter=True, subtitle_regex_filter=r"\(x\)"))
    box = tab.sentences_panel.use_subtitle_regex_checkbox
    assert box.checkState() == Qt.CheckState.PartiallyChecked
    tab._debounce_timer.stop()
    tab._settings_dirty = False

    box.click()

    assert tab._settings_dirty
    assert tab._debounce_timer.isActive()


def test_a_hand_set_worker_count_survives_a_commit(tab, test_config, no_modals):
    """D15 item 5: nothing on screen writes max_parallel_workers any more.

    The value changes after the panels loaded it, so a control that wrote back
    what it loaded (11) would overwrite the 7 and fail here.
    """
    tab.update_config(replace(test_config, max_parallel_workers=11))
    tab.config = replace(tab.config, max_parallel_workers=7)
    received: list[AnkiMinerConfig] = []
    tab.config_changed.connect(received.append)
    tab.anki_panel.anki_tags_input.setText("t")
    tab.commit_settings()
    assert received[-1].max_parallel_workers == 7


class TestAutoUpdateDictionaries:
    def test_checkbox_arms_debounce(self, tab):
        box = tab.dictionary_panel.auto_update_checkbox
        box.setChecked(not box.isChecked())
        assert tab._debounce_timer.isActive()

    def test_turning_it_off_is_saved(self, tab, test_config, no_modals):
        tab.update_config(replace(test_config, auto_update_dictionaries=True))
        received: list[AnkiMinerConfig] = []
        tab.config_changed.connect(received.append)
        tab.dictionary_panel.auto_update_checkbox.setChecked(False)
        assert "auto_update_dictionaries" in tab._pending_field_names()
        tab.commit_settings()
        assert received[-1].auto_update_dictionaries is False

    def test_a_reload_shows_the_saved_value(self, tab, test_config):
        tab.update_config(replace(test_config, auto_update_dictionaries=False))
        assert tab.dictionary_panel.auto_update_checkbox.isChecked() is False


def test_a_frequency_source_change_updates_the_ignored_range_warning(test_config, qtbot):
    """Word Filters stops saying the range is ignored once the list it asks for is added."""
    widget: SettingsTab | None = None

    def commit(config: AnkiMinerConfig) -> None:
        assert widget is not None
        widget.update_config(config)

    widget = _build_tab(replace(test_config, max_frequency_rank=10000, frequency_chain=()), qtbot, commit)
    try:
        warning = widget.filtering_panel.max_frequency_warning
        assert not warning.isHidden()

        widget._persist_frequency_chain_change((FreqEntry(source_id="jpdb", enabled=True),))
        assert warning.isHidden()

        assert widget._commit_frequency_removal(()).persisted
        assert not warning.isHidden()
    finally:
        _teardown_tab(widget, qtbot)


def test_close_flush_saves_a_rank_typed_without_leaving_the_box(test_config, qtbot):
    """The rank boxes report a typed number only on Enter or focus-out, which a close never sends."""
    committed: list[AnkiMinerConfig] = []
    widget = _build_tab(replace(test_config, max_frequency_rank=0), qtbot, committed.append)
    try:
        widget._debounce_timer.setInterval(60_000)
        editor = widget.filtering_panel.max_frequency_spinbox.lineEdit()
        editor.selectAll()
        QTest.keyClicks(editor, "10000")
        # The debounce passed while the caret was still in the box.
        widget._on_debounce_timeout()

        widget.flush_pending_settings()

        assert committed[-1].max_frequency_rank == 10000
    finally:
        _teardown_tab(widget, qtbot)
