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
        # Its eleven screens publish to the window's registry.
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
