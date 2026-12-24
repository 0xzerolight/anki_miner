"""Tests for SubtitlePlayerWidget (embedded libmpv backend).

CI has no libmpv, so the mpv boundary is mocked at the widget module's import
seam: ``{MODULE}.create_mpv_player`` returns a MagicMock player and
``{MODULE}.mpv_available`` is forced True. MpvVideoWidget needs no patching —
under QT_QPA_PLATFORM=offscreen an unshown QOpenGLWidget never initializes GL,
so ``attach(mock)`` only stores the handle. GUI-side behavior is driven by
calling the marshalling slots directly (``_on_time_pos`` etc.), exactly what
the queued signals would deliver.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from anki_miner.gui.widgets.subtitle_player_widget import SubtitlePlayerWidget
from anki_miner.languages.registry import audio_title_language

MODULE = "anki_miner.gui.widgets.subtitle_player_widget"


def _make_fake_player() -> MagicMock:
    player = MagicMock(name="mpv.MPV")
    player.pause = True
    player.track_list = []
    # mpv answers None for time-pos while idle, and current_seconds reads the
    # property directly — an attribute left as a MagicMock would be a number
    # the real core never returns.
    player.time_pos = None
    # event_callback is used as a decorator: player.event_callback("x")(fn)
    player.event_callback.return_value = lambda fn: fn
    return player


@pytest.fixture
def fake_mpv(monkeypatch):
    """Patch the widget module's mpv seam; yields the fake player instance.

    ``has_render_context`` is forced True so set_source's loadfile runs
    immediately (offscreen unshown widgets never create a real render
    context; the deferred-load path has dedicated tests in
    ``TestDeferredLoad``).
    """
    from anki_miner.gui.widgets.mpv_video_widget import MpvVideoWidget

    player = _make_fake_player()
    monkeypatch.setattr(MpvVideoWidget, "has_render_context", property(lambda self: True))
    with (
        patch(f"{MODULE}.mpv_available", return_value=True),
        patch(f"{MODULE}.create_mpv_player", return_value=player) as factory,
    ):
        yield {"player": player, "factory": factory}


@pytest.fixture
def fake_mpv_no_ctx():
    """Same seam WITHOUT a render context — the real first-load state:
    consumers call set_source in dialog __init__, before the widget is shown
    and any GL context exists."""
    player = _make_fake_player()
    with (
        patch(f"{MODULE}.mpv_available", return_value=True),
        patch(f"{MODULE}.create_mpv_player", return_value=player) as factory,
    ):
        yield {"player": player, "factory": factory}


def _widget(qtbot) -> SubtitlePlayerWidget:
    widget = SubtitlePlayerWidget()
    qtbot.addWidget(widget)
    return widget


VIDEO = Path("/tmp/fake_video.mkv")
ENTRIES = [(1.0, 2.5, "こんにちは"), (3.0, 4.0, "テスト")]

#: client.h MPV_END_FILE_REASON_ERROR, mirrored from the widget module.
_END_FILE_ERROR = 4


def _capture_event_callbacks(player: MagicMock) -> dict[str, object]:
    """Record the handler the widget registers per mpv event name."""
    handlers: dict[str, object] = {}

    def _decorator(name: str):
        def _wrap(fn):
            handlers[name] = fn
            return fn

        return _wrap

    player.event_callback.side_effect = _decorator
    return handlers


def _end_file_event(error: object) -> SimpleNamespace:
    return SimpleNamespace(data=SimpleNamespace(reason=_END_FILE_ERROR, error=error))


class TestInit:
    def test_no_player_until_set_source(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        assert widget.player is None
        assert widget.subtitle_entries == []
        fake_mpv["factory"].assert_not_called()

    def test_controls_exist(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        assert widget.play_button.text() == "Play"
        assert widget.position_slider.minimum() == 0
        # The strip is allocated from construction and empty, not hidden.
        assert widget.subtitle_strip.toPlainText() == ""
        assert not widget._backend_notice_label.isVisibleTo(widget)

    def test_play_button_fits_its_longer_translated_label(self, qtbot, fake_mpv):
        """Z.5 (UI audit 2026-09-29): the German curator's button read
        "iedergal": a flat 80px cut "Wiedergabe" off on both sides. It fits the
        wider of its two faces, so toggling does not move the steppers either.
        """
        from PyQt6.QtCore import QTranslator
        from PyQt6.QtWidgets import QApplication, QPushButton

        faces = {"Play": "Wiedergabe", "Pause": "Pausieren"}

        class _German(QTranslator):
            def translate(self, context, source, disambiguation=None, n=-1):  # noqa: N802
                return faces.get(source) if context == "SubtitlePlayerWidget" else None

        app = QApplication.instance()
        assert app is not None
        translator = _German()
        app.installTranslator(translator)
        try:
            widget = _widget(qtbot)
            probe = QPushButton()
            widest = 0
            for face in faces.values():
                probe.setText(face)
                widest = max(widest, probe.sizeHint().width())
            assert widget.play_button.minimumWidth() >= widest
        finally:
            app.removeTranslator(translator)


class TestSetSource:
    def test_creates_player_and_loads_file(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, 0.5, audio_track_override=1)
        fake_mpv["factory"].assert_called_once()
        fake_mpv["player"].loadfile.assert_called_once_with(str(VIDEO))
        assert widget.player is fake_mpv["player"]
        assert widget.subtitle_entries == ENTRIES
        assert widget._offset == 0.5
        assert widget._audio_track_override == 1

    def test_starts_paused(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        fake_mpv["player"].pause = False  # simulate leftover state
        widget.set_source(VIDEO, ENTRIES)
        assert fake_mpv["player"].pause is True

    def test_resource_reuses_single_instance(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        other = Path("/tmp/other.mkv")
        widget.set_source(other, [])
        fake_mpv["factory"].assert_called_once()  # ONE instance per widget lifetime
        assert fake_mpv["player"].loadfile.call_count == 2
        fake_mpv["player"].loadfile.assert_called_with(str(other))

    def test_resource_resets_transient_state(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_file_loaded()
        widget._at_eof = True
        widget.seek_seconds(5.0)
        widget.set_source(VIDEO, [])
        assert widget._file_loaded is False
        assert widget._pending_seek_ms is None
        assert widget._at_eof is False

    def test_registers_observers(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        observed = {call.args[0] for call in fake_mpv["player"].observe_property.call_args_list}
        assert {"time-pos", "duration", "pause", "eof-reached"} <= observed


class TestMpvUnavailable:
    def test_notice_shown_and_no_player(self, qtbot):
        with patch(f"{MODULE}.mpv_available", return_value=False):
            widget = _widget(qtbot)
            widget.set_source(VIDEO, ENTRIES, 0.25)
        assert widget.player is None
        assert widget._backend_notice_label.isVisibleTo(widget)
        assert "mpv" in widget._backend_notice_label.text()
        # The GL widget is not merely hidden — it is never constructed. Building
        # a QOpenGLWidget just to render a text notice over it is what made the
        # libmpv-absent path share the GL-abort blast radius.
        assert widget.video_widget is None
        assert not widget.video_surface_available
        # State for the overlay-driven consumers is still stored.
        assert widget.subtitle_entries == ENTRIES
        assert widget._offset == 0.25

    def test_controls_noop_without_player(self, qtbot):
        with patch(f"{MODULE}.mpv_available", return_value=False):
            widget = _widget(qtbot)
            widget.set_source(VIDEO, ENTRIES)
            widget.play()
            widget.pause()
            widget.stop()
            widget.toggle_play_pause()
            widget.seek_seconds(3.0)
            widget.set_offset(1.0)
        assert widget._offset == 1.0
        widget.release()  # must not raise


class TestBackendNoticeText:
    """The libmpv-unavailable notice is platform- and frozen-aware. A frozen
    Windows user (bundled libmpv-2.dll present but unloadable — the confirmed
    field bug) must NOT be told to `install libmpv2 / brew install mpv`: no such
    rescue exists on Windows. pip/dev on any OS, and frozen macOS/Linux (where
    the loader's system fall-through makes installing a system libmpv work),
    keep the original install advice."""

    def _notice(self, qtbot) -> str:
        with patch(f"{MODULE}.mpv_available", return_value=False):
            widget = _widget(qtbot)
            widget.set_source(VIDEO, ENTRIES)
        return widget._backend_notice_label.text()

    def test_frozen_windows_points_to_log_not_package_manager(self, qtbot, monkeypatch):
        monkeypatch.setattr(f"{MODULE}.frozen_state", lambda: (True, "C:\\meipass"))
        monkeypatch.setattr(sys, "platform", "win32")
        text = self._notice(qtbot)
        assert "anki_miner.log" in text
        assert "libmpv2" not in text  # the useless-on-Windows advice is gone
        assert "brew" not in text

    @pytest.mark.parametrize("platform", ["darwin", "linux"])
    def test_frozen_non_windows_keeps_install_advice(self, qtbot, monkeypatch, platform):
        monkeypatch.setattr(f"{MODULE}.frozen_state", lambda: (True, "/meipass"))
        monkeypatch.setattr(sys, "platform", platform)
        text = self._notice(qtbot)
        assert "libmpv2" in text
        assert "brew" in text

    def test_non_frozen_keeps_install_advice_even_on_windows(self, qtbot, monkeypatch):
        # A pip install on Windows genuinely can add a system libmpv.
        monkeypatch.setattr(f"{MODULE}.frozen_state", lambda: (False, None))
        monkeypatch.setattr(sys, "platform", "win32")
        text = self._notice(qtbot)
        assert "libmpv2" in text
        assert "brew" in text


class TestAudioTrackSelection:
    def _tracks(self):
        return [
            {"type": "video", "id": 1},
            {"type": "audio", "id": 1, "lang": "eng"},
            {"type": "audio", "id": 2, "lang": "jpn"},
        ]

    def test_override_maps_to_aid_plus_one(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, audio_track_override=1)
        fake_mpv["player"].track_list = self._tracks()
        widget._on_file_loaded()
        assert fake_mpv["player"].aid == 2

    def test_override_out_of_range_logs_and_leaves_default(self, qtbot, fake_mpv, caplog):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, audio_track_override=5)
        fake_mpv["player"].track_list = self._tracks()
        sentinel = object()
        fake_mpv["player"].aid = sentinel
        with caplog.at_level("WARNING"):
            widget._on_file_loaded()
        assert "out of range" in caplog.text
        assert fake_mpv["player"].aid is sentinel

    def test_jp_lang_fallback_sets_track_id(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)  # no override
        fake_mpv["player"].track_list = self._tracks()
        widget._on_file_loaded()
        assert fake_mpv["player"].aid == 2  # the jpn track's mpv id

    def test_tag_match_logs_the_matched_tag_not_japanese(self, qtbot, fake_mpv, caplog):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        fake_mpv["player"].track_list = self._tracks()
        with caplog.at_level("INFO", logger=MODULE):
            widget._on_file_loaded()
        assert "Selected audio track 1 (language: jpn) via mpv track metadata" in caplog.text
        assert "Selected Japanese" not in caplog.text

    def test_no_jp_anywhere_leaves_mpv_default(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        fake_mpv["player"].track_list = [
            {"type": "audio", "id": 1, "lang": "eng"},
            {"type": "audio", "id": 2, "lang": "ger"},
        ]
        sentinel = object()
        fake_mpv["player"].aid = sentinel
        widget._on_file_loaded()
        assert fake_mpv["player"].aid is sentinel


class TestAudioTrackTitleSelection:
    """The preview picks the track extraction picks: by tag, else an untagged track whose title names the language."""

    @staticmethod
    def _load(qtbot, fake_mpv, tracks: list[dict]) -> SubtitlePlayerWidget:
        widget = _widget(qtbot)
        widget.audio_track_titles = audio_title_language("ja")
        widget.set_source(VIDEO, ENTRIES)
        fake_mpv["player"].track_list = [{"type": "video", "id": 1}, *tracks]
        widget._on_file_loaded()
        return widget

    def test_untagged_remux_plays_the_japanese_titled_track(self, qtbot, fake_mpv, caplog):
        with caplog.at_level("INFO", logger=MODULE):
            self._load(
                qtbot,
                fake_mpv,
                [
                    {"type": "audio", "id": 1, "title": "English [Stereo]", "default": True},
                    {"type": "audio", "id": 2, "title": "Japanese [Stereo]", "default": False},
                ],
            )
        assert fake_mpv["player"].aid == 2
        assert "Selected audio track 1 (title: Japanese [Stereo]) via mpv track metadata" in caplog.text

    def test_language_tag_beats_title(self, qtbot, fake_mpv):
        self._load(
            qtbot,
            fake_mpv,
            [
                {"type": "audio", "id": 1, "title": "Japanese"},
                {"type": "audio", "id": 2, "lang": "jpn", "title": "Main"},
            ],
        )
        assert fake_mpv["player"].aid == 2

    def test_track_tagged_another_language_is_not_taken_by_title(self, qtbot, fake_mpv):
        fake_mpv["player"].aid = sentinel = object()
        self._load(
            qtbot,
            fake_mpv,
            [
                {"type": "audio", "id": 1, "lang": "eng", "title": "English"},
                {"type": "audio", "id": 2, "lang": "eng", "title": "Japanese commentary"},
            ],
        )
        assert fake_mpv["player"].aid is sentinel

    def test_override_still_wins_over_the_title(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.audio_track_titles = audio_title_language("ja")
        widget.set_source(VIDEO, ENTRIES, audio_track_override=0)
        fake_mpv["player"].track_list = [
            {"type": "audio", "id": 1, "title": "English"},
            {"type": "audio", "id": 2, "title": "Japanese"},
        ]
        widget._on_file_loaded()
        assert fake_mpv["player"].aid == 1


class TestSeek:
    def test_seek_before_file_loaded_is_queued(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.seek_seconds(12.5)
        fake_mpv["player"].command.assert_not_called()
        assert widget._pending_seek_ms == 12500

    def test_pending_seek_applied_once_on_file_loaded(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.seek_seconds(12.5)
        widget._on_file_loaded()
        fake_mpv["player"].command.assert_called_once_with("seek", 12.5, "absolute+exact")
        fake_mpv["player"].command.reset_mock()
        widget._on_file_loaded()  # a second file-loaded must not re-seek
        fake_mpv["player"].command.assert_not_called()

    def test_seek_after_loaded_is_immediate_and_exact(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_file_loaded()
        widget.seek_seconds(3.25)
        fake_mpv["player"].command.assert_called_once_with("seek", 3.25, "absolute+exact")

    def test_seek_clamps_negative(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_file_loaded()
        widget.seek_seconds(-4.0)
        fake_mpv["player"].command.assert_called_once_with("seek", 0.0, "absolute+exact")

    def test_slider_move_routes_through_seek(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_file_loaded()
        widget._on_slider_moved(1500)
        fake_mpv["player"].command.assert_called_once_with("seek", 1.5, "absolute+exact")


class TestPlayPauseStop:
    def test_play_unpauses(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.play()
        assert fake_mpv["player"].pause is False

    def test_play_at_eof_seeks_zero_first(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_file_loaded()
        widget._on_eof(True)
        widget.play()
        fake_mpv["player"].command.assert_called_once_with("seek", 0.0, "absolute+exact")
        assert fake_mpv["player"].pause is False

    def test_pause_sets_pause(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        fake_mpv["player"].pause = False
        widget.pause()
        assert fake_mpv["player"].pause is True

    def test_stop_pauses_at_zero_keeps_media(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_file_loaded()
        fake_mpv["player"].pause = False
        widget.stop()
        assert fake_mpv["player"].pause is True
        fake_mpv["player"].command.assert_called_once_with("seek", 0.0, "absolute+exact")
        fake_mpv["player"].stop.assert_not_called()  # mpv stop unloads; must not be used

    def test_toggle_both_directions(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        fake_mpv["player"].pause = True
        widget.toggle_play_pause()
        assert fake_mpv["player"].pause is False
        widget.toggle_play_pause()
        assert fake_mpv["player"].pause is True


class TestPlayRange:
    """Bounded clip preview — the word curator's audio clip strip drives this."""

    def _loaded(self, qtbot, fake_mpv) -> SubtitlePlayerWidget:
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_file_loaded()
        fake_mpv["player"].command.reset_mock()
        return widget

    def test_seeks_to_start_and_plays(self, qtbot, fake_mpv):
        widget = self._loaded(qtbot, fake_mpv)
        widget.play_range(4.0, 9.5)
        fake_mpv["player"].command.assert_called_once_with("seek", 4.0, "absolute+exact")
        assert fake_mpv["player"].pause is False
        assert widget._range_end == 9.5

    def test_pauses_at_the_end_once(self, qtbot, fake_mpv):
        widget = self._loaded(qtbot, fake_mpv)
        widget.play_range(4.0, 9.5)
        widget._on_time_pos(4.0)
        with qtbot.waitSignal(widget.range_finished, timeout=100):
            widget._on_time_pos(9.5)
        assert fake_mpv["player"].pause is True
        assert widget._range_end is None
        # A later tick must not re-pause: the range is spent, and the user may
        # have started playing again.
        fake_mpv["player"].pause = False
        widget._on_time_pos(12.0)
        assert fake_mpv["player"].pause is False

    def test_does_not_stop_before_the_end(self, qtbot, fake_mpv):
        widget = self._loaded(qtbot, fake_mpv)
        widget.play_range(4.0, 9.5)
        widget._on_time_pos(8.0)
        assert fake_mpv["player"].pause is False
        assert widget._range_end == 9.5

    def test_stale_tick_past_the_end_does_not_stop_the_clip(self, qtbot, fake_mpv):
        """mpv's seek is asynchronous: a tick from the pre-seek position, past
        the clip's end, can still arrive after play_range and must not stop it."""
        widget = self._loaded(qtbot, fake_mpv)
        finished = []
        widget.range_finished.connect(lambda: finished.append(True))
        fake_mpv["player"].pause = False  # playing past the clip's end
        widget.play_range(2.0, 4.0)

        widget._on_time_pos(10.5)
        assert fake_mpv["player"].pause is False
        assert finished == []
        assert widget._range_end == 4.0

        widget._on_time_pos(2.1)
        widget._on_time_pos(4.01)
        assert fake_mpv["player"].pause is True
        assert finished == [True]

    def test_eof_finishes_range_once(self, qtbot, fake_mpv):
        widget = self._loaded(qtbot, fake_mpv)
        finished = []
        widget.range_finished.connect(lambda: finished.append(True))
        widget.play_range(9.0, 10.5)
        widget._on_time_pos(10.0)
        widget._on_pause_changed(True)

        widget._on_eof(True)
        widget._on_eof(True)

        assert finished == [True]
        assert widget._range_end is None
        assert widget.play_button.text() == "Play"

    @pytest.mark.parametrize("action", ["play", "pause", "stop", "toggle_play_pause"])
    def test_transport_action_cancels_the_range(self, qtbot, fake_mpv, action):
        """A user taking over playback is never yanked to a stale boundary."""
        widget = self._loaded(qtbot, fake_mpv)
        widget.play_range(4.0, 9.5)

        with qtbot.waitSignal(widget.range_finished, timeout=100):
            getattr(widget, action)()

        assert widget._range_end is None
        fake_mpv["player"].pause = False
        widget._on_time_pos(9.5)
        assert fake_mpv["player"].pause is False

    def test_a_clip_played_at_eof_starts_at_the_clip(self, qtbot, fake_mpv):
        """The last line's clip ends at EOF; pressing it again must not rewind to 0:00."""
        widget = self._loaded(qtbot, fake_mpv)
        widget._on_eof(True)
        widget.play_range(4.0, 9.5)
        fake_mpv["player"].command.assert_called_once_with("seek", 4.0, "absolute+exact")
        assert fake_mpv["player"].pause is False

    def test_seek_elsewhere_cancels_the_range(self, qtbot, fake_mpv):
        widget = self._loaded(qtbot, fake_mpv)
        widget.play_range(4.0, 9.5)
        widget.seek_seconds(30.0)
        assert widget._range_end is None

    def test_cancel_is_idempotent_and_quiet(self, qtbot, fake_mpv):
        """No range in effect means no signal — consumers must not see a phantom stop."""
        widget = self._loaded(qtbot, fake_mpv)
        received = []
        widget.range_finished.connect(lambda: received.append(True))
        widget.cancel_range()
        widget.cancel_range()
        assert received == []

    def test_no_player_is_a_noop(self, qtbot, fake_mpv):
        widget = _widget(qtbot)  # set_source never called
        widget.play_range(1.0, 2.0)
        assert widget._range_end is None


class TestObserverSlots:
    def test_time_pos_none_is_ignored(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_time_pos(None)  # the NORMAL initial observer callback
        assert widget.time_label.text() == "00:00 / 00:00"

    def test_time_pos_updates_slider_label_subtitle(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_duration(60.0)
        widget._on_time_pos(1.5)
        assert widget.position_slider.value() == 1500
        assert widget.time_label.text() == "00:01 / 01:00"
        assert widget.subtitle_strip.toPlainText() == "こんにちは"

    def test_time_pos_respects_scrub_guard(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_duration(60.0)
        with patch.object(type(widget.position_slider), "isSliderDown", return_value=True):
            widget._on_time_pos(2.0)
        assert widget.position_slider.value() == 0  # not yanked mid-drag

    def test_duration_none_is_ignored(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_duration(None)  # initial observer callback before load
        assert widget.position_slider.maximum() == 0

    def test_duration_sets_range(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_duration(90.5)
        assert widget.position_slider.maximum() == 90500

    def test_pause_observer_drives_button_label(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_pause_changed(False)
        assert widget.play_button.text() == "Pause"
        widget._on_pause_changed(True)  # includes keep-open auto-pause at EOF
        assert widget.play_button.text() == "Play"
        widget._on_pause_changed(None)
        assert widget.play_button.text() == "Play"

    def test_eof_observer_none_and_bool(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_eof(None)
        assert widget._at_eof is False
        widget._on_eof(True)
        assert widget._at_eof is True

    def test_playback_error_surfaces_in_subtitle_strip(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_playback_error("demux failure")
        assert "demux failure" in widget.subtitle_strip.toPlainText()

    def test_render_failed_shows_audio_still_plays_notice(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.video_widget.render_failed.emit("no GL")
        assert widget._backend_notice_label.isVisibleTo(widget)
        assert "Audio and subtitles still play" in widget._backend_notice_label.text()
        assert not widget.video_widget.isVisibleTo(widget)


class TestCurrentSeconds:
    """The position a caller grabs a frame at — the curator's frame pick.

    The contract is the DISPLAYED frame, so mpv's ``time_pos`` is the authority
    and the slider is the mid-drag/no-player fallback. Values here are real
    frame boundaries (15 fps = 1/15 s apart), not the round numbers that hid
    the difference between the two sources.
    """

    def _loaded(self, qtbot, fake_mpv) -> SubtitlePlayerWidget:
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_duration(60.0)
        return widget

    def test_follows_playback(self, qtbot, fake_mpv):
        widget = self._loaded(qtbot, fake_mpv)
        fake_mpv["player"].time_pos = 12.5
        widget._on_time_pos(12.5)
        assert widget.current_seconds == 12.5

    def test_prefers_the_live_time_pos_over_a_stale_slider(self, qtbot, fake_mpv):
        """The bug: the slider is only as fresh as the last delivered tick.

        ``time-pos`` is observed on mpv's event thread and marshalled to the
        GUI thread by a queued signal, so under GUI load the slider trails the
        picture. Picking a frame off it stamps one the viewer already watched
        go past. Here the tick for frame 31 never arrives.
        """
        widget = self._loaded(qtbot, fake_mpv)
        widget._on_time_pos(30 / 15)  # frame 30 = 2.0 s, the last tick delivered
        fake_mpv["player"].time_pos = 31 / 15  # mpv has since moved on
        assert widget.current_seconds == pytest.approx(31 / 15)
        assert widget.position_slider.value() == 2000  # the slider is provably still stale

    def test_the_slider_wins_while_the_handle_is_held(self, qtbot, fake_mpv):
        """Mid-drag the slider IS the user's position — mpv is still catching up."""
        widget = self._loaded(qtbot, fake_mpv)
        widget.position_slider.setSliderDown(True)
        widget.position_slider.setValue(1541)
        fake_mpv["player"].time_pos = 9.0  # where mpv still is, not where the user points
        assert widget.current_seconds == 1.541

    def test_falls_back_to_the_slider_when_mpv_answers_none(self, qtbot, fake_mpv):
        """None is mpv's normal answer while idle, not an error."""
        widget = self._loaded(qtbot, fake_mpv)
        widget._on_time_pos(31 / 15)
        fake_mpv["player"].time_pos = None
        assert widget.current_seconds == 2.066

    def test_falls_back_to_the_slider_without_a_player(self, qtbot):
        with patch(f"{MODULE}.mpv_available", return_value=False):
            widget = _widget(qtbot)
            widget.set_source(VIDEO, ENTRIES)
        widget._on_duration(60.0)
        widget.position_slider.setValue(2066)
        assert widget.player is None
        assert widget.current_seconds == 2.066

    def test_is_zero_before_the_first_tick(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        assert widget.current_seconds == 0.0

    @pytest.mark.parametrize("fps", [15, 24])
    @pytest.mark.parametrize("frame", [1, 30, 31, 36, 37, 149])
    def test_slider_truncation_never_selects_the_previous_frame(self, qtbot, fake_mpv, fps, frame):
        """Why the ms-quantized fallback is safe rather than off by one.

        ``_on_time_pos`` truncates to whole milliseconds, and both mpv's exact
        seek and ``ffmpeg -ss`` resolve a timestamp to the first frame whose
        pts is at or after it. Truncation therefore always lands inside the
        displayed frame's own span, never in the one before it.
        """
        widget = self._loaded(qtbot, fake_mpv)
        widget._on_time_pos(frame / fps)
        quantized = widget.position_slider.value() / 1000.0
        assert (frame - 1) / fps < quantized <= frame / fps


class TestFrameStep:
    """Reaching a single frame — the slider spans the whole file, so it cannot."""

    def _loaded(self, qtbot, fake_mpv) -> SubtitlePlayerWidget:
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_file_loaded()
        fake_mpv["player"].command.reset_mock()
        return widget

    def test_forward_issues_mpvs_frame_step(self, qtbot, fake_mpv):
        widget = self._loaded(qtbot, fake_mpv)
        widget.step_frame(1)
        fake_mpv["player"].command.assert_called_once_with("frame-step")

    def test_back_issues_the_hyphenated_frame_back_step(self, qtbot, fake_mpv):
        """python-mpv's own frame_back_step() helper sends an underscore, which
        is not an mpv command name — the hyphen spelling is the command."""
        widget = self._loaded(qtbot, fake_mpv)
        widget.step_frame(-1)
        fake_mpv["player"].command.assert_called_once_with("frame-back-step")

    def test_a_step_cancels_a_pending_clip_preview_stop(self, qtbot, fake_mpv):
        widget = self._loaded(qtbot, fake_mpv)
        widget.play_range(1.0, 2.5)
        with qtbot.waitSignal(widget.range_finished, timeout=100):
            widget.step_frame(1)
        assert widget._range_end is None

    def test_noop_before_the_file_is_loaded(self, qtbot, fake_mpv_no_ctx):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        fake_mpv_no_ctx["player"].command.reset_mock()
        widget.step_frame(1)
        fake_mpv_no_ctx["player"].command.assert_not_called()

    def test_noop_without_a_player(self, qtbot):
        with patch(f"{MODULE}.mpv_available", return_value=False):
            widget = _widget(qtbot)
            widget.set_source(VIDEO, ENTRIES)
        widget.step_frame(-1)  # must not raise

    def test_the_buttons_drive_the_step(self, qtbot, fake_mpv):
        widget = self._loaded(qtbot, fake_mpv)
        widget.frame_forward_button.click()
        fake_mpv["player"].command.assert_called_once_with("frame-step")
        fake_mpv["player"].command.reset_mock()
        widget.frame_back_button.click()
        fake_mpv["player"].command.assert_called_once_with("frame-back-step")

    def test_buttons_hidden_without_a_video_surface(self, qtbot, fake_mpv, monkeypatch):
        """Audio-only: there is no frame to step to."""
        monkeypatch.setattr(f"{MODULE}.video_preview.preview_enabled", lambda: False)
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        assert not widget.frame_back_button.isVisibleTo(widget)
        assert not widget.frame_forward_button.isVisibleTo(widget)


class TestPlayFrom:
    """A parked preview's Play origin — the word curator parks on the card's
    screenshot frame but plays the line from its start."""

    def _parked(self, qtbot, fake_mpv) -> SubtitlePlayerWidget:
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_file_loaded()
        widget.seek_seconds(6.0)
        widget.pause()
        widget.set_play_from(5.0)
        fake_mpv["player"].command.reset_mock()
        return widget

    def test_play_seeks_to_the_origin_then_unpauses(self, qtbot, fake_mpv):
        widget = self._parked(qtbot, fake_mpv)
        widget.play()
        fake_mpv["player"].command.assert_called_once_with("seek", 5.0, "absolute+exact")
        assert fake_mpv["player"].pause is False

    def test_the_origin_is_consumed_once(self, qtbot, fake_mpv):
        widget = self._parked(qtbot, fake_mpv)
        widget.play()
        widget.pause()
        fake_mpv["player"].command.reset_mock()
        widget.play()
        fake_mpv["player"].command.assert_not_called()

    def test_the_origin_wins_over_the_eof_rewind(self, qtbot, fake_mpv):
        widget = self._parked(qtbot, fake_mpv)
        widget._on_eof(True)
        widget.play()
        fake_mpv["player"].command.assert_called_once_with("seek", 5.0, "absolute+exact")

    def test_a_seek_voids_the_origin(self, qtbot, fake_mpv):
        widget = self._parked(qtbot, fake_mpv)
        widget.seek_seconds(30.0)
        fake_mpv["player"].command.reset_mock()
        widget.play()
        fake_mpv["player"].command.assert_not_called()

    def test_a_frame_step_voids_the_origin(self, qtbot, fake_mpv):
        widget = self._parked(qtbot, fake_mpv)
        widget.step_frame(1)
        fake_mpv["player"].command.reset_mock()
        widget.play()
        fake_mpv["player"].command.assert_not_called()

    def test_a_new_source_voids_the_origin(self, qtbot, fake_mpv):
        widget = self._parked(qtbot, fake_mpv)
        widget.set_source(Path("/tmp/other_video.mkv"), ENTRIES)
        widget._on_file_loaded()
        fake_mpv["player"].command.reset_mock()
        widget.play()
        fake_mpv["player"].command.assert_not_called()

    def test_a_clip_preview_plays_its_own_start(self, qtbot, fake_mpv):
        widget = self._parked(qtbot, fake_mpv)
        widget.play_range(4.7, 7.3)
        fake_mpv["player"].command.assert_called_once_with("seek", 4.7, "absolute+exact")
        assert widget._range_end == 7.3

    def test_play_before_the_file_loads_queues_the_origin(self, qtbot, fake_mpv_no_ctx):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.seek_seconds(6.0)
        widget.set_play_from(5.0)
        widget.play()
        assert widget._pending_seek_ms == 5000
        assert fake_mpv_no_ctx["player"].pause is False


class TestLifecycleSignals:
    """The public seam consumers build a loading/failed state on (D35)."""

    def test_backend_available_reports_the_mpv_seam(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        assert widget.backend_available is True

    def test_backend_unavailable_is_reported(self, qtbot):
        with patch(f"{MODULE}.mpv_available", return_value=False):
            widget = _widget(qtbot)
        assert widget.backend_available is False

    def test_source_loaded_emits_when_mpv_opens_the_file(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        with qtbot.waitSignal(widget.source_loaded, timeout=1000):
            widget._on_file_loaded()

    def test_source_loaded_not_emitted_without_a_player(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        seen = []
        widget.source_loaded.connect(lambda: seen.append(True))
        widget._on_file_loaded()  # no set_source yet: player is None
        assert seen == []

    def test_playback_failed_carries_the_reason(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        with qtbot.waitSignal(widget.playback_failed, timeout=1000) as blocker:
            widget._on_playback_error("demux failure")
        assert blocker.args == ["demux failure"]

    def test_end_file_error_uses_mpv_own_message(self, qtbot, fake_mpv):
        """The reason becomes the banner's Details, so it must say something."""
        widget = _widget(qtbot)
        handlers = _capture_event_callbacks(fake_mpv["player"])
        widget.set_source(VIDEO, ENTRIES)

        with qtbot.waitSignal(widget.playback_failed, timeout=1000) as blocker:
            handlers["end-file"](_end_file_event("Unrecognized file format"))

        assert blocker.args == ["Unrecognized file format"]

    def test_end_file_error_without_a_message_falls_back(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        handlers = _capture_event_callbacks(fake_mpv["player"])
        widget.set_source(VIDEO, ENTRIES)

        with qtbot.waitSignal(widget.playback_failed, timeout=1000) as blocker:
            handlers["end-file"](_end_file_event(None))

        assert blocker.args == ["playback failed"]


class TestTeardown:
    def test_release_detaches_before_terminate(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        order = []
        with patch.object(widget.video_widget, "detach", side_effect=lambda: order.append("detach")):
            fake_mpv["player"].terminate.side_effect = lambda: order.append("terminate")
            widget.release()
        assert order == ["detach", "terminate"]
        assert widget.player is None

    def test_release_idempotent(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.release()
        widget.release()
        fake_mpv["player"].terminate.assert_called_once()

    def test_close_event_tears_down(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.close()
        fake_mpv["player"].terminate.assert_called_once()
        assert widget.player is None

    def test_release_without_source_is_noop(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.release()  # must not raise
        fake_mpv["factory"].assert_not_called()

    def test_set_source_after_release_builds_new_player(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.release()
        widget.set_source(VIDEO, ENTRIES)
        assert fake_mpv["factory"].call_count == 2
        assert widget.player is not None

    def test_slots_guard_after_teardown(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.release()
        widget._on_time_pos(5.0)  # must not raise (player is None)
        widget._on_file_loaded()  # must not raise
        widget.seek_seconds(2.0)  # queues silently
        widget.play()
        widget.pause()


class TestSubtitleOverlay:
    def test_overlay_respects_offset(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, offset=1.0)
        widget._update_subtitle(1.5)  # entry starts at 1.0 + offset 1.0 = 2.0
        assert widget.subtitle_strip.toPlainText() == ""
        widget._update_subtitle(2.5)
        assert widget.subtitle_strip.toPlainText() == "こんにちは"

    def test_set_offset_updates_live(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.set_offset(-0.5)
        widget._update_subtitle(0.6)  # 1.0 - 0.5 = 0.5 <= 0.6 <= 2.0
        assert widget.subtitle_strip.toPlainText() == "こんにちは"

    def test_overlay_hidden_outside_entries(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._update_subtitle(2.7)
        assert widget.subtitle_strip.toPlainText() == ""


class TestFormatTime:
    @pytest.mark.parametrize(
        "ms,expected",
        [(0, "00:00"), (-500, "00:00"), (1000, "00:01"), (61000, "01:01"), (3599000, "59:59")],
    )
    def test_format(self, ms, expected):
        assert SubtitlePlayerWidget._format_time(ms) == expected


class TestDeferredLoad:
    """loadfile must wait for the render context (the black-video regression:
    loading first makes mpv's VO init fail permanently — audio-only pane)."""

    def test_set_source_defers_loadfile_until_render_ready(self, qtbot, fake_mpv_no_ctx):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        fake_mpv_no_ctx["player"].loadfile.assert_not_called()
        assert widget._pending_load == str(VIDEO)
        widget.video_widget.render_ready.emit()
        fake_mpv_no_ctx["player"].loadfile.assert_called_once_with(str(VIDEO))
        assert widget._pending_load is None

    def test_render_ready_flushes_only_once(self, qtbot, fake_mpv_no_ctx):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.video_widget.render_ready.emit()
        widget.video_widget.render_ready.emit()
        fake_mpv_no_ctx["player"].loadfile.assert_called_once()

    def test_resource_before_ready_keeps_latest_source(self, qtbot, fake_mpv_no_ctx):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        other = Path("/tmp/other.mkv")
        widget.set_source(other, [])
        widget.video_widget.render_ready.emit()
        fake_mpv_no_ctx["player"].loadfile.assert_called_once_with(str(other))

    def test_render_failed_still_loads_for_audio(self, qtbot, fake_mpv_no_ctx):
        """The 'audio still plays' notice must be true: a failed render
        context still flushes the queued source."""
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.video_widget.render_failed.emit("no GL")
        fake_mpv_no_ctx["player"].loadfile.assert_called_once_with(str(VIDEO))
        assert widget._backend_notice_label.isVisibleTo(widget)

    def test_resource_after_render_failed_loads_now_and_keeps_video_hidden(self, qtbot, fake_mpv_no_ctx):
        """render_failed fires once: a later source (the curator's season
        episode swap) must load immediately, or it is parked forever."""
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.video_widget.render_failed.emit("no GL")
        other = Path("/tmp/other.mkv")
        widget.set_source(other, [])
        assert fake_mpv_no_ctx["player"].loadfile.call_args.args == (str(other),)
        assert widget._pending_load is None
        assert widget.video_widget.isHidden()
        assert widget._backend_notice_label.isVisibleTo(widget)

    def test_teardown_clears_pending_load(self, qtbot, fake_mpv_no_ctx):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.release()
        widget.video_widget.render_ready.emit()  # must not resurrect the load
        fake_mpv_no_ctx["player"].loadfile.assert_not_called()
        assert widget._pending_load is None

    def test_immediate_load_when_context_already_live(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)  # fixture forces has_render_context
        fake_mpv["player"].loadfile.assert_called_once_with(str(VIDEO))
        assert widget._pending_load is None


class TestSubtitleStrip:
    """The strip is two lines tall for the whole session (decision D45-B).

    It used to be a QLabel shown and hidden per cue, so the video jumped every
    time a line appeared and jumped again when a long line wrapped onto a
    second one.
    """

    def test_two_lines_are_reserved_before_any_cue(self, qtbot, fake_mpv):
        from anki_miner.gui.utils.fonts import JAPANESE_FEATURE, japanese_line_spacing

        widget = _widget(qtbot)
        assert widget.subtitle_strip.height() >= 2 * japanese_line_spacing(JAPANESE_FEATURE)

    def test_height_never_moves_across_the_whole_cue_cycle(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        before = widget.subtitle_strip.height()

        widget._update_subtitle(1.5)  # one short line
        during = widget.subtitle_strip.height()

        widget._update_subtitle(2.7)  # between cues
        between = widget.subtitle_strip.height()

        widget.subtitle_entries = [(1.0, 2.5, "これはとても長い字幕の行で、必ず二行以上に折り返されます。" * 2)]
        widget._update_subtitle(1.5)  # a line that must wrap
        wrapped = widget.subtitle_strip.height()

        widget._update_subtitle(99.0)  # after the last cue
        after = widget.subtitle_strip.height()

        assert {during, between, wrapped, after} == {before}

    def test_text_clears_between_cues_but_the_strip_stays(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._update_subtitle(1.5)
        assert widget.subtitle_strip.toPlainText() == "こんにちは"
        widget._update_subtitle(2.7)
        assert widget.subtitle_strip.toPlainText() == ""
        assert widget.subtitle_strip.height() > 0

    def test_the_cue_uses_the_japanese_face_at_the_scaled_feature_size(self, qtbot, fake_mpv):
        from anki_miner.gui.resources.styles import FONT_SIZES
        from anki_miner.gui.utils.fonts import make_japanese_font, resolved_families

        widget = _widget(qtbot)
        font = widget.subtitle_strip.font()
        assert font.family() == resolved_families().japanese
        assert font.pixelSize() == make_japanese_font(FONT_SIZES.japanese_feature).pixelSize()

    def test_the_cue_is_plain_text_with_no_generated_markup(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.subtitle_entries = [(1.0, 2.0, "<b>強調</b>")]
        widget._update_subtitle(1.5)
        assert widget.subtitle_strip.toPlainText() == "<b>強調</b>"
        assert "<ruby>" not in widget.subtitle_strip.toHtml()

    def test_the_strip_takes_no_focus_so_space_still_reaches_the_player(self, qtbot, fake_mpv):
        from PyQt6.QtCore import Qt

        widget = _widget(qtbot)
        assert widget.subtitle_strip.focusPolicy() == Qt.FocusPolicy.NoFocus
        assert widget.subtitle_strip.textInteractionFlags() == Qt.TextInteractionFlag.NoTextInteraction

    def test_the_leading_is_the_japanese_leading(self, qtbot, fake_mpv):
        from anki_miner.gui.resources.styles._variables import TYPOGRAPHY

        widget = _widget(qtbot)
        widget.subtitle_entries = [(1.0, 2.0, "こんにちは")]
        widget._update_subtitle(1.5)
        block = widget.subtitle_strip.document().firstBlock()
        assert block.blockFormat().lineHeight() == TYPOGRAPHY.japanese_leading_percent

    def test_another_language_keeps_the_default_leading(self, qtbot, fake_mpv):
        from anki_miner.languages.registry import get_profile

        widget = SubtitlePlayerWidget(content_style=get_profile("zh").content_style)
        qtbot.addWidget(widget)
        widget.subtitle_entries = [(1.0, 2.0, "你好")]
        widget._update_subtitle(1.5)
        block = widget.subtitle_strip.document().firstBlock()
        assert block.blockFormat().lineHeight() == 0.0


class TestSecondaryStrip:
    """F7: a second, always-allocated strip under the primary (D45-B rules apply)."""

    def test_hidden_until_a_second_track_is_loaded(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        assert not widget.secondary_strip.isVisibleTo(widget)
        widget.set_source(VIDEO, ENTRIES, secondary_entries=[(0.0, 2.0, "Hello.")])
        assert widget.secondary_strip.isVisibleTo(widget)

    def test_shows_the_secondary_cue_on_its_own_offset(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, secondary_entries=[(0.0, 2.0, "Hello.")], secondary_offset=1.0)
        widget._on_duration(60.0)
        widget._on_time_pos(2.5)  # primary こんにちは (1.0-2.5); secondary shifted to 1.0-3.0
        assert widget.subtitle_strip.toPlainText() == "こんにちは"
        assert widget.secondary_strip.toPlainText() == "Hello."

    def test_text_clears_between_cues_but_the_strip_stays(self, qtbot, fake_mpv):
        from unittest.mock import patch

        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, secondary_entries=[(0.0, 2.0, "Hello.")], secondary_offset=1.0)
        widget._on_duration(60.0)
        # D45-B: a cue tick never toggles visibility, only text.
        with patch.object(widget.secondary_strip, "setVisible") as set_visible:
            widget._on_time_pos(2.5)
            widget._on_time_pos(0.5)  # before the shifted cue
        set_visible.assert_not_called()
        assert widget.secondary_strip.toPlainText() == ""
        assert widget.secondary_strip.isVisibleTo(widget)

    def test_a_new_source_without_a_second_track_hides_it_again(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, secondary_entries=[(0.0, 2.0, "Hello.")])
        widget.set_source(VIDEO, ENTRIES)
        assert not widget.secondary_strip.isVisibleTo(widget)
        assert widget.secondary_strip.toPlainText() == ""

    def test_the_second_strip_takes_the_strip_rules_not_the_text_edit_frame(self, qtbot, qapp, fake_mpv):
        from anki_miner.gui.resources.styles.theme import Theme

        previous_sheet = qapp.styleSheet()
        previous_palette = qapp.palette()
        Theme.apply_to_app(qapp)
        try:
            widget = _widget(qtbot)
            widget.set_source(VIDEO, ENTRIES, secondary_entries=[(0.0, 2.0, "Hello.")])
            # contentsMargins reflect the sheet's border + padding once polished.
            primary = widget.subtitle_strip.contentsMargins()
            secondary = widget.secondary_strip.contentsMargins()
            assert (secondary.top(), secondary.bottom()) == (primary.top(), primary.bottom())
        finally:
            # Leave the shared app as found: a later file in this xdist worker
            # (test_theme_glyphs) reads pixel colours.
            qapp.setStyleSheet(previous_sheet)
            qapp.setPalette(previous_palette)


SECONDARY = [(1.0, 2.5, "Hello."), (5.0, 6.0, "Only the translation.")]
LONG_CUE = "これはとても長い字幕の行で、必ず二行以上に折り返されます。" * 2


def _overlay_widget(qtbot, content_style=None) -> SubtitlePlayerWidget:
    widget = SubtitlePlayerWidget(content_style=content_style, subtitle_overlay=True)
    qtbot.addWidget(widget)
    return widget


class TestCueOverVideo:
    """``subtitle_overlay``: the Word Curator draws the cue over the picture.

    Both lines ride one plate over the video (the translation smaller,
    beneath), and both strips go away while it does. Without a picture, or once
    rendering fails, the strips carry the cue exactly as before.
    """

    def test_off_by_default(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, secondary_entries=SECONDARY)
        widget._update_subtitle(1.5)
        assert widget.subtitle_overlay is None
        assert widget.subtitle_strip.isVisibleTo(widget)
        assert widget.secondary_strip.isVisibleTo(widget)
        assert widget.subtitle_strip.toPlainText() == "こんにちは"

    def test_both_strips_are_hidden_while_it_is_on(self, qtbot, fake_mpv):
        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, secondary_entries=SECONDARY)
        assert widget.subtitle_overlay is not None
        assert not widget.subtitle_strip.isVisibleTo(widget)
        assert not widget.secondary_strip.isVisibleTo(widget)

    def test_the_cue_goes_to_the_overlay(self, qtbot, fake_mpv):
        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_duration(60.0)
        widget._on_time_pos(1.5)
        overlay = widget.subtitle_overlay
        assert overlay.lines() == ("こんにちは", "")
        assert overlay.isVisibleTo(widget)
        assert overlay.primary.isVisibleTo(overlay)
        assert not overlay.secondary.isVisibleTo(overlay)
        assert widget.subtitle_strip.toPlainText() == ""

    def test_the_translation_sits_beneath_in_the_smaller_app_font(self, qtbot, fake_mpv):
        from anki_miner.gui.resources.styles import FONT_SIZES
        from anki_miner.gui.utils.fonts import make_scaled_font

        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, secondary_entries=SECONDARY)
        widget._update_subtitle(1.5)
        overlay = widget.subtitle_overlay
        assert overlay.lines() == ("こんにちは", "Hello.")
        assert overlay.secondary.isVisibleTo(overlay)
        layout = overlay.layout()
        assert layout.indexOf(overlay.secondary) > layout.indexOf(overlay.primary)
        assert overlay.secondary.font().pixelSize() == make_scaled_font(FONT_SIZES.body_sm).pixelSize()
        assert overlay.secondary.font().pixelSize() < overlay.primary.font().pixelSize()

    def test_the_translation_alone_still_shows(self, qtbot, fake_mpv):
        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, secondary_entries=SECONDARY)
        widget._update_subtitle(5.5)
        overlay = widget.subtitle_overlay
        assert overlay.lines() == ("", "Only the translation.")
        assert overlay.isVisibleTo(widget)
        assert not overlay.primary.isVisibleTo(overlay)

    def test_an_empty_cue_hides_the_plate(self, qtbot, fake_mpv):
        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, secondary_entries=SECONDARY)
        widget._update_subtitle(1.5)
        widget._update_subtitle(2.7)  # between cues on both tracks
        assert widget.subtitle_overlay.lines() == ("", "")
        assert not widget.subtitle_overlay.isVisibleTo(widget)

    def test_a_new_source_clears_the_plate(self, qtbot, fake_mpv):
        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, secondary_entries=SECONDARY)
        widget._update_subtitle(1.5)
        widget.set_source(VIDEO, ENTRIES)
        assert widget.subtitle_overlay.lines() == ("", "")
        assert not widget.subtitle_overlay.isVisibleTo(widget)
        assert not widget.secondary_strip.isVisibleTo(widget)

    def test_an_unchanged_cue_is_not_refitted_every_tick(self, qtbot, fake_mpv):
        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        with patch.object(widget.subtitle_overlay, "_fit") as fit:
            widget._update_subtitle(1.2)
            widget._update_subtitle(1.4)
            widget._update_subtitle(1.6)
        fit.assert_called_once()

    def test_a_playback_error_shows_on_the_plate(self, qtbot, fake_mpv):
        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._on_playback_error("demux failure")
        assert "demux failure" in widget.subtitle_overlay.lines()[0]
        assert widget.subtitle_overlay.isVisibleTo(widget)

    def test_the_overlay_shares_the_video_cell_without_becoming_its_child(self, qtbot, fake_mpv):
        from PyQt6.QtWidgets import QWidget

        widget = _overlay_widget(qtbot)
        assert widget.subtitle_overlay.parentWidget() is widget
        assert widget.video_widget.parentWidget() is widget
        assert widget.video_widget.findChildren(QWidget) == []
        siblings = [child for child in widget.children() if isinstance(child, QWidget)]
        assert siblings.index(widget.subtitle_overlay) > siblings.index(widget.video_widget)

    def test_clicks_and_focus_pass_through(self, qtbot, fake_mpv):
        from PyQt6.QtCore import Qt

        overlay = _overlay_widget(qtbot).subtitle_overlay
        assert overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        for part in (overlay, overlay.primary, overlay.secondary):
            assert part.focusPolicy() == Qt.FocusPolicy.NoFocus

    def test_the_cue_keeps_the_strips_face_and_japanese_leading(self, qtbot, fake_mpv):
        from anki_miner.gui.resources.styles._variables import TYPOGRAPHY

        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._update_subtitle(1.5)
        primary = widget.subtitle_overlay.primary
        assert primary.font() == widget.subtitle_strip.font()
        assert primary.document().firstBlock().blockFormat().lineHeight() == TYPOGRAPHY.japanese_leading_percent

    def test_another_language_keeps_the_default_leading(self, qtbot, fake_mpv):
        from anki_miner.languages.registry import get_profile

        widget = _overlay_widget(qtbot, get_profile("zh").content_style)
        widget.set_source(VIDEO, [(1.0, 2.0, "你好")])
        widget._update_subtitle(1.5)
        assert widget.subtitle_overlay.primary.document().firstBlock().blockFormat().lineHeight() == 0.0

    def test_an_rtl_cue_runs_right_to_left(self, qtbot, fake_mpv):
        """Even one that opens on a Latin name, which a guessed direction gets wrong."""
        from PyQt6.QtCore import Qt

        from anki_miner.languages.registry import get_profile

        widget = _overlay_widget(qtbot, get_profile("ar").content_style)
        kitab = "\N{ARABIC LETTER KAF}\N{ARABIC LETTER TEH}\N{ARABIC LETTER ALEF}\N{ARABIC LETTER BEH}"
        widget.set_source(VIDEO, [(1.0, 2.0, f"Sami {kitab}")])
        widget._update_subtitle(1.5)
        primary = widget.subtitle_overlay.primary
        assert primary.layoutDirection() == Qt.LayoutDirection.RightToLeft
        assert primary.document().defaultTextOption().textDirection() == Qt.LayoutDirection.RightToLeft

    def test_light_text_on_a_dark_plate_in_any_theme(self, qtbot, qapp, fake_mpv):
        from PyQt6.QtGui import QPalette

        from anki_miner.gui.resources.styles.theme import Theme

        previous_sheet = qapp.styleSheet()
        previous_palette = qapp.palette()
        Theme.apply_to_app(qapp, "light")
        try:
            overlay = _overlay_widget(qtbot).subtitle_overlay
            overlay.ensurePolished()
            for line in (overlay.primary, overlay.secondary):
                assert line.palette().color(QPalette.ColorRole.Text).name() == "#ffffff"
            assert "rgba(0, 0, 0," in overlay.styleSheet()
        finally:
            qapp.setStyleSheet(previous_sheet)
            qapp.setPalette(previous_palette)

    def test_the_plate_wraps_within_most_of_the_picture_width(self, qtbot, fake_mpv):
        widget = _overlay_widget(qtbot)
        widget.video_widget.resize(400, 300)
        widget.set_source(VIDEO, [(1.0, 2.0, LONG_CUE), (3.0, 4.0, "短い")])
        overlay = widget.subtitle_overlay

        widget._update_subtitle(1.5)
        margins = overlay.contentsMargins()
        long_width = overlay.primary.width() + margins.left() + margins.right()
        long_height = overlay.primary.height()
        assert long_width <= 0.9 * 400
        widget._update_subtitle(3.5)
        assert overlay.primary.width() < long_width / 2  # sized to the line, not the cap
        assert overlay.primary.height() < long_height  # the long cue wrapped

    def test_the_plate_rewraps_when_the_picture_is_resized(self, qtbot, fake_mpv):
        from PyQt6.QtCore import QCoreApplication, QSize
        from PyQt6.QtGui import QResizeEvent

        widget = _overlay_widget(qtbot)
        video = widget.video_widget
        video.resize(400, 300)
        widget.set_source(VIDEO, [(1.0, 2.0, LONG_CUE)])
        widget._update_subtitle(1.5)
        overlay = widget.subtitle_overlay
        wide = overlay.primary.width()

        video.resize(200, 150)
        QCoreApplication.sendEvent(video, QResizeEvent(QSize(200, 150), QSize(400, 300)))
        assert overlay.primary.width() < wide
        assert overlay.primary.width() <= 0.9 * 200

    def test_the_plate_holds_no_room_in_the_layout(self, qtbot, fake_mpv):
        """A plate fitted to a wide picture must not stop the pane narrowing."""
        widget = _overlay_widget(qtbot)
        widget.video_widget.resize(1200, 700)
        widget.set_source(VIDEO, [(1.0, 2.0, LONG_CUE)])
        widget._update_subtitle(1.5)
        assert widget.subtitle_overlay.primary.width() > 600
        assert widget.minimumSizeHint().width() < 600

    def test_render_failed_gives_the_strips_back(self, qtbot, fake_mpv):
        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, secondary_entries=SECONDARY)
        widget._update_subtitle(1.5)
        overlay = widget.subtitle_overlay

        widget.video_widget.render_failed.emit("no GL")

        assert widget.subtitle_overlay is None
        assert not overlay.isVisibleTo(widget)
        assert widget.subtitle_strip.isVisibleTo(widget)
        assert widget.secondary_strip.isVisibleTo(widget)
        # The cue on screen moves across at once, not at the next tick.
        assert widget.subtitle_strip.toPlainText() == "こんにちは"
        assert widget.secondary_strip.toPlainText() == "Hello."
        widget._update_subtitle(3.5)
        assert widget.subtitle_strip.toPlainText() == "テスト"
        assert overlay.lines() == ("こんにちは", "Hello.")

    def test_render_failed_without_a_second_track_keeps_its_strip_hidden(self, qtbot, fake_mpv):
        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.video_widget.render_failed.emit("no GL")
        assert widget.subtitle_strip.isVisibleTo(widget)
        assert not widget.secondary_strip.isVisibleTo(widget)

    def test_no_libmpv_keeps_the_strips(self, qtbot):
        with patch(f"{MODULE}.mpv_available", return_value=False):
            widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget._update_subtitle(1.5)
        assert widget.subtitle_overlay is None
        assert widget.subtitle_strip.isVisibleTo(widget)
        assert widget.subtitle_strip.toPlainText() == "こんにちは"


class TestSubtitlesButton:
    """The CC button: turns the overlay off for videos with burned-in subtitles."""

    def test_only_the_overlay_has_it(self, qtbot, fake_mpv):
        overlay_host = _overlay_widget(qtbot)
        strip_host = _widget(qtbot)
        assert overlay_host.subtitles_button.isVisibleTo(overlay_host)
        assert not strip_host.subtitles_button.isVisibleTo(strip_host)

    def test_starts_on(self, qtbot, fake_mpv):
        button = _overlay_widget(qtbot).subtitles_button
        assert button.isCheckable() and button.isChecked()

    def test_off_keeps_the_plate_hidden_through_ticks(self, qtbot, fake_mpv):
        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, secondary_entries=SECONDARY)
        widget._update_subtitle(1.5)
        widget.subtitles_button.setChecked(False)
        assert not widget.subtitle_overlay.isVisibleTo(widget)
        widget._update_subtitle(1.6)
        widget._update_subtitle(3.5)
        assert widget.subtitle_overlay.lines() == ("", "")
        assert not widget.subtitle_overlay.isVisibleTo(widget)
        assert not widget.subtitle_strip.isVisibleTo(widget)

    def test_back_on_shows_the_cue_at_the_playhead_while_paused(self, qtbot, fake_mpv):
        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, secondary_entries=SECONDARY)
        widget.subtitles_button.setChecked(False)
        fake_mpv["player"].time_pos = 1.5
        widget.subtitles_button.setChecked(True)
        assert widget.subtitle_overlay.lines() == ("こんにちは", "Hello.")
        assert widget.subtitle_overlay.isVisibleTo(widget)

    def test_a_playback_error_still_shows_while_off(self, qtbot, fake_mpv):
        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.subtitles_button.setChecked(False)
        widget._on_playback_error("demux failure")
        assert "demux failure" in widget.subtitle_overlay.lines()[0]
        assert widget.subtitle_overlay.isVisibleTo(widget)

    def test_render_failed_hides_it_and_the_strips_carry_the_cue(self, qtbot, fake_mpv):
        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES)
        widget.subtitles_button.setChecked(False)
        widget.video_widget.render_failed.emit("no GL")
        assert not widget.subtitles_button.isVisibleTo(widget)
        widget._update_subtitle(1.5)
        assert widget.subtitle_strip.toPlainText() == "こんにちは"

    def test_no_video_surface_has_no_button(self, qtbot):
        with patch(f"{MODULE}.mpv_available", return_value=False):
            widget = _overlay_widget(qtbot)
        assert not widget.subtitles_button.isVisibleTo(widget)


class TestPreviewSuppressed:
    """The preview turned off by ``ANKI_MINER_NO_VIDEO_PREVIEW``.

    Distinct from libmpv-absent (``TestMpvUnavailable``): libmpv loaded fine
    here, and audio is expected to keep working. Only the GL surface is gone.
    """

    @pytest.fixture(autouse=True)
    def _off(self, monkeypatch):
        from anki_miner.gui.utils import video_preview

        monkeypatch.setenv(video_preview.ENV_VAR, "1")
        video_preview._reset_for_tests()
        yield
        video_preview._reset_for_tests()

    def test_the_gl_widget_is_never_constructed(self, qtbot, fake_mpv):
        """THE load-bearing assertion of this whole change. Building the
        QOpenGLWidget is what aborts the process on an affected host, so a test
        that only checked visibility would pass while the app still died."""
        with patch(f"{MODULE}.MpvVideoWidget", side_effect=AssertionError("GL widget constructed")):
            widget = _widget(qtbot)
        assert widget.video_widget is None
        assert not widget.video_surface_available

    def test_backend_is_still_available(self, qtbot, fake_mpv):
        """libmpv loaded; only the surface is suppressed. Consumers that gate on
        backend_available must not treat this as "no player at all"."""
        widget = _widget(qtbot)
        assert widget.backend_available

    def test_notice_names_the_variable_not_the_install_advice(self, qtbot, fake_mpv):
        """Telling someone to install libmpv when libmpv is already loaded and
        they simply set the env var sends them in circles. There is deliberately
        no Settings checkbox, so the notice must name the one thing that works."""
        from anki_miner.gui.utils import video_preview

        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, 0.0)
        text = widget._backend_notice_label.text()
        assert widget._backend_notice_label.isVisibleTo(widget)
        assert video_preview.ENV_VAR in text
        assert "libmpv" not in text
        assert "Settings" not in text

    def test_player_is_built_audio_only(self, qtbot, fake_mpv):
        """A vo=libmpv core with no render context to attach logs
        'No render context set.' instead of playing, so video must be declined
        up front rather than left to fail."""
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, 0.0)
        assert fake_mpv["factory"].call_args.kwargs["video"] is False

    def test_loadfile_is_immediate_not_deferred(self, qtbot, fake_mpv_no_ctx):
        """With no surface no render context will ever exist, so the deferred
        path would park the load forever and play nothing."""
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, 0.0)
        assert widget._pending_load is None
        fake_mpv_no_ctx["player"].loadfile.assert_called_once_with(str(VIDEO))

    def test_teardown_still_terminates_the_core(self, qtbot, fake_mpv):
        widget = _widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, 0.0)
        with patch(f"{MODULE}.terminate_mpv_player") as terminate:
            widget._teardown_player()
        terminate.assert_called_once()
        assert widget.player is None

    def test_an_overlay_request_keeps_the_strips(self, qtbot, fake_mpv):
        """No picture to float over: the cue and its translation stay in the strips."""
        widget = _overlay_widget(qtbot)
        widget.set_source(VIDEO, ENTRIES, secondary_entries=SECONDARY)
        widget._update_subtitle(1.5)
        assert widget.subtitle_overlay is None
        assert widget.subtitle_strip.isVisibleTo(widget)
        assert widget.secondary_strip.isVisibleTo(widget)
        assert widget.subtitle_strip.toPlainText() == "こんにちは"
        assert widget.secondary_strip.toPlainText() == "Hello."


class TestMpvUnavailableSkipsGlWidget:
    def test_no_gl_widget_when_libmpv_is_absent(self, qtbot):
        """Pins the second half of the gate: the libmpv-absent path used to
        build a QOpenGLWidget purely to draw a text notice over it, sharing the
        GL-abort blast radius for no benefit."""
        with (
            patch(f"{MODULE}.mpv_available", return_value=False),
            patch(f"{MODULE}.MpvVideoWidget", side_effect=AssertionError("GL widget constructed")),
        ):
            widget = _widget(qtbot)
        assert widget.video_widget is None
