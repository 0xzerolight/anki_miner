"""WordCurationDialog season-curation media switching (lazy per-episode swap)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from anki_miner.gui.utils.phrase_wrap import WORD_JOINER
from anki_miner.gui.widgets.dialogs import word_curation_dialog as wcd
from anki_miner.gui.widgets.dialogs.word_curation_dialog import (
    TRANSLATION_COLUMN,
    CurationMediaContext,
    WordCurationDialog,
)
from anki_miner.languages.registry import get_profile
from anki_miner.models import TokenizedWord
from anki_miner.services.media_extractor import resolve_screenshot_time


def _word(
    lemma: str,
    start_time: float = 1.0,
    video: Path | None = None,
    sentence: str | None = None,
) -> TokenizedWord:
    return TokenizedWord(
        surface=lemma,
        lemma=lemma,
        reading="よみ",
        sentence=sentence or f"{lemma}の文",
        start_time=start_time,
        end_time=start_time + 2.0,
        duration=2.0,
        video_file=video,
    )


@pytest.fixture()
def ep1(tmp_path):
    p = tmp_path / "ep1.mkv"
    p.write_bytes(b"")
    return p


@pytest.fixture()
def ep2(tmp_path):
    p = tmp_path / "ep2.mkv"
    p.write_bytes(b"")
    return p


def _ctx_for(video: Path, resolver=None) -> CurationMediaContext:
    return CurationMediaContext(
        video_file=video,
        subtitle_entries=[(1.0, 3.0, "文")],
        offset=0.0,
        context_resolver=resolver,
    )


def _build_dialog(qtbot, words, ctx):
    from PyQt6.QtWidgets import QWidget

    real_stub = QWidget()
    with patch.object(WordCurationDialog, "_create_player_widget", return_value=real_stub):
        dlg = WordCurationDialog(words, media_context=ctx)
    qtbot.addWidget(dlg)
    mock_player = MagicMock()
    dlg.player_widget = mock_player
    return dlg, mock_player


def _focus_row(dlg, row):
    dlg.table.setCurrentCell(row, 0)
    dlg._on_row_focus_changed()
    dlg._focus_timer.stop()
    dlg._on_focus_timer_fired()


@pytest.fixture()
def sync_off_thread(monkeypatch):
    def fake_run_off_thread(parent, work, on_done, on_error=None, **kwargs):
        try:
            result = work()
        except Exception as exc:  # noqa: BLE001 — mirrors SingleCallWorker's error path
            if on_error is not None:
                on_error(str(exc))
            return MagicMock()
        on_done(result)
        return MagicMock()

    monkeypatch.setattr(wcd, "run_off_thread", fake_run_off_thread)


@pytest.fixture()
def deferred_off_thread(monkeypatch):
    pending: list[tuple] = []

    def fake_run_off_thread(parent, work, on_done, on_error=None, **kwargs):
        pending.append((work, on_done, on_error))
        return MagicMock()

    monkeypatch.setattr(wcd, "run_off_thread", fake_run_off_thread)
    return pending


class TestLazyEpisodeSwitch:
    def test_same_episode_focus_seeks_without_swap(self, qtbot, ep1, sync_off_thread):
        resolver = MagicMock()
        words = [_word("猫", video=ep1), _word("犬", start_time=5.0, video=ep1)]
        dlg, player = _build_dialog(qtbot, words, _ctx_for(ep1, resolver))
        _focus_row(dlg, 0)
        resolver.assert_not_called()
        player.set_source.assert_not_called()
        # +screenshot_offset: the preview parks where the card's frame comes from.
        player.seek_seconds.assert_called_with(
            resolve_screenshot_time(words[0], words[0].start_time, words[0].duration, 1.0)
        )

    def test_cross_episode_focus_resolves_and_swaps(self, qtbot, ep1, ep2, sync_off_thread):
        ep2_ctx = _ctx_for(ep2)
        resolver = MagicMock(return_value=ep2_ctx)
        words = [_word("猫", video=ep1), _word("犬", start_time=7.0, video=ep2)]
        dlg, player = _build_dialog(qtbot, words, _ctx_for(ep1, resolver))
        _focus_row(dlg, 1)
        resolver.assert_called_once_with(ep2)
        player.set_source.assert_called_once_with(
            ep2,
            ep2_ctx.subtitle_entries,
            ep2_ctx.offset,
            audio_track_override=None,
            secondary_entries=[],
            secondary_offset=0.0,
        )
        # Seek re-fired after the swap; seek_seconds self-defers until loaded.
        # 7.0 + screenshot_offset: the preview parks where the card's frame comes from.
        player.seek_seconds.assert_called_with(8.0)
        assert dlg._displayed_media_video == ep2

    def test_moving_to_an_unloaded_episode_stops_the_old_one(self, qtbot, ep1, ep2, deferred_off_thread):
        resolver = MagicMock(side_effect=lambda v: _ctx_for(v))
        words = [_word("猫", video=ep1), _word("犬", start_time=7.0, video=ep2)]
        dlg, player = _build_dialog(qtbot, words, _ctx_for(ep1, resolver))
        _focus_row(dlg, 0)
        player.reset_mock()

        _focus_row(dlg, 1)  # ep2 is still being built off-thread

        player.pause.assert_called_once_with()
        player.seek_seconds.assert_not_called()  # not ep2's time in ep1's video

    def test_second_visit_uses_cache(self, qtbot, ep1, ep2, sync_off_thread):
        resolver = MagicMock(return_value=_ctx_for(ep2))
        words = [_word("猫", video=ep1), _word("犬", start_time=7.0, video=ep2)]
        dlg, player = _build_dialog(qtbot, words, _ctx_for(ep1, resolver))
        _focus_row(dlg, 1)
        _focus_row(dlg, 0)
        _focus_row(dlg, 1)
        # ep1's context was seeded at construction; ep2 resolved exactly once.
        resolver.assert_called_once_with(ep2)
        assert player.set_source.call_count == 3  # ep2, back to ep1, ep2 again

    def test_stale_swap_dropped(self, qtbot, ep1, ep2, tmp_path, deferred_off_thread):
        ep3 = tmp_path / "ep3.mkv"
        ep3.write_bytes(b"")
        resolver = MagicMock(side_effect=lambda v: _ctx_for(v))
        words = [
            _word("猫", video=ep1),
            _word("犬", start_time=7.0, video=ep2),
            _word("鳥", start_time=9.0, video=ep3),
        ]
        dlg, player = _build_dialog(qtbot, words, _ctx_for(ep1, resolver))
        _focus_row(dlg, 1)  # dispatch resolve for ep2
        _focus_row(dlg, 2)  # dispatch resolve for ep3 — supersedes ep2
        assert len(deferred_off_thread) == 2
        # Deliver ep2's (stale) result first: must be dropped.
        work, on_done, _err = deferred_off_thread[0]
        on_done(work())
        player.set_source.assert_not_called()
        # ep3's (current) result applies.
        work, on_done, _err = deferred_off_thread[1]
        on_done(work())
        assert player.set_source.call_count == 1
        assert dlg._displayed_media_video == ep3

    def test_late_landing_after_moving_back_keeps_the_displayed_episode(self, qtbot, ep1, ep2, deferred_off_thread):
        resolver = MagicMock(side_effect=lambda v: _ctx_for(v))
        words = [
            _word("猫", video=ep1),
            _word("犬", start_time=7.0, video=ep2),
            _word("鳥", start_time=20.0, video=ep1),
        ]
        dlg, player = _build_dialog(qtbot, words, _ctx_for(ep1, resolver))
        _focus_row(dlg, 1)  # ep2 resolve dispatched
        _focus_row(dlg, 2)  # back to an ep1 word, the episode still showing
        work, on_done, _err = deferred_off_thread[-1]
        on_done(work())
        # Cached for the next ep2 visit, but the player follows the focused word.
        assert ep2 in dlg._media_ctx_cache
        assert dlg._displayed_media_video == ep1
        assert ep2 not in [c.args[0] for c in player.set_source.call_args_list]
        assert dlg._chosen_episode_displayed()

    def test_closing_blocks_swap_callback(self, qtbot, ep1, ep2, deferred_off_thread):
        resolver = MagicMock(side_effect=lambda v: _ctx_for(v))
        words = [_word("猫", video=ep1), _word("犬", start_time=7.0, video=ep2)]
        dlg, player = _build_dialog(qtbot, words, _ctx_for(ep1, resolver))
        _focus_row(dlg, 1)
        dlg._closing = True
        work, on_done, _err = deferred_off_thread[0]
        on_done(work())
        player.set_source.assert_not_called()

    def test_resolver_none_keeps_current_episode(self, qtbot, ep1, ep2, sync_off_thread):
        resolver = MagicMock(return_value=None)
        words = [_word("猫", video=ep1), _word("犬", start_time=7.0, video=ep2)]
        dlg, player = _build_dialog(qtbot, words, _ctx_for(ep1, resolver))
        _focus_row(dlg, 1)
        player.set_source.assert_not_called()
        assert dlg._displayed_media_video == ep1

    def test_no_resolver_never_swaps(self, qtbot, ep1, ep2, sync_off_thread):
        words = [_word("猫", video=ep1), _word("犬", start_time=7.0, video=ep2)]
        dlg, player = _build_dialog(qtbot, words, _ctx_for(ep1, resolver=None))
        _focus_row(dlg, 1)
        player.set_source.assert_not_called()
        # 7.0 + screenshot_offset: the preview parks where the card's frame comes from.
        player.seek_seconds.assert_called_with(8.0)


class TestClipPlayGate:
    def test_clip_play_noops_while_swap_in_flight(self, qtbot, ep1, ep2, deferred_off_thread):
        resolver = MagicMock(side_effect=lambda v: _ctx_for(v))
        words = [_word("猫", video=ep1), _word("犬", start_time=7.0, video=ep2)]
        dlg, player = _build_dialog(qtbot, words, _ctx_for(ep1, resolver))
        dlg.clip_editor = MagicMock()
        _focus_row(dlg, 1)  # swap dispatched, not yet applied
        dlg._on_clip_play_requested(6.0, 9.0)
        player.play_range.assert_not_called()
        dlg.clip_editor.set_playing.assert_called_with(False)
        # Space is gated the same way.
        dlg._toggle_play_pause()
        player.toggle_play_pause.assert_not_called()
        # Once the swap lands, playing works again.
        work, on_done, _err = deferred_off_thread[0]
        on_done(work())
        dlg._on_clip_play_requested(6.0, 9.0)
        player.play_range.assert_called_once_with(6.0, 9.0)

    def test_clip_play_unaffected_without_resolver(self, qtbot, ep1, sync_off_thread):
        words = [_word("猫", video=None)]
        dlg, player = _build_dialog(qtbot, words, _ctx_for(ep1))
        dlg.clip_editor = MagicMock()
        _focus_row(dlg, 0)
        dlg._on_clip_play_requested(0.5, 3.5)
        player.play_range.assert_called_once_with(0.5, 3.5)


class TestCandidatePresentation:
    def test_same_pick_distinguishes_episodes(self, ep1, ep2):
        a = _word("猫", start_time=1.0, video=ep1, sentence="同じ歌詞")
        b = _word("猫", start_time=1.0, video=ep2, sentence="同じ歌詞")
        assert WordCurationDialog._same_pick(a, a)
        assert not WordCurationDialog._same_pick(a, b)

    def test_candidate_rows_prefixed_only_cross_episode(self, qtbot, ep1, ep2, sync_off_thread):
        cand1 = _word("猫", start_time=1.0, video=ep1, sentence="一の文")
        cand2 = _word("猫", start_time=7.0, video=ep2, sentence="二の文")
        word = _word("猫", video=ep1, sentence="一の文")
        word.sentence_candidates = [cand1, cand2]
        single = _word("犬", start_time=2.0, video=ep1, sentence="犬文A")
        c1 = _word("犬", start_time=2.0, video=ep1, sentence="犬文A")
        c2 = _word("犬", start_time=4.0, video=ep1, sentence="犬文B")
        single.sentence_candidates = [c1, c2]
        dlg, _player = _build_dialog(qtbot, [word, single], _ctx_for(ep1))
        dlg._populate_candidate_list(word, 0)
        # Strip the BudouX word joiners: this test pins the episode prefix,
        # phrase wrapping is TestPhraseWrappedDisplay's contract.
        texts = [dlg.sentence_list.item(i).text().replace(WORD_JOINER, "") for i in range(dlg.sentence_list.count())]
        assert texts == ["[ep1] 一の文", "[ep2] 二の文"]
        dlg._populate_candidate_list(single, 1)
        texts = [dlg.sentence_list.item(i).text().replace(WORD_JOINER, "") for i in range(dlg.sentence_list.count())]
        assert texts == ["犬文A", "犬文B"]


class TestSelectionCarriesEpisode:
    def test_get_selected_words_preserves_video_file(self, qtbot, ep1, ep2, sync_off_thread):
        cand1 = _word("猫", start_time=1.0, video=ep1, sentence="一の文")
        cand2 = _word("猫", start_time=7.0, video=ep2, sentence="二の文")
        word = _word("猫", video=ep1, sentence="一の文")
        word.sentence_candidates = [cand1, cand2]
        dlg, _player = _build_dialog(qtbot, [word], _ctx_for(ep1))
        # Pick the ep2 candidate.
        dlg._chosen[0] = cand2
        selected = dlg.get_selected_words()
        assert len(selected) == 1
        assert selected[0].video_file == ep2
        # Clip-override copies keep the stamp too.
        dlg._clip_overrides[0] = (6.5, 8.5)
        selected = dlg.get_selected_words()
        assert selected[0].video_file == ep2
        assert selected[0].clip_override == (6.5, 8.5)


class TestExpansionButtonsSeason:
    def test_expansion_buttons_disabled_until_episode_context_cached(self, qtbot, ep1, ep2, deferred_off_thread):
        """A cross-episode word's expansion buttons stay off while the context
        swap is in flight, and refresh when _apply_media_context lands."""
        ep2_ctx = CurationMediaContext(
            video_file=ep2,
            subtitle_entries=[(7.0, 9.0, "犬の文"), (9.5, 11.0, "次の文")],
            offset=0.0,
        )
        resolver = MagicMock(return_value=ep2_ctx)
        words = [_word("猫", video=ep1, sentence="文"), _word("犬", start_time=7.0, video=ep2)]
        dlg, _player = _build_dialog(qtbot, words, _ctx_for(ep1, resolver))
        _focus_row(dlg, 1)  # ep2 swap dispatched, not yet applied
        assert not dlg.expand_prev_button.isEnabled()
        assert not dlg.expand_next_button.isEnabled()

        work, on_done, _err = deferred_off_thread[0]
        on_done(work())  # swap lands

        assert dlg.expand_next_button.isEnabled()
        assert not dlg.expand_prev_button.isEnabled()  # 犬's cue is the first entry


class TestAutoMergeAcrossEpisodes:
    """A stamped row of a not-yet-resolved episode (FUTURE_IDEAS 6).

    Its cues arrive with the episode's media context, so the row cannot show
    the merged sentence until then — and must stop showing the fragment the
    moment it can.
    """

    @staticmethod
    def _ep2_entries():
        return [(1.0, 3.0, "だから"), (3.5, 5.5, "行きました。")]

    def test_row_repaints_when_the_episode_context_lands(self, qtbot, ep1, ep2, deferred_off_thread):
        from anki_miner.gui.utils.qt_helpers import COPY_ROLE
        from anki_miner.services.word_filter import CUE_JOINER

        merged = "だから" + CUE_JOINER + "行きました。"
        here = _word("猫", video=ep1)
        there = _word("犬", start_time=1.0, video=ep2, sentence="だから")
        there.line_expansion = (0, 1)
        ep2_ctx = CurationMediaContext(video_file=ep2, subtitle_entries=self._ep2_entries(), offset=0.0)
        dlg, _player = _build_dialog(qtbot, [here, there], _ctx_for(ep1, MagicMock(return_value=ep2_ctx)))

        # Before the swap: no cues for ep2, so the row shows its fragment.
        assert dlg.table.item(1, 4).data(COPY_ROLE) == "だから"

        _focus_row(dlg, 1)
        assert dlg.chosen_sentence_label.text().replace(WORD_JOINER, "") == "だから"
        work, on_done, _on_error = deferred_off_thread[-1]
        on_done(work())

        assert dlg.table.item(1, 4).data(COPY_ROLE) == merged
        assert dlg.clip_editor.current_window() == (1.0 - 0.3, 5.5 + 0.3)
        # The Sentences pane, seeded from the same fragment, follows the row.
        assert dlg.chosen_sentence_label.text().replace(WORD_JOINER, "") == merged


class TestPerEpisodeTracks:
    """Each row reads its own episode's cues, as the card does."""

    def test_translation_cell_reads_the_rows_own_episode(self, qtbot, ep1, ep2, sync_off_thread):
        def resolver(video):
            return CurationMediaContext(
                video_file=video,
                subtitle_entries=[(10.0, 12.0, "犬の文")],
                secondary_entries=[(10.0, 12.0, "EP2 line")],
            )

        ctx = CurationMediaContext(
            video_file=ep1,
            subtitle_entries=[(10.0, 12.0, "猫の文")],
            secondary_entries=[(10.0, 12.0, "EP1 line")],
            context_resolver=resolver,
        )
        words = [_word("猫", start_time=10.0, video=ep1), _word("犬", start_time=10.0, video=ep2)]
        dlg, _player = _build_dialog(qtbot, words, ctx)

        def tooltip(idx):
            return dlg.table.item(dlg._visual_row_for_index(idx), TRANSLATION_COLUMN).toolTip()

        assert tooltip(1) == ""  # ep2's track has not loaded yet
        _focus_row(dlg, dlg._visual_row_for_index(1))
        assert tooltip(1) == "EP2 line"
        assert tooltip(0) == "EP1 line"

    def test_translation_column_shows_once_a_later_episode_has_a_track(self, qtbot, ep1, ep2, sync_off_thread):
        def resolver(video):
            return CurationMediaContext(
                video_file=video,
                subtitle_entries=[(10.0, 12.0, "犬の文")],
                secondary_entries=[(10.0, 12.0, "EP2 line")],
            )

        ctx = CurationMediaContext(video_file=ep1, subtitle_entries=[(10.0, 12.0, "猫の文")], context_resolver=resolver)
        words = [_word("猫", start_time=10.0, video=ep1), _word("犬", start_time=10.0, video=ep2)]
        dlg, _player = _build_dialog(qtbot, words, ctx)
        assert dlg.table.isColumnHidden(TRANSLATION_COLUMN)  # no episode known to have a track yet

        _focus_row(dlg, dlg._visual_row_for_index(1))

        assert not dlg.table.isColumnHidden(TRANSLATION_COLUMN)
        assert dlg.table.item(dlg._visual_row_for_index(1), TRANSLATION_COLUMN).toolTip() == "EP2 line"
        assert dlg.table.item(dlg._visual_row_for_index(0), TRANSLATION_COLUMN).toolTip() == ""

    def test_a_pick_from_an_unloaded_episode_gets_its_merge_once_it_lands(self, qtbot, ep1, ep2, sync_off_thread):
        from PyQt6.QtCore import Qt
        from PyQt6.QtWidgets import QApplication

        rules = get_profile("ja").sentence_rules

        def resolver(video):
            return CurationMediaContext(
                video_file=video,
                subtitle_entries=[(20.0, 22.0, "もう一度食べる"), (22.5, 24.0, "続きです。")],
                auto_merge_rules=rules,
            )

        ctx = CurationMediaContext(
            video_file=ep1,
            subtitle_entries=[(5.0, 7.0, "食べるのテスト。")],
            auto_merge_rules=rules,
            context_resolver=resolver,
        )
        primary = _word("食べる", start_time=5.0, video=ep1, sentence="食べるのテスト。")
        primary.sentence_candidates = [
            _word("食べる", start_time=5.0, video=ep1, sentence="食べるのテスト。"),
            _word("食べる", start_time=20.0, video=ep2, sentence="もう一度食べる"),
        ]
        dlg, _player = _build_dialog(qtbot, [primary], ctx)
        _focus_row(dlg, 0)
        dlg.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
        dlg._on_candidate_chosen(1)  # ep2's cues are not loaded yet
        qtbot.wait(20)  # the deferred preview resolves ep2
        QApplication.processEvents()
        assert ep2 in dlg._media_ctx_cache
        assert dlg.get_selected_words()[0].line_expansion == (0, 1)

    def test_a_pick_gets_its_merge_when_a_third_episode_supersedes_its_landing(
        self, qtbot, ep1, ep2, tmp_path, deferred_off_thread
    ):
        from PyQt6.QtWidgets import QApplication

        ep3 = tmp_path / "ep3.mkv"
        ep3.write_bytes(b"")
        rules = get_profile("ja").sentence_rules

        def resolver(video):
            return CurationMediaContext(
                video_file=video,
                subtitle_entries=[(20.0, 22.0, "もう一度食べる"), (22.5, 24.0, "続きです。")],
                auto_merge_rules=rules,
            )

        ctx = CurationMediaContext(
            video_file=ep1,
            subtitle_entries=[(5.0, 7.0, "食べるのテスト。")],
            auto_merge_rules=rules,
            context_resolver=resolver,
        )
        primary = _word("食べる", start_time=5.0, video=ep1, sentence="食べるのテスト。")
        primary.sentence_candidates = [
            _word("食べる", start_time=5.0, video=ep1, sentence="食べるのテスト。"),
            _word("食べる", start_time=20.0, video=ep2, sentence="もう一度食べる"),
        ]
        other = _word("猫", start_time=40.0, video=ep3, sentence="猫です。")
        dlg, _player = _build_dialog(qtbot, [primary, other], ctx)
        _focus_row(dlg, 0)
        dlg._on_candidate_chosen(1)  # ep2's cues are not loaded yet
        qtbot.wait(20)  # the deferred preview dispatches ep2's resolve
        QApplication.processEvents()
        _focus_row(dlg, dlg._visual_row_for_index(1))  # on to ep3 before ep2 lands
        assert len(deferred_off_thread) == 2
        for work, on_done, _err in list(deferred_off_thread):  # ep2 (superseded), then ep3
            on_done(work())
        assert ep2 in dlg._media_ctx_cache
        assert not dlg._unstamped_picks
        selected = {w.lemma: w for w in dlg.get_selected_words()}
        assert selected["食べる"].line_expansion == (0, 1)


class TestEditBeforeTheEpisodeLands:
    """A sentence edit confirmed while the row's episode is still being built."""

    @staticmethod
    def _edit(sentence: str) -> TokenizedWord:
        token = _word("猫", start_time=0.0, sentence=sentence)
        token.surface_start, token.surface_end = 0, 1
        return token

    def test_the_landing_keeps_the_edit_on_a_merged_row(self, qtbot, ep1, ep2, deferred_off_thread):
        from anki_miner.gui.utils.qt_helpers import COPY_ROLE

        there = _word("犬", start_time=1.0, video=ep2, sentence="だから")
        there.line_expansion = (0, 1)
        ep2_ctx = CurationMediaContext(video_file=ep2, subtitle_entries=[(1.0, 3.0, "だから"), (3.5, 5.5, "行く。")])
        words = [_word("鳥", video=ep1), there]
        dlg, _player = _build_dialog(qtbot, words, _ctx_for(ep1, MagicMock(return_value=ep2_ctx)))
        _focus_row(dlg, 1)
        dlg._apply_sentence_edit(1, self._edit("猫だから"))

        work, on_done, _err = deferred_off_thread[-1]
        on_done(work())

        assert dlg.table.item(1, 1).text() == "猫"
        assert dlg.table.item(1, 4).data(COPY_ROLE) == "猫だから"

    def test_the_landing_adds_no_merge_to_an_edited_pick(self, qtbot, ep1, ep2, deferred_off_thread):
        rules = get_profile("ja").sentence_rules
        ep2_ctx = CurationMediaContext(
            video_file=ep2,
            subtitle_entries=[(20.0, 22.0, "もう一度食べる"), (22.5, 24.0, "続きです。")],
            auto_merge_rules=rules,
        )
        ctx = CurationMediaContext(
            video_file=ep1,
            subtitle_entries=[(5.0, 7.0, "食べるのテスト。")],
            auto_merge_rules=rules,
            context_resolver=MagicMock(return_value=ep2_ctx),
        )
        primary = _word("食べる", start_time=5.0, video=ep1, sentence="食べるのテスト。")
        primary.sentence_candidates = [
            _word("食べる", start_time=5.0, video=ep1, sentence="食べるのテスト。"),
            _word("食べる", start_time=20.0, video=ep2, sentence="もう一度食べる"),
        ]
        dlg, _player = _build_dialog(qtbot, [primary], ctx)
        _focus_row(dlg, 0)
        dlg._on_candidate_chosen(1)
        dlg._preview_scene(20.0, ep2)  # what the deferred preview does: dispatches ep2's build
        dlg._apply_sentence_edit(0, self._edit("猫もう一度"))

        work, on_done, _err = deferred_off_thread[-1]
        on_done(work())
        assert dlg._line_expansions == {}
        assert dlg.table.item(0, 1).text() == "猫"

        # Dropping the edit gives the pick back the merge it was waiting for.
        dlg._reset_sentence_edit(0)
        assert dlg._line_expansions == {0: (0, 1)}
