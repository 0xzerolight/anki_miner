"""Settings and Utilities are built the first time they are needed (perf R4-05).

The window composes with a placeholder at each of the two indexes and swaps the
real tab in on first use. These tests pin that nothing changes but the moment of
construction: the tab row, every way into each tab, the routes, and the pushes
the window makes before the tab exists.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QWidget

from anki_miner.gui.capabilities import CapabilityTarget
from anki_miner.gui.utils import session_state
from anki_miner.gui.widgets.lazy_tab import LazyTabPlaceholder
from anki_miner.gui.widgets.subtitles_tab import SubtitlesTab

TITLES = ["Video", "Audiobooks", "Reading", "Analytics", "Utilities", "Settings"]


@pytest.fixture
def lazy_window(patch_heavy_init, test_config, qtbot):
    """The production composition, with nothing built on first open yet."""
    patch_heavy_init(test_config)
    from anki_miner.gui.app import compose_main_window

    window = compose_main_window(test_config).window
    qtbot.addWidget(window)
    yield window
    window.deleteLater()


def _titles(window) -> list[str]:
    return [window.tabs.tabText(i) for i in range(window.tabs.count())]


def _utilities_index(window) -> int:
    return TITLES.index("Utilities")


class TestComposition:
    def test_utilities_is_not_built_and_the_tab_row_is_unchanged(self, lazy_window):
        assert lazy_window.findChild(SubtitlesTab) is None
        assert _titles(lazy_window) == TITLES
        placeholder = lazy_window.tabs.widget(_utilities_index(lazy_window))
        assert isinstance(placeholder, LazyTabPlaceholder)
        assert placeholder.main_tab_key == "subtitles"

    def test_the_placeholder_answers_no_duck_typed_lookup(self, lazy_window):
        placeholder = lazy_window.tabs.widget(_utilities_index(lazy_window))
        for name in (
            "update_config",
            "iter_close_workers",
            "worker_thread",
            "shutdown",
            "release_dictionary_resources",
            "set_content_style",
            "QUEUE_STATE_KEY",
            "run_options_changed",
            "anki_panel",
            "open_ui_subtab",
        ):
            assert getattr(placeholder, name, None) is None, name

    def test_the_mining_marker_ids_equal_a_fully_built_window(self, lazy_window):
        from anki_miner.gui.widgets._mining_tab_base import MiningTabBase

        before = set(lazy_window.mining_marker.task_ids)
        for key in ("subtitles", "settings"):
            lazy_window.ensure_tab(key)
        discovered = {
            w.TASK_ID for w in lazy_window.findChildren(QWidget) if isinstance(w, MiningTabBase) and w.TASK_ID
        }
        assert before == discovered


class TestBuildingUtilities:
    def test_selecting_builds_it_once_at_the_same_index_and_keeps_it_current(self, lazy_window):
        index = _utilities_index(lazy_window)
        lazy_window.tabs.setCurrentIndex(index)

        built = lazy_window.tabs.widget(index)
        assert isinstance(built, SubtitlesTab)
        assert lazy_window.tabs.currentIndex() == index
        assert lazy_window.tabs.currentWidget() is built
        assert _titles(lazy_window) == TITLES
        assert lazy_window._current_main_tab_key() == "subtitles"

        lazy_window.tabs.setCurrentIndex(0)
        lazy_window.tabs.setCurrentIndex(index)
        assert lazy_window.findChildren(SubtitlesTab) == [built]

    def test_ensure_tab_builds_without_selecting_and_a_second_call_returns_the_same_tab(self, lazy_window):
        built = lazy_window.ensure_tab("subtitles")
        assert isinstance(built, SubtitlesTab)
        assert lazy_window.tabs.currentIndex() == 0
        assert lazy_window.ensure_tab("subtitles") is built
        assert lazy_window.findChildren(SubtitlesTab) == [built]

    def test_ensure_tab_on_an_unknown_key_is_none(self, lazy_window):
        assert lazy_window.ensure_tab("no-such-tab") is None
        assert lazy_window.findChild(SubtitlesTab) is None

    def test_the_built_tab_is_wired_like_an_eager_one(self, lazy_window):
        utilities = lazy_window.ensure_tab("subtitles")
        assert isinstance(utilities, SubtitlesTab)
        # Run options persist through the window, once each, also after a second ensure.
        lazy_window.ensure_tab("subtitles")
        screens = [w for w in utilities.findChildren(QWidget) if hasattr(w, "run_options_changed")]
        assert len(screens) >= 5
        for screen in screens:
            assert screen.receivers(screen.run_options_changed) == 1, type(screen).__name__
        # Its twelve screens publish to the window's registry.
        for name in (
            "generate_tab",
            "retime_tab",
            "condense_tab",
            "backfill_tab",
            "deck_filter_tab",
            "download_tab",
            "mokuro_tab",
            "booksync_tab",
            "readability_tab",
            "tracks_tab",
            "video_ocr_tab",
            "volume_tab",
        ):
            assert getattr(utilities, name)._task_registry is lazy_window.task_registry, name

    def test_config_refresh_reaches_the_built_tab(self, lazy_window):
        utilities = lazy_window.ensure_tab("subtitles")
        hidden = replace(lazy_window.config, hidden_utilities=("condense",))

        lazy_window.update_config(hidden)

        assert not utilities._inner_tabs.isTabVisible(utilities._subtab_index["condense"])

    def test_a_build_that_raises_leaves_the_placeholder_for_the_next_try(self, lazy_window, monkeypatch):
        from anki_miner.gui import app as app_module

        real_builder = app_module._build_utilities_tab

        def broken(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(app_module, "_build_utilities_tab", broken)
        with pytest.raises(RuntimeError, match="boom"):
            lazy_window.ensure_tab("subtitles")
        assert isinstance(lazy_window.tabs.widget(_utilities_index(lazy_window)), LazyTabPlaceholder)
        assert _titles(lazy_window) == TITLES

        monkeypatch.setattr(app_module, "_build_utilities_tab", real_builder)
        assert isinstance(lazy_window.ensure_tab("subtitles"), SubtitlesTab)


class TestEveryWayIn:
    def test_a_click_on_the_tab_bar_builds_it(self, lazy_window, qtbot):
        lazy_window.show()
        qtbot.waitExposed(lazy_window)
        bar = lazy_window.tabs.tabBar()
        index = _utilities_index(lazy_window)

        qtbot.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(index).center())

        assert isinstance(lazy_window.tabs.currentWidget(), SubtitlesTab)
        assert lazy_window.tabs.currentIndex() == index
        lazy_window.hide()

    def test_the_tab_shortcut_builds_it(self, lazy_window):
        lazy_window._tab_shortcuts["subtitles"].activated.emit()

        assert isinstance(lazy_window.tabs.currentWidget(), SubtitlesTab)

    def test_the_usage_guide_lands_on_the_tool(self, lazy_window):
        lazy_window.reveal_capability(CapabilityTarget("subtitles", "condense"))

        utilities = lazy_window.tabs.currentWidget()
        assert isinstance(utilities, SubtitlesTab)
        assert utilities.current_subtab_key() == "condense"

    def test_the_single_episode_retime_hand_off_lands_on_retime_with_the_pair(self, lazy_window, tmp_path):
        video, subs = tmp_path / "ep01.mkv", tmp_path / "ep01.srt"
        single = lazy_window.ensure_tab("video").single_tab

        single._hand_off_to_retime(video, subs)

        utilities = lazy_window.tabs.currentWidget()
        assert isinstance(utilities, SubtitlesTab)
        assert utilities.current_subtab_key() == "retime"
        assert Path(utilities.retime_tab.video_file_selector.get_path()) == video
        assert Path(utilities.retime_tab.subtitle_file_selector.get_path()) == subs

    def test_a_hidden_retime_still_gets_the_pair_as_it_did_when_built_at_start(self, lazy_window, tmp_path):
        lazy_window.config = replace(lazy_window.config, hidden_utilities=("retime",))
        video, subs = tmp_path / "ep01.mkv", tmp_path / "ep01.srt"

        lazy_window.ensure_tab("video").single_tab._hand_off_to_retime(video, subs)

        utilities = lazy_window.findChild(SubtitlesTab)
        assert utilities is not None
        assert Path(utilities.retime_tab.subtitle_file_selector.get_path()) == subs
        assert lazy_window._current_main_tab_key() == "settings"


class TestRoutes:
    def test_a_stored_sub_tab_is_applied_when_built(self, lazy_window):
        session_state.save_route("video", {"subtitles": "retime"})
        lazy_window.restore_session_state()
        assert lazy_window.findChild(SubtitlesTab) is None

        lazy_window._switch_to_main_tab("subtitles")

        utilities = lazy_window.tabs.currentWidget()
        assert isinstance(utilities, SubtitlesTab)
        assert utilities.current_subtab_key() == "retime"

    def test_a_route_never_opened_is_saved_unchanged(self, lazy_window):
        session_state.save_route("video", {"subtitles": "tracks"})
        lazy_window.restore_session_state()

        assert lazy_window._current_subtab_keys()["subtitles"] == "tracks"
        assert lazy_window.findChild(SubtitlesTab) is None

    def test_a_session_that_ended_on_utilities_reopens_built_there(self, lazy_window):
        session_state.save_route("subtitles", {"subtitles": "condense"})

        lazy_window.restore_session_state()

        utilities = lazy_window.tabs.currentWidget()
        assert isinstance(utilities, SubtitlesTab)
        assert utilities.current_subtab_key() == "condense"
        assert lazy_window._current_main_tab_key() == "subtitles"

    def test_closing_with_it_unbuilt_saves_the_route_and_builds_nothing(self, lazy_window, monkeypatch):
        session_state.save_route("video", {"subtitles": "readability"})
        lazy_window.restore_session_state()
        saved: list[tuple[object, dict]] = []
        monkeypatch.setattr(session_state, "save_route", lambda main, subs: saved.append((main, subs)))

        lazy_window.close()

        assert saved and saved[0][1]["subtitles"] == "readability"
        assert lazy_window.findChild(SubtitlesTab) is None


class TestSwap:
    """The insert-after swap (``MainWindow._materialize``) on a bare window."""

    class _Page(QWidget):
        def __init__(self, name: str, events: list[str]) -> None:
            super().__init__()
            self.name = name
            self._events = events

        def showEvent(self, event):  # noqa: N802 - Qt override
            self._events.append(f"show {self.name}")
            super().showEvent(event)

        def hideEvent(self, event):  # noqa: N802 - Qt override
            self._events.append(f"hide {self.name}")
            super().hideEvent(event)

    @pytest.fixture
    def bare(self, patch_heavy_init, test_config, qtbot):
        patch_heavy_init(test_config)
        from anki_miner.gui.main_window import MainWindow

        window = MainWindow(test_config)
        qtbot.addWidget(window)
        events: list[str] = []
        builds: list[str] = []
        window.tabs.addTab(self._Page("video", events), "Video")

        def make(name: str):
            def build() -> QWidget:
                builds.append(name)
                return self._Page(f"{name}-real", events)

            return build

        window.add_lazy_tab("subtitles", "Utilities", make("utilities"))
        window.add_lazy_tab("settings", "Settings", make("settings"))
        window.tabs.setTabToolTip(1, "tip")
        window.show()
        qtbot.waitExposed(window)
        events.clear()
        yield window, events, builds
        window.hide()

    def test_a_current_placeholder_delivers_only_hide_placeholder_show_real(self, bare):
        window, events, builds = bare
        window.tabs.setCurrentIndex(1)

        assert builds == ["utilities"]
        assert events == ["hide video", "show utilities-real"]
        assert window.tabs.currentWidget().name == "utilities-real"
        assert window.tabs.currentIndex() == 1
        assert window.tabs.tabToolTip(1) == "tip"
        assert window.tabs.count() == 3

    def test_building_a_tab_that_is_not_current_shows_and_hides_nothing(self, bare):
        window, events, builds = bare
        window.ensure_tab("subtitles")

        assert builds == ["utilities"]
        assert events == []
        assert window.tabs.currentIndex() == 0
        assert window.tabs.widget(1).name == "utilities-real"

    def test_building_left_of_the_current_tab_keeps_the_current_page(self, bare):
        window, events, _builds = bare
        window.tabs.setCurrentIndex(2)
        events.clear()

        window.ensure_tab("subtitles")

        assert events == []
        assert window.tabs.currentIndex() == 2
        assert window.tabs.currentWidget().name == "settings-real"

    def test_a_builder_that_asks_for_its_own_tab_builds_it_once(self, bare):
        window, _events, builds = bare
        placeholder = window.tabs.widget(1)
        inner = placeholder.build

        def reentrant() -> QWidget:
            window.ensure_tab("subtitles")
            window.tabs.setCurrentIndex(1)
            return inner()

        placeholder.build = reentrant
        window.ensure_tab("subtitles")

        assert builds == ["utilities"]
        assert window.tabs.widget(1).name == "utilities-real"
        assert window.tabs.count() == 3
        assert not window._materializing

    def test_the_pending_sub_tab_is_opened_before_the_tab_is_shown(self, bare):
        window, events, _builds = bare
        opened: list[str] = []

        class _Container(QWidget):
            def open_subtab(self, key: str) -> None:
                opened.append(f"{key} visible={self.isVisible()}")

        window.tabs.widget(1).build = _Container
        window.tabs.widget(1).open_subtab("retime")
        window.tabs.setCurrentIndex(1)

        assert opened == ["retime visible=False"]

    def test_the_underline_lands_under_the_built_tab(self, bare):
        window, _events, _builds = bare
        bar = window.tabs.tabBar()
        window.tabs.setCurrentIndex(1)

        assert bar.currentIndex() == 1
        assert bar._underline == bar.underline_target(1)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def _settings_index() -> int:
    return TITLES.index("Settings")


@pytest.fixture
def no_anki_fetch(monkeypatch):
    """Settings fetches deck / note-type lists on its first show; record instead of connecting."""
    from anki_miner.gui.controllers.anki_probe_controller import AnkiProbeController

    calls: list[str] = []
    monkeypatch.setattr(AnkiProbeController, "refresh_name_lists", lambda _self: calls.append("fetch"))
    return calls


class TestSettingsComposition:
    def test_neither_tab_is_built_at_start(self, lazy_window):
        from anki_miner.gui.widgets.settings_tab import SettingsTab

        assert lazy_window.findChild(SettingsTab) is None
        assert lazy_window.findChild(SubtitlesTab) is None
        placeholder = lazy_window.tabs.widget(_settings_index())
        assert isinstance(placeholder, LazyTabPlaceholder)
        assert lazy_window._settings_tab_index() == _settings_index()

    def test_tools_offers_resource_export_and_import_before_settings_exists(self, lazy_window):
        actions = lazy_window._tools_menu.actions()
        index = actions.index(lazy_window._download_resources_action)
        export_action, import_action = actions[index + 1 : index + 3]
        assert (export_action.text(), import_action.text()) == ("Export Resources…", "Import Resources…")
        assert "dictionaries, frequency and pitch lists" in export_action.toolTip()
        assert "Nothing you already have is replaced" in import_action.toolTip()

    def test_selecting_settings_builds_it_once_and_adopts_the_menu_actions(self, lazy_window):
        from anki_miner.gui.widgets.settings_tab import SettingsTab

        lazy_window.tabs.setCurrentIndex(_settings_index())

        settings = lazy_window.tabs.currentWidget()
        assert isinstance(settings, SettingsTab)
        assert lazy_window.tabs.currentIndex() == _settings_index()
        assert _titles(lazy_window) == TITLES
        actions = lazy_window._tools_menu.actions()
        index = actions.index(lazy_window._download_resources_action)
        assert actions[index + 1] is settings.export_resources_action
        assert actions[index + 2] is settings.import_resources_action
        lazy_window.tabs.setCurrentIndex(0)
        lazy_window.tabs.setCurrentIndex(_settings_index())
        assert lazy_window.findChildren(SettingsTab) == [settings]


class TestEveryWayIntoSettings:
    def test_the_open_settings_shortcut(self, lazy_window):
        from anki_miner.gui.widgets.settings_tab import SettingsTab

        lazy_window._settings_shortcut.activated.emit()

        assert isinstance(lazy_window.tabs.currentWidget(), SettingsTab)

    def test_a_fix_lands_on_its_setting(self, lazy_window):
        lazy_window.reveal_setting("youtube.ytdlp_update")

        settings = lazy_window.tabs.currentWidget()
        assert lazy_window._current_main_tab_key() == "settings"
        assert settings.current_subtab_key() == "youtube"

    def test_the_usage_guide_lands_on_a_settings_page(self, lazy_window):
        lazy_window.reveal_capability(CapabilityTarget("settings", "filtering"))

        assert lazy_window._current_main_tab_key() == "settings"
        assert lazy_window.tabs.currentWidget().current_subtab_key() == "filtering"

    def test_the_language_banner_lands_on_the_selector(self, lazy_window, monkeypatch):
        from anki_miner.gui.widgets.settings_tab import SettingsTab

        jumps: list[str] = []
        monkeypatch.setattr(SettingsTab, "jump_to_setting", lambda _self, stable_id: jumps.append(stable_id))

        lazy_window._open_mining_language_settings()

        assert isinstance(lazy_window.tabs.currentWidget(), SettingsTab)
        assert jumps == ["mining_language.mining_language_combo"]

    def test_the_theme_link_lands_on_appearance(self, lazy_window):
        lazy_window._open_theme_settings()

        assert lazy_window.tabs.currentWidget().current_subtab_key() == "ui"

    def test_the_profile_manager_gets_the_settings_actions(self, lazy_window, monkeypatch):
        from anki_miner.gui.widgets.dialogs import profile_manager_dialog as dialog_module
        from anki_miner.gui.widgets.settings_tab import SettingsTab

        opened: list[object] = []

        class _FakeDialog:
            def __init__(self, controller, on_profiles_changed, parent=None, *, settings_actions=None) -> None:
                opened.append(settings_actions)

            def exec(self) -> int:
                return 0

        monkeypatch.setattr(dialog_module, "ProfileManagerDialog", _FakeDialog)

        lazy_window._open_profile_manager()

        assert len(opened) == 1 and isinstance(opened[0], SettingsTab)
        assert lazy_window.tabs.currentIndex() == 0

    @pytest.mark.parametrize("action_index, method", [(1, "export_resources"), (2, "import_resources")])
    def test_tools_resources_before_settings_exists_builds_it_and_runs(
        self, lazy_window, monkeypatch, action_index, method
    ):
        from anki_miner.gui.widgets.settings_tab import SettingsTab

        ran: list[object] = []
        monkeypatch.setattr(SettingsTab, method, lambda self: ran.append(self))
        actions = lazy_window._tools_menu.actions()
        action = actions[actions.index(lazy_window._download_resources_action) + action_index]

        action.trigger()

        assert len(ran) == 1 and isinstance(ran[0], SettingsTab)
        assert lazy_window.findChild(SettingsTab) is ran[0]
        assert lazy_window.tabs.currentIndex() == 0


class TestSettingsRoutes:
    def test_the_stored_page_is_applied_on_build_and_saved_unchanged_when_never_opened(self, lazy_window):
        session_state.save_route("video", {"settings": "media"})
        lazy_window.restore_session_state()

        assert lazy_window._current_subtab_keys()["settings"] == "media"

        lazy_window._open_settings()
        assert lazy_window.tabs.currentWidget().current_subtab_key() == "media"

    def test_closing_with_both_unbuilt_saves_the_route_and_joins_nothing_of_theirs(self, lazy_window, monkeypatch):
        from anki_miner.gui.widgets.settings_tab import SettingsTab

        session_state.save_route("video", {"settings": "anki", "subtitles": "generate"})
        lazy_window.restore_session_state()
        saved: list[dict] = []
        monkeypatch.setattr(session_state, "save_route", lambda _main, subs: saved.append(subs))

        lazy_window.close()

        assert saved[0]["settings"] == "anki" and saved[0]["subtitles"] == "generate"
        assert lazy_window.findChild(SettingsTab) is None
        assert lazy_window.findChild(SubtitlesTab) is None


class TestSwapNeverShowsANeighbour:
    def test_selecting_utilities_next_to_a_built_unshown_settings(self, lazy_window, qtbot, monkeypatch, no_anki_fetch):
        from anki_miner.gui.widgets.settings_tab import SettingsTab

        shown: list[str] = []
        real_show = SettingsTab.showEvent

        def spy(self, event):
            shown.append("settings")
            real_show(self, event)

        monkeypatch.setattr(SettingsTab, "showEvent", spy)
        lazy_window.show()
        qtbot.waitExposed(lazy_window)
        settings = lazy_window.ensure_tab("settings")
        assert isinstance(settings, SettingsTab) and not settings.isVisible()

        lazy_window.tabs.setCurrentIndex(_utilities_index(lazy_window))
        qtbot.wait(10)

        assert isinstance(lazy_window.tabs.currentWidget(), SubtitlesTab)
        assert lazy_window.tabs.currentIndex() == _utilities_index(lazy_window)
        assert shown == []
        assert no_anki_fetch == []
        assert not settings.isVisible()
        lazy_window.hide()


class TestPushesBeforeTheBuild:
    """Status the window pushes into Settings before it exists is replayed in order."""

    @staticmethod
    def _push_sequence(window) -> None:
        from types import SimpleNamespace

        from anki_miner.models import ValidationIssue

        window._set_anki_connection_badge("connected")
        window._set_ytdlp_status_from_validation(
            SimpleNamespace(issues=[], tool_versions={"yt-dlp": "2026.08.19 [app-managed]"})
        )
        window.background_tasks.ytdlp_update_result.emit(SimpleNamespace(action="installed", message="Installed."))
        missing = ValidationIssue(component="yt-dlp", severity="WARNING", message="yt-dlp is missing.")
        window._set_ytdlp_status_from_validation(SimpleNamespace(issues=[missing], tool_versions={}))
        window._set_anki_connection_badge("disconnected")
        # A failure leaves the button as the last verdict set it.
        window.background_tasks.ytdlp_update_result.emit(SimpleNamespace(action="failed", message="No network."))

    @staticmethod
    def _panel_state(settings) -> tuple:
        badge = settings.anki_panel.connection_status
        youtube = settings.youtube_panel
        return (
            badge.text(),
            badge.toolTip(),
            dict(settings.anki_panel._status_parts),
            youtube.ytdlp_status_label.text(),
            youtube.ytdlp_status_label.toolTip(),
            youtube.update_ytdlp_button.text(),
        )

    def test_the_built_panels_show_what_an_eager_settings_would(
        self, lazy_window, patch_heavy_init, test_config, qtbot
    ):
        from anki_miner.gui.main_window import MainWindow
        from anki_miner.gui.widgets.settings_tab import SettingsTab

        # Reference: today's shape, a Settings that exists before the pushes.
        eager_window = MainWindow(test_config)
        qtbot.addWidget(eager_window)
        eager = SettingsTab(test_config)
        eager_window.tabs.addTab(eager, "Settings")
        eager_window.background_tasks.ytdlp_update_result.connect(eager.set_ytdlp_status_from_result)
        self._push_sequence(eager_window)

        self._push_sequence(lazy_window)
        built = lazy_window.ensure_tab("settings")

        assert self._panel_state(built) == self._panel_state(eager)
        # Not vacuous: the sequence moved the badge, the status line, the yt-dlp
        # line and its button (kept from the last verdict) off a fresh tab's.
        fresh = SettingsTab(test_config)
        qtbot.addWidget(fresh)
        badge_text, _tip, parts, line, _line_tip, button = self._panel_state(built)
        fresh_badge, _ftip, fresh_parts, fresh_line, _fline_tip, fresh_button = self._panel_state(fresh)
        assert (badge_text, line) == ("Not connected", "No network.")
        assert badge_text != fresh_badge and parts != fresh_parts and line != fresh_line and button != fresh_button
        assert lazy_window._settings_replay == []

    def test_pushes_after_the_build_go_straight_to_the_panels(self, lazy_window):
        settings = lazy_window.ensure_tab("settings")

        lazy_window._set_anki_connection_badge("connected")

        assert lazy_window._settings_replay == []
        assert settings.anki_panel.connection_status.text() == "Connected"


class TestValidationRouting:
    def test_answers_before_and_after_the_build_each_arrive_once(
        self, patch_heavy_init, test_config, qtbot, monkeypatch
    ):
        from types import SimpleNamespace

        from anki_miner.gui.app import compose_main_window
        from anki_miner.gui.main_window import MainWindow

        patch_heavy_init(test_config)
        delivered: list[object] = []
        monkeypatch.setattr(MainWindow, "_on_validation_finished", lambda _self, result: delivered.append(result))
        window = compose_main_window(test_config).window
        qtbot.addWidget(window)
        tasks = window.background_tasks
        url = window.get_config().ankiconnect_url

        def answer(result, endpoint=url):
            # What one finished ValidationWorkerThread emits through the controller.
            tasks.validation_result.emit(result)
            tasks.validation_result_for_endpoint.emit(endpoint, result)

        before, stale, after = SimpleNamespace(n=1), SimpleNamespace(n=2), SimpleNamespace(n=3)
        answer(before)
        answer(stale, "http://127.0.0.1:9")
        window.ensure_tab("settings")
        answer(after)
        answer(stale, "http://127.0.0.1:9")

        assert delivered == [before, after]


class TestMigrationAndDownloadLeases:
    def test_a_running_jmdict_migration_holds_the_built_panel_and_releases_on_finish(self, lazy_window, qtbot):
        from PyQt6.QtCore import QThread

        class _Busy(QThread):
            def isRunning(self) -> bool:  # noqa: N802 - Qt override
                return True

        tasks = lazy_window.background_tasks
        worker = _Busy()
        tasks.jmdict_migration_worker = worker

        settings = lazy_window.ensure_tab("settings")

        assert settings.dictionary_panel.has_active_mutation("jmdict-migration")
        tasks._finish_jmdict_migration(worker)
        assert not settings.dictionary_panel.has_active_mutation()
        assert tasks.jmdict_migration_worker is None

    def test_no_migration_means_no_token(self, lazy_window):
        settings = lazy_window.ensure_tab("settings")

        assert not settings.dictionary_panel.has_active_mutation()

    def test_a_lease_taken_at_the_migration_start_is_not_doubled(self, lazy_window):
        from PyQt6.QtCore import QThread

        class _Busy(QThread):
            def isRunning(self) -> bool:  # noqa: N802 - Qt override
                return True

        settings = lazy_window.ensure_tab("settings")
        tasks = lazy_window.background_tasks
        worker = _Busy()
        token = settings.dictionary_panel.hold_mutation("jmdict-migration")
        tasks.jmdict_migration_worker = worker
        tasks._jmdict_migration_lease = (worker, settings.dictionary_panel, token)

        tasks.set_dictionary_mutation_panel(settings.dictionary_panel)

        assert settings.dictionary_panel._mutation_counts["jmdict-migration"] == 1
        tasks._finish_jmdict_migration(worker)
        assert not settings.dictionary_panel.has_active_mutation()

    @pytest.fixture
    def started_download(self, lazy_window, monkeypatch):
        """Tools -> Download Recommended Resources, with the session faked past its lease."""
        from types import SimpleNamespace

        from anki_miner.gui.widgets.dialogs import resource_download_dialog

        leases: list[object] = []

        def fake_start(_parent, _config, *, acquire_mutation, **_kwargs):
            leases.append(acquire_mutation())
            return SimpleNamespace(task_id="resources.download", window=None)

        monkeypatch.setattr(resource_download_dialog, "start_resource_download", fake_start)
        lazy_window._download_recommended_resources()
        assert len(leases) == 1 and leases[0] is not None
        return leases[0]

    def test_a_download_started_unbuilt_builds_settings_unshown_and_holds_its_token(
        self, lazy_window, started_download, monkeypatch
    ):
        from anki_miner.gui.controllers import language_switch
        from anki_miner.gui.controllers.profile_controller import ProfileController
        from anki_miner.gui.utils.profile_store import ProfileStore
        from anki_miner.gui.widgets.settings_tab import SettingsTab

        settings = lazy_window.findChild(SettingsTab)
        assert settings is not None and not settings.isVisible()
        assert lazy_window.tabs.currentIndex() == 0
        assert settings.dictionary_panel.has_active_mutation("resource-download")

        monkeypatch.setattr(language_switch, "offer_first_visit_setup", lambda *a, **k: None)
        assert lazy_window.request_mining_language("de") is False
        assert lazy_window.issue_banner().current_issue().summary == "Settings are busy. Nothing was switched."
        assert lazy_window.config.language == "ja"

        ProfileStore.write_profile("b", replace(lazy_window.config, anki_deck_name="Deck B"), name="B")
        result = lazy_window.profile_controller.switch_to("b")
        assert result.switched is False
        assert result.reason == ProfileController._busy()

        _config, release = started_download
        release()
        assert not settings.dictionary_panel.has_active_mutation()

    def test_settings_opened_mid_download_is_locked_until_the_release(
        self, lazy_window, started_download, no_anki_fetch
    ):
        lazy_window._open_settings()
        panel = lazy_window.tabs.currentWidget().dictionary_panel

        assert panel.has_active_mutation()
        assert not panel._add_btn.isEnabled()

        _config, release = started_download
        release()
        assert not panel.has_active_mutation()
        assert panel._add_btn.isEnabled()


class TestSwitchesWithBothUnbuilt:
    """The mutation guard builds Settings, unshown, so its token is held as it always was."""

    def test_a_language_switch_lands_and_both_tabs_show_it(self, lazy_window, monkeypatch):
        from anki_miner.gui.controllers import language_switch

        monkeypatch.setattr(language_switch, "offer_first_visit_setup", lambda *a, **k: None)

        assert lazy_window.request_mining_language("de") is True

        assert lazy_window.config.language == "de"
        assert lazy_window.tabs.currentIndex() == 0
        settings = lazy_window.ensure_tab("settings")
        assert not settings.isVisible()
        assert settings.mining_language_panel.mining_language_combo.currentData() == "de"
        assert not settings.dictionary_panel.has_active_mutation()
        utilities = lazy_window.ensure_tab("subtitles")
        assert utilities.config.language == "de"

    def test_a_profile_switch_lands_and_settings_shows_it(self, lazy_window):
        from anki_miner.gui.utils.profile_store import ProfileStore

        ProfileStore.write_profile("b", replace(lazy_window.config, anki_deck_name="Deck B"), name="B")

        result = lazy_window.profile_controller.switch_to("b")

        assert result.switched is True
        assert lazy_window.tabs.currentIndex() == 0
        settings = lazy_window.ensure_tab("settings")
        assert settings.anki_panel.get_deck_name() == "Deck B"

    def test_a_ui_language_switch_still_shows_the_restart_note(self, lazy_window):
        """General's restart note compares against the language Qt runs with,
        captured when the panel is built: the guard builds it before the switch."""
        from anki_miner.gui.utils.profile_store import ProfileStore

        assert lazy_window.config.ui_language == "en"
        ProfileStore.write_profile("b", replace(lazy_window.config, ui_language="ja"), name="B")

        assert lazy_window.profile_controller.switch_to("b").switched is True

        ui_panel = lazy_window.ensure_tab("settings").ui_panel
        assert ui_panel.language_combo.currentData() == "ja"
        assert not ui_panel.language_restart_note.isHidden()

    def test_a_guard_holds_its_token_on_the_settings_it_builds(self, lazy_window):
        from anki_miner.gui.widgets.settings_tab import SettingsTab

        with lazy_window._dictionary_mutation_guard("setup-wizard") as ready:
            assert ready
            settings = lazy_window.findChild(SettingsTab)
            assert settings is not None and not settings.isVisible()
            assert settings.dictionary_panel.has_active_mutation("setup-wizard")
            # What a weekly dictionary update landing in the wizard's nested loop gets.
            assert lazy_window._acquire_resource_download_mutation() is None

        assert not settings.dictionary_panel.has_active_mutation()

    def test_a_refused_guard_builds_nothing(self, lazy_window, monkeypatch):
        from anki_miner.gui.widgets.settings_tab import SettingsTab

        monkeypatch.setattr(lazy_window.background_tasks, "prepare_dictionary_mutation", lambda: False)

        with lazy_window._dictionary_mutation_guard("setup-wizard") as ready:
            assert ready is False

        assert lazy_window.findChild(SettingsTab) is None
