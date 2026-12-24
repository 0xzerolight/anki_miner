"""Tests for episode_processor module."""

import dataclasses
import inspect
import re
import sqlite3
import threading
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest
import requests

from anki_miner.exceptions import AnkiBusyError, AnkiConnectionError, SetupError, SubtitleParseError
from anki_miner.exceptions.youtube import (
    TranscriptionFailedError,
    TranscriptionProducedNothingError,
)
from anki_miner.gui.utils.run_failure import known_run_failure
from anki_miner.models import (
    AnkiWriteState,
    CardPayload,
    LineLemmas,
    MediaData,
    NotMinedReason,
    SentenceEdit,
    TokenizedWord,
)
from anki_miner.models.processing import CANCELLED_ERROR
from anki_miner.models.reading import ReadingDocument
from anki_miner.models.youtube import FetchedMedia
from anki_miner.orchestration.episode_processor import (
    EpisodeProcessor,
    _build_lemma_context,
    _build_pos_context,
    _EpisodeContext,
    _source_label,
    sanitize_source_label,
)
from anki_miner.presenters import NullPresenter
from anki_miner.services.anki_service import AnkiService
from anki_miner.services.asr.subtitle_generation import SubtitleGenResult, SubtitleGenStatus
from anki_miner.services.definition_service import DefinitionService
from anki_miner.services.pitch_accent_service import PitchEntry
from anki_miner.services.subtitle_parser import SubtitleParserService
from anki_miner.services.word_filter import WordFilterService
from anki_miner.services.word_list_service import WordListService
from tests.conftest import build_processor
from tests.unit._processor_fixtures import make_media as _make_media
from tests.unit._processor_fixtures import make_word

# These suites build verbs unless a test says otherwise.
_make_word = partial(make_word, pos="動詞")


class TestSanitizeSourceLabel:
    """Tests for sanitize_source_label (Issue #83)."""

    def test_strips_arr_metadata_block_and_release_group(self):
        label = (
            "Season 01 — Gals Can't Be Kind to Otaku!! (2026) - S01E01 - "
            "Can a Gal Be Kind to Otaku [WEBRip-1080p][10bit][AV1][Opus 2.0][JA]-Trix"
        )
        assert sanitize_source_label(label) == (
            "Season 01 — Gals Can't Be Kind to Otaku!! (2026) - S01E01 - Can a Gal Be Kind to Otaku"
        )

    def test_preserves_mid_title_brackets(self):
        label = "Show [Blu-ray] - S01E01 - Title [JA]"
        assert sanitize_source_label(label) == "Show [Blu-ray] - S01E01 - Title"

    def test_no_brackets_is_noop(self):
        label = "TestSeries — Episode 1"
        assert sanitize_source_label(label) == label

    def test_trailing_group_without_release_group(self):
        assert sanitize_source_label("Some Title [JA]") == "Some Title"

    def test_multiple_adjacent_groups(self):
        label = "Title [1080p] [x265] [JA]-Group"
        assert sanitize_source_label(label) == "Title"

    def test_strips_surrounding_whitespace(self):
        assert sanitize_source_label("  Padded Title  ") == "Padded Title"

    def test_empty_string(self):
        assert sanitize_source_label("") == ""

    def test_all_metadata_collapses_to_empty(self):
        assert sanitize_source_label("[WEBRip][JA]-Trix") == ""

    @pytest.mark.parametrize(
        ("label", "expected"),
        [
            ("[SubsPlease] Frieren - 01 (1080p) [ABCD1234]", "Frieren - 01"),
            ("[Erai-raws] Show - 03 (BD 1080p HEVC)", "Show - 03"),
            ("[Grp] Show - 04 (1920x1080 x264)", "Show - 04"),
            ("Movie (2019)", "Movie (2019)"),
            ("[Oshi no Ko] - 01", "[Oshi no Ko] - 01"),
            # A bracket with a space reads as a title, not a release group.
            ("[Oshi no Ko] 01", "[Oshi no Ko] 01"),
            ("Anime — [Oshi no Ko] 01", "Anime — [Oshi no Ko] 01"),
            ("[Judas] Jujutsu Kaisen 0", "Jujutsu Kaisen 0"),
            ("Show [Blu-ray] - S01E01 - Title", "Show [Blu-ray] - S01E01 - Title"),
        ],
    )
    def test_strips_a_leading_group_tag_and_a_trailing_resolution(self, label, expected):
        assert sanitize_source_label(label) == expected

    def test_source_label_sanitizes_series_and_episode_separately(self):
        assert _source_label("[Grp] Series (1080p)", "[Grp] Series - 02 (1080p)") == "Series — Series - 02"

    def test_source_label_keeps_a_part_that_is_only_a_bracketed_title(self):
        assert _source_label("[Oshi no Ko]", "Episode 01") == "[Oshi no Ko] — Episode 01"
        assert _source_label("[Oshi no Ko] Season 2", "[Oshi no Ko] S2 - 01") == (
            "[Oshi no Ko] Season 2 — [Oshi no Ko] S2 - 01"
        )

    def test_source_label_drops_an_empty_part(self):
        assert _source_label("", "Episode 1") == "Episode 1"


class TestBuildLemmaContext:
    """Lemma context for the definition/glossary batches: a kana-front token
    (mined_form ゆう, lemma 言う) supplies its lemma so the dictionary lookup's
    Rule A' scope can prefer the right lexeme over same-reading homographs."""

    def test_kana_front_maps_mined_form_to_lemma(self):
        word = TokenizedWord(
            surface="ゆう",
            lemma="言う",
            reading="ユウ",
            sentence="そうゆうことか",
            start_time=1.0,
            end_time=2.0,
            duration=1.0,
            orth_base="ゆう",
            pos="動詞",
        )
        assert word.mined_form == "ゆう"
        assert _build_lemma_context([word]) == {"ゆう": "言う"}

    def test_identity_lemma_excluded(self):
        # 食べた: mined_form == lemma == 食べる — nothing to disambiguate.
        word = _make_word()
        assert word.mined_form == word.lemma
        assert _build_lemma_context([word]) == {}

    def test_empty_lemma_excluded(self):
        word = TokenizedWord(
            surface="ろう瑚",
            lemma="",
            reading="ロウゴ",
            sentence="ろう瑚のテスト",
            start_time=1.0,
            end_time=2.0,
            duration=1.0,
            pos="名詞",
        )
        assert _build_lemma_context([word]) == {}

    def test_first_seen_wins_for_duplicate_mined_forms(self):
        a = TokenizedWord(
            surface="ゆう",
            lemma="言う",
            reading="ユウ",
            sentence="そうゆうことか",
            start_time=1.0,
            end_time=2.0,
            duration=1.0,
            orth_base="ゆう",
            pos="動詞",
        )
        b = TokenizedWord(
            surface="ゆっ",
            lemma="結う",
            reading="ユッ",
            sentence="髪をゆった",
            start_time=3.0,
            end_time=4.0,
            duration=1.0,
            orth_base="ゆう",
            pos="動詞",
        )
        assert _build_lemma_context([a, b]) == {"ゆう": "言う"}


class TestLemmaContextCallShape:
    """Seam-1 (A-5): the legacy call shape at the ``get_definitions_batch`` /
    ``get_glossaries_batch`` call sites. An empty ``lemma_context`` must call
    both services WITHOUT the ``lemma_context`` kwarg at all (the pre-Rule-A'
    call shape some callers still rely on); a non-empty one must always pass
    it.

    A plain ``MagicMock`` would accept any kwarg silently and could not catch
    either regression, so the double here is a real function with a real
    signature: one variant has no ``lemma_context`` parameter at all (an
    unconditional ``lemma_context=...`` raises "unexpected keyword
    argument"), the other requires it with no default (dropping
    ``**lemma_kwargs`` entirely raises "missing 1 required keyword-only
    argument"). Either mutation surfaces as a caught exception that fails the
    run (`process_episode`'s broad ``except Exception`` turns it into
    ``result.errors``), not a crash — so the assertions read the result, not
    a raised exception.
    """

    def _strict_service(self, *, requires_lemma_context: bool) -> MagicMock:
        # ``pos_context`` is accepted by both variants: it follows its own
        # convention, pinned by TestPosContextCallShape.
        service = MagicMock(name="definition_service")
        if requires_lemma_context:

            def get_definitions_batch(
                words,
                progress_callback=None,
                fallback_context=None,
                *,
                is_cancelled=None,
                lemma_context,
                pos_context=None,
            ):
                assert lemma_context
                return ["1. def"] * len(words)

            def get_glossaries_batch(
                words,
                progress_callback=None,
                fallback_context=None,
                *,
                is_cancelled=None,
                lemma_context,
                pos_context=None,
            ):
                assert lemma_context
                return ["1. gloss"] * len(words)

        else:

            def get_definitions_batch(
                words, progress_callback=None, fallback_context=None, *, is_cancelled=None, pos_context=None
            ):
                return ["1. def"] * len(words)

            def get_glossaries_batch(
                words, progress_callback=None, fallback_context=None, *, is_cancelled=None, pos_context=None
            ):
                return ["1. gloss"] * len(words)

        service.get_definitions_batch = get_definitions_batch
        service.get_glossaries_batch = get_glossaries_batch
        service.has_usable_offline_provider.return_value = True
        return service

    def _run(self, test_config, mock_services, tmp_path, word, service):
        # Glossary field mapped so get_glossaries_batch's call shape is
        # exercised too, not just get_definitions_batch's.
        cfg = replace(test_config, anki_fields={**test_config.anki_fields, "glossary": "Glossary"})
        mock_services["definition_service"] = service
        proc = build_processor(config=cfg, **mock_services, presenter=NullPresenter())

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media("w"))]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        return proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

    def test_empty_lemma_context_calls_without_the_kwarg(self, test_config, mock_services, tmp_path):
        word = _make_word("食べる")  # mined_form == lemma -> empty lemma_context
        service = self._strict_service(requires_lemma_context=False)

        result = self._run(test_config, mock_services, tmp_path, word, service)

        assert result.errors == []
        assert result.cards_created == 1

    def test_nonempty_lemma_context_calls_with_the_kwarg(self, test_config, mock_services, tmp_path):
        word = TokenizedWord(
            surface="ゆう",
            lemma="言う",
            reading="ユウ",
            sentence="そうゆうことか",
            start_time=1.0,
            end_time=2.0,
            duration=1.0,
            orth_base="ゆう",
            pos="動詞",
        )
        service = self._strict_service(requires_lemma_context=True)

        result = self._run(test_config, mock_services, tmp_path, word, service)

        assert result.errors == []
        assert result.cards_created == 1


class TestBuildPosContext:
    """The token POS for the batches' row rank: wty rows of one headword differ
    only by part of speech, so it is what opens a verb's card on its verb row."""

    def test_maps_mined_form_to_pos(self):
        assert _build_pos_context([make_word("pick", surface="pick", pos="VERB")]) == {"pick": "VERB"}

    def test_a_token_without_pos_is_skipped(self):
        words = [make_word("pick", surface="pick", pos=None), make_word("go", surface="go", pos="")]
        assert _build_pos_context(words) == {}

    def test_first_seen_wins_for_duplicate_mined_forms(self):
        words = [make_word("watch", surface="watch", pos="VERB"), make_word("watch", surface="watch", pos="NOUN")]
        assert _build_pos_context(words) == {"watch": "VERB"}


class TestPosContextCallShape:
    """``pos_context`` reaches both batches when a token has a POS, and is left
    out entirely when none has (the legacy call shape)."""

    def _run(self, test_config, mock_services, tmp_path, word, seen):
        def get_definitions_batch(words, progress_callback=None, fallback_context=None, *, is_cancelled=None, **kw):
            seen.append(("definitions", kw))
            return ["1. def"] * len(words)

        def get_glossaries_batch(words, progress_callback=None, fallback_context=None, *, is_cancelled=None, **kw):
            seen.append(("glossaries", kw))
            return ["1. gloss"] * len(words)

        service = MagicMock(name="definition_service")
        service.get_definitions_batch = get_definitions_batch
        service.get_glossaries_batch = get_glossaries_batch
        service.has_usable_offline_provider.return_value = True
        cfg = replace(test_config, anki_fields={**test_config.anki_fields, "glossary": "Glossary"})
        mock_services["definition_service"] = service
        proc = build_processor(config=cfg, **mock_services, presenter=NullPresenter())
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media("w"))]
        mock_services["anki_service"].create_cards_batch.return_value = [1]
        return proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

    def test_the_token_pos_reaches_both_batches(self, test_config, mock_services, tmp_path):
        seen: list[tuple[str, dict]] = []
        result = self._run(test_config, mock_services, tmp_path, _make_word("食べる"), seen)
        assert result.errors == []
        assert seen == [
            ("definitions", {"pos_context": {"食べる": "動詞"}}),
            ("glossaries", {"pos_context": {"食べる": "動詞"}}),
        ]

    def test_no_pos_leaves_the_kwarg_out(self, test_config, mock_services, tmp_path):
        seen: list[tuple[str, dict]] = []
        result = self._run(test_config, mock_services, tmp_path, make_word("食べる", surface="食べる", pos=None), seen)
        assert result.errors == []
        assert seen == [("definitions", {}), ("glossaries", {})]


class TestProcessEpisode:
    """Tests for EpisodeProcessor.process_episode method."""

    @pytest.fixture
    def processor(self, test_config, mock_services):
        return build_processor(
            config=test_config,
            **mock_services,
            presenter=NullPresenter(),
        )

    def test_full_pipeline_happy_path(self, processor, mock_services, tmp_path):
        """All 5 phases complete successfully."""
        video = tmp_path / "ep01.mkv"
        sub = tmp_path / "ep01.ass"

        words = [_make_word("食べる"), _make_word("走る", 5.0)]
        media1, media2 = _make_media("taberu"), _make_media("hashiru")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [
            (words[0], media1),
            (words[1], media2),
        ]
        mock_services["definition_service"].get_definitions_batch.return_value = [
            "1. to eat",
            "1. to run",
        ]
        mock_services["anki_service"].create_cards_batch.return_value = [1, 2]

        result = processor.process_episode(video, sub)

        assert result.total_words_found == 2
        assert result.new_words_found == 2
        assert result.cards_created == 2
        assert result.success is True
        assert result.elapsed_time > 0

    def test_video_path_never_calls_sentence_tts(self, test_config, mock_services, tmp_path):
        """Sentence TTS is reading-only: process_episode never consults the fetcher,
        even with the feature fully enabled."""
        from dataclasses import replace as dc_replace

        cfg = dc_replace(test_config, reading_tts_enabled=True)
        sentence_fetcher = MagicMock(name="SentenceFetcher")
        proc = build_processor(
            config=cfg,
            **mock_services,
            presenter=NullPresenter(),
            sentence_audio_fetcher=sentence_fetcher,
        )
        assert proc._reading_tts_active is True  # gate on; path is what protects video

        words = [_make_word("食べる")]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [(words[0], _make_media("taberu"))]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        result = proc.process_episode(tmp_path / "ep01.mkv", tmp_path / "ep01.ass")

        assert result.cards_created == 1
        sentence_fetcher.fetch.assert_not_called()

    def test_skipped_duplicates_surfaced_as_warning(self, test_config, mock_services, tmp_path):
        """A non-zero last_skipped_duplicates from card creation is reported."""
        presenter = MagicMock()
        proc = build_processor(
            config=test_config,
            **mock_services,
            presenter=presenter,
        )

        words = [_make_word("食べる"), _make_word("走る", start_time=5.0)]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [
            (words[0], _make_media("taberu")),
            (words[1], _make_media("hashiru")),
        ]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. eat", "1. run"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]
        mock_services["anki_service"].last_skipped_duplicates = 1

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        warnings = [c.args[0] for c in presenter.show_warning.call_args_list]
        assert any("Skipped 1" in w and "already in anki" in w.lower() for w in warnings)

    def test_media_store_failures_surfaced_as_warning(self, test_config, mock_services, tmp_path):
        """A non-zero last_media_store_failures from card creation is reported."""
        presenter = MagicMock()
        proc = build_processor(
            config=test_config,
            **mock_services,
            presenter=presenter,
        )

        words = [_make_word("食べる"), _make_word("走る", start_time=5.0)]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [
            (words[0], _make_media("taberu")),
            (words[1], _make_media("hashiru")),
        ]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. eat", "1. run"]
        mock_services["anki_service"].create_cards_batch.return_value = [1, 2]
        mock_services["anki_service"].last_skipped_duplicates = 0
        mock_services["anki_service"].last_media_store_failures = 3

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        warnings = [c.args[0] for c in presenter.show_warning.call_args_list]
        assert any("3 media file" in w and "no audio or screenshot" in w for w in warnings)

    def test_early_return_no_words(self, processor, mock_services, tmp_path):
        """No words found in subtitles → early return."""
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = []

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.total_words_found == 0
        assert result.cards_created == 0
        mock_services["anki_service"].get_existing_vocabulary.assert_not_called()

    def test_empty_parse_after_cancel_is_cancelled(self, processor, mock_services, tmp_path):
        cancel_event = threading.Event()

        def _parse_then_cancel(_subtitle_file, _offset=None):
            cancel_event.set()
            return []

        mock_services["subtitle_parser"].parse_subtitle_file.side_effect = _parse_then_cancel

        result = processor.process_episode(
            tmp_path / "v.mkv",
            tmp_path / "s.ass",
            cancel_event=cancel_event,
        )

        assert result.errors == ["Processing cancelled by user"]

    def test_empty_filter_after_cancel_is_cancelled(self, processor, mock_services, tmp_path):
        cancel_event = threading.Event()
        word = _make_word()
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()

        def _filter_then_cancel(_words, _existing):
            cancel_event.set()
            return []

        mock_services["word_filter"].filter_unknown.side_effect = _filter_then_cancel

        result = processor.process_episode(
            tmp_path / "v.mkv",
            tmp_path / "s.ass",
            cancel_event=cancel_event,
        )

        assert result.errors == ["Processing cancelled by user"]

    def test_ambiguous_reading_count_is_reported(self, test_config, mock_services, tmp_path):
        presenter = MagicMock(spec=NullPresenter())
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = []
        mock_services["subtitle_parser"].ambiguous_reading_count = 2
        processor = build_processor(
            config=test_config,
            presenter=presenter,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        warnings = [str(c.args[0]) for c in presenter.show_warning.call_args_list]
        assert any("2" in warning and "more than one reading" in warning for warning in warnings)

    def test_early_return_all_words_known(self, processor, mock_services, tmp_path):
        """All words already in Anki → early return."""
        words = [_make_word()]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = {"食べる"}
        mock_services["word_filter"].filter_unknown.return_value = []

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.total_words_found == 1
        assert result.new_words_found == 0
        assert result.cards_created == 0
        mock_services["media_extractor"].extract_media_batch.assert_not_called()

    def test_early_return_no_media(self, processor, mock_services, tmp_path):
        """No media extracted → early return with error."""
        words = [_make_word()]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = []

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.cards_created == 0
        assert len(result.errors) > 0
        mock_services["definition_service"].get_definitions_batch.assert_not_called()

    @pytest.mark.parametrize(
        ("has_picture", "message"),
        [(False, "This file has no video picture."), (None, "This video file cannot be read.")],
    )
    def test_a_file_without_a_picture_stops_before_the_review(
        self, processor, mock_services, tmp_path, has_picture, message
    ):
        words = [_make_word()]
        mock_services["subtitle_parser"].parse_subtitle_file_with_index.return_value = (words, [])
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].has_picture.return_value = has_picture
        reviewed: list[list] = []

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=reviewed.append)

        assert result.errors == [message]
        assert reviewed == []
        mock_services["media_extractor"].extract_media_batch.assert_not_called()
        known = known_run_failure(message)
        assert known is not None and known.summary == message

    @pytest.mark.parametrize("skipped", ["no picture field", "audiobook"])
    def test_a_file_without_a_picture_mines_when_no_picture_is_cut(self, skipped, test_config, mock_services, tmp_path):
        config = test_config
        if skipped == "no picture field":
            config = replace(test_config, anki_fields={**test_config.anki_fields, "picture": ""})
        processor = build_processor(config=config, presenter=NullPresenter(), **mock_services)
        word = _make_word()
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].has_picture.return_value = False
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media("w"))]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        result = processor.process_episode(tmp_path / "v.m4b", tmp_path / "s.ass", audio_only=skipped == "audiobook")

        assert result.cards_created == 1

    def test_unmapped_picture_and_audio_skip_media_generation(self, test_config, mock_services, tmp_path):
        fields = dict(test_config.anki_fields)
        fields.update(picture="", audio="")
        proc = build_processor(
            config=replace(test_config, anki_fields=fields),
            **mock_services,
            presenter=NullPresenter(),
        )
        word = _make_word()
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.side_effect = AssertionError("media generated")
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        result = proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.cards_created == 1
        mock_services["media_extractor"].extract_media_batch.assert_not_called()
        payload = mock_services["anki_service"].create_cards_batch.call_args.args[0][0]
        assert payload.media == MediaData()

    def test_data_flow_between_phases(self, processor, mock_services, tmp_path):
        """Verify that outputs of one phase are passed as inputs to the next."""
        video = tmp_path / "v.mkv"
        sub = tmp_path / "s.ass"
        word = _make_word()
        media = _make_media()

        # Neutralize the per-field styling seam so this data-flow assertion stays
        # focused on phase wiring. The plain "1. to eat" definition carries no
        # miner markup, so attach_card_style_block leaves it unchanged anyway.
        mock_services["definition_service"].css_entries.return_value = []

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor.process_episode(video, sub)

        # Verify subtitle_parser gets the subtitle file
        mock_services["subtitle_parser"].parse_subtitle_file.assert_called_once_with(sub, None)

        # Verify word_filter gets all_words and existing vocab
        mock_services["word_filter"].filter_unknown.assert_called_once()
        args = mock_services["word_filter"].filter_unknown.call_args
        assert args[0][0] == [word]  # all_words
        assert args[0][1] == set()  # existing_vocabulary

        # Verify media_extractor gets the video and unknown words
        mock_services["media_extractor"].extract_media_batch.assert_called_once()
        me_args = mock_services["media_extractor"].extract_media_batch.call_args
        assert me_args[0][0] == video
        assert me_args[0][1] == [word]

        # Verify definition_service gets lemmas of words with media
        mock_services["definition_service"].get_definitions_batch.assert_called_once()
        ds_args = mock_services["definition_service"].get_definitions_batch.call_args
        assert ds_args[0][0] == [("食べる", "たべる")]
        # Lookup-miss fallback context (5.2): equal forms are harmless because
        # the candidate builder skips the duplicate.
        assert ds_args[0][2] == {"食べる": ("食べる", None)}

        # Verify anki_service gets combined CardPayload entries
        mock_services["anki_service"].create_cards_batch.assert_called_once()
        as_args = mock_services["anki_service"].create_cards_batch.call_args
        card_data = as_args[0][0]
        assert len(card_data) == 1
        # Every card now carries an unconditional "source" stamp (Issue #69);
        # the field-level opt-in in AnkiService decides whether it lands.
        expected_source = f"{video.parent.name} — {video.stem} @ 00:00:01"
        assert card_data[0] == CardPayload(
            word=word,
            media=media,
            definition="1. to eat",
            extra_fields={"source": expected_source},
        )

    def test_variant_spelling_keys_definition_lookup(self, processor, mock_services, tmp_path):
        """A different-kanji UniDic lemma is excluded from miss fallback."""
        video = tmp_path / "v.mkv"
        sub = tmp_path / "s.ass"
        word = _make_word(lemma="遣る")
        word.orth_base = "殺る"
        word.pos = "動詞"
        word.lemma_reading = "やる"
        word.expression_reading = "やる"
        media = _make_media()

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to do someone in"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor.process_episode(video, sub)

        ds_args = mock_services["definition_service"].get_definitions_batch.call_args
        assert ds_args[0][0] == [("殺る", "やる")]
        assert ds_args[0][2] == {"殺る": ("", None)}

    def test_audio_only_flag_reaches_extract_media_batch(self, processor, mock_services, tmp_path):
        """audio_only=True is threaded down to extract_media_batch."""
        video = tmp_path / "book.m4b"
        sub = tmp_path / "book.srt"
        word = _make_word()

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor.process_episode(video, sub, audio_only=True)

        me_kwargs = mock_services["media_extractor"].extract_media_batch.call_args.kwargs
        assert me_kwargs["audio_only"] is True

    def test_audio_only_defaults_false(self, processor, mock_services, tmp_path):
        """Default process_episode call passes audio_only=False to the extractor."""
        video = tmp_path / "ep01.mkv"
        sub = tmp_path / "ep01.ass"
        word = _make_word()

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor.process_episode(video, sub)

        me_kwargs = mock_services["media_extractor"].extract_media_batch.call_args.kwargs
        assert me_kwargs["audio_only"] is False

    def _run_phase3(
        self, test_config, mock_services, tmp_path, *, fmt="avif", resolved: "str | None" = "webp", audio_only=False
    ):
        """Drive process_episode through phase 3 with animated screenshots configured.

        Returns the MagicMock presenter so callers can inspect show_warning.
        """
        cfg = replace(test_config, screenshot_animated=True, screenshot_animated_format=fmt)
        presenter = MagicMock()
        proc = build_processor(
            config=cfg,
            **mock_services,
            presenter=presenter,
        )
        word = _make_word()
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].resolve_animated_format.return_value = resolved
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]
        proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass", audio_only=audio_only)
        return presenter

    def test_avif_fallback_warns_and_threads_webp(self, test_config, mock_services, tmp_path):
        """AVIF configured + resolver returns webp → warn once + thread animated_format=webp."""
        presenter = self._run_phase3(test_config, mock_services, tmp_path, fmt="avif", resolved="webp")

        warnings = [c.args[0] for c in presenter.show_warning.call_args_list]
        assert any("WebP" in w and "AVIF" in w for w in warnings)
        me_kwargs = mock_services["media_extractor"].extract_media_batch.call_args.kwargs
        assert me_kwargs["animated_format"] == "webp"

    def test_no_animated_encoder_warns_unavailable(self, test_config, mock_services, tmp_path):
        """Resolver returns None → 'unavailable' warning + thread animated_format=None."""
        presenter = self._run_phase3(test_config, mock_services, tmp_path, fmt="avif", resolved=None)

        warnings = [c.args[0] for c in presenter.show_warning.call_args_list]
        assert any("unavailable" in w.lower() for w in warnings)
        me_kwargs = mock_services["media_extractor"].extract_media_batch.call_args.kwargs
        assert me_kwargs["animated_format"] is None

    def test_webp_configured_missing_warns_unavailable_not_fallback(self, test_config, mock_services, tmp_path):
        """WebP-primary config + resolver None → generic 'unavailable', NOT the AVIF→WebP line."""
        presenter = self._run_phase3(test_config, mock_services, tmp_path, fmt="webp", resolved=None)

        warnings = [c.args[0] for c in presenter.show_warning.call_args_list]
        assert any("unavailable" in w.lower() for w in warnings)
        assert not any("Using WebP" in w for w in warnings)

    def test_usable_format_does_not_warn(self, test_config, mock_services, tmp_path):
        """AVIF configured + resolver returns avif → no fallback warning."""
        presenter = self._run_phase3(test_config, mock_services, tmp_path, fmt="avif", resolved="avif")

        warnings = [c.args[0] for c in presenter.show_warning.call_args_list]
        assert not any("animated screenshot" in w.lower() for w in warnings)
        me_kwargs = mock_services["media_extractor"].extract_media_batch.call_args.kwargs
        assert me_kwargs["animated_format"] == "avif"

    def test_audio_only_skips_resolve_and_warning(self, test_config, mock_services, tmp_path):
        """audio_only=True → resolver never consulted, no fallback warning, no animated_format kwarg."""
        presenter = self._run_phase3(test_config, mock_services, tmp_path, fmt="avif", resolved="webp", audio_only=True)

        mock_services["media_extractor"].resolve_animated_format.assert_not_called()
        warnings = [c.args[0] for c in presenter.show_warning.call_args_list]
        assert not any("WebP" in w for w in warnings)
        me_kwargs = mock_services["media_extractor"].extract_media_batch.call_args.kwargs
        assert "animated_format" not in me_kwargs

    def test_fallback_warning_once_per_episode(self, test_config, mock_services, tmp_path):
        """Each episode (each process_episode call) emits exactly one fallback warning."""
        self._run_phase3(test_config, mock_services, tmp_path, fmt="avif", resolved="webp")
        presenter = self._run_phase3(test_config, mock_services, tmp_path, fmt="avif", resolved="webp")

        # The second run's presenter saw exactly one AVIF→WebP warning.
        webp_warnings = [c.args[0] for c in presenter.show_warning.call_args_list if "Using WebP" in c.args[0]]
        assert len(webp_warnings) == 1

    def test_subtitle_parse_error_handling(self, processor, mock_services, tmp_path):
        """SubtitleParseError should be caught and returned as error."""
        mock_services["subtitle_parser"].parse_subtitle_file.side_effect = SubtitleParseError("parse failed")

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.success is False
        assert any("parse failed" in e for e in result.errors)
        assert result.elapsed_time > 0

    def test_unexpected_exception_handling(self, processor, mock_services, tmp_path):
        """Unexpected exceptions should be caught and returned as error."""
        mock_services["subtitle_parser"].parse_subtitle_file.side_effect = RuntimeError("unexpected")

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.success is False
        assert any("unexpected" in e.lower() for e in result.errors)

    def test_elapsed_time_positive(self, processor, mock_services, tmp_path):
        """Elapsed time should always be > 0."""
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = []

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.elapsed_time > 0

    def test_partial_media_extraction(self, processor, mock_services, tmp_path):
        """When only some words get media, only those should get definitions/cards."""
        words = [_make_word("食べる"), _make_word("走る", 5.0), _make_word("泳ぐ", 10.0)]
        media1 = _make_media("taberu")
        # Only first word gets media

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [
            (words[0], media1),
        ]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # Only 1 definition fetched (for the word with media)
        ds_args = mock_services["definition_service"].get_definitions_batch.call_args
        assert ds_args[0][0] == [("食べる", "たべる")]

        assert result.cards_created == 1

    def test_mid_batch_failure_preserves_partial_card_ids(self, test_config, mock_services, tmp_path):
        """OVH-008: mid-batch AnkiConnectionError → partial IDs from completed
        batches are harvested from last_created_note_ids and returned in the
        result so the Undo button can appear.
        """
        from anki_miner.exceptions import AnkiConnectionError

        batch1_ids = [101, 102, 103]
        words = [_make_word("食べる")]
        media = _make_media("taberu")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [(words[0], media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]

        # Simulate: create_cards_batch raises mid-run but the AnkiService finally
        # has already stashed batch-1 IDs in last_created_note_ids.
        def _raise_mid_batch(card_data, progress_callback=None):
            mock_services["anki_service"].last_created_note_ids = batch1_ids
            raise AnkiConnectionError("Anki connection lost on batch 2")

        mock_services["anki_service"].create_cards_batch.side_effect = _raise_mid_batch

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.card_ids == batch1_ids
        assert result.cards_created == len(batch1_ids)
        assert result.total_words_found == 1
        assert result.new_words_found == 1
        assert result.success is False
        assert any("3 card" in e for e in result.errors)

    def test_mid_batch_failure_records_confirmed_cards(self, test_config, mock_services, tmp_path):
        """R1a-001: cards Anki confirmed before a later batch failed get the same
        'mined' known-words receipt and stats session as a created card would."""
        from anki_miner.services.known_word_db import KnownWordDB

        known_db = KnownWordDB(tmp_path / "known_words.db", language="ja")
        known_db.initialize()
        mock_stats = MagicMock()
        mock_stats.is_available.return_value = True
        words = [_make_word("食べる")]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [(words[0], _make_media("taberu"))]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]

        def _raise_mid_batch(card_data, progress_callback=None):
            mock_services["anki_service"].last_created_note_ids = [1, 2]
            mock_services["anki_service"].last_created_mined_forms = ["a", "b"]
            raise AnkiConnectionError("Anki connection lost on batch 2")

        mock_services["anki_service"].create_cards_batch.side_effect = _raise_mid_batch
        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            stats_service=mock_stats,
            known_word_db=known_db,
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.card_ids == [1, 2]
        assert result.mined_forms == ["a", "b"]
        mock_stats.record_session.assert_called_once()
        assert mock_stats.record_session.call_args[0][0].note_ids == [1, 2]
        assert known_db.get_words_by_source("mined") == {"a", "b"}

    def test_early_phase_failure_does_not_attribute_prior_episode_ids(self, test_config, mock_services, tmp_path):
        """OVH-008 correctness guard: a failure in phase 1-4 (before
        create_cards_batch runs) must NOT attribute the PREVIOUS episode's IDs.

        The processor resets last_created_note_ids at the START of
        process_episode so stale IDs from an earlier run are cleared before
        the except handler reads them.

        Guard strength: stale IDs are injected directly onto anki_service
        IMMEDIATELY BEFORE the crashing call — the reset at the top of
        process_episode is the ONLY thing that can clear them, so removing
        that line makes this test fail.
        """
        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            **mock_services,
        )

        # Phase 1 crashes before create_cards_batch ever runs.
        mock_services["subtitle_parser"].parse_subtitle_file.side_effect = RuntimeError("parse crash")

        # Plant stale IDs directly on anki_service right before the call.
        # No prior process_episode run touches them — only the reset inside
        # process_episode can clear them before the except handler reads the
        # attribute.
        mock_services["anki_service"].last_created_note_ids = [201, 202]

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.card_ids == []
        assert result.cards_created == 0
        assert result.success is False


class TestWaitForAnkiAfterReview:
    """I1-017: a closed Anki after the word review is waited out, so the choices survive."""

    @staticmethod
    def _closed() -> AnkiConnectionError:
        exc = AnkiConnectionError("Cannot connect to AnkiConnect. Is Anki running?")
        exc.__cause__ = requests.exceptions.ConnectionError("refused")
        return exc

    @pytest.fixture
    def processor(self, test_config, mock_services):
        return build_processor(config=test_config, **mock_services, presenter=NullPresenter())

    @pytest.fixture
    def run(self, processor, mock_services, tmp_path, monkeypatch):
        monkeypatch.setattr("anki_miner.orchestration.episode_processor._ANKI_WAIT_POLL_S", 0)
        words = [_make_word("食べる")]
        anki = mock_services["anki_service"]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["subtitle_parser"].parse_subtitle_file_with_index.return_value = (words, [])
        mock_services["subtitle_parser"].count_fronts.return_value = {}
        anki.get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [(words[0], _make_media("taberu"))]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        processor.waits_for_anki_after_review = True

        def _run(**kwargs):
            return processor.process_episode(tmp_path / "ep01.mkv", tmp_path / "ep01.ass", **kwargs)

        return _run

    def test_waits_until_anki_answers_then_creates_the_cards(self, run, mock_services):
        anki = mock_services["anki_service"]
        anki.create_cards_batch.side_effect = [self._closed(), [1]]
        anki.collection_answers.side_effect = [False, False, True]
        reviews: list = []

        result = run(curation_callback=lambda words: reviews.append(words) or words)

        assert result.success is True
        assert result.cards_created == 1
        assert len(reviews) == 1
        assert anki.collection_answers.call_count == 3

    def test_cancel_ends_the_wait(self, run, mock_services):
        anki = mock_services["anki_service"]
        cancel = threading.Event()
        anki.create_cards_batch.side_effect = self._closed()
        anki.collection_answers.side_effect = lambda: cancel.set()

        result = run(curation_callback=lambda words: words, cancel_event=cancel)

        assert result.errors == [CANCELLED_ERROR]
        assert anki.create_cards_batch.call_count == 1

    def test_a_drop_while_cards_are_written_is_never_repeated(self, run, mock_services):
        anki = mock_services["anki_service"]

        def _drop(*_args):
            anki.anki_write_state = AnkiWriteState.NOTE_WRITE_UNCERTAIN
            raise self._closed()

        anki.create_cards_batch.side_effect = _drop

        result = run(curation_callback=lambda words: words)

        assert result.success is False
        anki.collection_answers.assert_not_called()

    @pytest.mark.parametrize("headless", [True, False])
    def test_no_wait_without_a_review_or_on_the_command_line(self, run, processor, mock_services, headless):
        anki = mock_services["anki_service"]
        anki.create_cards_batch.side_effect = self._closed()
        processor.waits_for_anki_after_review = not headless

        result = run(curation_callback=(lambda words: words) if headless else None)

        assert result.success is False
        anki.collection_answers.assert_not_called()


class TestOptionalServices:
    """Tests for EpisodeProcessor with optional pitch accent and frequency services."""

    def test_frequency_service_attaches_ranks(self, test_config, mock_services, tmp_path):
        """Frequency attaches min + harmonic + per-source breakdown from ONE fetch."""
        word = _make_word("食べる")
        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        # Two sources so min (200) and harmonic differ, proving both are derived.
        mock_frequency.lookup_all_many.side_effect = lambda pairs: [
            [("BCCWJ", 400, None), ("JPDB", 200, None)] for _ in pairs
        ]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            frequency_service=mock_frequency,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # A single batched per-source fetch, reading-scoped (word.reading "タベル"
        # → hiragana-normalized "たべる"); min + harmonic are derived locally from
        # that one lookup_all_many via the pure min_rank/harmonic_rank helpers.
        mock_frequency.lookup_all_many.assert_called_once_with([(word.lemma, "たべる")])
        # Derived from the fetched breakdown: min = 200 (drives filtering),
        # harmonic = floor(2 / (1/400 + 1/200)) = 266 (drives the sort field).
        assert word.frequency_rank == 200
        assert word.frequency_harmonic_rank == 266
        assert word.frequency_sources == [("BCCWJ", 400, None), ("JPDB", 200, None)]

    def test_same_stem_frequency_lemma_retry_on_miss(self, test_config, mock_services, tmp_path):
        """Whole-result retry remains for same-kanji okurigana alternates."""
        word = _make_word(lemma="表わす")
        word.orth_base = "表せる"
        word.lemma_reading = "あらわす"
        word.expression_reading = "あらわせる"
        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        mock_frequency.lookup_all_many.side_effect = [[[]], [[("BCCWJ", 1500, None)]]]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to bet"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            frequency_service=mock_frequency,
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert mock_frequency.lookup_all_many.call_args_list == [
            call([("表せる", "あらわせる")]),
            call([("表わす", "あらわす")]),
        ]
        assert word.frequency_rank == 1500

    def test_unsafe_lemma_does_not_supply_frequency_on_miss(self, test_config, mock_services, tmp_path):
        word = _make_word(lemma="返る")
        word.orth_base = "帰れる"
        word.lemma_reading = "かえる"
        word.expression_reading = "かえれる"
        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        mock_frequency.lookup_all_many.return_value = [[]]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. can go home"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            frequency_service=mock_frequency,
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_frequency.lookup_all_many.assert_called_once_with([("帰れる", "かえれる")])
        assert word.frequency_rank is None

    def test_variant_spelling_frequency_no_retry_when_spelling_ranked(self, test_config, mock_services, tmp_path):
        """A spelling any source ranks keeps its own rank — no lemma retry, so
        賭ける never inherits 掛ける's rank (the reported bug)."""
        word = _make_word(lemma="掛ける")
        word.orth_base = "賭ける"
        word.lemma_reading = "かける"
        word.expression_reading = "かける"
        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        mock_frequency.lookup_all_many.side_effect = lambda pairs: [[("JPDB", 12000, None)] for _ in pairs]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to bet"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            frequency_service=mock_frequency,
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_frequency.lookup_all_many.assert_called_once_with([("賭ける", "かける")])
        assert word.frequency_rank == 12000

    def test_lemma_fallback_batch_only_contains_missed_words(self, test_config, mock_services, tmp_path):
        """The fallback batch carries ONLY the whole-result-miss words, and each
        fallback result merges back onto the right word — neighbours keep their
        spelling-true sources."""
        hit1 = _make_word("食べる")
        miss = _make_word(lemma="表わす", start_time=5.0)
        miss.orth_base = "表せる"
        miss.lemma_reading = "あらわす"
        miss.expression_reading = "あらわせる"
        hit2 = _make_word("走る", 10.0)

        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        mock_frequency.lookup_all_many.side_effect = [
            # Primary batch: hit, miss, hit.
            [[("JPDB", 100, None)], [], [("JPDB", 300, None)]],
            # Fallback batch: only the missed word's lemma.
            [[("BCCWJ", 1500, None)]],
        ]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [hit1, miss, hit2]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [hit1, miss, hit2]
        mock_services["media_extractor"].extract_media_batch.return_value = [(hit1, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            frequency_service=mock_frequency,
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # Second call = fallback: exactly the one missed word, keyed by lemma.
        assert mock_frequency.lookup_all_many.call_args_list[1] == call([("表わす", "あらわす")])
        assert hit1.frequency_rank == 100
        assert miss.frequency_rank == 1500
        assert hit2.frequency_rank == 300

    def test_categorical_only_word_gets_no_numeric_rank_but_keeps_label(self, test_config, mock_services, tmp_path):
        """A word ranked ONLY by a word-based (categorical) source has no numeric
        rank/sort, yet its level label still reaches the card breakdown."""
        from anki_miner.services.frequency.render import render_frequency_html
        from anki_miner.services.frequency.storage import CATEGORICAL_RANK

        word = _make_word("食べる")
        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        mock_frequency.lookup_all_many.side_effect = lambda pairs: [[("JLPT", CATEGORICAL_RANK, "N5")] for _ in pairs]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            frequency_service=mock_frequency,
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # Sentinel excluded from both scalar aggregates -> no numeric rank/sort.
        assert word.frequency_rank is None
        assert word.frequency_harmonic_rank is None
        # But the breakdown keeps the source, and it renders the label (not the sentinel).
        assert word.frequency_sources == [("JLPT", CATEGORICAL_RANK, "N5")]
        html = render_frequency_html(word.frequency_sources)
        assert "N5" in html
        assert str(CATEGORICAL_RANK) not in html

    def test_mixed_numeric_and_categorical_uses_numeric_only(self, test_config, mock_services, tmp_path):
        """A word ranked by a real numeric source AND tagged by a categorical one
        keeps the numeric rank/sort — the categorical sentinel must not collapse
        the rank nor inflate the harmonic count n (45000, not 90000)."""
        from anki_miner.services.frequency.storage import CATEGORICAL_RANK

        word = _make_word("食べる")
        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        mock_frequency.lookup_all_many.side_effect = lambda pairs: [
            [("Freq", 45000, None), ("JLPT", CATEGORICAL_RANK, "N5")] for _ in pairs
        ]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            frequency_service=mock_frequency,
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert word.frequency_rank == 45000
        assert word.frequency_harmonic_rank == 45000  # NOT 90000 (no phantom n)
        assert word.frequency_sources == [("Freq", 45000, None), ("JLPT", CATEGORICAL_RANK, "N5")]

    def test_frequency_filter_removes_words(self, test_config, mock_services, tmp_path):
        """Frequency filter should remove words outside the threshold."""
        config = replace(test_config, max_frequency_rank=1000)

        word1 = _make_word("食べる")
        word1.frequency_rank = 500
        word2 = _make_word("走る", 5.0)
        word2.frequency_rank = 5000

        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        # One batch call covering both words: word1 → 500, word2 → 5000.
        mock_frequency.lookup_all_many.return_value = [[("BCCWJ", 500, None)], [("BCCWJ", 5000, None)]]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1, word2]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word1, word2]
        # word_filter.filter_by_frequency should be called; make it filter to just word1
        mock_services["word_filter"].filter_by_frequency.return_value = [word1]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word1, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            frequency_service=mock_frequency,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # Verify filter_by_frequency was called with the max_rank
        mock_services["word_filter"].filter_by_frequency.assert_called_once_with(
            [word1, word2], 1000, min_rank=0, keep_unranked=False
        )

    def test_a_minimum_alone_activates_the_frequency_filter(self, test_config, mock_services, tmp_path):
        """A min-only band must reach the filter; the gate used to read max only."""
        config = replace(test_config, min_frequency_rank=1000)

        word1 = _make_word("食べる")
        word1.frequency_rank = 500
        word2 = _make_word("走る", 5.0)
        word2.frequency_rank = 5000

        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        mock_frequency.lookup_all_many.return_value = [[("BCCWJ", 500, None)], [("BCCWJ", 5000, None)]]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1, word2]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word1, word2]
        # The minimum keeps the rarer word: rank 500 is inside the top 1000.
        mock_services["word_filter"].filter_by_frequency.return_value = [word2]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word2, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to run"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            frequency_service=mock_frequency,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].filter_by_frequency.assert_called_once_with(
            [word1, word2], 0, min_rank=1000, keep_unranked=False
        )

    def test_keep_unranked_is_passed_through(self, test_config, mock_services, tmp_path):
        """The unranked-words checkbox has to reach the filter, not just the config."""
        config = replace(test_config, max_frequency_rank=1000, frequency_keep_unranked=True)

        word1 = _make_word("食べる")
        word1.frequency_rank = 500

        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        mock_frequency.lookup_all_many.return_value = [[("BCCWJ", 500, None)]]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word1]
        mock_services["word_filter"].filter_by_frequency.return_value = [word1]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word1, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            frequency_service=mock_frequency,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].filter_by_frequency.assert_called_once_with(
            [word1], 1000, min_rank=0, keep_unranked=True
        )

    def test_bypass_optional_filters_skips_frequency(self, test_config, mock_services, tmp_path):
        """bypass_optional_filters=True skips the frequency cutoff."""
        config = replace(test_config, max_frequency_rank=1000, bypass_optional_filters=True)

        word1 = _make_word("食べる")
        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        mock_frequency.lookup_all_many.side_effect = lambda pairs: [[("BCCWJ", 500, None)] for _ in pairs]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word1]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word1, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            frequency_service=mock_frequency,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].filter_by_frequency.assert_not_called()

    def test_freq_cutoff_skipped_when_no_source_loaded(self, test_config, mock_services, tmp_path):
        """Regression (reported bug): a max_frequency_rank cutoff with NO frequency
        source loaded must NOT wipe every word. Pre-fix the ungated filter dropped
        every None-ranked word → 0 cards + a misleading 'All words already in Anki!',
        which the reporter mistook for 'won't re-mine deleted cards'.

        Uses a REAL WordFilterService so the actual None-rank drop executes — a
        mocked filter_by_frequency returns a truthy MagicMock and hides the bug.
        """
        config = replace(test_config, max_frequency_rank=15000, deduplicate_sentences=False)
        word = _make_word("食べる")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        presenter = MagicMock(spec=NullPresenter())
        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=presenter,
            frequency_service=None,  # no source loaded — the trigger condition
            **services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # The word survives the skipped cutoff and reaches card creation (pre-fix
        # this was never called — the list was empty).
        mock_services["anki_service"].create_cards_batch.assert_called_once()
        # And the user is told the cutoff is inert instead of silently getting 0.
        assert any(
            "frequency source" in str(c.args[0]).lower() for c in presenter.show_warning.call_args_list
        ), presenter.show_warning.call_args_list

    def test_freq_band_skipped_when_only_a_minimum_is_set(self, test_config, mock_services, tmp_path):
        """Same inert-band path as the max-only cutoff above, driven by the minimum.

        Also a REAL WordFilterService: a min-only band with no source would drop
        every None-ranked word just as the max-only one did.
        """
        config = replace(test_config, min_frequency_rank=500, deduplicate_sentences=False)
        word = _make_word("食べる")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        presenter = MagicMock(spec=NullPresenter())
        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=presenter,
            frequency_service=None,
            **services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["anki_service"].create_cards_batch.assert_called_once()
        assert any(
            "frequency source" in str(c.args[0]).lower() for c in presenter.show_warning.call_args_list
        ), presenter.show_warning.call_args_list

    def test_freq_cutoff_skipped_when_source_unavailable(self, test_config, mock_services, tmp_path):
        """Regression A2: the gate is two-part — service present AND has a loaded
        numeric source. A service whose on-disk index failed to load
        (has_numeric_source False) must also skip the cutoff, not wipe every word."""
        config = replace(test_config, max_frequency_rank=15000, deduplicate_sentences=False)
        word = _make_word("食べる")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = False
        mock_frequency.has_numeric_source.return_value = False

        presenter = MagicMock(spec=NullPresenter())
        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=presenter,
            frequency_service=mock_frequency,
            **services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["anki_service"].create_cards_batch.assert_called_once()
        assert any("frequency source" in str(c.args[0]).lower() for c in presenter.show_warning.call_args_list)

    def test_freq_cutoff_skipped_when_only_categorical_source(self, test_config, mock_services, tmp_path):
        """Bug F1: a chain whose ONLY loaded source is categorical (e.g. a JLPT-band
        dict) reports is_available True but has_numeric_source False — every row is
        CATEGORICAL_RANK, so no word gets a numeric rank. Gating the cutoff on
        is_available (pre-fix) dropped 100% of words → silent 0 cards. The cutoff
        must stay inert and the word must survive to card creation."""
        config = replace(test_config, max_frequency_rank=15000, deduplicate_sentences=False)
        word = _make_word("食べる")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True  # a source IS loaded...
        mock_frequency.has_numeric_source.return_value = False  # ...but it's categorical-only
        # Categorical rows excluded from scalars → every pair resolves empty.
        mock_frequency.lookup_all_many.side_effect = lambda pairs: [[] for _ in pairs]

        presenter = MagicMock(spec=NullPresenter())
        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=presenter,
            frequency_service=mock_frequency,
            **services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # The word is NOT dropped by the inert cutoff and reaches card creation.
        mock_services["anki_service"].create_cards_batch.assert_called_once()

    def test_all_filtered_out_message_names_filters_not_anki(self, test_config, mock_services, tmp_path):
        """Regression B: when a LOADED frequency source removes every surviving
        word, the terminal message must say the words were removed by filters — NOT
        'All words already in Anki!' (the misdiagnosis in the original report)."""
        config = replace(test_config, max_frequency_rank=100, deduplicate_sentences=False)
        word = _make_word("食べる")

        # Loaded source, but the word ranks far below the cutoff → real filter drops it.
        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        mock_frequency.lookup_all_many.side_effect = lambda pairs: [[("Src", 5000, None)] for _ in pairs]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()

        presenter = MagicMock(spec=NullPresenter())
        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=presenter,
            frequency_service=mock_frequency,
            **services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # Positive: the corrected message on show_warning...
        assert any(
            "removed by active filters" in str(c.args[0]).lower() for c in presenter.show_warning.call_args_list
        ), presenter.show_warning.call_args_list
        # Negative (targets the OTHER method): the old string is show_info, so a
        # method-agnostic check could false-pass — assert specifically on show_info.
        assert not any("already in anki" in str(c.args[0]).lower() for c in presenter.show_info.call_args_list)

    def test_pitch_accent_populates_extra_fields(self, test_config, mock_services, tmp_path):
        """Pitch accent service should populate extra_fields in card data."""
        word = _make_word("食べる")
        media = _make_media()

        mock_pitch = MagicMock()
        mock_pitch.is_available.return_value = True
        mock_pitch.lookup_batch_detailed.return_value = [("0", "平板")]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            pitch_accent_service=mock_pitch,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # Verify card data includes pitch fields in extra_fields
        card_data = mock_services["anki_service"].create_cards_batch.call_args[0][0]
        assert len(card_data) == 1
        extra_fields = card_data[0].extra_fields
        assert extra_fields is not None
        assert extra_fields["pitch_position"] == "0"
        assert extra_fields["pitch_category"] == "平板"

    def test_pitch_graph_text_unmapped_by_default(self, test_config, mock_services, tmp_path):
        """Default config: pitch_graph/pitch_text unmapped → not populated, no lookup_entry."""
        word = _make_word("食べる")
        media = _make_media()

        mock_pitch = MagicMock()
        mock_pitch.is_available.return_value = True
        mock_pitch.lookup_batch_detailed.return_value = [("0", "平板")]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            pitch_accent_service=mock_pitch,
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        extra_fields = mock_services["anki_service"].create_cards_batch.call_args[0][0][0].extra_fields
        assert "pitch_graph" not in extra_fields
        assert "pitch_text" not in extra_fields
        # The extra per-word entry lookup is skipped entirely when both are off.
        mock_pitch.lookup_entry.assert_not_called()

    def test_pitch_graph_text_mapped_renders_inline_markup(self, test_config, mock_services, tmp_path):
        """Mapped pitch_graph/pitch_text → extra_fields carries rendered SVG/overline."""
        word = _make_word("食べる")  # reading タベル → 3 morae
        media = _make_media()

        mock_pitch = MagicMock()
        mock_pitch.is_available.return_value = True
        mock_pitch.lookup_batch_detailed.return_value = [("0", "平板")]
        mock_pitch.lookup_entry.return_value = PitchEntry("0", nasal=(), devoice=())

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        config = replace(
            test_config,
            anki_fields={**test_config.anki_fields, "pitch_graph": "PitchGraph", "pitch_text": "PitchText"},
        )
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            pitch_accent_service=mock_pitch,
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        extra_fields = mock_services["anki_service"].create_cards_batch.call_args[0][0][0].extra_fields
        assert 'class="pronunciation-graph"' in extra_fields["pitch_graph"]
        assert 'viewBox="0 0 200 100"' in extra_fields["pitch_graph"]  # 50 * (3 + 1)
        assert 'class="pronunciation-text"' in extra_fields["pitch_text"]
        # The entry lookup uses the SAME reading the pitch batch lookup used.
        mock_pitch.lookup_entry.assert_called_once_with(word.lemma, "タベル")

    def test_hl_pitch_entry_writes_numeric_position(self, test_config, mock_services, tmp_path):
        """An H/L entry fills PitchPosition with its downstep; the graph keeps the H/L pattern."""
        word = _make_word("食べる")  # reading タベル → 3 morae
        media = _make_media()

        mock_pitch = MagicMock()
        mock_pitch.is_available.return_value = True
        mock_pitch.lookup_batch_detailed.return_value = [("LHL", "nakadaka")]
        mock_pitch.lookup_entry.return_value = PitchEntry("LHL", nasal=(), devoice=())

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        config = replace(test_config, anki_fields={**test_config.anki_fields, "pitch_graph": "PitchGraph"})
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            pitch_accent_service=mock_pitch,
            **mock_services,
        )
        with patch(
            "anki_miner.orchestration.episode_processor.render_pitch_graph_field",
            return_value="<svg/>",
        ) as render_graph:
            processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        extra_fields = mock_services["anki_service"].create_cards_batch.call_args[0][0][0].extra_fields
        assert extra_fields["pitch_position"] == "2"
        render_graph.assert_called_once_with("LHL", "タベル")

    def test_both_services_full_pipeline(self, test_config, mock_services, tmp_path):
        """Both services active should produce card data with both extra fields."""
        word = _make_word("食べる")
        media = _make_media()

        mock_pitch = MagicMock()
        mock_pitch.is_available.return_value = True
        mock_pitch.lookup_batch_detailed.return_value = [("0", "平板")]

        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        mock_frequency.lookup_all_many.side_effect = lambda pairs: [
            [("BCCWJ", 500, None), ("JPDB", 612, "612/9M")] for _ in pairs
        ]
        # min = 500, harmonic = floor(2 / (1/500 + 1/612)) = 550 — both derived
        # locally from the single lookup_all_many fetch, not re-queried on the service.

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        # Map the optional frequency_sort field so the sort column is emitted.
        config = replace(test_config, anki_fields={**test_config.anki_fields, "frequency_sort": "FrequencySort"})
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            pitch_accent_service=mock_pitch,
            frequency_service=mock_frequency,
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.cards_created == 1
        card_data = mock_services["anki_service"].create_cards_batch.call_args[0][0]
        extra_fields = card_data[0].extra_fields
        assert extra_fields is not None
        assert extra_fields["pitch_position"] == "0"
        assert extra_fields["pitch_category"] == "平板"
        # frequency is the rendered per-source bullet list — JPDB carries a
        # display_value ("612/9M") that wins over its bare rank on the card, while
        # frequency_sort keeps the numeric harmonic-mean rank (not the display,
        # not the bare MIN) for Anki's numeric sort column.
        assert extra_fields["frequency"] == "<ul><li>BCCWJ: 500</li><li>JPDB: 612/9M</li></ul>"
        assert extra_fields["frequency_sort"] == "550"

    def test_word_absent_from_all_sources_gets_no_frequency_fields(self, test_config, mock_services, tmp_path):
        """Unranked word + unmapped frequency_sort field: neither field is written."""
        word = _make_word("食べる")
        media = _make_media()

        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        # No source ranks this word — min + harmonic derive to None.
        mock_frequency.lookup_all_many.side_effect = lambda pairs: [[] for _ in pairs]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        # test_config leaves frequency_sort unmapped, so the sentinel is suppressed
        # and the default-config wire stays byte-identical to pre-harmonic behavior.
        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            frequency_service=mock_frequency,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # frequency_rank stays None so frequency filtering still works.
        assert word.frequency_rank is None
        assert word.frequency_sources == []
        card_data = mock_services["anki_service"].create_cards_batch.call_args[0][0]
        extra_fields = card_data[0].extra_fields or {}
        assert "frequency" not in extra_fields
        assert "frequency_sort" not in extra_fields

    def test_unranked_word_leaves_sort_field_unwritten_when_mapped(self, test_config, mock_services, tmp_path):
        """Unranked word + mapped frequency_sort field: the field is left unwritten.

        v2.7.8-v2.11.0 stamped a 9999999 placeholder here, which read as a real
        (absurd) rank on the card. No rank means no value.
        """
        word = _make_word("食べる")
        media = _make_media()

        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        # No source ranks this word — min + harmonic derive to None.
        mock_frequency.lookup_all_many.side_effect = lambda pairs: [[] for _ in pairs]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        config = replace(test_config, anki_fields={**test_config.anki_fields, "frequency_sort": "FrequencySort"})
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            frequency_service=mock_frequency,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        card_data = mock_services["anki_service"].create_cards_batch.call_args[0][0]
        extra_fields = card_data[0].extra_fields or {}
        # Neither the per-source breakdown nor the sort value: no rank, no claim.
        assert "frequency" not in extra_fields
        assert "frequency_sort" not in extra_fields

    def test_no_frequency_service_leaves_sort_field_unwritten(self, test_config, mock_services, tmp_path):
        """Mapped frequency_sort + NO frequency source at all: nothing is written.

        Applying a note-type preset auto-maps FreqSort, so this is the config a
        preset user with no frequency list installed runs — every card used to
        get the 9999999 placeholder.
        """
        word = _make_word("食べる")
        media = _make_media()

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        config = replace(test_config, anki_fields={**test_config.anki_fields, "frequency_sort": "FrequencySort"})
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            frequency_service=None,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        card_data = mock_services["anki_service"].create_cards_batch.call_args[0][0]
        extra_fields = card_data[0].extra_fields or {}
        assert "frequency_sort" not in extra_fields


class TestPitchLemmaReading:
    """Regression tests for OVH-025: pitch lookup should use lemma_reading, not surface reading.

    When a word's surface form has a different reading from its lemma (e.g. a
    conjugated verb), the pitch mora-count / category must be derived from the
    lemma reading, not the surface reading.
    """

    def test_lemma_reading_passed_to_pitch_service(self, test_config, mock_services, tmp_path):
        """When lemma_reading is set, pitch lookup receives lemma_reading, not surface reading."""
        # Construct a word where surface reading differs from lemma reading.
        # e.g. surface "食べた" (surface reading "タベタ") but lemma "食べる"
        # with lemma_reading "タベル".
        word = TokenizedWord(
            surface="食べた",
            lemma="食べる",
            reading="タベタ",  # surface kana — must NOT reach pitch service
            sentence="食べたのテスト",
            start_time=1.0,
            end_time=3.0,
            duration=2.0,
            pos="動詞",
            lemma_reading="タベル",  # lemma kana — must be passed to pitch service
        )

        mock_pitch = MagicMock()
        mock_pitch.is_available.return_value = True
        mock_pitch.lookup_batch_detailed.return_value = [("0", "平板")]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            pitch_accent_service=mock_pitch,
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # Verify the pitch service received the lemma reading, not the surface reading.
        call_args = mock_pitch.lookup_batch_detailed.call_args
        words_arg = call_args[0][0]  # First positional arg is the list of tuples.
        assert len(words_arg) == 1
        lemma, reading, pos = words_arg[0]
        assert lemma == "食べる"
        assert (
            reading == "タベル"
        ), f"Expected lemma_reading 'タベル', got '{reading}' — surface reading must not reach pitch lookup"
        assert pos == "動詞"

    def test_falls_back_to_surface_reading_when_lemma_reading_empty(self, test_config, mock_services, tmp_path):
        """When lemma_reading is empty, surface reading is used as fallback (common case)."""
        word = TokenizedWord(
            surface="食べる",
            lemma="食べる",
            reading="タベル",  # surface reading
            sentence="食べるのテスト",
            start_time=1.0,
            end_time=3.0,
            duration=2.0,
            pos="動詞",
            lemma_reading="",  # empty — common case, should fall back to reading
        )

        mock_pitch = MagicMock()
        mock_pitch.is_available.return_value = True
        mock_pitch.lookup_batch_detailed.return_value = [("0", "平板")]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            pitch_accent_service=mock_pitch,
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        call_args = mock_pitch.lookup_batch_detailed.call_args
        words_arg = call_args[0][0]
        lemma, reading, pos = words_arg[0]
        assert lemma == "食べる"
        assert reading == "タベル", f"Expected surface reading 'タベル' as fallback, got '{reading}'"

    def test_mined_form_and_expression_reading_are_primary_key(self, test_config, mock_services, tmp_path):
        word = TokenizedWord(
            surface="呪言",
            lemma="言祝ぎ",
            reading="コトホギ",
            sentence="呪言師",
            start_time=1.0,
            end_time=3.0,
            duration=2.0,
            pos="名詞",
            expression_reading="じゅごん",
            lemma_reading="ことほぎ",
        )
        mock_pitch = MagicMock()
        mock_pitch.is_available.return_value = True
        mock_pitch.lookup_batch_detailed.return_value = [("1", "頭高")]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["curse speech"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            pitch_accent_service=mock_pitch,
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert mock_pitch.lookup_batch_detailed.call_args_list[0].args[0] == [("呪言", "じゅごん", "名詞")]

    def test_unsafe_lemma_key_is_not_a_pitch_fallback(self, test_config, mock_services, tmp_path):
        word = TokenizedWord(
            surface="呪言",
            lemma="言祝ぎ",
            reading="コトホギ",
            sentence="呪言師",
            start_time=1.0,
            end_time=3.0,
            duration=2.0,
            pos="名詞",
            expression_reading="じゅごん",
            lemma_reading="ことほぎ",
        )
        mock_pitch = MagicMock()
        mock_pitch.is_available.return_value = True
        mock_pitch.lookup_batch_detailed.return_value = [(None, None)]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["curse speech"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            pitch_accent_service=mock_pitch,
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_pitch.lookup_batch_detailed.assert_called_once_with(
            [("呪言", "じゅごん", "名詞")],
            fmt=test_config.pitch_category_format,
        )

    def test_unsafe_lemma_key_is_not_used_for_pitch_entry(self, test_config, mock_services, tmp_path):
        word = TokenizedWord(
            surface="帰れ",
            lemma="返る",
            orth_base="帰れる",
            reading="カエレ",
            sentence="帰れる。",
            start_time=1.0,
            end_time=3.0,
            duration=2.0,
            pos="動詞",
            expression_reading="かえれる",
            lemma_reading="かえる",
        )
        mock_pitch = MagicMock()
        mock_pitch.is_available.return_value = True
        mock_pitch.lookup_batch_detailed.return_value = [("0", "平板")]
        mock_pitch.lookup_entry.side_effect = [None, PitchEntry("0", nasal=(), devoice=())]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["can go home"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]
        config = replace(
            test_config,
            anki_fields={**test_config.anki_fields, "pitch_graph": "PitchGraph", "pitch_text": "PitchText"},
        )
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            pitch_accent_service=mock_pitch,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_pitch.lookup_entry.assert_called_once_with("帰れる", "かえれる")

    @staticmethod
    def _overridden_word() -> TokenizedWord:
        # As the parser emits 感じた after the じる/ずる resolver override: front
        # 感じる, but the lemma stays the archaic 感ずる. A miss-only lemma retry
        # must keep resolved_reading (かんじる), not use the lemma's かんずる.
        return TokenizedWord(
            surface="感じ",
            lemma="感ずる",
            orth_base="感じる",
            reading="カンジ",
            sentence="そう感じたのテスト",
            start_time=1.0,
            end_time=3.0,
            duration=2.0,
            pos="動詞",
            expression_reading="かんじる",
            lemma_reading="かんずる",
            resolved_reading="かんじる",
        )

    def test_resolved_reading_preferred_in_lemma_fallback(self, test_config, mock_services, tmp_path):
        """A miss-only lemma retry keeps resolved_reading over lemma_reading."""
        word = self._overridden_word()

        mock_pitch = MagicMock()
        mock_pitch.is_available.return_value = True
        mock_pitch.lookup_batch_detailed.side_effect = [[(None, None)], [("0", "平板")]]

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to feel"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            pitch_accent_service=mock_pitch,
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert [c.args[0] for c in mock_pitch.lookup_batch_detailed.call_args_list] == [
            [("感じる", "かんじる", "動詞")],
            [("感ずる", "かんじる", "動詞")],
        ]

    def test_resolved_reading_preferred_in_pitch_entry_lookup(self, test_config, mock_services, tmp_path):
        """Site 2: the pitch-graph/text entry lookup keys on resolved_reading too."""
        from dataclasses import replace

        word = self._overridden_word()

        mock_pitch = MagicMock()
        mock_pitch.is_available.return_value = True
        mock_pitch.lookup_batch_detailed.return_value = [("0", "平板")]
        mock_pitch.lookup_entry.return_value = PitchEntry("0", nasal=(), devoice=())

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to feel"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        config = replace(
            test_config,
            anki_fields={**test_config.anki_fields, "pitch_graph": "PitchGraph", "pitch_text": "PitchText"},
        )
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            pitch_accent_service=mock_pitch,
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_pitch.lookup_entry.assert_called_once_with("感じる", "かんじる")


class TestKnownWordDBIntegration:
    """Tests for EpisodeProcessor with known_word_db."""

    def test_known_word_db_syncs_and_refilters(self, test_config, mock_services, tmp_path):
        """Known word DB should sync with Anki and filter against the merged set in one pass.

        Performance contract: ``get_known_words`` is invoked exactly once per
        episode; the post-sync state is reconstructed in-memory by unioning
        ``anki_vocab`` with the pre-fetched set rather than re-reading SQLite.
        ``filter_unknown`` therefore runs exactly once with the merged set.
        """
        word1 = _make_word("食べる")
        word2 = _make_word("走る", start_time=5.0)
        media1 = _make_media("taberu")

        mock_known_db = MagicMock()
        mock_known_db.is_available.return_value = True
        mock_known_db.get_known_words.return_value = {"走る"}
        mock_known_db.get_words_by_source.return_value = set()
        mock_known_db.sync_with_anki.return_value = (1, 10)  # 1 added, 10 total

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1, word2]
        mock_services["anki_service"].get_existing_vocabulary.return_value = {"走る", "泳ぐ"}
        mock_services["word_filter"].filter_unknown.return_value = [word1]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word1, media1)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=replace(test_config, use_known_words_db=True),
            presenter=NullPresenter(),
            known_word_db=mock_known_db,
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_known_db.sync_with_anki.assert_called_once()
        # One scan, not three.
        assert mock_known_db.get_known_words.call_count == 1
        # sync_with_anki must be called with the pre-fetched set as ``existing=``.
        sync_kwargs = mock_known_db.sync_with_anki.call_args.kwargs
        assert sync_kwargs.get("existing") == {"走る"}
        # Filter runs once against the merged set.
        assert mock_services["word_filter"].filter_unknown.call_count == 1
        merged_known = mock_services["word_filter"].filter_unknown.call_args[0][1]
        assert merged_known == {"走る", "泳ぐ"}
        assert result.cards_created == 1

    def test_known_word_db_records_mined_words(self, test_config, mock_services, tmp_path):
        """After creating cards, mined words should be added to the known word DB."""
        word = _make_word("食べる")
        media = _make_media()

        mock_known_db = MagicMock()
        mock_known_db.is_available.return_value = True
        mock_known_db.get_known_words.return_value = set()
        mock_known_db.get_words_by_source.return_value = set()
        mock_known_db.sync_with_anki.return_value = (0, 0)

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]

        def _create_batch(card_data, progress_callback=None):
            mock_services["anki_service"].last_created_mined_forms = ["食べる"]
            return [1]

        mock_services["anki_service"].create_cards_batch.side_effect = _create_batch

        processor = build_processor(
            config=replace(test_config, use_known_words_db=True),
            presenter=NullPresenter(),
            known_word_db=mock_known_db,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_known_db.add_words_with_receipt.assert_called_once_with({"食べる"}, source="mined")

    def test_locked_db_on_post_create_add_words_keeps_successful_result(self, test_config, mock_services, tmp_path):
        """A locked known_words.db during the post-create add_words must NOT
        discard a successful run's result (T-19).

        Anki (or a parallel run) can hold the SQLite file, raising
        ``OperationalError('database is locked')``. The cards were already
        created in Anki; swallowing that into the generic except path reports
        ``cards_created=0`` with no note IDs — a successful run as a failure.
        """
        import sqlite3

        word = _make_word("食べる")
        media = _make_media()

        mock_known_db = MagicMock()
        mock_known_db.is_available.return_value = True
        mock_known_db.get_known_words.return_value = set()
        mock_known_db.get_words_by_source.return_value = set()
        mock_known_db.sync_with_anki.return_value = (0, 0)
        mock_known_db.add_words_with_receipt.side_effect = sqlite3.OperationalError("database is locked")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]

        # Simulate what the real create_cards_batch does: set its confirmed receipts
        # as side effects (the process_episode early reset clears pre-call note IDs).
        def _create_batch(card_data, progress_callback=None):
            mock_services["anki_service"].last_created_note_ids = [12345]
            mock_services["anki_service"].last_created_mined_forms = ["食べる"]
            return [12345]

        mock_services["anki_service"].create_cards_batch.side_effect = _create_batch

        processor = build_processor(
            config=replace(test_config, use_known_words_db=True),
            presenter=NullPresenter(),
            known_word_db=mock_known_db,
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # The lock was hit, but the successful run is preserved.
        mock_known_db.add_words_with_receipt.assert_called_once()
        assert result.cards_created == 1
        assert result.card_ids == [12345]
        assert not result.errors

    def test_locked_db_on_phase2_known_words_access_does_not_abort_run(self, test_config, mock_services, tmp_path):
        """Bug F6: a locked/raising known_words.db during the PHASE-2 read
        (get_words_by_source / get_known_words / sync_with_anki) must NOT abort the
        run. Pre-fix these reads were unguarded, so a Manage-Known-Words dialog or a
        second concurrent run holding the file threw OperationalError into the generic
        except and turned a whole run into a failure. The run must fall back to Anki's
        existing vocabulary and still create cards."""
        import sqlite3

        word = _make_word("食べる")
        media = _make_media()

        mock_known_db = MagicMock()
        mock_known_db.is_available.return_value = True
        # Every phase-2 read raises as if the file were locked.
        mock_known_db.get_words_by_source.side_effect = sqlite3.OperationalError("database is locked")
        mock_known_db.get_known_words.side_effect = sqlite3.OperationalError("database is locked")
        mock_known_db.sync_with_anki.side_effect = sqlite3.OperationalError("database is locked")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]

        def _create_batch(card_data, progress_callback=None):
            mock_services["anki_service"].last_created_note_ids = [999]
            return [999]

        mock_services["anki_service"].create_cards_batch.side_effect = _create_batch

        processor = build_processor(
            config=replace(test_config, use_known_words_db=True),
            presenter=NullPresenter(),
            known_word_db=mock_known_db,
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # The locked DB was hit but the run completed, falling back to Anki vocab.
        mock_services["anki_service"].get_existing_vocabulary.assert_called()
        assert result.cards_created == 1
        assert not result.errors

    def test_user_ignore_list_applied_when_cache_disabled(self, test_config, mock_services, tmp_path):
        """source='user' words filter the candidate set even when use_known_words_db is off (Issue #42).

        The sync path must NOT run (cache disabled), but the user ignore list is
        still unioned into the set passed to ``filter_unknown``.
        """
        word1 = _make_word("食べる")
        word2 = _make_word("ラーメン", pos="名詞", start_time=5.0)

        mock_known_db = MagicMock()
        mock_known_db.is_available.return_value = True
        mock_known_db.get_words_by_source.return_value = {"ラーメン"}

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1, word2]
        mock_services["anki_service"].get_existing_vocabulary.return_value = {"泳ぐ"}
        mock_services["word_filter"].filter_unknown.return_value = [word1]
        mock_services["media_extractor"].extract_media_batch.return_value = []
        mock_services["anki_service"].create_cards_batch.return_value = []

        processor = build_processor(
            config=replace(test_config, use_known_words_db=False),
            presenter=NullPresenter(),
            known_word_db=mock_known_db,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # Cache disabled → no sync, query Anki directly.
        mock_known_db.sync_with_anki.assert_not_called()
        mock_known_db.get_known_words.assert_not_called()
        mock_known_db.get_words_by_source.assert_called_once_with("user")
        # filter_unknown receives Anki vocab UNIONED with the user ignore list.
        merged_known = mock_services["word_filter"].filter_unknown.call_args[0][1]
        assert merged_known == {"泳ぐ", "ラーメン"}


class TestIncludeKnownWordsFlag:
    """Tests for the include_known_words config flag."""

    def test_include_known_words_true_bypasses_subtraction(self, test_config, mock_services, tmp_path):
        """With include_known_words=True, filter_unknown is not called and all words pass through Phase 2."""
        config = replace(test_config, include_known_words=True)

        # Both words would normally be "known" — filter_unknown would drop them.
        word1 = _make_word("食べる")
        word2 = _make_word("走る", start_time=5.0)
        media1, media2 = _make_media("taberu"), _make_media("hashiru")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1, word2]
        # Anki reports both words as already known.
        mock_services["anki_service"].get_existing_vocabulary.return_value = {"食べる", "走る"}
        mock_services["media_extractor"].extract_media_batch.return_value = [(word1, media1), (word2, media2)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat", "1. to run"]
        mock_services["anki_service"].create_cards_batch.return_value = [1, 2]

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # filter_unknown must NOT have been called — known-words subtraction is bypassed.
        mock_services["word_filter"].filter_unknown.assert_not_called()
        # Both words reached Phase 3 (both got media extracted).
        extract_call_args = mock_services["media_extractor"].extract_media_batch.call_args
        words_sent_to_extract = extract_call_args[0][1]
        assert len(words_sent_to_extract) == 2
        assert result.new_words_found == 2
        assert result.cards_created == 2

    def test_include_known_words_true_with_known_db_bypasses_subtraction(self, test_config, mock_services, tmp_path):
        """include_known_words=True also bypasses the known_word_db path (not just the bare Anki path)."""
        config = replace(test_config, include_known_words=True)

        word1 = _make_word("食べる")
        word2 = _make_word("走る", start_time=5.0)
        media1, media2 = _make_media("taberu"), _make_media("hashiru")

        mock_known_db = MagicMock()
        mock_known_db.is_available.return_value = True
        mock_known_db.get_known_words.return_value = {"食べる", "走る"}
        mock_known_db.get_words_by_source.return_value = set()
        mock_known_db.sync_with_anki.return_value = (0, 2)

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1, word2]
        mock_services["anki_service"].get_existing_vocabulary.return_value = {"食べる", "走る"}
        mock_services["media_extractor"].extract_media_batch.return_value = [(word1, media1), (word2, media2)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat", "1. to run"]
        mock_services["anki_service"].create_cards_batch.return_value = [1, 2]

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            known_word_db=mock_known_db,
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # Neither the DB read nor filter_unknown should be called.
        mock_known_db.get_known_words.assert_not_called()
        mock_known_db.sync_with_anki.assert_not_called()
        mock_services["word_filter"].filter_unknown.assert_not_called()
        assert result.new_words_found == 2
        assert result.cards_created == 2

    def test_include_known_words_false_default_subtracts_known(self, test_config, mock_services, tmp_path):
        """Default config (include_known_words=False) preserves the standard known-words filter."""
        # test_config has include_known_words=False by default.
        assert test_config.include_known_words is False

        word1 = _make_word("食べる")
        word2 = _make_word("走る", start_time=5.0)
        media1 = _make_media("taberu")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1, word2]
        # Anki reports word2 as known; filter_unknown returns only word1.
        mock_services["anki_service"].get_existing_vocabulary.return_value = {"走る"}
        mock_services["word_filter"].filter_unknown.return_value = [word1]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word1, media1)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # filter_unknown must have been called (standard path runs).
        mock_services["word_filter"].filter_unknown.assert_called_once()
        # Only word1 (unknown) reaches Phase 3.
        words_sent_to_extract = mock_services["media_extractor"].extract_media_batch.call_args[0][1]
        assert words_sent_to_extract == [word1]
        assert result.new_words_found == 1
        assert result.cards_created == 1


class TestKnownByRenderedCardFront:
    """Audit L1-004: ko cards an all-Hanja word (學校) under KRDICT's hangul headword (학교),
    so Anki's first field holds 학교 while mined_form stays 學校. The next run must read the
    word as known (R2 "already in Anki"), not re-offer it for Anki to refuse as a duplicate.
    At phase 2 no word carries a definition yet, so the front comes from an offline lookup."""

    KRDICT_ROW = '<span lang="ko" style="font-weight: bold">학교</span> <span lang="en">school</span>'

    @staticmethod
    def _word(form: str) -> TokenizedWord:
        return TokenizedWord(
            surface=form, lemma=form, reading="", sentence=f"{form}에 갔다",
            start_time=1.0, end_time=3.0, duration=2.0, mined_form_override=form,
        )  # fmt: skip

    def _processor(self, test_config, language: str, vocabulary: set[str], profile=None):
        from anki_miner.languages.registry import get_profile

        config = replace(test_config, language=language)
        anki = MagicMock()
        anki.get_existing_vocabulary.return_value = vocabulary
        definitions = MagicMock()
        definitions.lookup_all_offline.side_effect = lambda word, lemma=None, pos=None: (
            [("KRDICT", self.KRDICT_ROW)] if word == "學校" else []
        )
        processor = build_processor(
            config=config,
            anki_service=anki,
            definition_service=definitions,
            word_filter=WordFilterService(config),
            profile=profile if profile is not None else get_profile(language),
        )
        return processor, definitions

    @staticmethod
    def _unknown(processor, words, counts=None):
        from anki_miner.orchestration.episode_processor import _Phase2Counts

        kept = processor._phase2_known_words(words, counts if counts is not None else _Phase2Counts())
        return [word.mined_form for word in kept]

    def test_hanja_word_whose_rendered_front_is_in_anki_is_known(self, test_config):
        processor, _ = self._processor(test_config, "ko", {"학교"})
        assert self._unknown(processor, [self._word("學校")]) == []

    @pytest.mark.parametrize("release", ["1.0.0", "2.0.0"])
    def test_the_front_comes_out_of_either_krdict_build(self, test_config, tmp_path, release):
        """The real lookup path: 2.0.0 keeps 학교 in the reading column, not in the row's text."""
        from anki_miner.services.definition_service import DefinitionService
        from tests.fixtures.dictionary.krdict_rows import krdict_provider

        processor, _ = self._processor(test_config, "ko", {"학교"})
        service = DefinitionService(processor.config, [krdict_provider(release, tmp_path)])
        processor.definition_service = service
        try:
            words = [self._word("學校"), self._word("强"), self._word("物")]
            kept = processor._drop_known_card_fronts(words, {"학교", "물"})
            assert [word.mined_form for word in kept] == ["强", "物"]
        finally:
            service.close()

    def test_hanja_word_whose_rendered_front_is_not_in_anki_stays_unknown(self, test_config):
        processor, _ = self._processor(test_config, "ko", set())
        assert self._unknown(processor, [self._word("學校")]) == ["學校"]

    def test_known_hits_count_the_rendered_front(self, test_config):
        from anki_miner.orchestration.episode_processor import _Phase2Counts

        processor, _ = self._processor(test_config, "ko", {"학교"})
        counts = _Phase2Counts()
        assert self._unknown(processor, [self._word("學校"), self._word("학생")], counts) == ["학생"]
        assert counts.known_hits == 1

    def test_only_an_all_hanja_word_is_looked_up(self, test_config):
        processor, definitions = self._processor(test_config, "ko", {"학교"})
        assert self._unknown(processor, [self._word("학생"), self._word("韓國사람")]) == ["학생", "韓國사람"]
        definitions.lookup_all_offline.assert_not_called()

    def test_a_language_without_a_front_hook_looks_nothing_up(self, test_config):
        """ja, and the golden contract that drives ja phase 2, never pay for the probe."""
        processor, definitions = self._processor(test_config, "ja", {"학교"})
        assert self._unknown(processor, [self._word("學校")]) == ["學校"]
        definitions.lookup_all_offline.assert_not_called()

    def test_a_raising_front_hook_leaves_the_word_unknown(self, test_config, caplog):
        """Like phase 5's hook loop: a hook bug is logged, never a failed run."""
        from anki_miner.languages.registry import get_profile

        class _Boom:
            def field_names(self):
                return ()

            def render(self, word, *, config):
                return {}

            def card_front(self, mined, definition_html):
                raise RuntimeError("boom")

        profile = dataclasses.replace(get_profile("ko"), render_hooks=(_Boom(),))
        processor, _ = self._processor(test_config, "ko", {"학교"}, profile=profile)

        assert self._unknown(processor, [self._word("學校")]) == ["學校"]
        assert "_Boom" in caplog.text


class TestWordListServiceIntegration:
    """Tests for EpisodeProcessor with word_list_service."""

    def test_word_list_service_filters_words(self, test_config, mock_services, tmp_path):
        """Word list service should apply blacklist/whitelist filtering."""
        word1 = _make_word("食べる")
        word2 = _make_word("走る", start_time=5.0)
        media = _make_media()

        mock_wls = MagicMock()
        mock_wls.is_available.return_value = True

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1, word2]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word1, word2]
        # filter_by_word_lists removes word2
        mock_services["word_filter"].filter_by_word_lists.return_value = [word1]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word1, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            word_list_service=mock_wls,
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].filter_by_word_lists.assert_called_once_with([word1, word2], mock_wls)
        assert result.cards_created == 1


class TestWordsetServiceIntegration:
    """Tests for EpisodeProcessor with wordset_service (Issue #59)."""

    def test_wordset_service_filters_words(self, test_config, mock_services, tmp_path):
        """Wordset service should drop matched proper nouns via filter_by_wordsets."""
        word1 = _make_word("食べる")
        word2 = _make_word("田中", start_time=5.0)
        media = _make_media()

        mock_ws = MagicMock()
        mock_ws.is_available.return_value = True

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1, word2]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word1, word2]
        # filter_by_wordsets removes word2 (the surname)
        mock_services["word_filter"].filter_by_wordsets.return_value = [word1]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word1, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            wordset_service=mock_ws,
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # filter_by_wordsets called with both words + the wordset service
        mock_services["word_filter"].filter_by_wordsets.assert_called_once_with([word1, word2], mock_ws)
        assert result.cards_created == 1

    def test_bypass_optional_filters_skips_wordset_filter(self, test_config, mock_services, tmp_path):
        """bypass_optional_filters=True must skip the wordset filter."""
        config = replace(test_config, bypass_optional_filters=True)

        word1 = _make_word("食べる")
        mock_ws = MagicMock()
        mock_ws.is_available.return_value = True

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word1]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word1, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            wordset_service=mock_ws,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].filter_by_wordsets.assert_not_called()


class TestWhitelistForceInclude:
    """Force-include: a whitelisted lemma bypasses every optional coverage filter
    (partition-then-merge), while staying subject to the integrity gates
    (already-in-Anki, offline-definition existence). Uses a REAL WordFilterService
    and a REAL WordListService loaded from a temp file so the partition and the real
    filters run — a mocked word_filter would replay stubs, and a bare MagicMock
    WordListService would force-include every word."""

    def _wls(self, tmp_path, *lemmas):
        wl = tmp_path / "wl.txt"
        wl.write_text("\n".join(lemmas) + "\n", encoding="utf-8")
        svc = WordListService(whitelist_path=wl)
        svc.load()
        return svc

    def test_force_includes_past_script_type_filter(self, test_config, mock_services, tmp_path):
        """Whitelisted katakana word survives exclude_katakana_only_words; a
        non-whitelisted katakana word is still dropped (guards against a mock that
        would force-include everything)."""
        config = replace(test_config, use_whitelist=True, exclude_katakana_only_words=True)
        kept = _make_word("コーヒー", surface="コーヒー", pos="名詞")
        dropped = _make_word("ソファ", surface="ソファ", start_time=5.0, pos="名詞")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [kept, dropped]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["media_extractor"].extract_media_batch.return_value = [(kept, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. coffee"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            word_list_service=self._wls(tmp_path, "コーヒー"),
            **services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        sent = mock_services["media_extractor"].extract_media_batch.call_args.args[1]
        assert [w.mined_form for w in sent] == ["コーヒー"]

    def test_force_includes_past_sentence_length_filter(self, test_config, mock_services, tmp_path):
        """Whitelisted word survives the sentence-length filter's char cap."""
        config = replace(test_config, use_whitelist=True, max_sentence_chars=1)
        kept = _make_word("食べる")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [kept]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["media_extractor"].extract_media_batch.return_value = [(kept, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            word_list_service=self._wls(tmp_path, "食べる"),
            **services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["anki_service"].create_cards_batch.assert_called_once()

    def test_lemma_of_another_kanji_is_not_force_included(self, test_config, mock_services, tmp_path):
        """Whitelist-only mining: 返る and 持ち帰る on the list, a coverage filter that
        drops everything else. 帰る (UniDic lemma 返る) is another word and stays
        filtered; 持ち帰る is mined, and the report does not count 返る as mined."""
        config = replace(test_config, use_whitelist=True, max_sentence_chars=1)
        kaeru = _make_word("返る", surface="帰る")
        kaeru.orth_base = "帰る"
        mochikaeru = _make_word("持ち帰る", surface="持ち帰っ", start_time=5.0)
        mochikaeru.orth_base = "持ち帰る"

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [kaeru, mochikaeru]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["media_extractor"].extract_media_batch.return_value = [(mochikaeru, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to take home"]
        anki = mock_services["anki_service"]

        def _create(card_data, progress_callback=None):
            anki.last_created_mined_forms = [p.word.mined_form for p in card_data]
            anki.last_created_lemmas = [p.word.lemma for p in card_data]
            anki.last_created_note_ids = [1]
            return [1]

        anki.create_cards_batch.side_effect = _create

        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            word_list_service=self._wls(tmp_path, "返る", "持ち帰る"),
            **services,
        )
        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        sent = mock_services["media_extractor"].extract_media_batch.call_args.args[1]
        assert [w.mined_form for w in sent] == ["持ち帰る"]
        assert result.whitelist_coverage is not None
        assert result.whitelist_coverage.mined == {"持ち帰る"}

    def test_kana_spelling_of_a_listed_kanji_word_is_still_kana_filtered(self, test_config, mock_services, tmp_path):
        """丁度 on the list with hiragana-only words skipped: ちょうど matches only
        through its lemma, so the script filter drops it; 丁度 itself is mined."""
        config = replace(test_config, use_whitelist=True, exclude_hiragana_only_words=True)
        kana = _make_word("丁度", surface="ちょうど", pos="副詞")
        kanji = _make_word("丁度", surface="丁度", start_time=5.0, pos="副詞")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [kana, kanji]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["media_extractor"].extract_media_batch.return_value = [(kanji, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. exactly"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            word_list_service=self._wls(tmp_path, "丁度"),
            **services,
        )
        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        sent = mock_services["media_extractor"].extract_media_batch.call_args.args[1]
        assert [w.mined_form for w in sent] == ["丁度"]
        assert result.not_mined is not None
        assert result.not_mined.forms(NotMinedReason.SCRIPT_FILTER) == {"ちょうど"}

    def test_still_dropped_when_no_offline_definition(self, test_config, mock_services, tmp_path):
        """Integrity gate: a whitelisted word with no offline definition is still
        dropped (force-include does NOT bypass the offline-def existence filter)."""
        config = replace(test_config, use_whitelist=True)
        word = _make_word("食べる")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["definition_service"].has_offline_definitions.side_effect = lambda lemmas: dict.fromkeys(
            lemmas, False
        )
        mock_services["anki_service"].create_cards_batch.return_value = []

        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            word_list_service=self._wls(tmp_path, "食べる"),
            **services,
        )
        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.new_words_found == 0
        mock_services["anki_service"].create_cards_batch.assert_not_called()
        # Dropped before the partition, so it is neither mined nor known: the
        # report lists it as not mined rather than misfiling it as known.
        assert result.whitelist_coverage is not None
        assert result.whitelist_coverage.missing == {"食べる"}

    def test_not_force_included_when_already_in_anki(self, test_config, mock_services, tmp_path):
        """Integrity gate: a whitelisted word already in Anki is excluded (partition
        runs after filter_unknown, so force-include never re-mines an existing card)."""
        config = replace(test_config, use_whitelist=True)
        word = _make_word("食べる")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = {word.mined_form}
        mock_services["anki_service"].create_cards_batch.return_value = []

        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            word_list_service=self._wls(tmp_path, "食べる"),
            **services,
        )
        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.new_words_found == 0
        mock_services["anki_service"].create_cards_batch.assert_not_called()

    def test_use_whitelist_false_no_force_include(self, test_config, mock_services, tmp_path):
        """With use_whitelist False the partition is skipped: a word on the whitelist
        file is NOT force-included and is dropped by the katakana filter."""
        config = replace(test_config, use_whitelist=False, exclude_katakana_only_words=True)
        word = _make_word("コーヒー", surface="コーヒー", pos="名詞")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["anki_service"].create_cards_batch.return_value = []

        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            word_list_service=self._wls(tmp_path, "コーヒー"),
            **services,
        )
        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.new_words_found == 0
        mock_services["anki_service"].create_cards_batch.assert_not_called()

    def test_coverage_names_mined_known_and_missing_entries(self, test_config, mock_services, tmp_path):
        """食べる gets a card, 飲む is already in Anki, 走る never appears: the
        result says so in the whitelist's own words."""
        config = replace(test_config, use_whitelist=True)
        taberu = _make_word("食べる")
        nomu = _make_word("飲む", start_time=5.0)

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [taberu, nomu]
        mock_services["anki_service"].get_existing_vocabulary.return_value = {nomu.mined_form}
        mock_services["media_extractor"].extract_media_batch.return_value = [(taberu, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        anki = mock_services["anki_service"]

        def _create(card_data, progress_callback=None):
            # Mirror the real service: the confirmation lists are written by
            # create_cards_batch itself (the run start resets them).
            anki.last_created_mined_forms = [p.word.mined_form for p in card_data]
            anki.last_created_lemmas = [p.word.lemma for p in card_data]
            anki.last_created_note_ids = [1]
            return [1]

        anki.create_cards_batch.side_effect = _create

        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            word_list_service=self._wls(tmp_path, "食べる", "飲む", "走る"),
            **services,
        )
        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        coverage = result.whitelist_coverage
        assert coverage is not None
        assert coverage.mined == {"食べる"}
        assert coverage.known == {"飲む"}
        assert coverage.missing == {"走る"}

    def test_coverage_survives_a_curator_that_keeps_nothing(self, test_config, mock_services, tmp_path):
        """A zero-card curator skip still returns through build_result, so a
        batch can fold the entries and known words this item did establish."""
        config = replace(test_config, use_whitelist=True)
        word = _make_word("食べる")

        # A curation callback makes phase 1 take the with-index parse.
        mock_services["subtitle_parser"].parse_subtitle_file_with_index.return_value = ([word], [])
        mock_services["subtitle_parser"].count_fronts.return_value = {}
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()

        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            word_list_service=self._wls(tmp_path, "食べる"),
            **services,
        )
        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=lambda words: [])

        assert result.cards_created == 0
        assert result.whitelist_coverage is not None
        assert result.whitelist_coverage.missing == {"食べる"}
        mock_services["anki_service"].create_cards_batch.assert_not_called()

    def test_a_cancelled_run_keeps_the_entries_and_known_words(self, test_config, mock_services, tmp_path):
        """A curator reject returns a cancelled result built outside build_result;
        the funnel still stamps what phase 2 established."""
        config = replace(test_config, use_whitelist=True)
        taberu = _make_word("食べる")
        nomu = _make_word("飲む", start_time=5.0)

        # A curation callback makes phase 1 take the with-index parse.
        mock_services["subtitle_parser"].parse_subtitle_file_with_index.return_value = ([taberu, nomu], [])
        mock_services["subtitle_parser"].count_fronts.return_value = {}
        mock_services["anki_service"].get_existing_vocabulary.return_value = {nomu.mined_form}

        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            word_list_service=self._wls(tmp_path, "食べる", "飲む"),
            **services,
        )
        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=lambda words: None)

        assert result.success is False
        assert result.whitelist_coverage is not None
        assert result.whitelist_coverage.known == {"飲む"}
        assert result.whitelist_coverage.missing == {"食べる"}

    def test_a_run_that_failed_after_anki_confirmed_cards_still_counts_them_mined(
        self, test_config, mock_services, tmp_path
    ):
        """Mined is read from Anki's own confirmation lists at the funnel, so a
        connection drop after the first batch does not turn a carded word into
        'not mined'."""
        config = replace(test_config, use_whitelist=True)
        word = _make_word("食べる")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        anki = mock_services["anki_service"]

        def _create_then_drop(card_data, progress_callback=None):
            anki.last_created_mined_forms = ["食べる"]
            anki.last_created_lemmas = ["食べる"]
            anki.last_created_note_ids = [1]
            raise AnkiConnectionError("connection dropped")

        anki.create_cards_batch.side_effect = _create_then_drop

        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            word_list_service=self._wls(tmp_path, "食べる", "走る"),
            **services,
        )
        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.success is False
        assert result.cards_created == 1
        assert result.whitelist_coverage is not None
        assert result.whitelist_coverage.mined == {"食べる"}
        assert result.whitelist_coverage.missing == {"走る"}

    def test_no_coverage_when_the_whitelist_is_off(self, test_config, mock_services, tmp_path):
        config = replace(test_config, use_whitelist=False)
        word = _make_word("食べる")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["anki_service"].create_cards_batch.return_value = []

        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            word_list_service=self._wls(tmp_path, "食べる"),
            **services,
        )
        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.whitelist_coverage is None


def test_process_episode_does_not_expose_dead_cross_episode_input():
    assert "cross_episode_counts" not in inspect.signature(EpisodeProcessor.process_episode).parameters


class TestDefinitionSkipping:
    """Tests for skipping words without definitions."""

    def test_skips_words_without_definitions(self, test_config, mock_services, tmp_path):
        """Words with None definitions should be skipped when creating cards."""
        word1 = _make_word("食べる")
        word2 = _make_word("走る", start_time=5.0)
        media1, media2 = _make_media("taberu"), _make_media("hashiru")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1, word2]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word1, word2]
        mock_services["media_extractor"].extract_media_batch.return_value = [
            (word1, media1),
            (word2, media2),
        ]
        # word1 has a definition, word2 does not
        mock_services["definition_service"].get_definitions_batch.return_value = [
            "1. to eat",
            None,
        ]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # Only 1 card should be created (word2 skipped)
        card_data = mock_services["anki_service"].create_cards_batch.call_args[0][0]
        assert len(card_data) == 1
        assert card_data[0].word == word1


class TestStatsServiceIntegration:
    """Tests for EpisodeProcessor with stats_service."""

    def test_records_session_on_success(self, test_config, mock_services, tmp_path):
        """Stats service should record a session after successful processing."""
        mock_stats = MagicMock()
        mock_stats.is_available.return_value = True

        word = _make_word("食べる")
        media = _make_media()

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            stats_service=mock_stats,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_stats.record_session.assert_called_once()
        mock_stats.record_difficulty.assert_called_once()

    def test_difficulty_is_committed_after_card_creation(self, test_config, mock_services, tmp_path):
        events = []
        mock_stats = MagicMock()
        mock_stats.record_difficulty.side_effect = lambda **_kwargs: events.append("difficulty")
        word = _make_word("食べる")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]

        def _create_cards(_card_data, _progress_callback=None):
            events.append("cards")
            return [1]

        mock_services["anki_service"].create_cards_batch.side_effect = _create_cards
        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            stats_service=mock_stats,
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.success is True
        assert events == ["cards", "difficulty"]

    def test_failed_media_run_does_not_record_difficulty(self, test_config, mock_services, tmp_path):
        mock_stats = MagicMock()
        word = _make_word("食べる")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = []
        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            stats_service=mock_stats,
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.success is False
        mock_stats.record_difficulty.assert_not_called()

    def test_cancelled_filter_run_does_not_record_difficulty(self, test_config, mock_services, tmp_path):
        cancel_event = threading.Event()
        mock_stats = MagicMock()
        word = _make_word("食べる")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["definition_service"].has_offline_definitions.return_value = {word.mined_form: True}

        def _filter_then_cancel(_words, _existing):
            cancel_event.set()
            return [word]

        mock_services["word_filter"].filter_unknown.side_effect = _filter_then_cancel
        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            stats_service=mock_stats,
            **mock_services,
        )

        result = processor.process_episode(
            tmp_path / "v.mkv",
            tmp_path / "s.ass",
            cancel_event=cancel_event,
        )

        assert result.errors == ["Processing cancelled by user"]
        mock_stats.record_difficulty.assert_not_called()

    def test_first_writes_reach_uninitialized_stats_service(self, test_config, mock_services, tmp_path):
        """Caller guards must not bypass StatsService's first-write initialization."""
        mock_stats = MagicMock()
        mock_stats.is_available.return_value = False

        word = _make_word("食べる")
        media = _make_media()
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            stats_service=mock_stats,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_stats.record_difficulty.assert_called_once()
        mock_stats.record_session.assert_called_once()

    def test_records_difficulty_after_phase2(self, test_config, mock_services, tmp_path):
        """Difficulty should be recorded with correct word counts."""
        mock_stats = MagicMock()
        mock_stats.is_available.return_value = True

        words = [_make_word("食べる"), _make_word("走る", 5.0)]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [words[0]]  # 1 unknown
        mock_services["media_extractor"].extract_media_batch.return_value = [(words[0], _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            stats_service=mock_stats,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # Verify difficulty was recorded with correct counts.
        # With no optional filters active, the pre-filter candidate count is 1.
        call_args = mock_stats.record_difficulty.call_args
        assert call_args.kwargs["total_words"] == 2  # len(all_words)
        assert call_args.kwargs["unknown_words"] == 1

    def test_difficulty_counts_distinct_unknown_fronts_sharing_lemma(self, test_config, mock_services, tmp_path):
        config = replace(
            test_config,
            include_known_words=True,
            bypass_optional_filters=True,
            allow_duplicate_cards=True,
        )
        words = [
            TokenizedWord(
                surface=front,
                lemma="掛ける",
                orth_base=front,
                reading="カケル",
                sentence=front,
                start_time=float(index),
                end_time=float(index + 1),
                duration=1.0,
                pos="動詞",
            )
            for index, front in enumerate(("賭ける", "掛ける"))
        ]
        mock_stats = MagicMock()
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [
            (word, _make_media(str(index))) for index, word in enumerate(words)
        ]
        mock_services["definition_service"].get_definitions_batch.return_value = ["definition"] * 2
        mock_services["anki_service"].create_cards_batch.return_value = [1, 2]

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            stats_service=mock_stats,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert mock_stats.record_difficulty.call_args.kwargs["unknown_words"] == 2

    def test_difficulty_uses_pre_filter_unknown_count(self, test_config, mock_services, tmp_path):
        """OVH-024: record_difficulty must use the pre-filter comprehension-unknown
        count (candidate_words_found), not the post-filter mineable count.

        With i+1 or frequency filters active the mineable set can collapse to a
        handful; difficulty_score would then report near-zero for a hard episode.
        """
        # Enable frequency filter so it shrinks unknown_words from 2 → 1.
        config = replace(test_config, max_frequency_rank=100)

        common = _make_word("食べる")  # stays after frequency filter
        rare = _make_word("拝謁", start_time=5.0)  # dropped by frequency filter

        mock_stats = MagicMock()
        mock_stats.is_available.return_value = True

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [common, rare]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        # Both words are unknown (pre-filter set = 2).
        mock_services["word_filter"].filter_unknown.return_value = [common, rare]
        # Frequency filter drops the rare word → mineable set = 1.
        mock_services["word_filter"].filter_by_frequency.return_value = [common]
        mock_services["media_extractor"].extract_media_batch.return_value = [(common, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        # Frequency cutoff is gated on a loaded service now; inject one so the
        # mocked filter_by_frequency still runs and the 2->1 shrink stays real
        # (lookup_all_many returns per-pair 3-tuples the rank loop unpacks).
        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        mock_frequency.lookup_all_many.side_effect = lambda pairs: [[("Src", 1, None)] for _ in pairs]

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            stats_service=mock_stats,
            frequency_service=mock_frequency,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        call_kwargs = mock_stats.record_difficulty.call_args.kwargs
        # Pre-filter unknown count (2) must be used, not the post-filter count (1).
        assert (
            call_kwargs["unknown_words"] == 2
        ), "record_difficulty must use candidate_words_found (pre-filter), not unknown_words (post-filter)"
        assert call_kwargs["total_words"] == 2  # len(all_words) unchanged

    def test_no_crash_without_stats_service(self, test_config, mock_services, tmp_path):
        """Processing should work fine without stats_service."""
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = []

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")
        assert result.total_words_found == 0

    def test_no_session_recorded_on_error(self, test_config, mock_services, tmp_path):
        """Stats service should NOT record a session if processing fails."""
        mock_stats = MagicMock()
        mock_stats.is_available.return_value = True

        mock_services["subtitle_parser"].parse_subtitle_file.side_effect = RuntimeError("fail")

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            stats_service=mock_stats,
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")
        assert result.success is False
        mock_stats.record_session.assert_not_called()
        mock_stats.record_difficulty.assert_not_called()

    def test_locked_stats_db_on_record_session_keeps_successful_result(self, test_config, mock_services, tmp_path):
        """A locked stats.db during the post-create session record must NOT
        discard a successful run's result (T-19 follow-up).

        Anki (or a parallel run) can hold the SQLite file, raising
        ``OperationalError('database is locked')``. The cards were already
        created in Anki; letting it bubble into the generic except path
        reports ``cards_created=0`` with no note IDs — a successful run as a
        failure. Same exposure as the known_words.db write one line above.
        """
        import sqlite3

        mock_stats = MagicMock()
        mock_stats.is_available.return_value = True
        mock_stats.record_session.side_effect = sqlite3.OperationalError("database is locked")

        word = _make_word("食べる")
        media = _make_media()

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]

        # Simulate what the real create_cards_batch does: set last_created_note_ids
        # as a side effect (the process_episode early reset clears any pre-call value).
        def _create_batch(card_data, progress_callback=None):
            mock_services["anki_service"].last_created_note_ids = [12345]
            return [12345]

        mock_services["anki_service"].create_cards_batch.side_effect = _create_batch

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            stats_service=mock_stats,
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # The lock was hit, but the successful run is preserved.
        mock_stats.record_session.assert_called_once()
        assert result.cards_created == 1
        assert result.card_ids == [12345]
        assert not result.errors

    def test_oserror_on_record_session_keeps_successful_result(self, test_config, mock_services, tmp_path):
        """A non-sqlite OSError (e.g. WAL write to a full/RO disk) during the
        post-create session record must also be swallowed, not reported as a
        failed run with cards_created=0 (F6)."""
        mock_stats = MagicMock()
        mock_stats.is_available.return_value = True
        mock_stats.record_session.side_effect = OSError("No space left on device")

        word = _make_word("食べる")
        media = _make_media()

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]

        def _create_batch(card_data, progress_callback=None):
            mock_services["anki_service"].last_created_note_ids = [12345]
            return [12345]

        mock_services["anki_service"].create_cards_batch.side_effect = _create_batch

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            stats_service=mock_stats,
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_stats.record_session.assert_called_once()
        assert result.cards_created == 1
        assert result.card_ids == [12345]
        assert not result.errors


class TestReadingTerminalCancellation:
    @staticmethod
    def _document() -> ReadingDocument:
        return ReadingDocument(title="Book", kind="book", series="Books", episode="Book")

    def test_empty_parse_after_cancel_is_cancelled(self, test_config, mock_services):
        cancel_event = threading.Event()

        def _parse_then_cancel(*_args, **_kwargs):
            cancel_event.set()
            return [], None, {}

        mock_services["subtitle_parser"].parse_text_units.side_effect = _parse_then_cancel
        processor = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        result = processor.process_reading(self._document(), cancel_event=cancel_event)

        assert result.errors == ["Processing cancelled by user"]

    def test_empty_filter_after_cancel_is_cancelled(self, test_config, mock_services):
        cancel_event = threading.Event()
        word = _make_word()
        mock_services["subtitle_parser"].parse_text_units.return_value = (
            [word],
            None,
            {word.mined_form: 1},
        )
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()

        def _filter_then_cancel(_words, _existing):
            cancel_event.set()
            return []

        mock_services["word_filter"].filter_unknown.side_effect = _filter_then_cancel
        processor = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        result = processor.process_reading(self._document(), cancel_event=cancel_event)

        assert result.errors == ["Processing cancelled by user"]


class TestPerRunTempFolder:
    """Isolate temp media per run instead of sharing one folder across calls."""

    def test_extract_media_batch_receives_unique_temp_folder_per_run(self, test_config, mock_services, tmp_path):
        words = [_make_word("食べる")]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [(words[0], _make_media("a"))]
        mock_services["definition_service"].get_definitions_batch.return_value = ["def"]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        calls = mock_services["media_extractor"].extract_media_batch.call_args_list
        assert len(calls) == 2
        first_folder = calls[0].kwargs["temp_folder"]
        second_folder = calls[1].kwargs["temp_folder"]
        assert first_folder is not None
        assert second_folder is not None
        assert first_folder != second_folder
        # Both folders removed on cleanup.
        assert not first_folder.exists()
        assert not second_folder.exists()

    def test_run_folder_is_made_after_the_word_review(self, test_config, mock_services, tmp_path):
        """A folder made before the review sat empty in the system temp dir for as
        long as the user curated, and a temp cleaner removing it there failed every
        cut of the run: no cards after a long review."""
        word = _make_word("食べる")
        parser = mock_services["subtitle_parser"]
        parser.parse_subtitle_file.return_value = [word]
        parser.parse_subtitle_file_with_index.return_value = ([word], [])
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["definition_service"].get_definitions_batch.return_value = ["def"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]
        processor = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)
        allocate = MagicMock(wraps=processor._allocate_run_temp_folder)
        folders_at_review: list[int] = []
        extract_folders: list = []
        existed_at_extract: list[bool] = []

        def _curate(words):
            folders_at_review.append(allocate.call_count)
            return words

        def _extract(_video, words, *_args, temp_folder=None, **_kwargs):
            extract_folders.append(temp_folder)
            existed_at_extract.append(temp_folder is not None and temp_folder.is_dir())
            return [(w, _make_media("a")) for w in words]

        mock_services["media_extractor"].extract_media_batch.side_effect = _extract
        with patch.object(processor, "_allocate_run_temp_folder", allocate):
            result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=_curate)

        assert folders_at_review == [0]
        assert allocate.call_count == 1
        assert existed_at_extract == [True]
        assert result.success
        assert not extract_folders[0].exists()

    def test_run_that_ends_before_media_makes_no_folder(self, test_config, mock_services, tmp_path):
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = []
        mock_services["subtitle_parser"].parse_raw_entries.return_value = []
        processor = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        with patch.object(processor, "_allocate_run_temp_folder") as allocate:
            processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        allocate.assert_not_called()

    def test_keep_temp_env_var_preserves_folder(self, test_config, mock_services, tmp_path, monkeypatch):
        monkeypatch.setenv("ANKI_MINER_KEEP_TEMP", "1")

        config = replace(test_config, media_temp_folder=tmp_path / "persisted")
        words = [_make_word("食べる")]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [(words[0], _make_media("a"))]
        mock_services["definition_service"].get_definitions_batch.return_value = ["def"]

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            **mock_services,
        )
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        folder = mock_services["media_extractor"].extract_media_batch.call_args.kwargs["temp_folder"]
        assert folder is not None
        assert folder.exists()
        # Lives under the configured base, not a random system temp dir.
        assert config.media_temp_folder in folder.parents


class TestProcessYoutubeUrl:
    """Tests for EpisodeProcessor.process_youtube_url."""

    def _happy_pipeline(self, mock_services, word, media):
        sp = mock_services["subtitle_parser"]
        # Curation builds the line index; mirror the plain parse result through
        # the with-index path (no sentence candidates).
        sp.parse_subtitle_file_with_index.side_effect = lambda f, offset=None: (sp.parse_subtitle_file.return_value, [])
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

    def test_missing_fetcher_raises_runtime_error(self, test_config, mock_services, tmp_path):
        """process_youtube_url on a processor without a fetcher raises RuntimeError."""
        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            **mock_services,
        )

        with pytest.raises(RuntimeError, match="YouTube mining is unavailable"):
            processor.process_youtube_url(
                url="https://youtu.be/abc",
                video_id="abc",
                workspace=tmp_path,
                sub_mode="manual_only",
                cancel_event=threading.Event(),
            )

    def test_happy_path_calls_fetch_then_process_episode(self, test_config, mock_services, tmp_path):
        """process_youtube_url should call fetch_video then run the mining pipeline."""
        video_file = tmp_path / "abc123.mp4"
        subtitle_file = tmp_path / "abc123.ja.srt"
        video_file.touch()
        subtitle_file.touch()

        word = _make_word("食べる")
        media = _make_media()
        self._happy_pipeline(mock_services, word, media)

        mock_fetcher = MagicMock()
        mock_fetcher.fetch_video.return_value = FetchedMedia(
            video_file=video_file,
            subtitle_file=subtitle_file,
            sub_source="manual",
        )

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            youtube_fetcher=mock_fetcher,
            **mock_services,
        )

        cancel_event = threading.Event()
        result = processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=cancel_event,
        )

        # Fetcher was called with expected args
        mock_fetcher.fetch_video.assert_called_once()
        call = mock_fetcher.fetch_video.call_args
        assert call.args[0] == "https://youtu.be/abc123"
        assert call.args[1] == "abc123"
        assert call.args[2] == tmp_path
        assert call.args[3] == "manual_only"
        assert call.kwargs["cancel_event"] is cancel_event

        # Mining pipeline ran and produced a card
        mock_services["subtitle_parser"].parse_subtitle_file.assert_called_once_with(subtitle_file, None)
        assert result.cards_created == 1
        assert result.total_words_found == 1

    def test_cancel_at_entry_does_not_invoke_fetcher(self, test_config, mock_services, tmp_path):
        """Cancellation set before entry should short-circuit without calling fetch_video."""
        mock_fetcher = MagicMock()

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            youtube_fetcher=mock_fetcher,
            **mock_services,
        )

        cancel_event = threading.Event()
        cancel_event.set()

        result = processor.process_youtube_url(
            url="https://youtu.be/abc",
            video_id="abc",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=cancel_event,
        )

        mock_fetcher.fetch_video.assert_not_called()
        assert result.success is False
        assert any("cancel" in e.lower() for e in result.errors)

    def test_fetcher_exception_propagates(self, test_config, mock_services, tmp_path):
        """Exceptions from the fetcher propagate; orchestrator does not swallow or cleanup."""
        mock_fetcher = MagicMock()
        mock_fetcher.fetch_video.side_effect = RuntimeError("boom")

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            youtube_fetcher=mock_fetcher,
            **mock_services,
        )

        with pytest.raises(RuntimeError, match="boom"):
            processor.process_youtube_url(
                url="https://youtu.be/abc",
                video_id="abc",
                workspace=tmp_path,
                sub_mode="manual_only",
                cancel_event=threading.Event(),
            )

        # Mining pipeline must not have run after the fetch failed.
        mock_services["subtitle_parser"].parse_subtitle_file.assert_not_called()

    def test_episode_identity_overridden_to_yt_video_id(self, test_config, mock_services, tmp_path):
        """Stats service should receive YT:<video_id> as episode name, not video_file.stem."""
        video_file = tmp_path / "abc123.mp4"
        subtitle_file = tmp_path / "abc123.ja.srt"
        video_file.touch()
        subtitle_file.touch()

        word = _make_word("食べる")
        media = _make_media()
        self._happy_pipeline(mock_services, word, media)

        mock_fetcher = MagicMock()
        mock_fetcher.fetch_video.return_value = FetchedMedia(
            video_file=video_file,
            subtitle_file=subtitle_file,
            sub_source="manual",
        )

        mock_stats = MagicMock()
        mock_stats.is_available.return_value = True

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            youtube_fetcher=mock_fetcher,
            stats_service=mock_stats,
            **mock_services,
        )

        processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
        )

        # Difficulty recorded with YT identity
        diff_kwargs = mock_stats.record_difficulty.call_args.kwargs
        assert diff_kwargs["episode_name"] == "YT:abc123"
        assert diff_kwargs["series_name"] == "YouTube"

        # Session recorded with YT identity
        mock_stats.record_session.assert_called_once()
        session = mock_stats.record_session.call_args.args[0]
        assert session.episode_name == "YT:abc123"
        assert session.series_name == "YouTube"

    def test_episode_identity_names_another_site(self, test_config, mock_services, tmp_path):
        """A Bilibili run files under its own site, not under YouTube."""
        video_file = tmp_path / "BV12N4y1M7rh.mp4"
        subtitle_file = tmp_path / "BV12N4y1M7rh.zh-CN.srt"
        video_file.touch()
        subtitle_file.touch()
        word = _make_word("食べる")
        media = _make_media()
        self._happy_pipeline(mock_services, word, media)
        mock_fetcher = MagicMock()
        mock_fetcher.fetch_video.return_value = FetchedMedia(
            video_file=video_file, subtitle_file=subtitle_file, sub_source="manual"
        )
        mock_stats = MagicMock()
        mock_stats.is_available.return_value = True
        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            youtube_fetcher=mock_fetcher,
            stats_service=mock_stats,
            **mock_services,
        )

        processor.process_youtube_url(
            url="https://www.bilibili.com/video/BV12N4y1M7rh",
            video_id="BV12N4y1M7rh",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
            site="Bilibili",
        )

        session = mock_stats.record_session.call_args.args[0]
        assert session.episode_name == "Bilibili:BV12N4y1M7rh"
        assert session.series_name == "Bilibili"

    def test_episode_name_override_preserves_default_when_none(self, test_config, mock_services, tmp_path):
        """process_episode with no override still derives identity from video_file paths."""
        mock_stats = MagicMock()
        mock_stats.is_available.return_value = True

        word = _make_word("食べる")
        media = _make_media()
        self._happy_pipeline(mock_services, word, media)

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            stats_service=mock_stats,
            **mock_services,
        )

        series_dir = tmp_path / "MySeries"
        series_dir.mkdir()
        video_file = series_dir / "ep01.mkv"
        subtitle_file = series_dir / "ep01.ass"

        processor.process_episode(video_file, subtitle_file)

        diff_kwargs = mock_stats.record_difficulty.call_args.kwargs
        assert diff_kwargs["series_name"] == "MySeries"
        assert diff_kwargs["episode_name"] == "ep01"

    def _make_processor_with_fetcher(self, test_config, mock_services, tmp_path):
        """Build a processor wired to a fetcher that returns test media."""
        video_file = tmp_path / "abc123.mp4"
        subtitle_file = tmp_path / "abc123.ja.srt"
        video_file.touch()
        subtitle_file.touch()

        word = _make_word("食べる")
        media = _make_media()
        self._happy_pipeline(mock_services, word, media)

        mock_fetcher = MagicMock()
        mock_fetcher.fetch_video.return_value = FetchedMedia(
            video_file=video_file,
            subtitle_file=subtitle_file,
            sub_source="manual",
        )

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            youtube_fetcher=mock_fetcher,
            **mock_services,
        )
        return processor

    def test_curation_callback_forwarded_to_process_episode(self, test_config, mock_services, tmp_path):
        """Supplied curation_callback reaches process_episode and gets invoked."""
        processor = self._make_processor_with_fetcher(test_config, mock_services, tmp_path)

        seen: list = []

        def _curate(words):
            seen.append(list(words))
            # Returning the same list keeps the rest of the pipeline running.
            return words

        processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
            curation_callback=_curate,
        )

        # Callback was invoked exactly once with the post-filter word list.
        assert len(seen) == 1
        assert [w.lemma for w in seen[0]] == ["食べる"]

    def test_curation_returning_none_is_cancelled(self, test_config, mock_services, tmp_path):
        """Curation callback returning None ⇒ cancelled result, no cards."""
        processor = self._make_processor_with_fetcher(test_config, mock_services, tmp_path)

        result = processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
            curation_callback=lambda words: None,
        )

        mock_services["anki_service"].create_cards_batch.assert_not_called()
        assert result.cards_created == 0
        assert "Processing cancelled by user" in result.errors

    def test_curation_returning_empty_list_is_completed_zero_cards(self, test_config, mock_services, tmp_path):
        """Curation callback returning [] (confirmed, nothing selected) ⇒
        completed run with zero cards — NOT a cancellation."""
        processor = self._make_processor_with_fetcher(test_config, mock_services, tmp_path)

        result = processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
            curation_callback=lambda words: [],
        )

        mock_services["anki_service"].create_cards_batch.assert_not_called()
        assert result.cards_created == 0
        assert result.new_words_found == 0
        assert "Processing cancelled by user" not in result.errors

    def test_curation_defaults_to_none(self, test_config, mock_services, tmp_path):
        """Omitting the optional kwargs preserves default behaviour: curation off, cards created."""
        processor = self._make_processor_with_fetcher(test_config, mock_services, tmp_path)

        result = processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
        )

        # Default behaviour: cards are created, and the pipeline did not
        # attempt to run a curation callback (we didn't pass one).
        mock_services["anki_service"].create_cards_batch.assert_called_once()
        assert result.cards_created == 1

    def test_on_fetched_callback_fires_with_fetched_media(self, test_config, mock_services, tmp_path):
        """on_fetched is called with the FetchedMedia returned by fetch_video."""
        processor = self._make_processor_with_fetcher(test_config, mock_services, tmp_path)

        received: list[FetchedMedia] = []

        processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
            on_fetched=received.append,
        )

        assert len(received) == 1
        assert isinstance(received[0], FetchedMedia)

    def test_on_fetched_callback_fires_before_process_episode(self, test_config, mock_services, tmp_path):
        """on_fetched must be invoked before the mining pipeline starts."""
        video_file = tmp_path / "abc123.mp4"
        subtitle_file = tmp_path / "abc123.ja.srt"
        video_file.touch()
        subtitle_file.touch()

        word = _make_word("食べる")
        media = _make_media()
        self._happy_pipeline(mock_services, word, media)

        fetched_media = FetchedMedia(
            video_file=video_file,
            subtitle_file=subtitle_file,
            sub_source="manual",
        )
        mock_fetcher = MagicMock()
        mock_fetcher.fetch_video.return_value = fetched_media

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            youtube_fetcher=mock_fetcher,
            **mock_services,
        )

        call_order: list[str] = []

        def _on_fetched(fm):
            call_order.append("on_fetched")

        original_process_episode = processor.process_episode

        def _process_episode_spy(*args, **kwargs):
            call_order.append("process_episode")
            return original_process_episode(*args, **kwargs)

        processor.process_episode = _process_episode_spy  # type: ignore[method-assign]

        processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
            on_fetched=_on_fetched,
        )

        assert call_order == ["on_fetched", "process_episode"]

    def test_on_fetched_none_by_default_no_error(self, test_config, mock_services, tmp_path):
        """Omitting on_fetched (default None) runs without error."""
        processor = self._make_processor_with_fetcher(test_config, mock_services, tmp_path)

        # No exception should be raised when on_fetched is not supplied.
        result = processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
        )

        assert result.cards_created == 1


class TestProcessYoutubeUrlTranscription:
    """A subtitle-less fetch (transcribe mode) is filled by local ASR.

    The stage runs before ``on_fetched`` so the curator preview receives a real
    SRT, and it writes into the caller-owned workspace the queue worker already
    rmtree's.
    """

    def _pipeline(self, mock_services):
        sp = mock_services["subtitle_parser"]
        word = _make_word("食べる")
        sp.parse_subtitle_file_with_index.side_effect = lambda f, offset=None: (sp.parse_subtitle_file.return_value, [])
        sp.parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

    def _processor(self, test_config, mock_services, tmp_path):
        video_file = tmp_path / "abc123.mp4"
        video_file.touch()
        fetcher = MagicMock()
        fetcher.fetch_video.return_value = FetchedMedia(
            video_file=video_file,
            subtitle_file=None,
            sub_source="generated",
        )
        return build_processor(
            config=test_config,
            presenter=NullPresenter(),
            youtube_fetcher=fetcher,
            **mock_services,
        )

    def _patch_asr(self, monkeypatch, status, out_srt=None, on_call=None):
        from anki_miner.services.asr import subtitle_generation

        def _fake(config, extractor, video_path, srt_path, **kwargs):
            if on_call is not None:
                on_call(video_path, srt_path, kwargs)
            if status is SubtitleGenStatus.SUCCESS:
                target = out_srt if out_srt is not None else srt_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("1\n00:00:00,000 --> 00:00:01,000\n食べる\n", encoding="utf-8")
                return SubtitleGenResult(status=status, out_srt=target)
            return SubtitleGenResult(status=status)

        monkeypatch.setattr(subtitle_generation, "generate_subtitle_one", _fake)

    def test_a_subtitle_less_fetch_is_transcribed_and_mined(self, test_config, mock_services, tmp_path, monkeypatch):
        self._pipeline(mock_services)
        self._patch_asr(monkeypatch, SubtitleGenStatus.SUCCESS)
        processor = self._processor(test_config, mock_services, tmp_path)
        seen: list[FetchedMedia] = []

        result = processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="transcribe",
            cancel_event=threading.Event(),
            on_fetched=seen.append,
        )

        assert seen[0].subtitle_file is not None
        assert seen[0].sub_source == "generated"
        mock_services["subtitle_parser"].parse_subtitle_file.assert_called_once_with(seen[0].subtitle_file, None)
        assert result.cards_created == 1

    def test_the_srt_lands_in_the_caller_owned_workspace(self, test_config, mock_services, tmp_path, monkeypatch):
        """The worker rmtree's the workspace; anything written elsewhere leaks."""
        self._pipeline(mock_services)
        calls: list[tuple] = []
        self._patch_asr(
            monkeypatch,
            SubtitleGenStatus.SUCCESS,
            on_call=lambda video, srt, kw: calls.append((video, srt, kw)),
        )
        processor = self._processor(test_config, mock_services, tmp_path)

        processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="transcribe",
            cancel_event=threading.Event(),
        )

        video, srt, _ = calls[0]
        assert video == tmp_path / "abc123.mp4"
        assert srt.parent == tmp_path

    def test_no_speech_raises_a_deterministic_error(self, test_config, mock_services, tmp_path, monkeypatch):
        self._pipeline(mock_services)
        self._patch_asr(monkeypatch, SubtitleGenStatus.NO_SPEECH)
        processor = self._processor(test_config, mock_services, tmp_path)

        with pytest.raises(TranscriptionProducedNothingError):
            processor.process_youtube_url(
                url="https://youtu.be/abc123",
                video_id="abc123",
                workspace=tmp_path,
                sub_mode="transcribe",
                cancel_event=threading.Event(),
            )

    def test_extraction_failure_raises_a_deterministic_error(self, test_config, mock_services, tmp_path, monkeypatch):
        self._pipeline(mock_services)
        self._patch_asr(monkeypatch, SubtitleGenStatus.EXTRACTION_FAILED)
        processor = self._processor(test_config, mock_services, tmp_path)

        with pytest.raises(TranscriptionFailedError):
            processor.process_youtube_url(
                url="https://youtu.be/abc123",
                video_id="abc123",
                workspace=tmp_path,
                sub_mode="transcribe",
                cancel_event=threading.Event(),
            )

    def test_a_cancelled_transcription_returns_a_cancelled_result(
        self, test_config, mock_services, tmp_path, monkeypatch
    ):
        """Cancel is a result, not a raise: the worker still emits item_finished."""
        self._pipeline(mock_services)
        self._patch_asr(monkeypatch, SubtitleGenStatus.CANCELLED)
        processor = self._processor(test_config, mock_services, tmp_path)

        result = processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="transcribe",
            cancel_event=threading.Event(),
        )

        assert CANCELLED_ERROR in result.errors
        assert result.cards_created == 0
        mock_services["subtitle_parser"].parse_subtitle_file.assert_not_called()

    def test_progress_and_language_reach_the_asr_call(self, test_config, mock_services, tmp_path, monkeypatch):
        """ASR is the longest stage in the run; it must not look hung."""
        self._pipeline(mock_services)
        seen_kwargs: dict = {}

        def _capture(video, srt, kwargs):
            seen_kwargs.update(kwargs)
            kwargs["on_extract_start"]()
            kwargs["on_transcribe_start"]()
            kwargs["transcribe_progress_cb"](0.5)

        self._patch_asr(monkeypatch, SubtitleGenStatus.SUCCESS, on_call=_capture)
        processor = self._processor(test_config, mock_services, tmp_path)
        reported: list[tuple[str, float | None]] = []

        processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="transcribe",
            cancel_event=threading.Event(),
            fetch_progress_cb=lambda label, frac: reported.append((label, frac)),
        )

        assert seen_kwargs["language"] == "ja"
        labels = [label for label, _ in reported]
        assert "Extracting audio" in labels
        assert ("Transcribing", 0.5) in reported

    def test_a_caption_run_never_transcribes(self, test_config, mock_services, tmp_path, monkeypatch):
        self._pipeline(mock_services)
        called: list[int] = []
        self._patch_asr(monkeypatch, SubtitleGenStatus.SUCCESS, on_call=lambda *a: called.append(1))
        subtitle_file = tmp_path / "abc123.ja.srt"
        subtitle_file.touch()
        video_file = tmp_path / "abc123.mp4"
        video_file.touch()
        fetcher = MagicMock()
        fetcher.fetch_video.return_value = FetchedMedia(
            video_file=video_file, subtitle_file=subtitle_file, sub_source="manual"
        )
        processor = build_processor(
            config=test_config, presenter=NullPresenter(), youtube_fetcher=fetcher, **mock_services
        )

        processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
        )

        assert called == []


class TestProcessYoutubeUrlAlignment:
    """The per-run "Align captions to audio" stage.

    Best-effort by contract: retime_subtitle never raises for content or tool
    reasons, so a failed alignment leaves the fetched captions in place and the
    run continues.
    """

    def _pipeline(self, mock_services):
        sp = mock_services["subtitle_parser"]
        word = _make_word("食べる")
        sp.parse_subtitle_file_with_index.side_effect = lambda f, offset=None: (sp.parse_subtitle_file.return_value, [])
        sp.parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

    def _processor(self, test_config, mock_services, tmp_path, *, subtitle_file, sub_source="manual"):
        video_file = tmp_path / "abc123.mp4"
        video_file.touch()
        fetcher = MagicMock()
        fetcher.fetch_video.return_value = FetchedMedia(
            video_file=video_file,
            subtitle_file=subtitle_file,
            sub_source=sub_source,
        )
        return build_processor(
            config=test_config,
            presenter=NullPresenter(),
            youtube_fetcher=fetcher,
            **mock_services,
        )

    def _captions(self, tmp_path):
        captions = tmp_path / "abc123.ja.srt"
        captions.write_text("1\n00:00:00,000 --> 00:00:01,000\n食べる\n", encoding="utf-8")
        return captions

    def _patch_retime(self, monkeypatch, outcome, on_call=None):
        from anki_miner.services import subtitle_retimer

        def _fake(config, video, in_sub, out_sub, **kwargs):
            if on_call is not None:
                on_call(video, in_sub, out_sub, kwargs)
            if outcome.ok:
                out_sub.write_text(in_sub.read_text(encoding="utf-8"), encoding="utf-8")
            return outcome

        monkeypatch.setattr(subtitle_retimer, "retime_subtitle", _fake)

    def test_alignment_swaps_in_the_retimed_subtitle(self, test_config, mock_services, tmp_path, monkeypatch):
        from anki_miner.services.subtitle_retimer import RetimeOutcome

        self._pipeline(mock_services)
        self._patch_retime(monkeypatch, RetimeOutcome(ok=True, engine="ffsubsync"))
        processor = self._processor(test_config, mock_services, tmp_path, subtitle_file=self._captions(tmp_path))
        seen: list[FetchedMedia] = []

        result = processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
            on_fetched=seen.append,
            align_captions=True,
        )

        assert seen[0].subtitle_file is not None
        assert seen[0].subtitle_file.name == "abc123.ja.retimed.srt"
        mock_services["subtitle_parser"].parse_subtitle_file.assert_called_once_with(seen[0].subtitle_file, None)
        assert result.cards_created == 1

    def test_a_failed_alignment_keeps_the_original_captions(self, test_config, mock_services, tmp_path, monkeypatch):
        from anki_miner.services.subtitle_retimer import RetimeOutcome

        self._pipeline(mock_services)
        self._patch_retime(monkeypatch, RetimeOutcome(ok=False, reason="no engine available"))
        captions = self._captions(tmp_path)
        processor = self._processor(test_config, mock_services, tmp_path, subtitle_file=captions)
        seen: list[FetchedMedia] = []

        result = processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
            on_fetched=seen.append,
            align_captions=True,
        )

        assert seen[0].subtitle_file == captions
        assert result.cards_created == 1

    def test_alignment_writes_beside_the_original_not_over_it(self, test_config, mock_services, tmp_path, monkeypatch):
        """retime_subtitle overwrites in place with no copy kept when told to."""
        from anki_miner.services.subtitle_retimer import RetimeOutcome

        self._pipeline(mock_services)
        calls: list[tuple] = []
        self._patch_retime(
            monkeypatch,
            RetimeOutcome(ok=True, engine="alass"),
            on_call=lambda video, in_sub, out_sub, kw: calls.append((video, in_sub, out_sub, kw)),
        )
        captions = self._captions(tmp_path)
        processor = self._processor(test_config, mock_services, tmp_path, subtitle_file=captions)

        processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
            align_captions=True,
        )

        video, in_sub, out_sub, kwargs = calls[0]
        assert video == tmp_path / "abc123.mp4"
        assert in_sub == captions
        assert out_sub != captions
        assert out_sub.parent == tmp_path
        assert kwargs["cancel_event"] is not None

    def test_alignment_is_skipped_for_a_transcribed_subtitle(self, test_config, mock_services, tmp_path, monkeypatch):
        """A locally transcribed track already came from this audio."""
        from anki_miner.services.asr import subtitle_generation
        from anki_miner.services.subtitle_retimer import RetimeOutcome

        self._pipeline(mock_services)
        called: list[int] = []
        self._patch_retime(monkeypatch, RetimeOutcome(ok=True), on_call=lambda *a: called.append(1))

        def _fake_asr(config, extractor, video_path, srt_path, **kwargs):
            srt_path.write_text("1\n00:00:00,000 --> 00:00:01,000\n食べる\n", encoding="utf-8")
            return SubtitleGenResult(status=SubtitleGenStatus.SUCCESS, out_srt=srt_path)

        monkeypatch.setattr(subtitle_generation, "generate_subtitle_one", _fake_asr)
        processor = self._processor(test_config, mock_services, tmp_path, subtitle_file=None, sub_source="generated")

        processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="transcribe",
            cancel_event=threading.Event(),
            align_captions=True,
        )

        assert called == []

    def test_native_auto_captions_are_mined_as_fetched(self, test_config, mock_services, tmp_path, monkeypatch):
        """YouTube timed them from this very audio; the aligners only find false optima on them (#137)."""
        from anki_miner.services.subtitle_retimer import RetimeOutcome

        self._pipeline(mock_services)
        called: list[int] = []
        self._patch_retime(monkeypatch, RetimeOutcome(ok=True), on_call=lambda *a: called.append(1))
        captions = self._captions(tmp_path)
        processor = self._processor(test_config, mock_services, tmp_path, subtitle_file=captions, sub_source="auto")

        processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="auto_only",
            cancel_event=threading.Event(),
            align_captions=True,
        )

        assert called == []
        mock_services["subtitle_parser"].parse_subtitle_file.assert_called_once_with(captions, None)

    def test_alignment_is_off_by_default(self, test_config, mock_services, tmp_path, monkeypatch):
        from anki_miner.services.subtitle_retimer import RetimeOutcome

        self._pipeline(mock_services)
        called: list[int] = []
        self._patch_retime(monkeypatch, RetimeOutcome(ok=True), on_call=lambda *a: called.append(1))
        processor = self._processor(test_config, mock_services, tmp_path, subtitle_file=self._captions(tmp_path))

        processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
        )

        assert called == []

    def test_a_cancelled_alignment_returns_a_cancelled_result(self, test_config, mock_services, tmp_path, monkeypatch):
        from anki_miner.services.subtitle_retimer import RetimeOutcome

        self._pipeline(mock_services)
        self._patch_retime(monkeypatch, RetimeOutcome(ok=False, cancelled=True, reason="cancelled"))
        processor = self._processor(test_config, mock_services, tmp_path, subtitle_file=self._captions(tmp_path))

        result = processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
            align_captions=True,
        )

        assert CANCELLED_ERROR in result.errors
        mock_services["subtitle_parser"].parse_subtitle_file.assert_not_called()

    def test_alignment_reports_progress(self, test_config, mock_services, tmp_path, monkeypatch):
        from anki_miner.services.subtitle_retimer import RetimeOutcome

        self._pipeline(mock_services)
        self._patch_retime(monkeypatch, RetimeOutcome(ok=True, engine="ffsubsync"))
        processor = self._processor(test_config, mock_services, tmp_path, subtitle_file=self._captions(tmp_path))
        reported: list[tuple[str, float | None]] = []

        processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
            fetch_progress_cb=lambda label, frac: reported.append((label, frac)),
            align_captions=True,
        )

        assert ("Aligning subtitles", None) in reported


class TestProcessYoutubeUrlCancelPropagation:
    """The worker's cancel_event must reach process_episode's checkpoints (T-01).

    Historically process_youtube_url consulted cancel_event once pre-fetch and
    forwarded it only to fetch_video; the subsequent process_episode polled
    self._cancelled, which nothing set on the YouTube path — Stop All was
    ignored mid-mine and a curation dialog could pop after Stop.
    """

    def _build(self, test_config, mock_services, tmp_path):
        """Processor wired to a happy fetcher + happy 5-phase mocks."""
        video_file = tmp_path / "abc123.mp4"
        subtitle_file = tmp_path / "abc123.ja.srt"
        video_file.touch()
        subtitle_file.touch()

        word = _make_word("食べる")
        media = _make_media()
        sp = mock_services["subtitle_parser"]
        # Curation builds the line index; mirror the plain parse result through
        # the with-index path (no sentence candidates).
        sp.parse_subtitle_file_with_index.side_effect = lambda f, offset=None: (sp.parse_subtitle_file.return_value, [])
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        mock_fetcher = MagicMock()
        mock_fetcher.fetch_video.return_value = FetchedMedia(
            video_file=video_file,
            subtitle_file=subtitle_file,
            sub_source="manual",
        )

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            youtube_fetcher=mock_fetcher,
            **mock_services,
        )
        return processor, mock_fetcher

    def _run(self, processor, tmp_path, cancel_event, **kwargs):
        return processor.process_youtube_url(
            url="https://youtu.be/abc123",
            video_id="abc123",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=cancel_event,
            **kwargs,
        )

    def test_cancel_event_during_parse_stops_pipeline(self, test_config, mock_services, tmp_path):
        """Stop during phase 1 must end the run before media extraction."""
        processor, _ = self._build(test_config, mock_services, tmp_path)
        cancel_event = threading.Event()

        word = _make_word("食べる")

        def _parse_then_cancel(sub_file, _offset=None):
            cancel_event.set()  # user pressed Stop All mid-parse
            return [word]

        mock_services["subtitle_parser"].parse_subtitle_file.side_effect = _parse_then_cancel

        result = self._run(processor, tmp_path, cancel_event)

        assert any("cancel" in e.lower() for e in result.errors)
        assert result.cards_created == 0
        mock_services["media_extractor"].extract_media_batch.assert_not_called()
        mock_services["anki_service"].create_cards_batch.assert_not_called()

    def test_cancel_event_during_filter_skips_curation_dialog(self, test_config, mock_services, tmp_path):
        """Stop during phase 2 must not invoke the curation callback afterwards."""
        processor, _ = self._build(test_config, mock_services, tmp_path)
        cancel_event = threading.Event()

        word = _make_word("食べる")

        def _filter_then_cancel(all_words, existing):
            cancel_event.set()  # Stop lands while filtering, before curation
            return [word]

        mock_services["word_filter"].filter_unknown.side_effect = _filter_then_cancel
        curation = MagicMock(name="curation_callback")

        result = self._run(processor, tmp_path, cancel_event, curation_callback=curation)

        curation.assert_not_called()
        assert any("cancel" in e.lower() for e in result.errors)
        mock_services["media_extractor"].extract_media_batch.assert_not_called()

    def test_cancel_event_during_definitions_stops_next_request_and_card_creation(
        self,
        test_config,
        mock_services,
        tmp_path,
    ):
        """Stop during phase 4 must reach DefinitionService's request loop."""
        config = replace(test_config, bypass_optional_filters=True)
        processor, _ = self._build(config, mock_services, tmp_path)
        cancel_event = threading.Event()
        words = [_make_word("食べる"), _make_word("走る", start_time=5.0)]
        provider_calls: list[str] = []

        def lookup(word: str) -> None:
            provider_calls.append(word)
            cancel_event.set()
            return None

        provider = SimpleNamespace(
            name="Legacy",
            load=lambda: None,
            is_available=lambda: True,
            lookup=lookup,
        )
        processor.definition_service = DefinitionService(config, providers=[provider])
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [
            (words[0], _make_media("taberu")),
            (words[1], _make_media("hashiru")),
        ]

        result = self._run(processor, tmp_path, cancel_event)

        assert provider_calls == ["食べる"]
        assert any("cancel" in e.lower() for e in result.errors)
        assert result.cards_created == 0
        mock_services["anki_service"].create_cards_batch.assert_not_called()

    def test_cancel_event_drives_media_extractor_cancelled_check(self, test_config, mock_services, tmp_path):
        """The cancelled_check handed to extract_media_batch must reflect cancel_event live."""
        processor, _ = self._build(test_config, mock_services, tmp_path)
        cancel_event = threading.Event()
        observed: dict[str, bool] = {}

        def _extract(video, words, cb, cancelled_check=None, temp_folder=None, **kwargs):
            observed["before"] = cancelled_check()
            cancel_event.set()  # Stop lands mid-extraction (the long ffmpeg loop)
            observed["after"] = cancelled_check()
            return []

        mock_services["media_extractor"].extract_media_batch.side_effect = _extract

        self._run(processor, tmp_path, cancel_event)

        assert observed == {"before": False, "after": True}

    def test_cancel_event_set_during_fetch_skips_mining(self, test_config, mock_services, tmp_path):
        """A cancel that lands as the fetch completes must not start the pipeline."""
        processor, mock_fetcher = self._build(test_config, mock_services, tmp_path)
        cancel_event = threading.Event()

        fetched = mock_fetcher.fetch_video.return_value

        def _fetch_then_cancel(*args, **kwargs):
            cancel_event.set()  # cancel arrives right as yt-dlp finishes
            return fetched

        mock_fetcher.fetch_video.side_effect = _fetch_then_cancel

        result = self._run(processor, tmp_path, cancel_event)

        assert any("cancel" in e.lower() for e in result.errors)
        mock_services["subtitle_parser"].parse_subtitle_file.assert_not_called()

    def test_cancelled_run_does_not_poison_next_run(self, test_config, mock_services, tmp_path):
        """Per-run reset: the bridge from run 1's cancel_event must not leak into run 2.

        YouTubeTab reuses ONE EpisodeProcessor across runs and _cancelled is only
        reset in __init__ — a sticky flag (or a leaked event reference) set on
        run 1 would cancel every later run.
        """
        processor, _ = self._build(test_config, mock_services, tmp_path)

        run1_event = threading.Event()

        word = _make_word("食べる")

        def _parse_then_cancel(sub_file, _offset=None):
            run1_event.set()
            return [word]

        mock_services["subtitle_parser"].parse_subtitle_file.side_effect = _parse_then_cancel
        result1 = self._run(processor, tmp_path, run1_event)
        assert any("cancel" in e.lower() for e in result1.errors)

        # Run 2: same processor, fresh event; run 1's event stays set.
        mock_services["subtitle_parser"].parse_subtitle_file.side_effect = None
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        result2 = self._run(processor, tmp_path, threading.Event())

        assert processor.cancelled is False
        assert result2.cards_created == 1
        assert not result2.errors


def _make_line_lemmas(text="新しい単語", lemmas=("新しい",), start=1.0, end=3.0):
    return LineLemmas(
        line_text=text,
        lemmas=frozenset(lemmas),
        start_time=start,
        end_time=end,
        duration=end - start,
    )


def test_i_plus_one_cannot_change_unknown_noun_front_to_known_sibling(test_config):
    config = replace(test_config, use_i_plus_one_filter=True)
    processor = EpisodeProcessor.__new__(EpisodeProcessor)
    processor.config = config
    processor.presenter = MagicMock()
    processor.frequency_service = None
    processor.known_word_db = None
    processor.anki_service = MagicMock()
    processor.anki_service.get_existing_vocabulary.return_value = {"取引"}
    processor.word_filter = WordFilterService(config)
    processor.word_list_service = None
    processor.wordset_service = None
    processor.stats_service = None
    processor.definition_service = MagicMock()
    processor.definition_service.has_offline_definitions.side_effect = lambda terms: dict.fromkeys(terms, True)
    processor.definition_service.offline_term_identities.return_value = {}

    def _noun(surface: str, start_time: float) -> TokenizedWord:
        return TokenizedWord(
            surface=surface,
            lemma="取り引き",
            reading="トリヒキ",
            expression_reading="とりひき",
            sentence=f"{surface}する。",
            start_time=start_time,
            end_time=start_time + 1.0,
            duration=1.0,
            pos="名詞",
        )

    lines = [
        LineLemmas(
            "取引する。",
            frozenset({"取り引き"}),
            0.0,
            1.0,
            1.0,
            lemma_spans=(("取り引き", "取引", 0, 2, 2),),
        ),
        LineLemmas(
            "取り引きする。",
            frozenset({"取り引き"}),
            2.0,
            3.0,
            1.0,
            lemma_spans=(("取り引き", "取り引き", 0, 4, 4),),
        ),
    ]
    ctx = _EpisodeContext(0.0, "", "", "e", "s", "")

    result = processor._phase2_filter(ctx, [_noun("取引", 0.0), _noun("取り引き", 2.0)], lines, None)

    assert [word.mined_form for word in result] == ["取り引き"]


class TestIPlusOneFilter:
    """Tests for the use_i_plus_one_filter wiring in EpisodeProcessor."""

    @pytest.fixture
    def mock_services(self, mock_services):
        mock_services["word_filter"].filter_i_plus_one.side_effect = (
            lambda words, idx, all_unknown_lemmas=None, all_unknown_fronts=None, max_unknown=1: words
        )
        return mock_services

    def _config_with_flag(self, test_config, *, flag: bool, dedup: bool = True):
        return replace(
            test_config,
            use_i_plus_one_filter=flag,
            deduplicate_sentences=dedup,
        )

    def _wire_happy_pipeline(self, mock_services, word, media):
        """Set up media/definitions/cards so the pipeline reaches the end."""
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. def"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

    def test_calls_parse_with_index_when_flag_on(self, test_config, mock_services, tmp_path):
        """Flag on routes Phase 1 through parse_subtitle_file_with_index."""
        config = self._config_with_flag(test_config, flag=True)
        word = _make_word("食べる")
        line = _make_line_lemmas(lemmas=("食べる",))

        mock_services["subtitle_parser"].parse_subtitle_file_with_index.return_value = (
            [word],
            [line],
        )
        self._wire_happy_pipeline(mock_services, word, _make_media())

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # The offset is a per-call argument now; every non-batch caller passes
        # None and the parser falls back to its own config value.
        mock_services["subtitle_parser"].parse_subtitle_file_with_index.assert_called_once_with(
            tmp_path / "s.ass", None
        )
        mock_services["subtitle_parser"].parse_subtitle_file.assert_not_called()

    def test_calls_legacy_parse_when_flag_off(self, test_config, mock_services, tmp_path):
        """Flag off, with no other sentence picker on, preserves the legacy parse_subtitle_file call.

        One card per sentence reads the line index too since F-06, so it is off
        here (``_config_with_flag`` turns it on by default).
        """
        config = self._config_with_flag(test_config, flag=False, dedup=False)
        word = _make_word("食べる")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        self._wire_happy_pipeline(mock_services, word, _make_media())

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["subtitle_parser"].parse_subtitle_file.assert_called_once_with(tmp_path / "s.ass", None)
        mock_services["subtitle_parser"].parse_subtitle_file_with_index.assert_not_called()

    def test_skips_dedup_when_flag_on(self, test_config, mock_services, tmp_path):
        """With flag on, dedup is bypassed even if deduplicate_sentences=True."""
        config = self._config_with_flag(test_config, flag=True, dedup=True)
        word = _make_word("食べる")
        line = _make_line_lemmas(lemmas=("食べる",))

        mock_services["subtitle_parser"].parse_subtitle_file_with_index.return_value = (
            [word],
            [line],
        )
        self._wire_happy_pipeline(mock_services, word, _make_media())

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].deduplicate_by_sentence.assert_not_called()
        mock_services["word_filter"].filter_i_plus_one.assert_called_once()
        # Filter receives the unknown words, the line_index from the parser,
        # and the full unknown-lemma snapshot (Issue #74).
        call_args = mock_services["word_filter"].filter_i_plus_one.call_args
        assert call_args[0][0] == [word]
        assert call_args[0][1] == [line]
        assert call_args.kwargs["all_unknown_lemmas"] == {"食べる"}

    def test_i_plus_one_sees_lemmas_dropped_by_frequency_filter(self, test_config, mock_services, tmp_path):
        """Issue #74: the all_unknown_lemmas snapshot is taken BEFORE the
        frequency filter, so an unknown word outside max_frequency_rank stays
        visible to the i+1 check even though it is no longer mineable."""
        config = self._config_with_flag(test_config, flag=True)
        config = replace(config, max_frequency_rank=100)
        common = _make_word("食べる")
        rare = _make_word("拝謁", start_time=5.0)
        line = _make_line_lemmas(lemmas=("食べる",))

        mock_services["subtitle_parser"].parse_subtitle_file_with_index.return_value = (
            [common, rare],
            [line],
        )
        self._wire_happy_pipeline(mock_services, common, _make_media())
        mock_services["word_filter"].filter_unknown.return_value = [common, rare]
        # Frequency filter drops the rare word before i+1 runs.
        mock_services["word_filter"].filter_by_frequency.return_value = [common]

        # The frequency cutoff is now gated on a loaded frequency_service (a
        # cutoff with no source is skipped entirely). Inject one so the mocked
        # filter_by_frequency stays reachable; lookup_all_many must return
        # per-pair (name, rank, display) 3-tuples because the rank loop unpacks them.
        mock_frequency = MagicMock()
        mock_frequency.is_available.return_value = True
        mock_frequency.lookup_all_many.side_effect = lambda pairs: [[("Src", 1, None)] for _ in pairs]

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            frequency_service=mock_frequency,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        call_args = mock_services["word_filter"].filter_i_plus_one.call_args
        assert call_args[0][0] == [common]
        assert call_args.kwargs["all_unknown_lemmas"] == {"食べる", "拝謁"}

    def test_runs_dedup_when_flag_off(self, test_config, mock_services, tmp_path):
        """With flag off, dedup runs and filter_i_plus_one does not."""
        config = self._config_with_flag(test_config, flag=False, dedup=True)
        word = _make_word("食べる")

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        # One card per sentence builds the line index since F-06; this file has none.
        mock_services["subtitle_parser"].parse_subtitle_file_with_index.side_effect = lambda f, offset=None: (
            [word],
            [],
        )
        self._wire_happy_pipeline(mock_services, word, _make_media())

        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].deduplicate_by_sentence.assert_called_once()
        mock_services["word_filter"].filter_i_plus_one.assert_not_called()

    def test_presenter_message_when_filter_runs(self, test_config, mock_services, tmp_path):
        """Filter run emits 'i+1 filter: kept N/M words (P%)' via show_info."""
        config = self._config_with_flag(test_config, flag=True)
        word1 = _make_word("食べる")
        word2 = _make_word("走る", start_time=5.0)
        line1 = _make_line_lemmas(text="食べる", lemmas=("食べる",))
        line2 = _make_line_lemmas(text="走る", lemmas=("走る", "速い"), start=5.0, end=7.0)

        mock_services["subtitle_parser"].parse_subtitle_file_with_index.return_value = (
            [word1, word2],
            [line1, line2],
        )
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word1, word2]
        # Pretend i+1 keeps only word1.
        mock_services["word_filter"].filter_i_plus_one.side_effect = (
            lambda words, idx, all_unknown_lemmas=None, all_unknown_fronts=None, max_unknown=1: [word1]
        )
        mock_services["media_extractor"].extract_media_batch.return_value = [(word1, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. def"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        spy_presenter = MagicMock(spec=NullPresenter())

        processor = build_processor(
            config=config,
            presenter=spy_presenter,
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        pattern = re.compile(r"i\+1 filter: kept \d+/\d+ words \(\d+%\)")
        matched = [
            call.args[0]
            for call in spy_presenter.show_info.call_args_list
            if call.args and isinstance(call.args[0], str) and pattern.search(call.args[0])
        ]
        assert (
            matched
        ), f"Expected an i+1 filter show_info message; got: {[c.args for c in spy_presenter.show_info.call_args_list]}"
        # Specifically: kept 1/2 (50%).
        assert "kept 1/2 words (50%)" in matched[0]

    def test_bypass_optional_filters_skips_i_plus_one(self, test_config, mock_services, tmp_path):
        """bypass_optional_filters=True skips i+1 even when its flag is on."""
        config = replace(test_config, use_i_plus_one_filter=True, bypass_optional_filters=True)
        word = _make_word("食べる")
        line = _make_line_lemmas(lemmas=("食べる",))

        mock_services["subtitle_parser"].parse_subtitle_file_with_index.return_value = ([word], [line])
        self._wire_happy_pipeline(mock_services, word, _make_media())

        processor = build_processor(config=config, presenter=NullPresenter(), **mock_services)
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].filter_i_plus_one.assert_not_called()


class TestGlossaryFetch:
    """Tests for optional multi-dict glossary fetch in process_episode."""

    def _seed_happy_path(self, mock_services, tmp_path):
        words = [_make_word("食べる")]
        media = _make_media("taberu")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [(words[0], media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]
        return tmp_path / "v.mkv", tmp_path / "s.ass"

    def test_glossary_fetched_when_field_mapped(self, test_config, mock_services, tmp_path):
        cfg = replace(test_config, anki_fields={**test_config.anki_fields, "glossary": "Glossary"})
        processor = build_processor(config=cfg, **mock_services)
        video, sub = self._seed_happy_path(mock_services, tmp_path)

        glossary_html = '<div class="yomitan-glossary"><ol data-count="1"><li data-dictionary="X">X def</li></ol></div>'
        mock_services["definition_service"].get_glossaries_batch.return_value = [glossary_html]
        mock_services["definition_service"].css_entries.return_value = [
            ("x-id", "X", '.yomitan-glossary [data-dictionary="X"]{color:red}')
        ]

        processor.process_episode(video, sub)

        mock_services["definition_service"].get_glossaries_batch.assert_called_once()
        # entries read once per episode, not per card
        mock_services["definition_service"].css_entries.assert_called_once()
        call_args = mock_services["anki_service"].create_cards_batch.call_args
        card_data = call_args[0][0]
        assert len(card_data) == 1
        payload = card_data[0]
        assert payload.extra_fields is not None
        field = payload.extra_fields["glossary"]
        # Self-contained: the glossary HTML leads verbatim and its own TRAILING
        # <style> block (base glossary.css + scoped dict CSS) follows — trailing
        # placement survives the DOMParser→body.innerHTML round-trips of JS note
        # types; a leading block would be head-hoisted and dropped.
        assert field.startswith(glossary_html)
        assert field.endswith("</style>")
        assert '[data-dictionary="X"]{color:red}' in field  # scoped dict CSS embedded
        assert "ol[data-count]" in field  # base sheet embedded
        # The definition field is plain text here (no miner markup), so it gets
        # no block — attach_card_style_block leaves it byte-identical.
        assert payload.definition == "1. to eat"

    def test_style_block_base_follows_each_card(self, test_config, mock_services, tmp_path):
        # The <style> base is picked PER CARD — a card whose glossary carries an
        # image embeds the images region, a plain card gets the smaller core —
        # while dictionary CSS is collected once.
        cfg = replace(test_config, anki_fields={**test_config.anki_fields, "glossary": "Glossary"})
        processor = build_processor(config=cfg, **mock_services)
        video, sub = self._seed_happy_path(mock_services, tmp_path)

        words = [_make_word("食べる"), _make_word("飲む")]
        media = _make_media("taberu")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [(words[0], media), (words[1], media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat", "1. to drink"]
        plain = '<div class="yomitan-glossary"><ol data-count="1"><li data-dictionary="X">plain</li></ol></div>'
        with_image = (
            '<div class="yomitan-glossary"><ol data-count="1">'
            '<li data-dictionary="X"><img class="gloss-image" src="p.svg"></li></ol></div>'
        )
        mock_services["definition_service"].get_glossaries_batch.return_value = [plain, with_image]
        mock_services["definition_service"].css_entries.return_value = []

        processor.process_episode(video, sub)

        # dict CSS still read once per episode
        mock_services["definition_service"].css_entries.assert_called_once()
        card_data = mock_services["anki_service"].create_cards_batch.call_args[0][0]
        assert len(card_data) == 2
        head_plain = card_data[0].extra_fields["glossary"].split("<style>")[1]
        head_image = card_data[1].extra_fields["glossary"].split("<style>")[1]
        assert "gloss-image" not in head_plain  # no image, no images region
        assert "gloss-image" in head_image  # …but embedded where the field has one
        assert len(head_plain) < len(head_image)

    def test_glossary_miss_does_not_retry_unsafe_lemma(self, test_config, mock_services, tmp_path):
        cfg = replace(test_config, anki_fields={**test_config.anki_fields, "glossary": "Glossary"})
        processor = build_processor(config=cfg, **mock_services)

        word = _make_word(lemma="遣る")
        word.orth_base = "殺る"
        word.lemma_reading = "やる"
        word.expression_reading = "やる"
        media = _make_media("yaru")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to do someone in"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        mock_services["definition_service"].get_glossaries_batch.return_value = [None]
        mock_services["definition_service"].css_entries.return_value = []

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["definition_service"].get_glossaries_batch.assert_called_once()
        glossary_call = mock_services["definition_service"].get_glossaries_batch.call_args
        # The ladder gets no alternate: a different-kanji lemma may be another homograph.
        assert glossary_call.args == ([("殺る", "やる")], None, {"殺る": ("", None)})
        assert glossary_call.kwargs["is_cancelled"]() is False
        payload = mock_services["anki_service"].create_cards_batch.call_args[0][0][0]
        assert "glossary" not in (payload.extra_fields or {})

    def test_glossary_miss_no_retry_for_non_variant(self, test_config, mock_services, tmp_path):
        """A miss on a word whose mined_form == lemma retries nothing — there is
        no second spelling to try."""
        cfg = replace(test_config, anki_fields={**test_config.anki_fields, "glossary": "Glossary"})
        processor = build_processor(config=cfg, **mock_services)
        video, sub = self._seed_happy_path(mock_services, tmp_path)
        mock_services["definition_service"].get_glossaries_batch.return_value = [None]
        mock_services["definition_service"].css_entries.return_value = []

        processor.process_episode(video, sub)

        mock_services["definition_service"].get_glossaries_batch.assert_called_once()

    def test_glossary_skipped_when_field_unmapped(self, test_config, mock_services, tmp_path):
        # Default test_config has anki_fields["glossary"] == "" but definition
        # mapped, so the style block is still built (it rides the definition
        # field).
        processor = build_processor(config=test_config, **mock_services)
        video, sub = self._seed_happy_path(mock_services, tmp_path)
        mock_services["definition_service"].css_entries.return_value = []

        processor.process_episode(video, sub)

        mock_services["definition_service"].get_glossaries_batch.assert_not_called()
        call_args = mock_services["anki_service"].create_cards_batch.call_args
        card_data = call_args[0][0]
        payload = card_data[0]
        # extra_fields may be None or a dict — but must NOT contain glossary.
        if payload.extra_fields is not None:
            assert "glossary" not in payload.extra_fields

    def test_style_block_trails_definition_when_glossary_unmapped(self, test_config, mock_services, tmp_path):
        # Default config maps definition but not glossary: the DEFINITION field
        # must carry its own TRAILING <style> block (base glossary.css + scoped
        # dict CSS) so default-config cards are self-contained — exactly once,
        # with the original definition leading verbatim (never a leading block:
        # DOMParser head-hoists it, see card_style_block module docstring).
        processor = build_processor(config=test_config, **mock_services)
        video, sub = self._seed_happy_path(mock_services, tmp_path)

        definition_html = (
            '<div class="yomitan-glossary"><ol data-count="1"><li data-dictionary="X">1. to eat</li></ol></div>'
        )
        mock_services["definition_service"].get_definitions_batch.return_value = [definition_html]
        mock_services["definition_service"].css_entries.return_value = [
            ("x-id", "X", '.yomitan-glossary [data-dictionary="X"]{color:red}')
        ]

        processor.process_episode(video, sub)

        # entries read once per episode, not per card
        mock_services["definition_service"].css_entries.assert_called_once()
        card_data = mock_services["anki_service"].create_cards_batch.call_args[0][0]
        assert len(card_data) == 1
        definition = card_data[0].definition
        assert definition.startswith(definition_html)  # original definition leads verbatim
        assert definition.endswith("</style>")
        assert definition.count("<style>") == 1  # exactly once
        assert "ol[data-count]" in definition  # base sheet embedded
        assert '[data-dictionary="X"]{color:red}' in definition  # scoped dict CSS embedded

    def test_rtl_profile_block_ends_with_the_rtl_rule(self, test_config, mock_services, tmp_path):
        # S21: the processor passes its profile's direction to the one attach
        # seam, so an rtl language's definition block carries the example rule.
        from anki_miner.languages.registry import get_profile
        from anki_miner.services.dictionary.card_style_block import RTL_GLOSSARY_CSS

        processor = build_processor(config=test_config, **mock_services)
        ja = get_profile("ja")
        processor.profile = replace(ja, content_style=replace(ja.content_style, direction="rtl"))
        video, sub = self._seed_happy_path(mock_services, tmp_path)
        definition_html = (
            '<div class="yomitan-glossary"><ol data-count="1"><li data-dictionary="X">1. to eat</li></ol></div>'
        )
        mock_services["definition_service"].get_definitions_batch.return_value = [definition_html]
        mock_services["definition_service"].css_entries.return_value = []

        processor.process_episode(video, sub)

        definition = mock_services["anki_service"].create_cards_batch.call_args[0][0][0].definition
        assert definition.startswith(definition_html)
        assert definition.endswith("\n" + RTL_GLOSSARY_CSS + "</style>")
        assert definition.count("<style>") == 1

    def test_ltr_profile_block_has_no_rtl_rule(self, test_config, mock_services, tmp_path):
        from anki_miner.services.dictionary.card_style_block import RTL_GLOSSARY_CSS

        processor = build_processor(config=test_config, **mock_services)
        video, sub = self._seed_happy_path(mock_services, tmp_path)
        mock_services["definition_service"].get_definitions_batch.return_value = [
            '<div class="yomitan-glossary"><ol data-count="1"><li data-dictionary="X">1. to eat</li></ol></div>'
        ]
        mock_services["definition_service"].css_entries.return_value = []

        processor.process_episode(video, sub)

        definition = mock_services["anki_service"].create_cards_batch.call_args[0][0][0].definition
        assert definition.endswith("</style>")
        assert RTL_GLOSSARY_CSS not in definition

    def test_both_mapped_fields_each_self_contained(self, test_config, mock_services, tmp_path):
        # Kiku-class regression (per-field delivery): with BOTH definition and
        # glossary mapped, EACH field carries its own trailing block — JS note
        # types render fields in isolation, so a block in one field never styles
        # the other. The old single-carrier model shipped the definition naked.
        cfg = replace(test_config, anki_fields={**test_config.anki_fields, "glossary": "Glossary"})
        processor = build_processor(config=cfg, **mock_services)
        video, sub = self._seed_happy_path(mock_services, tmp_path)

        definition_html = (
            '<div class="yomitan-glossary"><ol data-count="1"><li data-dictionary="X">X def</li></ol></div>'
        )
        glossary_html = (
            '<div class="yomitan-glossary"><ol data-count="1"><li data-dictionary="X">X def</li></ol></div>'
            '<div class="yomitan-glossary"><ol data-count="1"><li data-dictionary="Y">Y def</li></ol></div>'
        )
        mock_services["definition_service"].get_definitions_batch.return_value = [definition_html]
        mock_services["definition_service"].get_glossaries_batch.return_value = [glossary_html]
        mock_services["definition_service"].css_entries.return_value = [
            ("x-id", "X", '.yomitan-glossary [data-dictionary="X"]{color:red}'),
            ("y-id", "Y", '.yomitan-glossary [data-dictionary="Y"]{color:blue}'),
        ]

        processor.process_episode(video, sub)

        payload = mock_services["anki_service"].create_cards_batch.call_args[0][0][0]
        definition = payload.definition
        glossary = payload.extra_fields["glossary"]
        for field in (definition, glossary):
            assert field.count("<style>") == 1
            assert field.endswith("</style>")
            assert not field.startswith("<style>")
        # Per-field dict-CSS filter: the definition field carries only dict X
        # (the one present in it); the glossary field carries both.
        assert '[data-dictionary="X"]{color:red}' in definition
        assert '[data-dictionary="Y"]{color:blue}' not in definition
        assert '[data-dictionary="X"]{color:red}' in glossary
        assert '[data-dictionary="Y"]{color:blue}' in glossary


class TestAudioTrackOverrideForwarding:
    """Verify process_episode forwards audio_track_override to extract_media_batch."""

    @pytest.fixture
    def processor(self, test_config, mock_services):
        return build_processor(
            config=test_config,
            **mock_services,
            presenter=NullPresenter(),
        )

    def test_audio_track_override_forwarded_to_extract_media_batch(self, processor, mock_services, tmp_path):
        """process_episode must pass audio_track_override to extract_media_batch."""
        word = _make_word()
        media = _make_media()

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        video = tmp_path / "ep01.mkv"
        sub = tmp_path / "ep01.ass"

        processor.process_episode(video, sub, audio_track_override=3)

        call_kwargs = mock_services["media_extractor"].extract_media_batch.call_args[1]
        assert call_kwargs.get("audio_track_override") == 3

    def test_audio_track_override_none_by_default(self, processor, mock_services, tmp_path):
        """process_episode must default audio_track_override to None."""
        word = _make_word()
        media = _make_media()

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        video = tmp_path / "ep01.mkv"
        sub = tmp_path / "ep01.ass"

        processor.process_episode(video, sub)

        call_kwargs = mock_services["media_extractor"].extract_media_batch.call_args[1]
        assert call_kwargs.get("audio_track_override") is None

    def test_process_episode_invalidates_audio_stream_cache(self, processor, mock_services, tmp_path):
        """process_episode must invalidate the per-file audio stream cache at run start.

        Prevents cross-run staleness: if the user replaces a video file on
        disk between runs, the resolver must re-probe rather than match
        against stale ffprobe output cached from the previous run.
        """
        word = _make_word()
        media = _make_media()

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        video = tmp_path / "ep01.mkv"
        sub = tmp_path / "ep01.ass"

        processor.process_episode(video, sub)

        mock_services["media_extractor"].invalidate_audio_stream_cache.assert_called_once_with(video)


class TestFormatTimestamp:
    """Tests for the _format_timestamp module helper (Issue #69)."""

    @pytest.mark.parametrize(
        "seconds,expected",
        [
            (0, "00:00:00"),
            (59, "00:00:59"),
            (3661, "01:01:01"),
            (-5, "00:00:00"),
            (62.9, "00:01:02"),
        ],
    )
    def test_format(self, seconds, expected):
        from anki_miner.orchestration.episode_processor import _format_timestamp

        assert _format_timestamp(seconds) == expected


class TestSourceField:
    """Tests for the card "source" extra field (Issue #69)."""

    @pytest.fixture
    def processor(self, test_config, mock_services):
        return build_processor(
            config=test_config,
            presenter=NullPresenter(),
            **mock_services,
        )

    def _wire_single_word(self, mock_services, word, media):
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

    def test_default_source_label_from_video_path(self, processor, mock_services, tmp_path):
        """Without an override, source_label is '<folder> — <stem>' plus timestamp."""
        word = _make_word("食べる", start_time=62.0)
        media = _make_media()
        self._wire_single_word(mock_services, word, media)

        folder = tmp_path / "My Show"
        folder.mkdir()
        video = folder / "Episode 01.mkv"
        sub = folder / "Episode 01.ass"

        processor.process_episode(video, sub)

        card_data = mock_services["anki_service"].create_cards_batch.call_args[0][0]
        assert card_data[0].extra_fields["source"] == "My Show — Episode 01 @ 00:01:02"

    def test_source_label_override_wins(self, processor, mock_services, tmp_path):
        """source_label_override replaces the derived '<folder> — <stem>' origin."""
        word = _make_word("食べる", start_time=3661.0)
        media = _make_media()
        self._wire_single_word(mock_services, word, media)

        processor.process_episode(
            tmp_path / "ep01.mkv",
            tmp_path / "ep01.ass",
            source_label_override="A Cool Video Title",
        )

        card_data = mock_services["anki_service"].create_cards_batch.call_args[0][0]
        assert card_data[0].extra_fields["source"] == "A Cool Video Title @ 01:01:01"


class TestPreflightCardTarget:
    """Tests for Issue #52: pre-flight Anki target check before the mining pipeline."""

    @pytest.fixture
    def mock_services(self, mock_services):
        mock_services["anki_service"] = MagicMock(spec=AnkiService)
        return mock_services

    @pytest.fixture
    def processor(self, test_config, mock_services):
        return build_processor(
            config=test_config,
            presenter=NullPresenter(),
            **mock_services,
        )

    def test_setup_error_propagates_and_aborts_pipeline(self, processor, mock_services, tmp_path):
        """SetupError from verify_card_target raises out of process_episode; Phase 1 never starts."""
        mock_services["anki_service"].verify_card_target.side_effect = SetupError("bad note type")
        mock_services["definition_service"].has_usable_offline_provider.return_value = False

        with patch.object(processor, "_allocate_run_temp_folder") as mock_alloc:
            with pytest.raises(SetupError, match="bad note type"):
                processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")
            mock_alloc.assert_not_called()

        mock_services["subtitle_parser"].parse_subtitle_file.assert_not_called()
        mock_services["media_extractor"].extract_media_batch.assert_not_called()
        mock_services["anki_service"].create_cards_batch.assert_not_called()
        mock_services["definition_service"].has_usable_offline_provider.assert_not_called()

    def test_anki_connection_error_propagates(self, processor, mock_services, tmp_path):
        """AnkiConnectionError from verify_card_target raises out of process_episode."""
        mock_services["anki_service"].verify_card_target.side_effect = AnkiConnectionError("unreachable")

        with pytest.raises(AnkiConnectionError):
            processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["subtitle_parser"].parse_subtitle_file.assert_not_called()

    def test_preflight_card_target_os_error_yields_structured_failure(self, processor, mock_services, tmp_path):
        """Task 15 / SM7: a non-AnkiMinerException from verify_card_target (OSError)
        must not escape process_episode raw — it converts to a structured
        ProcessingResult failure, unlike SetupError/AnkiConnectionError above,
        which are pinned to keep propagating raw."""
        mock_services["anki_service"].verify_card_target.side_effect = OSError("disk full")

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.success is False
        assert result.cards_created == 0
        assert any("disk full" in e for e in result.errors)
        mock_services["subtitle_parser"].parse_subtitle_file.assert_not_called()

    def test_allocate_temp_folder_os_error_yields_structured_failure(self, processor, mock_services, tmp_path):
        """Task 15 / SM7: mkdtemp failure inside _allocate_run_temp_folder also
        converts to a structured ProcessingResult instead of a raw escape. The
        folder is made when phase 3 needs it, so the run gets that far first."""
        word = _make_word("食べる")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]

        with patch.object(processor, "_allocate_run_temp_folder", side_effect=OSError("no space left on device")):
            result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.success is False
        assert result.cards_created == 0
        assert any("no space left on device" in e for e in result.errors)
        mock_services["media_extractor"].extract_media_batch.assert_not_called()

    def test_preflight_called_before_subtitle_parsing(self, test_config, mock_services, tmp_path):
        """verify_card_target is called exactly once and before parse_subtitle_file."""
        word = _make_word("食べる")
        media = _make_media()

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        parent = MagicMock()
        parent.attach_mock(mock_services["anki_service"], "anki_service")
        parent.attach_mock(mock_services["subtitle_parser"], "subtitle_parser")

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            **mock_services,
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        call_names = [c[0] for c in parent.mock_calls]
        assert "anki_service.verify_card_target" in call_names
        assert "subtitle_parser.parse_subtitle_file" in call_names
        preflight_idx = call_names.index("anki_service.verify_card_target")
        parse_idx = call_names.index("subtitle_parser.parse_subtitle_file")
        assert preflight_idx < parse_idx

        mock_services["anki_service"].verify_card_target.assert_called_once()

    def test_missing_offline_provider_raises_after_card_target_before_parsing(
        self, test_config, mock_services, tmp_path
    ):
        mock_services["definition_service"].has_usable_offline_provider.return_value = False
        parent = MagicMock()
        parent.attach_mock(mock_services["anki_service"], "anki_service")
        parent.attach_mock(mock_services["definition_service"], "definition_service")
        parent.attach_mock(mock_services["subtitle_parser"], "subtitle_parser")
        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            **mock_services,
        )

        with pytest.raises(SetupError) as exc_info:
            processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        message = str(exc_info.value)
        assert "Tools → Download Recommended Resources" in message
        assert "Settings → Dictionaries" in message
        call_names = [call[0] for call in parent.mock_calls]
        assert call_names.index("anki_service.verify_card_target") < call_names.index(
            "definition_service.has_usable_offline_provider"
        )
        assert "subtitle_parser.parse_subtitle_file" not in call_names

    def test_valid_offline_provider_with_zero_new_words_remains_success(self, test_config, mock_services, tmp_path):
        mock_services["definition_service"].has_usable_offline_provider.return_value = True
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = []
        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.success is True
        assert result.cards_created == 0
        assert result.errors == []
        mock_services["definition_service"].has_usable_offline_provider.assert_called_once_with()

    def test_bypass_optional_filters_does_not_require_offline_provider(self, test_config, mock_services, tmp_path):
        config = replace(test_config, bypass_optional_filters=True)
        mock_services["definition_service"].has_usable_offline_provider.return_value = False
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = []
        processor = build_processor(
            config=config,
            presenter=NullPresenter(),
            **mock_services,
        )

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.success is True
        mock_services["definition_service"].has_usable_offline_provider.assert_not_called()

    def test_bypass_run_keeping_the_dictionary_gates_requires_offline_provider(
        self, test_config, mock_services, tmp_path
    ):
        """R2 (audit L5-007): Deck Builder refuses to start without an offline dictionary."""
        config = replace(test_config, bypass_optional_filters=True)
        mock_services["definition_service"].has_usable_offline_provider.return_value = False
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = []
        processor = build_processor(config=config, presenter=NullPresenter(), **mock_services)
        processor.bypass_skips_dictionary_gates = False

        with pytest.raises(SetupError):
            processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["definition_service"].has_usable_offline_provider.assert_called_once_with()

    def test_run_waits_for_a_syncing_anki_then_mines(self, test_config, mock_services, tmp_path):
        anki = mock_services["anki_service"]
        anki.verify_card_target.side_effect = [AnkiBusyError("busy"), None]
        anki.wait_until_free.side_effect = lambda limit_s, cancelled, on_wait: on_wait()
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = []
        presenter = MagicMock()
        processor = build_processor(config=test_config, presenter=presenter, **mock_services)

        assert processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass").success is True
        presenter.show_info.assert_any_call("Waiting for Anki to finish syncing…")

    @pytest.mark.parametrize("youtube", [False, True])
    def test_cancel_during_the_sync_wait_is_a_cancelled_run(self, youtube, test_config, mock_services, tmp_path):
        anki = mock_services["anki_service"]
        anki.verify_card_target.side_effect = AnkiBusyError("busy")
        cancel = threading.Event()
        anki.wait_until_free.side_effect = lambda *_args, **_kwargs: cancel.set()
        fetcher = MagicMock()
        processor = self._make_youtube_processor(test_config, mock_services, fetcher)

        if youtube:
            result = processor.process_youtube_url(
                url="https://youtu.be/abc",
                video_id="abc",
                workspace=tmp_path,
                sub_mode="manual_only",
                cancel_event=cancel,
            )
        else:
            result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", cancel_event=cancel)

        assert result.errors == [CANCELLED_ERROR]
        fetcher.fetch_video.assert_not_called()
        mock_services["subtitle_parser"].parse_subtitle_file.assert_not_called()

    def test_anki_still_syncing_at_the_limit_fails_with_the_busy_message(self, processor, mock_services, tmp_path):
        mock_services["anki_service"].verify_card_target.side_effect = AnkiBusyError("busy")
        mock_services["anki_service"].wait_until_free.side_effect = AnkiBusyError("still busy")

        with pytest.raises(AnkiBusyError, match="still busy"):
            processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

    @pytest.mark.parametrize("youtube", [False, True])
    def test_missing_ffmpeg_stops_the_run_before_any_work(self, youtube, test_config, mock_services, tmp_path):
        mock_services["media_extractor"].ffmpeg_available.return_value = False
        fetcher = MagicMock()
        processor = self._make_youtube_processor(test_config, mock_services, fetcher)

        with pytest.raises(SetupError, match="ffmpeg was not found"):
            if youtube:
                processor.process_youtube_url(
                    url="https://youtu.be/abc",
                    video_id="abc",
                    workspace=tmp_path,
                    sub_mode="manual_only",
                    cancel_event=threading.Event(),
                )
            else:
                processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        fetcher.fetch_video.assert_not_called()
        mock_services["subtitle_parser"].parse_subtitle_file.assert_not_called()

    @pytest.mark.parametrize("unchecked", ["no media fields", "api"])
    def test_a_run_that_cuts_nothing_ignores_missing_ffmpeg(self, unchecked, test_config, mock_services, tmp_path):
        mock_services["media_extractor"].ffmpeg_available.return_value = False
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = []
        config = test_config
        if unchecked == "no media fields":
            fields = {**test_config.anki_fields, "picture": "", "audio": ""}
            config = replace(test_config, anki_fields=fields)
        processor = build_processor(config=config, presenter=NullPresenter(), **mock_services)
        processor.preflight_ffmpeg = unchecked != "api"

        assert processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass").success is True

    def test_reading_run_ignores_missing_ffmpeg(self, test_config, mock_services):
        mock_services["media_extractor"].ffmpeg_available.return_value = False
        mock_services["subtitle_parser"].parse_text_units.return_value = ([], {}, {})
        processor = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        assert (
            processor.process_reading(
                ReadingDocument(title="Book", kind="book", series="Books", episode="Book")
            ).success
            is True
        )

    # --- process_youtube_url pre-flight tests ---

    def _make_youtube_processor(self, test_config, mock_services, mock_fetcher):
        return build_processor(
            config=test_config,
            presenter=NullPresenter(),
            youtube_fetcher=mock_fetcher,
            **mock_services,
        )

    def test_youtube_setup_error_aborts_before_fetch(self, test_config, mock_services, tmp_path):
        """SetupError raised before fetch_video is called for YouTube URLs."""
        mock_services["anki_service"].verify_card_target.side_effect = SetupError("bad note type")
        mock_fetcher = MagicMock()

        processor = self._make_youtube_processor(test_config, mock_services, mock_fetcher)

        with pytest.raises(SetupError, match="bad note type"):
            processor.process_youtube_url(
                url="https://youtu.be/abc",
                video_id="abc",
                workspace=tmp_path,
                sub_mode="manual_only",
                cancel_event=threading.Event(),
            )

        mock_fetcher.fetch_video.assert_not_called()

    def test_youtube_anki_connection_error_aborts_before_fetch(self, test_config, mock_services, tmp_path):
        """AnkiConnectionError from verify_card_target propagates before fetch_video is called."""
        mock_services["anki_service"].verify_card_target.side_effect = AnkiConnectionError("unreachable")
        mock_fetcher = MagicMock()

        processor = self._make_youtube_processor(test_config, mock_services, mock_fetcher)

        with pytest.raises(AnkiConnectionError):
            processor.process_youtube_url(
                url="https://youtu.be/abc",
                video_id="abc",
                workspace=tmp_path,
                sub_mode="manual_only",
                cancel_event=threading.Event(),
            )

        mock_fetcher.fetch_video.assert_not_called()

    def test_youtube_preflight_resets_prior_write_state(self, test_config, mock_services, tmp_path):
        observed_states = []
        mock_services["anki_service"].anki_write_state = AnkiWriteState.NOTE_WRITE_CONFIRMED

        def _fail_preflight():
            observed_states.append(mock_services["anki_service"].anki_write_state)
            raise AnkiConnectionError("unreachable")

        mock_services["anki_service"].verify_card_target.side_effect = _fail_preflight
        mock_fetcher = MagicMock()
        processor = self._make_youtube_processor(test_config, mock_services, mock_fetcher)

        with pytest.raises(AnkiConnectionError):
            processor.process_youtube_url(
                url="https://youtu.be/abc",
                video_id="abc",
                workspace=tmp_path,
                sub_mode="manual_only",
                cancel_event=threading.Event(),
            )

        assert observed_states == [AnkiWriteState.NO_NOTE_WRITE]
        mock_fetcher.fetch_video.assert_not_called()

    def test_no_usable_dictionary_aborts_before_youtube_fetch(self, test_config, mock_services, tmp_path):
        config = replace(test_config, dictionary_chain=())
        mock_services["definition_service"].has_usable_offline_provider.return_value = False
        mock_fetcher = MagicMock()
        processor = self._make_youtube_processor(config, mock_services, mock_fetcher)

        with pytest.raises(SetupError) as exc_info:
            processor.process_youtube_url(
                url="https://youtu.be/abc",
                video_id="abc",
                workspace=tmp_path,
                sub_mode="manual_only",
                cancel_event=threading.Event(),
            )

        assert "Settings → Dictionaries" in str(exc_info.value)
        mock_fetcher.fetch_video.assert_not_called()

    def test_youtube_preflight_called_before_fetch(self, test_config, mock_services, tmp_path):
        """verify_card_target is called before fetch_video in process_youtube_url."""
        video_file = tmp_path / "abc.mp4"
        subtitle_file = tmp_path / "abc.ja.srt"
        video_file.touch()
        subtitle_file.touch()

        word = _make_word("食べる")
        media = _make_media()
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. def"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        mock_fetcher = MagicMock()
        mock_fetcher.fetch_video.return_value = FetchedMedia(
            video_file=video_file,
            subtitle_file=subtitle_file,
            sub_source="manual",
        )

        parent = MagicMock()
        parent.attach_mock(mock_services["anki_service"], "anki_service")
        parent.attach_mock(mock_fetcher, "fetcher")

        processor = self._make_youtube_processor(test_config, mock_services, mock_fetcher)

        processor.process_youtube_url(
            url="https://youtu.be/abc",
            video_id="abc",
            workspace=tmp_path,
            sub_mode="manual_only",
            cancel_event=threading.Event(),
        )

        call_names = [c[0] for c in parent.mock_calls]
        assert "anki_service.verify_card_target" in call_names
        assert "fetcher.fetch_video" in call_names
        preflight_idx = call_names.index("anki_service.verify_card_target")
        fetch_idx = call_names.index("fetcher.fetch_video")
        assert preflight_idx < fetch_idx


class TestDictionaryResourceFacade:
    """Dictionary-resource facade (T-60): GUI callers stay out of definition_service internals."""

    @pytest.fixture
    def processor(self, test_config):
        return build_processor(
            config=test_config,
            presenter=NullPresenter(),
        )

    def test_release_dictionary_resources_closes_definition_service(self, processor):
        processor.release_dictionary_resources()
        processor.definition_service.close.assert_called_once_with()

    def test_release_dictionary_resources_idempotent(self, processor):
        processor.release_dictionary_resources()
        processor.release_dictionary_resources()
        assert processor.definition_service.close.call_count == 2

    def test_release_dictionary_resources_closes_frequency_service(self, test_config):
        freq = MagicMock()
        proc = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            frequency_service=freq,
        )
        proc.release_dictionary_resources()
        freq.close.assert_called_once_with()

    def test_release_dictionary_resources_no_frequency_service_is_safe(self, processor):
        # frequency_service defaults to None; releasing must not raise.
        processor.release_dictionary_resources()
        processor.definition_service.close.assert_called_once_with()

    def test_offline_lookup_fn_is_definition_service_offline_lookup(self, processor):
        assert processor.offline_lookup_fn is processor.definition_service.lookup_all_offline

    def test_release_dictionary_resources_closes_audio_fetcher(self, test_config):
        """PB3: the persistent audio-pack handle must drop before Settings ->
        Audio panel's pack-removal rmtree runs, same as the dict sqlite handles."""
        fetcher = MagicMock()
        proc = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            expression_audio_fetcher=fetcher,
        )
        proc.release_dictionary_resources()
        fetcher.close.assert_called_once_with()


class TestProcessorClose:
    """close() releases all per-run resources (Windows back-to-back-mining freeze)."""

    def _make(self, test_config, audio_fetcher=None, frequency_service=None):
        return build_processor(
            config=test_config,
            presenter=NullPresenter(),
            expression_audio_fetcher=audio_fetcher,
            frequency_service=frequency_service,
        )

    def test_close_closes_definition_service(self, test_config):
        proc = self._make(test_config)
        proc.close()
        proc.definition_service.close.assert_called_once_with()

    def test_close_closes_frequency_service(self, test_config):
        freq = MagicMock()
        proc = self._make(test_config, frequency_service=freq)
        proc.close()
        freq.close.assert_called_once_with()

    def test_close_with_no_frequency_service_is_safe(self, test_config):
        proc = self._make(test_config, frequency_service=None)
        proc.close()  # must not raise
        proc.definition_service.close.assert_called_once_with()

    def test_close_closes_audio_fetcher(self, test_config):
        fetcher = MagicMock()
        proc = self._make(test_config, audio_fetcher=fetcher)
        proc.close()
        proc.definition_service.close.assert_called_once_with()
        fetcher.close.assert_called_once_with()

    def test_close_closes_sentence_audio_fetcher(self, test_config):
        """Papago's requests.Session must join the close() fan-out."""
        fetcher = MagicMock()
        proc = self._make(test_config)
        proc.sentence_audio_fetcher = fetcher
        proc.close()
        fetcher.close.assert_called_once_with()

    def test_close_with_no_audio_fetcher_is_safe(self, test_config):
        proc = self._make(test_config, audio_fetcher=None)
        proc.close()  # must not raise
        proc.definition_service.close.assert_called_once_with()

    def test_close_tolerates_audio_fetcher_without_close(self, test_config):
        class _NoClose:
            def fetch(self, *a, **k):
                return None

        proc = self._make(test_config, audio_fetcher=_NoClose())
        proc.close()  # must not raise
        proc.definition_service.close.assert_called_once_with()

    def test_close_suppresses_audio_fetcher_close_exception(self, test_config):
        fetcher = MagicMock()
        fetcher.close.side_effect = RuntimeError("boom")
        proc = self._make(test_config, audio_fetcher=fetcher)
        proc.close()  # must not raise
        proc.definition_service.close.assert_called_once_with()


class TestPhase2FilterOrdering:
    """Pin the order of the Phase-2 optional filters.

    The i+1 filter MUST run before the sentence-length filter: ``filter_i_plus_one``
    swaps each word's example sentence (and duration) to its chosen i+1 line, so a
    length cap applied before the swap would be silently bypassed by the swap
    target (documented invariant near episode_processor.py). The script-type
    filter runs before i+1. These use ``attach_mock`` + ``mock_calls`` so a future
    reorder trips the test.
    """

    @pytest.fixture
    def mock_services(self, mock_services):
        word_filter = mock_services["word_filter"]
        # All Phase-2 filters pass through so each one actually fires and the
        # pipeline reaches the next; signatures differ (positional vs kwargs).
        word_filter.filter_i_plus_one.side_effect = (
            lambda words, idx, all_unknown_lemmas=None, all_unknown_fronts=None, max_unknown=1: words
        )
        word_filter.filter_by_sentence_length.side_effect = lambda words, **kw: words
        word_filter.filter_by_script_type.side_effect = lambda words, **kw: words
        return mock_services

    def _wire_pipeline_with_index(self, mock_services, word, line, media):
        mock_services["subtitle_parser"].parse_subtitle_file_with_index.return_value = ([word], [line])
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. def"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

    def test_i_plus_one_runs_before_sentence_length(self, test_config, mock_services, tmp_path):
        config = replace(
            test_config,
            use_i_plus_one_filter=True,
            max_sentence_chars=40,
        )
        word = _make_word("食べる")
        line = _make_line_lemmas(lemmas=("食べる",))
        self._wire_pipeline_with_index(mock_services, word, line, _make_media())

        parent = MagicMock()
        parent.attach_mock(mock_services["word_filter"], "word_filter")

        processor = build_processor(config=config, presenter=NullPresenter(), **mock_services)
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        call_names = [c[0] for c in parent.mock_calls]
        assert "word_filter.filter_i_plus_one" in call_names
        assert "word_filter.filter_by_sentence_length" in call_names
        assert call_names.index("word_filter.filter_i_plus_one") < call_names.index(
            "word_filter.filter_by_sentence_length"
        )

    def test_script_type_runs_before_i_plus_one(self, test_config, mock_services, tmp_path):
        config = replace(
            test_config,
            use_i_plus_one_filter=True,
            exclude_hiragana_only_words=True,
        )
        word = _make_word("食べる")
        line = _make_line_lemmas(lemmas=("食べる",))
        self._wire_pipeline_with_index(mock_services, word, line, _make_media())

        parent = MagicMock()
        parent.attach_mock(mock_services["word_filter"], "word_filter")

        processor = build_processor(config=config, presenter=NullPresenter(), **mock_services)
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        call_names = [c[0] for c in parent.mock_calls]
        assert "word_filter.filter_by_script_type" in call_names
        assert "word_filter.filter_i_plus_one" in call_names
        assert call_names.index("word_filter.filter_by_script_type") < call_names.index("word_filter.filter_i_plus_one")

    def test_script_type_filter_wiring(self, test_config, mock_services, tmp_path):
        """filter_by_script_type is called with the configured exclude flags and
        its output drives the rest of the pipeline."""
        config = replace(
            test_config,
            exclude_hiragana_only_words=True,
            exclude_katakana_only_words=True,
        )
        word1 = _make_word("食べる")
        word2 = _make_word("ラーメン", pos="名詞", start_time=5.0)
        media = _make_media()

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1, word2]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word1, word2]
        # script-type filter drops the katakana-only word2 (override the
        # fixture's pass-through side_effect so return_value takes effect).
        mock_services["word_filter"].filter_by_script_type.side_effect = None
        mock_services["word_filter"].filter_by_script_type.return_value = [word1]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word1, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(config=config, presenter=NullPresenter(), **mock_services)
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].filter_by_script_type.assert_called_once_with(
            [word1, word2],
            exclude_hiragana_only=True,
            exclude_katakana_only=True,
        )
        # Only word1 (survivor) reached media extraction.
        assert mock_services["media_extractor"].extract_media_batch.call_args[0][1] == [word1]

    def test_script_type_filter_summary_names_the_profile_kinds(self, test_config, mock_services, tmp_path):
        """A ko run names ko's own option (hangul-only), not ja's kana kinds."""
        config = replace(test_config, language="ko", exclude_hiragana_only_words=True)
        word1 = _make_word("먹다")
        word2 = _make_word("사과", pos="名詞", start_time=5.0)
        media = _make_media()

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word1, word2]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word1, word2]
        mock_services["word_filter"].filter_by_script_type.side_effect = None
        mock_services["word_filter"].filter_by_script_type.return_value = [word1]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word1, media)]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        presenter = MagicMock()
        processor = build_processor(config=config, presenter=presenter, **mock_services)
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        infos = [str(c.args[0]) for c in presenter.show_info.call_args_list]
        assert "Script-type filter: removed 1 hangul-only words" in infos

    def test_script_type_filter_bypassed_by_optional_filters_flag(self, test_config, mock_services, tmp_path):
        """bypass_optional_filters=True must skip the script-type filter."""
        config = replace(
            test_config,
            exclude_hiragana_only_words=True,
            bypass_optional_filters=True,
        )
        word = _make_word("食べる")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(config=config, presenter=NullPresenter(), **mock_services)
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].filter_by_script_type.assert_not_called()

    def test_sentence_length_filter_bypassed_by_optional_filters_flag(self, test_config, mock_services, tmp_path):
        """bypass_optional_filters=True must skip the sentence-length filter too."""
        config = replace(
            test_config,
            max_sentence_chars=40,
            bypass_optional_filters=True,
        )
        word = _make_word("食べる")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(config=config, presenter=NullPresenter(), **mock_services)
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].filter_by_sentence_length.assert_not_called()

    def test_sentence_length_filter_off_when_both_caps_are_zero(self, test_config, mock_services, tmp_path):
        """No master toggle: caps (0, 0) is off, exactly like the old toggle-off state."""
        config = replace(test_config, max_sentence_duration_seconds=0.0, max_sentence_chars=0)
        word = _make_word("食べる")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(config=config, presenter=NullPresenter(), **mock_services)
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].filter_by_sentence_length.assert_not_called()

    def test_sentence_length_filter_on_when_one_cap_is_set(self, test_config, mock_services, tmp_path):
        """No master toggle: caps (30, 0) alone turns the filter on."""
        config = replace(test_config, max_sentence_duration_seconds=30.0, max_sentence_chars=0)
        word = _make_word("食べる")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(config=config, presenter=NullPresenter(), **mock_services)
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].filter_by_sentence_length.assert_called_once_with(
            [word], max_duration=30.0, max_chars=0
        )


class TestActiveFilterNames:
    """``_active_filter_names`` names the sentence-length filter by the same
    no-master-toggle rule as the filter itself: caps (0, 0) is off, any
    non-zero cap is on."""

    def test_no_sentence_length_name_when_both_caps_are_zero(self, test_config):
        config = replace(test_config, max_sentence_duration_seconds=0.0, max_sentence_chars=0)
        processor = build_processor(config=config)

        assert "sentence-length" not in processor._active_filter_names()

    def test_sentence_length_name_present_when_duration_cap_is_set(self, test_config):
        config = replace(test_config, max_sentence_duration_seconds=30.0, max_sentence_chars=0)
        processor = build_processor(config=config)

        assert "sentence-length" in processor._active_filter_names()

    def test_sentence_length_name_present_when_chars_cap_is_set(self, test_config):
        config = replace(test_config, max_sentence_duration_seconds=0.0, max_sentence_chars=80)
        processor = build_processor(config=config)

        assert "sentence-length" in processor._active_filter_names()

    def test_a_bypass_run_still_names_the_known_words_db(self, test_config):
        """P3 (audit L2-006/L5-011): bypass skips the optional filters, not known words,
        so a Deck Builder run that skips known words names that filter too."""
        config = replace(test_config, bypass_optional_filters=True, use_known_words_db=True)
        processor = build_processor(config=config)

        assert processor._active_filter_names() == ["known-db", "bypass"]

    def test_include_known_words_does_not_name_the_known_words_db(self, test_config):
        """include_known_words skips known-words subtraction entirely (_phase2_known_words),
        so the receipt must not claim the known-words DB filtered this run."""
        config = replace(test_config, include_known_words=True, use_known_words_db=True)
        processor = build_processor(config=config)

        assert "known-db" not in processor._active_filter_names()

    @pytest.mark.parametrize("max_unknown", [1, 2, 3])
    def test_the_sentence_rule_is_named_with_its_cap(self, test_config, max_unknown):
        """Issue #156: the receipt says which i+N the run used."""
        config = replace(test_config, use_i_plus_one_filter=True, sentence_rule_max_unknown=max_unknown)
        processor = build_processor(config=config)

        assert f"i+{max_unknown}" in processor._active_filter_names()


# ---------------------------------------------------------------------------
# OVH-023 / OVH-038 — guard record_difficulty against locked stats.db
# ---------------------------------------------------------------------------


class TestRecordDifficultyGuard:
    """A locked stats.db during terminal commit must not abort process_episode (OVH-023/038)."""

    def _make_stats_service(self, tmp_path):
        from anki_miner.services.stats_service import StatsService

        svc = StatsService(tmp_path / "stats.db")
        svc.load()
        return svc

    def test_locked_stats_db_does_not_abort_run(self, test_config, mock_services, tmp_path):
        """record_difficulty raising OperationalError must be caught during commit;
        process_episode still returns a valid result instead of raising."""
        import sqlite3

        stats = self._make_stats_service(tmp_path)
        word = _make_word("食べる")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            stats_service=stats,
            **mock_services,
        )

        with patch.object(
            stats,
            "record_difficulty",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        # The run must succeed — cards were created despite the locked stats.db.
        assert result.cards_created == 1
        assert result.success is True

    def test_non_operational_sqlite_error_also_caught(self, test_config, mock_services, tmp_path):
        """A non-OperationalError sqlite failure (e.g. DatabaseError) must also be
        caught, not just OperationalError, so a corrupt/disk-IO stats.db can't turn
        a successful run into an apparent failure (F11)."""
        import sqlite3

        stats = self._make_stats_service(tmp_path)
        word = _make_word("食べる")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            stats_service=stats,
            **mock_services,
        )

        with patch.object(
            stats,
            "record_difficulty",
            side_effect=sqlite3.DatabaseError("database disk image is malformed"),
        ):
            result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.cards_created == 1
        assert result.success is True

    def test_difficulty_recorded_when_db_available(self, test_config, mock_services, tmp_path):
        """Sanity: record_difficulty is called when the stats service is healthy."""
        stats = self._make_stats_service(tmp_path)
        word = _make_word("食べる")
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            stats_service=stats,
            **mock_services,
        )

        with patch.object(stats, "record_difficulty", wraps=stats.record_difficulty) as spy:
            processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        spy.assert_called_once()


# ---------------------------------------------------------------------------
# OVH-030 — mined_forms populated on ProcessingResult
# ---------------------------------------------------------------------------


class TestMinedFormsOnResult:
    """ProcessingResult.mined_forms is populated on a successful run (OVH-030)."""

    def test_mined_forms_empty_without_known_word_insert_receipt(self, test_config, mock_services, tmp_path):
        """No known-word DB insert means there are no rows Undo may remove."""
        # Verb: mined_form == lemma; noun: mined_form == surface.
        verb = TokenizedWord(
            surface="食べた",
            lemma="食べる",
            reading="タベル",
            sentence="食べた",
            start_time=1.0,
            end_time=3.0,
            duration=2.0,
            pos="動詞",
        )
        noun = TokenizedWord(
            surface="猫",
            lemma="猫",
            reading="ネコ",
            sentence="猫だ",
            start_time=4.0,
            end_time=6.0,
            duration=2.0,
            pos="名詞",
        )

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [verb, noun]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [verb, noun]
        mock_services["media_extractor"].extract_media_batch.return_value = [
            (verb, _make_media("taberu")),
            (noun, _make_media("neko")),
        ]
        mock_services["definition_service"].get_definitions_batch.return_value = [
            "1. to eat",
            "1. cat",
        ]
        mock_services["anki_service"].create_cards_batch.return_value = [1, 2]

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            **mock_services,
        )
        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.cards_created == 2
        assert result.mined_forms == []

    def test_mined_forms_empty_when_no_cards_created(self, test_config, mock_services, tmp_path):
        """mined_forms must be empty when no words are found."""
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = []

        processor = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            **mock_services,
        )
        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.mined_forms == []

    def test_mined_forms_excludes_prior_session_mined_rows(self, test_config, mock_services, tmp_path):
        """Undo set excludes a 'mined' row a prior session created and this run
        merely re-encountered — only THIS session's new rows are revertable."""
        prior = _make_word("食べる")  # verb → mined_form == lemma 食べる
        fresh = _make_word("猫", surface="猫", pos="名詞", start_time=4.0)  # noun → mined_form == surface 猫

        mock_known_db = MagicMock()
        mock_known_db.is_available.return_value = True
        mock_known_db.get_known_words.return_value = set()
        mock_known_db.sync_with_anki.return_value = (0, 0)
        mock_known_db.add_words_with_receipt.return_value = {"猫"}

        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [prior, fresh]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [prior, fresh]
        mock_services["media_extractor"].extract_media_batch.return_value = [
            (prior, _make_media("taberu")),
            (fresh, _make_media("neko")),
        ]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat", "1. cat"]

        def _create_batch(card_data, progress_callback=None):
            mock_services["anki_service"].last_created_mined_forms = ["食べる", "猫"]
            return [1, 2]

        mock_services["anki_service"].create_cards_batch.side_effect = _create_batch

        processor = build_processor(
            config=replace(test_config, use_known_words_db=True),
            presenter=NullPresenter(),
            known_word_db=mock_known_db,
            **mock_services,
        )
        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.cards_created == 2
        # Both were mined, but 食べる predates this session → only 猫 is revertable.
        assert result.mined_forms == ["猫"]
        # The full set is still recorded in the DB.
        mock_known_db.add_words_with_receipt.assert_called_once_with({"食べる", "猫"}, source="mined")

    def test_undo_defaults_empty_and_uses_only_new_forms(self, test_config, mock_services, tmp_path):
        """Undo receipt is exact on success and empty when the DB insert fails."""
        prior = _make_word("食べる")
        fresh = _make_word("猫", surface="猫", pos="名詞", start_time=4.0)
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [prior, fresh]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [prior, fresh]
        mock_services["media_extractor"].extract_media_batch.return_value = [
            (prior, _make_media("taberu")),
            (fresh, _make_media("neko")),
        ]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat", "1. cat"]

        def _create_batch(card_data, progress_callback=None):
            mock_services["anki_service"].last_created_mined_forms = ["食べる", "猫"]
            return [1, 2]

        mock_services["anki_service"].create_cards_batch.side_effect = _create_batch

        mock_known_db = MagicMock()
        mock_known_db.is_available.return_value = True
        mock_known_db.get_known_words.return_value = set()
        mock_known_db.get_words_by_source.return_value = set()
        mock_known_db.sync_with_anki.return_value = (0, 0)
        mock_known_db.add_words_with_receipt.return_value = {"猫"}
        processor = build_processor(
            config=replace(test_config, use_known_words_db=True),
            presenter=NullPresenter(),
            known_word_db=mock_known_db,
            **mock_services,
        )

        inserted = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")
        assert inserted.mined_forms == ["猫"]

        mock_known_db.add_words_with_receipt.side_effect = sqlite3.OperationalError("database is locked")
        locked = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")
        assert locked.cards_created == 2
        assert locked.mined_forms == []


def test_definition_filter_precedes_sentence_dedup(test_config):
    config = replace(
        test_config,
        include_known_words=True,
        deduplicate_sentences=True,
    )
    definition_service = MagicMock()
    definition_service.has_offline_definitions.return_value = {
        "学校": False,
        "猫": True,
    }
    definition_service.offline_term_identities.return_value = {}
    processor = build_processor(
        config=config,
        word_filter=WordFilterService(config),
        definition_service=definition_service,
    )
    sentence = "学校で猫を見る。"
    school = _make_word("学校", surface="学校", pos="名詞")
    cat = _make_word("猫", surface="猫", pos="名詞", start_time=5.0)
    school.sentence = sentence
    cat.sentence = sentence
    ctx = _EpisodeContext(0.0, "", "", "episode", "series", "")

    result = processor._phase2_filter(ctx, [school, cat], None, None)

    assert [word.mined_form for word in result] == ["猫"]


def test_a_cancelled_run_keeps_its_comprehension(test_config, mock_services, tmp_path):
    """View details aggregates comprehension from each item's own share (audit L2-004),
    so a run cancelled in the curator must carry phase 2's figure, not 0."""
    known, new = _make_word("猫"), _make_word("犬", 5.0)
    mock_services["subtitle_parser"].parse_subtitle_file_with_index.side_effect = lambda f, offset=None: (
        [known, new],
        [],
    )
    mock_services["anki_service"].get_existing_vocabulary.return_value = {"猫"}
    mock_services["definition_service"].has_offline_definitions.side_effect = lambda terms: dict.fromkeys(terms, True)
    mock_services["definition_service"].offline_term_identities.return_value = {}
    services = {**mock_services, "word_filter": WordFilterService(test_config)}
    processor = build_processor(config=test_config, presenter=NullPresenter(), **services)

    result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=lambda words: None)

    assert result.errors == [CANCELLED_ERROR]
    assert result.comprehension_percentage == 50.0


class TestOfflineDefinitionPreFilter:
    """Pre-curator offline definition filter — words with no offline definition
    are dropped before the curation dialog (and batch) sees them."""

    def _build(self, config, mock_services):
        return build_processor(
            config=config,
            **mock_services,
            presenter=NullPresenter(),
        )

    def _prime(self, mock_services, words):
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["subtitle_parser"].parse_subtitle_file_with_index.side_effect = lambda f, offset=None: (
            mock_services["subtitle_parser"].parse_subtitle_file.return_value,
            [],
        )
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = list(words)

    def test_no_definition_words_dropped_before_curation(self, test_config, mock_services, tmp_path):
        keep, drop = _make_word("食べる"), _make_word("走る", 5.0)
        self._prime(mock_services, [keep, drop])
        mock_services["definition_service"].has_offline_definitions.return_value = {
            "食べる": True,
            "走る": False,
        }
        mock_services["media_extractor"].extract_media_batch.return_value = [(keep, _make_media("k"))]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

        captured: dict = {}

        def cb(words):
            captured["lemmas"] = [w.lemma for w in words]
            return words

        proc = self._build(test_config, mock_services)
        proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass", curation_callback=cb)

        assert captured["lemmas"] == ["食べる"]

    def test_rejects_are_recorded_for_the_run(self, test_config, mock_services, tmp_path):
        keep, drop = _make_word("食べる"), _make_word("走る", 5.0)
        self._prime(mock_services, [keep, drop])
        mock_services["definition_service"].has_offline_definitions.return_value = {"食べる": True, "走る": False}
        proc = self._build(test_config, mock_services)
        proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass", curation_callback=lambda words: None)
        assert proc.last_definition_rejects == [drop]
        mock_services["definition_service"].has_offline_definitions.return_value = {"食べる": True, "走る": True}
        proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass", curation_callback=lambda words: None)
        assert proc.last_definition_rejects == []  # replaced per run, never accumulated

    def test_words_with_definition_retained(self, test_config, mock_services, tmp_path):
        w1, w2 = _make_word("食べる"), _make_word("走る", 5.0)
        self._prime(mock_services, [w1, w2])
        mock_services["definition_service"].has_offline_definitions.return_value = {
            "食べる": True,
            "走る": True,
        }

        captured: dict = {}

        def cb(words):
            captured["lemmas"] = [w.lemma for w in words]
            return None  # cancel after curation; we only assert the input

        proc = self._build(test_config, mock_services)
        proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass", curation_callback=cb)

        assert captured["lemmas"] == ["食べる", "走る"]

    def test_filter_skipped_when_bypass_optional_filters(self, test_config, mock_services, tmp_path):
        """The golden contract's bypass path: phase 5 stays the skip point."""
        config = replace(test_config, bypass_optional_filters=True)
        w1, w2 = _make_word("食べる"), _make_word("走る", 5.0)
        self._prime(mock_services, [w1, w2])

        captured: dict = {}

        def cb(words):
            captured["lemmas"] = [w.lemma for w in words]
            return None

        proc = self._build(config, mock_services)
        proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass", curation_callback=cb)

        mock_services["definition_service"].has_offline_definitions.assert_not_called()
        assert captured["lemmas"] == ["食べる", "走る"]

    def test_filter_runs_on_a_bypass_run_that_keeps_the_dictionary_gates(self, test_config, mock_services, tmp_path):
        """R2 (audit L5-007): Deck Builder bypasses the optional filters but keeps this
        integrity gate, so its preview and curator count only cardable words."""
        config = replace(test_config, bypass_optional_filters=True)
        w1, w2 = _make_word("食べる"), _make_word("走る", 5.0)
        self._prime(mock_services, [w1, w2])
        mock_services["definition_service"].has_offline_definitions.side_effect = None
        mock_services["definition_service"].has_offline_definitions.return_value = {"食べる": True, "走る": False}

        captured: dict = {}

        def cb(words):
            captured["lemmas"] = [w.lemma for w in words]
            return None

        proc = self._build(config, mock_services)
        proc.bypass_skips_dictionary_gates = False
        proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass", curation_callback=cb)

        assert captured["lemmas"] == ["食べる"]

    def test_probe_uses_safe_alternate_and_deinflection_terms(self, test_config, mock_services, tmp_path):
        deinflection_hit = _make_word("返る")
        deinflection_hit.orth_base = "帰れる"
        safe_lemma_hit = _make_word("表わす", start_time=5.0)
        safe_lemma_hit.orth_base = "表せる"
        both_miss = _make_word("走る", start_time=9.0)
        self._prime(mock_services, [deinflection_hit, safe_lemma_hit, both_miss])
        defs = {"帰れる": False, "返る": True, "表せる": False, "表わす": True, "走る": False}
        mock_services["definition_service"].has_offline_definitions.side_effect = lambda terms: {
            t: defs.get(t, False) for t in terms
        }
        mock_services["definition_service"].offline_deinflection_terms_exist.side_effect = lambda candidates: {
            term for term, _conditions in candidates if term == "帰る"
        }

        captured: dict = {}

        def cb(words):
            captured["mined_forms"] = [w.mined_form for w in words]
            return None

        proc = self._build(test_config, mock_services)
        proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass", curation_callback=cb)

        probe_args = mock_services["definition_service"].has_offline_definitions.call_args[0][0]
        assert set(probe_args) == {"帰れる", "表せる", "表わす", "走る"}
        deinflection_args = mock_services["definition_service"].offline_deinflection_terms_exist.call_args.args[0]
        assert any(term == "帰る" for term, _conditions in deinflection_args)
        assert all(term != "返る" for term, _conditions in deinflection_args)
        assert captured["mined_forms"] == ["帰れる", "表せる"]

    def test_unsafe_lemma_definition_does_not_make_word_viable(self, test_config, mock_services, tmp_path):
        word = _make_word("返る")
        word.orth_base = "帰れる"
        self._prime(mock_services, [word])
        mock_services["definition_service"].has_offline_definitions.side_effect = lambda terms: {
            term: term == "返る" for term in terms
        }
        mock_services["definition_service"].offline_deinflection_terms_exist.return_value = set()

        proc = self._build(test_config, mock_services)
        result = proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass")

        assert result.new_words_found == 0
        mock_services["media_extractor"].extract_media_batch.assert_not_called()

    def test_none_definition_probes_degrade_to_misses(self, test_config, mock_services, tmp_path):
        word = _make_word("返る")
        word.orth_base = "帰れる"
        self._prime(mock_services, [word])
        mock_services["definition_service"].has_offline_definitions.return_value = None
        mock_services["definition_service"].offline_deinflection_terms_exist.return_value = None

        proc = self._build(test_config, mock_services)
        result = proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass")

        assert result.errors == []
        assert result.new_words_found == 0
        mock_services["media_extractor"].extract_media_batch.assert_not_called()


class TestWithinRunDuplicateCollapse:
    """Words colliding on mined_form within one run are collapsed before the
    curator, so it never offers a word Anki will silently skip as a duplicate."""

    def _build(self, config, mock_services):
        return build_processor(
            config=config,
            **mock_services,
            presenter=NullPresenter(),
        )

    def _prime(self, mock_services, words):
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["subtitle_parser"].parse_subtitle_file_with_index.side_effect = lambda f, offset=None: (
            mock_services["subtitle_parser"].parse_subtitle_file.return_value,
            [],
        )
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = list(words)
        # Every word survives the offline-definition pre-filter so the collapse
        # is the only thing acting on the list the curator receives.
        mock_services["definition_service"].has_offline_definitions.side_effect = lambda lemmas: dict.fromkeys(
            lemmas, True
        )
        mock_services["definition_service"].offline_term_identities.return_value = {}

    @staticmethod
    def _word(form: str, reading: str, start_time: float) -> TokenizedWord:
        word = _make_word(form, surface=form, start_time=start_time, pos="名詞")
        word.reading = reading
        word.expression_reading = reading
        return word

    def test_duplicate_mined_forms_collapsed_before_curation(self, test_config, mock_services, tmp_path):
        # Two verbs share lemma 食べる ⇒ identical mined_form (mined_form == lemma
        # for verbs). The curator must see exactly one.
        dup_a, dup_b = _make_word("食べる", start_time=1.0), _make_word("食べる", start_time=9.0)
        self._prime(mock_services, [dup_a, dup_b])

        captured: dict = {}

        def cb(words):
            captured["mined_forms"] = [w.mined_form for w in words]
            return None

        proc = self._build(test_config, mock_services)
        proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass", curation_callback=cb)

        assert captured["mined_forms"] == ["食べる"]

    def test_distinct_mined_forms_not_collapsed(self, test_config, mock_services, tmp_path):
        w1, w2 = _make_word("食べる"), _make_word("走る", start_time=5.0)
        self._prime(mock_services, [w1, w2])

        captured: dict = {}

        def cb(words):
            captured["mined_forms"] = [w.mined_form for w in words]
            return None

        proc = self._build(test_config, mock_services)
        proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass", curation_callback=cb)

        assert captured["mined_forms"] == ["食べる", "走る"]

    @pytest.mark.parametrize(
        ("first_form", "second_form", "reading", "sequence"),
        [
            ("よそ見", "余所見", "よそみ", 1544190),
            ("肉じゃが", "肉ジャガ", "にくじゃが", 1463530),
        ],
    )
    def test_shared_dictionary_identity_collapses_orthographic_alias(
        self,
        test_config,
        mock_services,
        tmp_path,
        first_form,
        second_form,
        reading,
        sequence,
    ):
        first = self._word(first_form, reading, 1.0)
        second = self._word(second_form, reading, 9.0)
        self._prime(mock_services, [first, second])
        identity = ("jmdict", sequence, reading)
        mock_services["definition_service"].offline_term_identities.return_value = {
            (first_form, reading): {identity},
            (second_form, reading): {identity},
        }
        captured: dict = {}

        def cb(words):
            captured["mined_forms"] = [w.mined_form for w in words]
            return None

        proc = self._build(test_config, mock_services)
        proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass", curation_callback=cb)

        assert captured["mined_forms"] == [first_form]

    def test_same_reading_different_sequences_are_preserved(self, test_config, mock_services, tmp_path):
        bridge = self._word("橋", "はし", 1.0)
        chopsticks = self._word("箸", "はし", 9.0)
        self._prime(mock_services, [bridge, chopsticks])
        mock_services["definition_service"].offline_term_identities.return_value = {
            ("橋", "はし"): {("jmdict", 1258040, "はし")},
            ("箸", "はし"): {("jmdict", 1496060, "はし")},
        }
        captured: dict = {}

        def cb(words):
            captured["mined_forms"] = [w.mined_form for w in words]
            return None

        proc = self._build(test_config, mock_services)
        proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass", curation_callback=cb)

        assert captured["mined_forms"] == ["橋", "箸"]

    def test_reading_only_match_without_exact_identity_is_preserved(self, test_config, mock_services, tmp_path):
        legitimate = self._word("出でる", "いでる", 1.0)
        reading_only_junk = self._word("いでる", "いでる", 9.0)
        self._prime(mock_services, [legitimate, reading_only_junk])
        mock_services["definition_service"].offline_term_identities.return_value = {
            ("出でる", "いでる"): {("jmdict", 2534980, "いでる")}
        }
        captured: dict = {}

        def cb(words):
            captured["mined_forms"] = [w.mined_form for w in words]
            return None

        proc = self._build(test_config, mock_services)
        proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass", curation_callback=cb)

        assert captured["mined_forms"] == ["出でる", "いでる"]

    def test_duplicates_preserved_when_allow_duplicate_cards(self, test_config, mock_services, tmp_path):
        # allow_duplicate_cards=True ⇒ Anki creates both, so showing both is
        # correct and the collapse must be skipped.
        config = replace(test_config, allow_duplicate_cards=True)
        dup_a, dup_b = _make_word("食べる", start_time=1.0), _make_word("食べる", start_time=9.0)
        self._prime(mock_services, [dup_a, dup_b])

        captured: dict = {}

        def cb(words):
            captured["mined_forms"] = [w.mined_form for w in words]
            return None

        proc = self._build(config, mock_services)
        proc.process_episode(tmp_path / "ep.mkv", tmp_path / "ep.ass", curation_callback=cb)

        assert captured["mined_forms"] == ["食べる", "食べる"]

    def test_collapses_words_that_share_the_languages_comparison_fold(self, test_config):
        """P4 (audit L3-001): de Essen and essen are one identity to known words, word lists,
        excluded decks and Anki's in-batch check (profile.dedup_fold), so the collapse keeps
        one, deterministically. spaCy languages carry no reading, so no dictionary identity."""
        from anki_miner.languages.registry import get_profile
        from anki_miner.orchestration.episode_processor import _Phase2Counts

        config = replace(test_config, language="de", allow_duplicate_cards=False)
        noun = TokenizedWord(
            surface="Essen", lemma="Essen", reading="", sentence="Das Essen ist kalt.",
            start_time=1.0, end_time=3.0, duration=2.0, pos="NOUN", mined_form_override="Essen",
        )  # fmt: skip
        verb = TokenizedWord(
            surface="essen", lemma="essen", reading="", sentence="Wir essen jetzt.",
            start_time=5.0, end_time=7.0, duration=2.0, pos="VERB", mined_form_override="essen",
        )  # fmt: skip
        definitions = MagicMock()
        definitions.offline_term_identities.return_value = {}
        processor = build_processor(config=config, definition_service=definitions, profile=get_profile("de"))

        result = processor._phase2_collapse_duplicates([noun, verb], _Phase2Counts())

        assert [w.mined_form for w in result] == ["Essen"]


class TestDictionaryStalenessGate:
    """4.0 backstop: process_episode refuses to start when an enabled indexed
    dict slot is schema-stale, rather than silently emitting zero cards."""

    def _make_meta(self, tmp_path):
        from anki_miner.services.dictionary.registry import DictMeta

        return DictMeta(
            dict_id="old-dict",
            source_name="Old Dict",
            format="yomitan",
            entry_count=0,
            schema_ok=False,
            db_path=tmp_path / "old-dict" / "index.sqlite",
        )

    def test_stale_enabled_slot_raises_actionable_error(self, test_config, tmp_path):
        registry = MagicMock()
        registry.stale_enabled.return_value = [self._make_meta(tmp_path)]
        proc = build_processor(config=test_config, dictionary_registry=registry)

        with pytest.raises(SetupError, match="Reimport All"):
            proc.process_episode(tmp_path / "ep01.mkv", tmp_path / "ep01.ass")
        # Aborted before any Anki work / parsing.
        proc.anki_service.verify_card_target.assert_not_called()
        proc.subtitle_parser.parse_subtitle_file.assert_not_called()

    def test_no_stale_slot_proceeds(self, test_config, tmp_path):
        registry = MagicMock()
        registry.stale_enabled.return_value = []
        proc = build_processor(config=test_config, dictionary_registry=registry)

        proc.subtitle_parser.parse_subtitle_file.return_value = []
        # No words → early return, but the point is it did NOT raise.
        result = proc.process_episode(tmp_path / "ep01.mkv", tmp_path / "ep01.ass")
        assert result is not None
        proc.subtitle_parser.parse_subtitle_file.assert_called_once()

    def test_no_registry_is_noop(self, test_config, tmp_path):
        proc = build_processor(config=test_config, dictionary_registry=None)
        proc.subtitle_parser.parse_subtitle_file.return_value = []
        proc.process_episode(tmp_path / "ep01.mkv", tmp_path / "ep01.ass")
        proc.subtitle_parser.parse_subtitle_file.assert_called_once()


class TestSharedLookupOwnership:
    """owns_lookup_services=False (worker-owned shared services): the processor
    must NOT close the injected definition/frequency handles — the sharing
    worker's finally owns that teardown (Issue #30 stays guaranteed there)."""

    def test_close_skips_shared_lookup_services(self, test_config):
        freq = MagicMock()
        fetcher = MagicMock()
        proc = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            frequency_service=freq,
            expression_audio_fetcher=fetcher,
            owns_lookup_services=False,
        )
        proc.close()
        proc.definition_service.close.assert_not_called()
        freq.close.assert_not_called()
        # Per-item resources still close unconditionally.
        fetcher.close.assert_called_once_with()

    def test_release_dictionary_resources_respects_ownership(self, test_config):
        freq = MagicMock()
        proc = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            frequency_service=freq,
            owns_lookup_services=False,
        )
        proc.release_dictionary_resources()
        proc.definition_service.close.assert_not_called()
        freq.close.assert_not_called()

    def test_release_dictionary_resources_closes_audio_fetcher_even_when_shared(self, test_config):
        """The audio fetcher is processor-owned even over a shared lookup bundle
        (SharedLookupServices holds no audio fetcher) — release_dictionary_resources
        must close it regardless of ownership, so pack-removal rmtree still works."""
        fetcher = MagicMock()
        proc = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            expression_audio_fetcher=fetcher,
            owns_lookup_services=False,
        )
        proc.release_dictionary_resources()
        fetcher.close.assert_called_once_with()
        proc.definition_service.close.assert_not_called()

    def test_default_ownership_still_closes(self, test_config):
        freq = MagicMock()
        proc = build_processor(
            config=test_config,
            presenter=NullPresenter(),
            frequency_service=freq,
        )
        proc.close()
        proc.definition_service.close.assert_called_once_with()
        freq.close.assert_called_once_with()


class TestPhaseTimingLogs:
    """Every pipeline phase logs one [timing] line to the module logger."""

    def test_phase_timings_logged(self, test_config, tmp_path, caplog):
        import logging

        word = _make_word("食べる")
        services = {
            "subtitle_parser": MagicMock(),
            "word_filter": MagicMock(),
            "media_extractor": MagicMock(),
            "definition_service": MagicMock(),
            "anki_service": MagicMock(),
        }
        services["word_filter"].deduplicate_by_sentence.side_effect = lambda words: words
        services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        services["anki_service"].get_existing_vocabulary.return_value = set()
        services["word_filter"].filter_unknown.return_value = [word]
        services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        services["anki_service"].create_cards_batch.return_value = [1]

        processor = build_processor(config=test_config, presenter=NullPresenter(), **services)
        with caplog.at_level(logging.INFO, logger="anki_miner.orchestration.episode_processor"):
            processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        timings = [r.getMessage() for r in caplog.records if "[timing]" in r.getMessage()]
        for phase in ("parse", "filter", "extract", "lookup", "cards"):
            matching = [t for t in timings if t.startswith(f"[timing] {phase}: ")]
            assert len(matching) == 1, (phase, timings)


class TestAnkiWriteProvenance:
    """D30: every returned result must say what the run can prove about Anki.

    ``_run_pipeline`` is the single funnel — success, early phase return,
    cancellation and failure all pass through it — so no result can escape
    carrying the constructor's fail-closed placeholder instead of the run's
    real answer.
    """

    @pytest.fixture
    def mock_services(self, mock_services):
        mock_services["anki_service"].last_created_note_ids = []
        return mock_services

    @pytest.fixture
    def processor(self, test_config, mock_services):
        return build_processor(config=test_config, **mock_services, presenter=NullPresenter())

    def _wire_full_run(self, mock_services):
        """Drive all five phases to completion with one mined word."""
        words = [_make_word("食べる")]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [(words[0], _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

    @staticmethod
    def _transient() -> AnkiConnectionError:
        """An AnkiConnectionError chained from a real connection drop."""
        try:
            try:
                raise requests.exceptions.ConnectionError("reset by peer")
            except requests.exceptions.ConnectionError as cause:
                raise AnkiConnectionError("Cannot connect to AnkiConnect. Is Anki running?") from cause
        except AnkiConnectionError as exc:
            return exc

    def test_success_carries_the_services_confirmation(self, processor, mock_services, tmp_path):
        self._wire_full_run(mock_services)

        def _create(card_data, progress_callback=None):
            mock_services["anki_service"].anki_write_state = AnkiWriteState.NOTE_WRITE_CONFIRMED
            return [1]

        mock_services["anki_service"].create_cards_batch.side_effect = _create

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.anki_write_state is AnkiWriteState.NOTE_WRITE_CONFIRMED
        assert result.failure_is_transient is False
        assert result.auto_retry_eligible is False

    def test_early_phase_return_is_stamped_not_left_at_the_default(self, processor, mock_services, tmp_path):
        """A "no words found" return never touched Anki — say so explicitly."""
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = []

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.anki_write_state is AnkiWriteState.NO_NOTE_WRITE

    def test_cancelled_run_is_stamped(self, processor, mock_services, tmp_path):
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [_make_word("食べる")]
        cancel_event = threading.Event()
        cancel_event.set()

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", cancel_event=cancel_event)

        assert result.anki_write_state is AnkiWriteState.NO_NOTE_WRITE

    def test_transient_failure_before_anki_is_auto_retryable(self, processor, mock_services, tmp_path):
        mock_services["subtitle_parser"].parse_subtitle_file.side_effect = self._transient()

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.success is False
        assert result.failure_is_transient is True
        assert result.anki_write_state is AnkiWriteState.NO_NOTE_WRITE
        assert result.auto_retry_eligible is True

    def test_transient_failure_mid_write_is_not_auto_retryable(self, processor, mock_services, tmp_path):
        """The write may have landed — replaying it would duplicate cards."""
        self._wire_full_run(mock_services)
        transient = self._transient()

        def _create(card_data, progress_callback=None):
            mock_services["anki_service"].anki_write_state = AnkiWriteState.NOTE_WRITE_UNCERTAIN
            raise transient

        mock_services["anki_service"].create_cards_batch.side_effect = _create

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.failure_is_transient is True
        assert result.anki_write_state is AnkiWriteState.NOTE_WRITE_UNCERTAIN
        assert result.auto_retry_eligible is False

    def test_partial_write_failure_keeps_confirmed_state_and_ids(self, processor, mock_services, tmp_path):
        self._wire_full_run(mock_services)

        def _create(card_data, progress_callback=None):
            mock_services["anki_service"].anki_write_state = AnkiWriteState.NOTE_WRITE_CONFIRMED
            mock_services["anki_service"].last_created_note_ids = [101, 102]
            raise AnkiConnectionError("deck was not found: Anki Miner")

        mock_services["anki_service"].create_cards_batch.side_effect = _create

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.card_ids == [101, 102]
        assert result.anki_write_state is AnkiWriteState.NOTE_WRITE_CONFIRMED
        assert result.auto_retry_eligible is False

    def test_ankiconnect_side_error_is_not_transient(self, processor, mock_services, tmp_path):
        """No chained transport cause — a re-run fails identically."""
        mock_services["subtitle_parser"].parse_subtitle_file.side_effect = AnkiConnectionError("deck was not found")

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.failure_is_transient is False
        assert result.anki_write_state is AnkiWriteState.NO_NOTE_WRITE
        assert result.auto_retry_eligible is False

    def test_unexpected_exception_is_not_transient(self, processor, mock_services, tmp_path):
        mock_services["subtitle_parser"].parse_subtitle_file.side_effect = RuntimeError("parse crash")

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.failure_is_transient is False
        assert result.anki_write_state is AnkiWriteState.NO_NOTE_WRITE

    def test_non_enum_service_state_falls_back_to_uncertain(self, processor, mock_services, tmp_path):
        """Fail closed on a stubbed/garbled service rather than promising safety."""
        self._wire_full_run(mock_services)

        def _create(card_data, progress_callback=None):
            mock_services["anki_service"].anki_write_state = "no_note_write"
            return [1]

        mock_services["anki_service"].create_cards_batch.side_effect = _create

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        assert result.anki_write_state is AnkiWriteState.NOTE_WRITE_UNCERTAIN

    def test_next_run_resets_state_before_preflight(self, processor, mock_services, tmp_path):
        """Batch regression: pair one confirms a write, pair two dies in preflight
        on the SAME shared AnkiService and must still report its own
        NO_NOTE_WRITE — otherwise pair two inherits pair one's confirmation and
        a safe retry is suppressed forever."""
        self._wire_full_run(mock_services)

        def _create(card_data, progress_callback=None):
            mock_services["anki_service"].anki_write_state = AnkiWriteState.NOTE_WRITE_CONFIRMED
            return [1]

        mock_services["anki_service"].create_cards_batch.side_effect = _create
        first = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")
        assert first.anki_write_state is AnkiWriteState.NOTE_WRITE_CONFIRMED

        mock_services["anki_service"].verify_card_target.side_effect = SetupError("note type is missing a field")
        with pytest.raises(SetupError):
            processor.process_episode(tmp_path / "v2.mkv", tmp_path / "s2.ass")

        assert mock_services["anki_service"].anki_write_state is AnkiWriteState.NO_NOTE_WRITE


class TestDefinitionServiceRunCacheClear:
    """``_run_pipeline`` is the single per-item funnel (see
    ``TestAnkiWriteProvenance``) — ``DefinitionService.clear_run_cache()``
    rides that same funnel's ``finally`` so a processor built over a shared,
    multi-item ``DefinitionService`` (``SharedLookupServices``) never
    accumulates cache across items, whatever way each item ended."""

    @pytest.fixture
    def mock_services(self, mock_services):
        mock_services["anki_service"].last_created_note_ids = []
        return mock_services

    @pytest.fixture
    def processor(self, test_config, mock_services):
        return build_processor(config=test_config, **mock_services, presenter=NullPresenter())

    def _wire_full_run(self, mock_services):
        words = [_make_word("食べる")]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.return_value = [(words[0], _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

    def test_cleared_after_a_successful_run(self, processor, mock_services, tmp_path):
        self._wire_full_run(mock_services)
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")
        mock_services["definition_service"].clear_run_cache.assert_called_once_with()

    def test_cleared_after_an_early_phase_return(self, processor, mock_services, tmp_path):
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = []
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")
        mock_services["definition_service"].clear_run_cache.assert_called_once_with()

    def test_cleared_after_a_cancelled_run(self, processor, mock_services, tmp_path):
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [_make_word("食べる")]
        cancel_event = threading.Event()
        cancel_event.set()
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", cancel_event=cancel_event)
        mock_services["definition_service"].clear_run_cache.assert_called_once_with()

    def test_cleared_after_an_unexpected_exception(self, processor, mock_services, tmp_path):
        mock_services["subtitle_parser"].parse_subtitle_file.side_effect = RuntimeError("parse crash")
        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")
        mock_services["definition_service"].clear_run_cache.assert_called_once_with()

    def test_not_cleared_on_a_preflight_failure_nothing_was_probed_yet(self, processor, mock_services, tmp_path):
        """A SetupError from preflight propagates raw before ``_run_pipeline``'s
        body/finally ever run — no probe happened this item, so there is
        nothing to clear."""
        mock_services["anki_service"].verify_card_target.side_effect = SetupError("note type is missing a field")
        with pytest.raises(SetupError):
            processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")
        mock_services["definition_service"].clear_run_cache.assert_not_called()


class TestCurationQuietMarker:
    """A callback carrying suppress_curation_messages=True (season pre-pass
    capture) silences _run_curation's two info lines; an unmarked callback
    keeps them — pinned so season mode can't regress per-episode logs."""

    def _run(self, test_config, mock_services, tmp_path, callback):
        words = [_make_word("食べる")]
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
        # curation_callback forces want_line_index → the indexed parse path.
        mock_services["subtitle_parser"].parse_subtitle_file_with_index.return_value = (words, [])
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        presenter = MagicMock()
        processor = build_processor(
            config=test_config,
            **mock_services,
            presenter=presenter,
        )
        processor.process_episode(
            tmp_path / "ep.mkv",
            tmp_path / "ep.ass",
            curation_callback=callback,
        )
        return [str(c.args[0]) for c in presenter.show_info.call_args_list]

    def test_quiet_callback_suppresses_empty_selection_info(self, test_config, mock_services, tmp_path):
        def callback(words):
            return []

        callback.suppress_curation_messages = True
        infos = self._run(test_config, mock_services, tmp_path, callback)
        assert not any("No words selected" in msg for msg in infos)

    def test_unmarked_callback_keeps_empty_selection_info(self, test_config, mock_services, tmp_path):
        infos = self._run(test_config, mock_services, tmp_path, lambda words: [])
        assert any("No words selected" in msg for msg in infos)

    def test_unmarked_callback_keeps_mining_info(self, test_config, mock_services, tmp_path):
        infos = self._run(test_config, mock_services, tmp_path, lambda words: list(words))
        assert any("selected word" in msg for msg in infos)


class TestCurationLineExpansion:
    """Issue #120: curator line expansions materialize between curation and phase 3."""

    @pytest.fixture
    def mock_services(self, mock_services):
        word_filter = mock_services["word_filter"]
        # The real dedup, so the automatic merge's second pass (which keys on
        # the merged text) is exercised rather than stubbed away.
        word_filter.deduplicate_by_sentence.side_effect = (
            lambda words, text_of=None: WordFilterService.deduplicate_by_sentence(word_filter, words, text_of)
        )
        return mock_services

    def _wire(self, mock_services, words, media):
        sp = mock_services["subtitle_parser"]
        # Curation builds the line index; mirror the plain parse result through
        # the with-index path (no sentence candidates).
        sp.parse_subtitle_file_with_index.side_effect = lambda f, offset=None: (sp.parse_subtitle_file.return_value, [])
        sp.parse_subtitle_file.return_value = list(words)
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = list(words)
        mock_services["media_extractor"].extract_media_batch.return_value = [(words[0], media)]
        mock_services["definition_service"].get_definitions_batch.side_effect = lambda ws, *a, **kw: ["1. def"] * len(
            ws
        )
        mock_services["anki_service"].create_cards_batch.return_value = [1]

    def test_curation_expansion_materialized_before_extraction(self, test_config, mock_services, tmp_path):
        """A curated word carrying line_expansion is rebuilt via expand_word_lines
        against parse_raw_entries, and phase 3 extracts the rebuilt word."""
        word = _make_word("食べる")
        self._wire(mock_services, [word], _make_media())
        intent = replace(word, line_expansion=(1, 0))
        merged = replace(word, sentence="前の行 食べるのテスト", start_time=0.0)
        entries = [(0.0, 1.0, "前の行"), (1.0, 3.0, "食べるのテスト")]
        mock_services["subtitle_parser"].parse_raw_entries.return_value = entries
        mock_services["word_filter"].expand_word_lines.return_value = merged
        proc = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=lambda ws: [intent])

        mock_services["word_filter"].expand_word_lines.assert_called_once_with(intent, entries)
        extracted = mock_services["media_extractor"].extract_media_batch.call_args[0][1]
        assert extracted == [merged]

    def test_untouched_words_bypass_expand(self, test_config, mock_services, tmp_path):
        """Only nonzero-expansion words go through expand_word_lines; the rest
        pass through identity, preserving list order."""
        word_a = _make_word("食べる", start_time=1.0)
        word_b = _make_word("走る", start_time=5.0)
        self._wire(mock_services, [word_a, word_b], _make_media())
        intent = replace(word_a, line_expansion=(0, 1))
        merged = replace(word_a, sentence="merged", line_expansion=(0, 0))
        mock_services["word_filter"].expand_word_lines.return_value = merged
        proc = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=lambda ws: [intent, word_b])

        mock_services["word_filter"].expand_word_lines.assert_called_once()
        extracted = mock_services["media_extractor"].extract_media_batch.call_args[0][1]
        assert extracted == [merged, word_b]

    def test_auto_merge_off_never_stamps_or_reparses(self, test_config, mock_services, tmp_path):
        """The default config is byte-identical to before the feature: no stamp,
        no expansion, and no second parse_raw_entries call (FUTURE_IDEAS 6)."""
        word = _make_word("食べる")
        self._wire(mock_services, [word], _make_media())
        mock_services["subtitle_parser"].parse_raw_entries.return_value = [
            (1.0, 3.0, "食べるのテスト"),
            (3.5, 5.0, "続きです。"),
        ]
        proc = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].expand_word_lines.assert_not_called()
        assert mock_services["subtitle_parser"].parse_raw_entries.call_count == 1

    def test_auto_merge_stamps_and_materializes_without_a_curator(self, test_config, mock_services, tmp_path):
        """Setting on, no curator: the unterminated cue absorbs the next one and
        the merged word is what phase 3 extracts."""
        word = _make_word("食べる")
        self._wire(mock_services, [word], _make_media())
        entries = [(1.0, 3.0, "食べるのテスト"), (3.5, 5.0, "続きです。")]
        mock_services["subtitle_parser"].parse_raw_entries.return_value = entries
        merged = replace(word, sentence="食べるのテスト 続きです。", end_time=5.0)
        mock_services["word_filter"].expand_word_lines.return_value = merged
        config = replace(test_config, merge_incomplete_cues=True)
        proc = build_processor(config=config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        stamped = mock_services["word_filter"].expand_word_lines.call_args[0][0]
        assert stamped.line_expansion == (0, 1)
        extracted = mock_services["media_extractor"].extract_media_batch.call_args[0][1]
        assert extracted == [merged]

    def test_auto_merge_reaches_the_curator_as_intent(self, test_config, mock_services, tmp_path):
        """The curator opens on the stamped word, so its row shows the merged
        sentence and its ± buttons extend from there."""
        word = _make_word("食べる")
        self._wire(mock_services, [word], _make_media())
        mock_services["subtitle_parser"].parse_raw_entries.return_value = [
            (1.0, 3.0, "食べるのテスト"),
            (3.5, 5.0, "続きです。"),
        ]
        mock_services["word_filter"].expand_word_lines.side_effect = lambda w, e: w
        seen: list = []
        config = replace(test_config, merge_incomplete_cues=True)
        proc = build_processor(config=config, presenter=NullPresenter(), **mock_services)

        def _curate(words):
            seen.extend(words)
            return list(words)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=_curate)

        assert [w.line_expansion for w in seen] == [(0, 1)]

    def test_auto_merge_dedupes_words_that_converge_on_one_sentence(self, test_config, mock_services, tmp_path):
        """Two words on adjacent cues merge into the SAME sentence, which is the
        duplicate sentence dedup exists to drop — before curation, so nothing the
        user kept is taken away afterwards."""
        word_a = replace(_make_word("食べる", start_time=1.0), sentence="だから")
        word_b = replace(_make_word("走る", start_time=3.5), sentence="行きました。")
        self._wire(mock_services, [word_a, word_b], _make_media())
        mock_services["subtitle_parser"].parse_raw_entries.return_value = [
            (1.0, 3.0, "だから"),
            (3.5, 5.5, "行きました。"),
        ]
        mock_services["word_filter"].expand_word_lines.side_effect = lambda w, e: w
        config = replace(test_config, merge_incomplete_cues=True, deduplicate_sentences=True)
        proc = build_processor(config=config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        extracted = mock_services["media_extractor"].extract_media_batch.call_args[0][1]
        assert [w.lemma for w in extracted] == ["食べる"]

    def test_both_words_survive_with_the_merge_off(self, test_config, mock_services, tmp_path):
        """The same two cues without the setting: two fragments, two cards."""
        word_a = replace(_make_word("食べる", start_time=1.0), sentence="だから")
        word_b = replace(_make_word("走る", start_time=3.5), sentence="行きました。")
        self._wire(mock_services, [word_a, word_b], _make_media())
        mock_services["subtitle_parser"].parse_raw_entries.return_value = [
            (1.0, 3.0, "だから"),
            (3.5, 5.5, "行きました。"),
        ]
        proc = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        extracted = mock_services["media_extractor"].extract_media_batch.call_args[0][1]
        assert [w.lemma for w in extracted] == ["食べる", "走る"]

    def test_auto_merge_leaves_a_terminated_neighbourhood_alone(self, test_config, mock_services, tmp_path):
        """Nothing to absorb: the word's cue is last in the file and the cue
        before it ends its own sentence."""
        word = _make_word("食べる")
        self._wire(mock_services, [word], _make_media())
        mock_services["subtitle_parser"].parse_raw_entries.return_value = [
            (0.0, 0.5, "前です。"),
            (1.0, 3.0, "食べるのテスト"),
        ]
        config = replace(test_config, merge_incomplete_cues=True)
        proc = build_processor(config=config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["word_filter"].expand_word_lines.assert_not_called()

    def test_no_expansion_skips_extra_raw_entry_parse(self, test_config, mock_services, tmp_path):
        """The all-zero fast path never re-parses: parse_raw_entries stays at the
        single phase-1 logging call and expand_word_lines is untouched."""
        word = _make_word("食べる")
        self._wire(mock_services, [word], _make_media())
        proc = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=lambda ws: list(ws))

        mock_services["word_filter"].expand_word_lines.assert_not_called()
        assert mock_services["subtitle_parser"].parse_raw_entries.call_count == 1


class TestPerCallSubtitleOffset:
    """``process_episode(subtitle_offset=...)`` overrides the config for one call.

    A batch run drives ONE processor over queue items that each carry their own
    offset, so the offset must reach every time-carrying parser entry point per
    call instead of being baked into the processor's config.
    """

    def _wire(self, mock_services, word):
        sp = mock_services["subtitle_parser"]
        sp.parse_subtitle_file.return_value = [word]
        sp.parse_subtitle_file_with_index.side_effect = lambda f, offset=None: ([word], [])
        sp.parse_raw_entries.return_value = [(1.0, 3.0, "文")]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = [word]
        mock_services["media_extractor"].extract_media_batch.return_value = [(word, _make_media())]
        mock_services["definition_service"].get_definitions_batch.return_value = ["1. def"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]

    def test_offset_reaches_plain_parse_and_raw_entries(self, test_config, mock_services, tmp_path):
        """The i+1-off path: parse_subtitle_file and the phase-1 raw-entry parse
        both take this call's offset."""
        word = _make_word("食べる")
        self._wire(mock_services, word)
        proc = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", subtitle_offset=1.5)

        sp = mock_services["subtitle_parser"]
        assert sp.parse_subtitle_file.call_args[0][1] == 1.5
        assert sp.parse_raw_entries.call_args[0][1] == 1.5

    def test_offset_reaches_with_index_parse(self, test_config, mock_services, tmp_path):
        """The i+1 phase-1 path (the one batch runs actually take) takes it too."""
        config = replace(test_config, use_i_plus_one_filter=True)
        word = _make_word("食べる")
        self._wire(mock_services, word)
        mock_services["word_filter"].filter_i_plus_one.return_value = [word]
        proc = build_processor(config=config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", subtitle_offset=1.5)

        sp = mock_services["subtitle_parser"]
        assert sp.parse_subtitle_file_with_index.call_args[0][1] == 1.5
        sp.parse_subtitle_file.assert_not_called()

    def test_offset_reaches_line_expansion_reparse(self, test_config, mock_services, tmp_path):
        """The curator's expansion re-parse must land on the same timeline as
        the words it merges (Issue #120), so it takes the same offset."""
        word = _make_word("食べる")
        self._wire(mock_services, word)
        intent = replace(word, line_expansion=(1, 0))
        mock_services["word_filter"].expand_word_lines.return_value = word
        proc = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(
            tmp_path / "v.mkv",
            tmp_path / "s.ass",
            curation_callback=lambda ws: [intent],
            subtitle_offset=1.5,
        )

        offsets = {c.args[1] for c in mock_services["subtitle_parser"].parse_raw_entries.call_args_list}
        assert offsets == {1.5}

    def test_omitted_offset_passes_none_and_keeps_config_behaviour(self, test_config, mock_services, tmp_path):
        """Every non-batch caller passes nothing: the parser then falls back to
        its own config value, byte-identical to the pre-change behaviour."""
        word = _make_word("食べる")
        self._wire(mock_services, word)
        proc = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        sp = mock_services["subtitle_parser"]
        assert sp.parse_subtitle_file.call_args[0][1] is None
        assert sp.parse_raw_entries.call_args[0][1] is None


class TestSecondarySubtitles:
    """F7: the second track is parsed once at a zero offset and attached after curation."""

    SECOND = [(0.5, 2.5, "I eat."), (2.9, 5.0, "You run.")]  # the second cue touches 1.0-3.0 by 0.1 s only

    def _run(
        self,
        test_config,
        mock_services,
        tmp_path,
        *,
        curation_callback=None,
        secondary=True,
        offset=0.0,
        second_raises=False,
    ):
        video, sub, second = tmp_path / "ep01.mkv", tmp_path / "ep01.ass", tmp_path / "ep01.en.srt"
        words = [_make_word("食べる", start_time=1.0)]  # 1.0-3.0
        parser = mock_services["subtitle_parser"]
        parser.parse_subtitle_file.return_value = words
        parser.parse_subtitle_file_with_index.return_value = (words, [])

        def _raw(path, offset=None, *, encodings=None, translation=False):
            if path == second:
                if second_raises:
                    raise SubtitleParseError("bad translation track")
                return list(self.SECOND)
            return [(1.0, 3.0, "食べるのテスト")]

        parser.parse_raw_entries.side_effect = _raw
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = words
        mock_services["media_extractor"].extract_media_batch.side_effect = lambda _v, ws, *a, **k: [
            (w, _make_media("w")) for w in ws
        ]
        mock_services["definition_service"].get_definitions_batch.side_effect = lambda ws, *a, **k: ["def"] * len(ws)
        mock_services["anki_service"].create_cards_batch.return_value = [1]
        processor = build_processor(config=test_config, **mock_services, presenter=NullPresenter())
        result = processor.process_episode(
            video,
            sub,
            curation_callback=curation_callback,
            secondary_subtitle_file=second if secondary else None,
            secondary_subtitle_offset=offset,
        )
        return result, parser, second

    @staticmethod
    def _extracted(mock_services):
        """The words handed to phase 3 — the attach has run by then."""
        return mock_services["media_extractor"].extract_media_batch.call_args.args[1]

    def test_translation_is_attached_from_the_secondary_track(self, test_config, mock_services, tmp_path):
        _result, parser, second = self._run(test_config, mock_services, tmp_path)
        assert self._extracted(mock_services)[0].sentence_translation == "I eat."
        parser.parse_raw_entries.assert_any_call(second, 0.0, encodings=(), translation=True)

    def test_the_offset_is_applied_at_match_time_not_parse_time(self, test_config, mock_services, tmp_path):
        _result, parser, second = self._run(test_config, mock_services, tmp_path, offset=-2.0)
        # "You run." 2.9-5.0 shifted to 0.9-3.0 now covers the word; "I eat." moved out.
        assert self._extracted(mock_services)[0].sentence_translation == "You run."
        parser.parse_raw_entries.assert_any_call(second, 0.0, encodings=(), translation=True)

    def test_no_second_track_leaves_the_field_empty(self, test_config, mock_services, tmp_path):
        _result, parser, second = self._run(test_config, mock_services, tmp_path, secondary=False)
        assert self._extracted(mock_services)[0].sentence_translation == ""
        assert all(call.args[0] != second for call in parser.parse_raw_entries.call_args_list)

    def test_attach_runs_after_the_curator_moved_the_window(self, test_config, mock_services, tmp_path):
        def _pick(words):
            return [dataclasses.replace(words[0], start_time=2.9, end_time=5.0, duration=2.1)]

        self._run(test_config, mock_services, tmp_path, curation_callback=_pick)
        assert self._extracted(mock_services)[0].sentence_translation == "You run."

    def test_an_unparseable_second_track_fails_the_run(self, test_config, mock_services, tmp_path):
        """The user picked the file deliberately: fail like a primary would, before any card."""
        result, _parser, _second = self._run(test_config, mock_services, tmp_path, second_raises=True)
        assert result.success is False
        assert result.errors == ["The translation file ep01.en.srt could not be read. Check the file format."]
        mock_services["anki_service"].create_cards_batch.assert_not_called()


class TestCurationSentenceEdit:
    """A curator sentence edit is re-tokenised and rebuilt between curation and phase 3."""

    @pytest.fixture
    def mock_services(self, mock_services):
        mock_services["word_filter"].expand_word_lines.side_effect = lambda word, entries: word
        return mock_services

    def _wire(self, mock_services, words, media):
        sp = mock_services["subtitle_parser"]
        sp.parse_subtitle_file_with_index.side_effect = lambda f, offset=None: (sp.parse_subtitle_file.return_value, [])
        sp.parse_subtitle_file.return_value = list(words)
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["word_filter"].filter_unknown.return_value = list(words)
        mock_services["media_extractor"].extract_media_batch.return_value = [(words[0], media)]
        mock_services["definition_service"].get_definitions_batch.side_effect = lambda ws, *a, **kw: ["1. def"] * len(
            ws
        )
        mock_services["anki_service"].create_cards_batch.return_value = [1]

    @staticmethod
    def _parsed(text):
        return TokenizedWord(
            surface="持久",
            lemma="持久",
            reading="ジキュウ",
            sentence=text,
            start_time=0.0,
            end_time=0.0,
            duration=0.0,
            pos="名詞",
            surface_start=0,
            surface_end=2,
            expression_reading="じきゅう",
            mined_form_override="持久",
        )

    def test_edit_is_rebuilt_through_parse_text_units_before_extraction(self, test_config, mock_services, tmp_path):
        word = _make_word("時給", surface="時給", pos="名詞")
        self._wire(mock_services, [word], _make_media())
        edited = "持久系のスポーツは本当に苦手"
        intent = replace(word, sentence_edit=SentenceEdit(text=edited, target_start=0, target_end=2))
        sp = mock_services["subtitle_parser"]
        sp.parse_text_units.side_effect = lambda units, want_line_index, **kw: ([self._parsed(units[0].text)], None, {})
        proc = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=lambda ws: [intent])

        units = sp.parse_text_units.call_args[0][0]
        assert [u.text for u in units] == [edited]
        assert sp.parse_text_units.call_args[0][1] is False  # no line index for one sentence
        extracted = mock_services["media_extractor"].extract_media_batch.call_args[0][1]
        assert [w.mined_form for w in extracted] == ["持久"]
        assert extracted[0].sentence == edited
        assert extracted[0].start_time == word.start_time  # timing is the original cue's
        assert extracted[0].sentence_edit is None

    def test_untouched_words_never_reach_the_parser(self, test_config, mock_services, tmp_path):
        word = _make_word("食べる")
        self._wire(mock_services, [word], _make_media())
        proc = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=lambda ws: [word])

        mock_services["subtitle_parser"].parse_text_units.assert_not_called()

    def test_order_is_preserved_around_an_edit(self, test_config, mock_services, tmp_path):
        first = _make_word("時給", surface="時給", pos="名詞", start_time=1.0)
        second = _make_word("走る", start_time=5.0)
        self._wire(mock_services, [first, second], _make_media())
        intent = replace(first, sentence_edit=SentenceEdit(text="持久系", target_start=0, target_end=2))
        sp = mock_services["subtitle_parser"]
        sp.parse_text_units.side_effect = lambda units, want_line_index, **kw: ([self._parsed(units[0].text)], None, {})
        proc = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=lambda ws: [intent, second])

        extracted = mock_services["media_extractor"].extract_media_batch.call_args[0][1]
        assert [w.mined_form for w in extracted] == ["持久", "走る"]

    def test_edited_word_is_re_ranked(self, test_config, mock_services, tmp_path):
        word = _make_word("時給", surface="時給", pos="名詞")
        self._wire(mock_services, [word], _make_media())
        intent = replace(word, sentence_edit=SentenceEdit(text="持久系", target_start=0, target_end=2))
        sp = mock_services["subtitle_parser"]
        sp.parse_text_units.side_effect = lambda units, want_line_index, **kw: ([self._parsed(units[0].text)], None, {})
        frequency = MagicMock()
        frequency.is_available.return_value = True
        frequency.lookup_all_many.side_effect = lambda pairs: [[("jpdb", 777, None)] for _ in pairs]
        proc = build_processor(
            config=test_config, presenter=NullPresenter(), frequency_service=frequency, **mock_services
        )

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=lambda ws: [intent])

        # Phase 2 ranked the original spelling; materialisation ranked the edited one.
        queried = [call.args[0] for call in frequency.lookup_all_many.call_args_list]
        assert queried[0] == [("時給", "たべる")]  # phase 2: katakana_to_hiragana(word.reading)
        assert queried[-1] == [("持久", "じきゅう")]
        extracted = mock_services["media_extractor"].extract_media_batch.call_args[0][1]
        assert extracted[0].frequency_rank == 777

    def test_unresolvable_edit_keeps_the_original_word(self, test_config, mock_services, tmp_path):
        word = _make_word("時給", surface="時給", pos="名詞")
        self._wire(mock_services, [word], _make_media())
        intent = replace(word, sentence_edit=SentenceEdit(text="持久系", target_start=0, target_end=2))
        mock_services["subtitle_parser"].parse_text_units.return_value = ([], None, {})
        proc = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=lambda ws: [intent])

        extracted = mock_services["media_extractor"].extract_media_batch.call_args[0][1]
        assert extracted[0].mined_form == "時給"
        assert extracted[0].sentence_edit is None

    def test_edit_onto_another_selected_word_keeps_one_card(self, test_config, mock_services, tmp_path):
        """BA-020: an edit that turns a word into another selected word's card front would put
        two notes with one first field into one addNotes request, which AnkiConnect rejects
        and rolls back as a whole; the run keeps the first of the two."""
        first = _make_word("持久", surface="持久", pos="名詞", start_time=1.0)
        second = _make_word("時給", surface="時給", pos="名詞", start_time=5.0)
        self._wire(mock_services, [first, second], _make_media())
        intent = replace(second, sentence_edit=SentenceEdit(text="持久系", target_start=0, target_end=2))
        sp = mock_services["subtitle_parser"]
        sp.parse_text_units.side_effect = lambda units, want_line_index, **kw: ([self._parsed(units[0].text)], None, {})
        proc = build_processor(config=test_config, presenter=NullPresenter(), **mock_services)

        proc.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=lambda ws: [first, intent])

        extracted = mock_services["media_extractor"].extract_media_batch.call_args[0][1]
        assert [w.mined_form for w in extracted] == ["持久"]
        assert extracted[0].start_time == 1.0

    def test_edit_onto_a_fold_twin_of_another_selected_word_keeps_one_card(self, test_config):
        """P4 (audit L3-004): the edit dedup keys on the language's comparison fold, the
        identity phase 2's collapse and Anki's in-batch check use (de essen beside Essen)."""
        from anki_miner.languages.registry import get_profile

        config = replace(test_config, language="de", allow_duplicate_cards=False)
        fields = {"lemma": "", "reading": "", "start_time": 1.0, "end_time": 3.0, "duration": 2.0}
        noun = TokenizedWord(
            **{**fields, "lemma": "Essen"},
            surface="Essen",
            sentence="Das Essen ist kalt.",
            pos="NOUN",
            mined_form_override="Essen",
        )
        other = TokenizedWord(**{**fields, "lemma": "jetzt"}, surface="jetzt", sentence="Wir essen jetzt.", pos="ADV")
        other.sentence_edit = SentenceEdit(text="Wir essen jetzt.", target_start=4, target_end=9)
        edited = TokenizedWord(
            **{**fields, "lemma": "essen"},
            surface="essen",
            sentence="Wir essen jetzt.",
            pos="VERB",
            mined_form_override="essen",
        )
        processor = build_processor(config=config, profile=get_profile("de"))

        with patch(
            "anki_miner.orchestration.episode_processor.resolve_sentence_edit", side_effect=lambda word, _p: edited
        ):
            result = processor._materialize_sentence_edits([noun, other])

        assert [w.mined_form for w in result] == ["Essen"]


class TestParseSentenceFacade:
    def test_parse_sentence_fn_wraps_one_reading_unit(self, test_config):
        parser = MagicMock()
        parser.parse_text_units.return_value = (["tok"], None, {})
        proc = build_processor(config=test_config, subtitle_parser=parser)

        assert proc.parse_sentence_fn("持久系のスポーツ") == ["tok"]

        units, want_index = parser.parse_text_units.call_args[0]
        assert len(units) == 1
        assert (units[0].text, units[0].index) == ("持久系のスポーツ", 0)
        assert want_index is False


def test_expression_audio_curation_fn_delegates_to_the_audio_stage(test_config):
    proc = build_processor(test_config)
    sentinel = object()
    proc._audio_stage = MagicMock()
    proc._audio_stage.curation_fetch_fn = sentinel

    assert proc.expression_audio_curation_fn is sentinel


def test_run_temp_root_keeps_the_run_folder_inside_it(test_config, mock_services, tmp_path):
    """An API run keeps its temp media inside its own run folder (run_temp_root)."""
    processor = build_processor(test_config, run_temp_root=tmp_path / "media", **mock_services)
    folder = processor._allocate_run_temp_folder()
    assert folder.parent == tmp_path / "media"


def test_run_temp_root_default_is_the_system_temp(test_config, mock_services):
    import tempfile
    from pathlib import Path

    folder = build_processor(test_config, **mock_services)._allocate_run_temp_folder()
    try:
        assert folder.parent == Path(tempfile.gettempdir())
    finally:
        folder.rmdir()


def test_phase3_records_cut_failures_per_word(test_config, mock_services, tmp_path):
    """Per-word media_missing: the mapped cuts each word came out without."""
    import time

    from anki_miner.orchestration.episode_processor import _EpisodeContext

    processor = build_processor(test_config, **mock_services)
    assert processor.last_media_missing == {}
    a, b = make_word("猫"), make_word("犬")
    mock_services["media_extractor"].extract_media_batch.return_value = [(a, MediaData(audio_path=tmp_path / "a.opus"))]
    ctx = _EpisodeContext(
        start_time=time.time(),
        video_file_str=str(tmp_path / "v.mkv"),
        subtitle_file_str=str(tmp_path / "s.ass"),
        episode_name="ep01",
        series_name="TestSeries",
        source_label="TestSeries — ep01",
    )
    processor._phase3_extract(ctx, tmp_path / "v.mkv", [a, b], None, tmp_path)
    # test_config maps picture and audio; "a" lost its screenshot, "b" was dropped entirely.
    assert processor.last_media_missing == {a.mined_form: ["picture"], b.mined_form: ["picture", "audio"]}


def test_a_dropped_word_names_only_the_cut_that_failed(test_config, mock_services, tmp_path):
    """A word dropped for its picture is not told its audio clip failed too."""
    import time

    from anki_miner.orchestration.episode_processor import _EpisodeContext
    from anki_miner.services.media_extractor import MediaExtractorService

    word = make_word("猫")
    extractor = MediaExtractorService(test_config)
    processor = build_processor(test_config, **{**mock_services, "media_extractor": extractor})
    ctx = _EpisodeContext(
        start_time=time.time(),
        video_file_str=str(tmp_path / "v.mkv"),
        subtitle_file_str=str(tmp_path / "s.ass"),
        episode_name="ep01",
        series_name="TestSeries",
        source_label="TestSeries — ep01",
    )
    clip = tmp_path / "a.opus"
    clip.write_bytes(b"audio")
    cut = MediaData(audio_path=clip, audio_filename=clip.name)
    with patch.object(extractor, "extract_media", return_value=cut):
        assert processor._phase3_extract(ctx, tmp_path / "v.mkv", [word], None, tmp_path) == []
    assert processor.last_word_drops == {word.mined_form: "media_failed"}
    assert processor.last_media_missing == {word.mined_form: ["picture"]}


def test_phase3_records_dropped_words_unless_cancelled(test_config, mock_services, tmp_path):
    """A word extract_media_batch dropped is media_failed; after a Stop it is only unattempted."""
    import time

    from anki_miner.orchestration.episode_processor import _EpisodeContext

    a, b = make_word("猫"), make_word("犬")
    ctx = _EpisodeContext(
        start_time=time.time(),
        video_file_str=str(tmp_path / "v.mkv"),
        subtitle_file_str=str(tmp_path / "s.ass"),
        episode_name="ep01",
        series_name="TestSeries",
        source_label="TestSeries — ep01",
    )
    processor = build_processor(test_config, **mock_services)
    assert processor.last_word_drops == {}
    mock_services["media_extractor"].extract_media_batch.return_value = [(a, MediaData(audio_path=tmp_path / "a.opus"))]
    processor._phase3_extract(ctx, tmp_path / "v.mkv", [a, b], None, tmp_path)
    assert processor.last_word_drops == {b.mined_form: "media_failed"}

    stopped = build_processor(test_config, **mock_services)
    stopped.cancel()
    stopped._phase3_extract(ctx, tmp_path / "v.mkv", [a, b], None, tmp_path)
    assert stopped.last_word_drops == {}

    # A Stop during the expression-audio fetch, after the cuts, keeps the real cut failure.
    late = build_processor(test_config, **mock_services)
    late._audio_stage = MagicMock()
    late._audio_stage.fetch_expression_audio.side_effect = lambda *_a, **_k: late.cancel()
    late._phase3_extract(ctx, tmp_path / "v.mkv", [a, b], None, tmp_path)
    assert late.last_word_drops == {b.mined_form: "media_failed"}


def test_phase5_records_words_with_no_definition(test_config, mock_services, tmp_path):
    eat, run = make_word("食べる", pos="動詞"), make_word("走る", start_time=5.0, pos="動詞")
    mock_services["subtitle_parser"].parse_subtitle_file.return_value = [eat, run]
    mock_services["anki_service"].get_existing_vocabulary.return_value = set()
    mock_services["word_filter"].filter_unknown.return_value = [eat, run]
    mock_services["media_extractor"].extract_media_batch.return_value = [
        (eat, _make_media("e")),
        (run, _make_media("r")),
    ]
    mock_services["definition_service"].get_definitions_batch.return_value = ["1. to eat", None]
    mock_services["anki_service"].create_cards_batch.return_value = [1]
    processor = build_processor(replace(test_config, bypass_optional_filters=True), **mock_services)
    processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")
    assert processor.last_word_drops == {run.mined_form: "no_definition"}


class TestAutoMergeKeepsForcedWords:
    """The automatic cue merge's second sentence dedup honours whitelist force-include."""

    @staticmethod
    def _word(form, sentence, start, end):
        return TokenizedWord(
            surface=form,
            lemma=form,
            reading="",
            sentence=sentence,
            start_time=start,
            end_time=end,
            duration=end - start,
            pos="名詞",
        )

    def test_merge_re_dedup_never_drops_a_whitelist_force_include(self, test_config, tmp_path):
        """BA-053: phase 2 keeps both whitelisted line-mates (force-include bypasses sentence
        dedup); a merge elsewhere in the episode must not drop the second one."""
        config = replace(test_config, merge_incomplete_cues=True, deduplicate_sentences=True, use_whitelist=True)
        parser = MagicMock()
        parser.parse_raw_entries.return_value = [
            (1.0, 2.0, "猫と犬。"),
            (10.0, 11.0, "それは"),
            (11.2, 12.0, "鳥だ。"),
        ]
        whitelist = MagicMock()
        whitelist.is_available.return_value = True
        whitelist.is_whitelisted.side_effect = lambda key: key in {"猫", "犬"}
        proc = build_processor(
            config=config,
            subtitle_parser=parser,
            word_filter=WordFilterService(config),
            word_list_service=whitelist,
        )
        words = [
            self._word("猫", "猫と犬。", 1.0, 2.0),
            self._word("犬", "猫と犬。", 1.0, 2.0),
            self._word("鳥", "それは", 10.0, 11.0),
        ]

        out = proc._auto_stamp_line_expansions(words, tmp_path / "ep01.srt")

        assert [w.mined_form for w in out] == ["猫", "犬", "鳥"]
        assert out[2].line_expansion == (0, 1)


class TestAutoMergeSentenceLengthCaps:
    """The sentence-length caps measure the merged sentence, not the fragment phase 2 saw.

    The fragment 鳥は (10-12s) passes a 5s / 6-char cap; merged with 飛んだ。 it spans
    10-20s and 7 characters, which is what the card would carry.
    """

    ENTRIES = [(10.0, 12.0, "鳥は"), (12.5, 20.0, "飛んだ。")]

    @staticmethod
    def _word(form, sentence, start, end):
        return TokenizedWord(
            surface=form,
            lemma=form,
            reading="",
            sentence=sentence,
            start_time=start,
            end_time=end,
            duration=end - start,
            pos="名詞",
        )

    def _stamp(self, config, tmp_path, word_list_service=None):
        parser = MagicMock()
        parser.parse_raw_entries.return_value = list(self.ENTRIES)
        proc = build_processor(
            config=config,
            subtitle_parser=parser,
            word_filter=WordFilterService(config),
            word_list_service=word_list_service,
        )
        return proc._auto_stamp_line_expansions([self._word("鳥", "鳥は", 10.0, 12.0)], tmp_path / "ep01.srt")

    def test_merged_window_over_the_duration_cap_drops_the_word(self, test_config, tmp_path):
        config = replace(test_config, merge_incomplete_cues=True, max_sentence_duration_seconds=5.0)
        assert self._stamp(config, tmp_path) == []

    def test_merged_text_over_the_character_cap_drops_the_word(self, test_config, tmp_path):
        config = replace(test_config, merge_incomplete_cues=True, max_sentence_chars=6)
        assert self._stamp(config, tmp_path) == []

    def test_merged_sentence_within_both_caps_keeps_its_stamp(self, test_config, tmp_path):
        config = replace(
            test_config, merge_incomplete_cues=True, max_sentence_duration_seconds=10.0, max_sentence_chars=8
        )
        out = self._stamp(config, tmp_path)
        assert [w.line_expansion for w in out] == [(0, 1)]

    def test_bypass_optional_filters_skips_the_caps(self, test_config, tmp_path):
        config = replace(
            test_config, merge_incomplete_cues=True, max_sentence_duration_seconds=5.0, bypass_optional_filters=True
        )
        out = self._stamp(config, tmp_path)
        assert [w.line_expansion for w in out] == [(0, 1)]

    def test_whitelist_force_include_bypasses_the_caps(self, test_config, tmp_path):
        """Phase 2 exempts force-included words from the coverage filters, so the merge does too."""
        config = replace(test_config, merge_incomplete_cues=True, max_sentence_duration_seconds=5.0, use_whitelist=True)
        whitelist = MagicMock()
        whitelist.is_available.return_value = True
        whitelist.is_whitelisted.side_effect = lambda key: key == "鳥"
        out = self._stamp(config, tmp_path, word_list_service=whitelist)
        assert [w.line_expansion for w in out] == [(0, 1)]

    def test_a_merge_dropped_word_is_reported_as_too_long(self, test_config, tmp_path):
        config = replace(test_config, merge_incomplete_cues=True, max_sentence_duration_seconds=5.0)
        parser = MagicMock()
        parser.parse_raw_entries.return_value = list(self.ENTRIES)
        proc = build_processor(config=config, subtitle_parser=parser, word_filter=WordFilterService(config))
        drops: dict = {}

        proc._auto_stamp_line_expansions([self._word("鳥", "鳥は", 10.0, 12.0)], tmp_path / "ep01.srt", drops=drops)

        assert drops == {"鳥": NotMinedReason.SENTENCE_LENGTH}

    def test_new_words_found_counts_what_the_merge_keeps(self, test_config, mock_services, tmp_path):
        """P3 (audit L2-005): with no curator, a partial drop by the merge's caps must
        show in new_words_found, as a full drop (0) and the curator's re-stamp already do."""
        config = replace(test_config, merge_incomplete_cues=True, max_sentence_duration_seconds=5.0)
        cat = self._word("猫", "猫だ。", 1.0, 2.0)  # a complete cue: not merged, kept
        bird = self._word("鳥", "鳥は", 10.0, 12.0)  # merged to 10-20s: over the 5s cap
        parser = mock_services["subtitle_parser"]
        parser.parse_subtitle_file.return_value = [cat, bird]
        parser.parse_raw_entries.return_value = [(1.0, 2.0, "猫だ。"), *self.ENTRIES]
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["definition_service"].has_offline_definitions.return_value = {"猫": True, "鳥": True}
        mock_services["definition_service"].offline_term_identities.return_value = {}
        mock_services["media_extractor"].extract_media_batch.return_value = [(cat, _make_media("cat"))]
        mock_services["definition_service"].get_definitions_batch.return_value = ["cat"]
        mock_services["anki_service"].create_cards_batch.return_value = [1]
        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(config=config, presenter=NullPresenter(), **services)

        result = processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mined = mock_services["media_extractor"].extract_media_batch.call_args.args[1]
        assert [w.mined_form for w in mined] == ["猫"]
        assert result.new_words_found == 1

    def test_run_that_loses_every_word_to_the_caps_stops_before_media(self, test_config, mock_services, tmp_path):
        """Phase 2 passes the fragment; the merge pushes it over the cap and the run ends
        with the filters message instead of extracting media for nothing."""
        config = replace(test_config, merge_incomplete_cues=True, max_sentence_duration_seconds=5.0)
        word = self._word("鳥", "鳥は", 10.0, 12.0)
        mock_services["subtitle_parser"].parse_subtitle_file.return_value = [word]
        mock_services["subtitle_parser"].parse_raw_entries.return_value = list(self.ENTRIES)
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        presenter = MagicMock(spec=NullPresenter())
        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(config=config, presenter=presenter, **services)

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        mock_services["media_extractor"].extract_media_batch.assert_not_called()
        assert any(
            "removed by active filters" in str(c.args[0]).lower() for c in presenter.show_warning.call_args_list
        ), presenter.show_warning.call_args_list


class TestCollapseAfterCueMerge:
    """Audit L2-001 (P2): the within-run collapse is a lossy group selector, so the automatic
    cue merge's per-word caps and re-dedup run before it on the episode path.

    よそ見 sits on an incomplete cue that the merge stretches; 余所見 on a complete cue. The
    offline dictionary gives both one identity. Collapsing first kept よそ見, the merge then
    dropped it, and neither spelling was mined.
    """

    IDENTITY = ("jmdict", 1, "よそみ")
    CAP_ENTRIES = [(10.0, 12.0, "よそ見は"), (12.5, 20.0, "飛んだ。"), (30.0, 32.0, "余所見するな。")]

    @staticmethod
    def _word(form, sentence, start, end, reading="ヨソミ"):
        return TokenizedWord(
            surface=form, lemma=form, reading=reading, sentence=sentence,
            start_time=start, end_time=end, duration=end - start, pos="名詞",
        )  # fmt: skip

    def _mined(self, config, mock_services, tmp_path, words, entries, *, shared_identity=True, word_list_service=None):
        sp = mock_services["subtitle_parser"]
        sp.parse_subtitle_file.return_value = list(words)
        sp.parse_subtitle_file_with_index.side_effect = lambda f, offset=None: (list(words), [])
        sp.parse_raw_entries.return_value = list(entries)
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        mock_services["anki_service"].create_cards_batch.side_effect = lambda cards, *a, **k: list(
            range(1, len(cards) + 1)
        )
        ds = mock_services["definition_service"]
        ds.has_offline_definitions.side_effect = lambda forms: dict.fromkeys(forms, True)
        aliases = {"よそ見", "余所見"} if shared_identity else set()
        ds.offline_term_identities.side_effect = lambda pairs: {
            pair: {self.IDENTITY} for pair in pairs if pair[0] in aliases
        }
        ds.get_definitions_batch.side_effect = lambda pairs, *a, **k: ["gloss"] * len(pairs)
        mock_services["media_extractor"].extract_media_batch.side_effect = lambda video, batch, *a, **k: [
            (w, _make_media(w.mined_form)) for w in batch
        ]
        services = {**mock_services, "word_filter": WordFilterService(config)}
        processor = build_processor(
            config=config, presenter=NullPresenter(), word_list_service=word_list_service, **services
        )

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass")

        calls = mock_services["media_extractor"].extract_media_batch.call_args_list
        return [w.mined_form for call_ in calls for w in call_.args[1]]

    def test_alias_dropped_by_the_merge_cap_does_not_erase_the_surviving_alias(
        self, test_config, mock_services, tmp_path
    ):
        """よそ見 passes phase 2's 5 s cap on its 2 s cue; merged to 10-20 s the cap drops it."""
        config = replace(test_config, merge_incomplete_cues=True, max_sentence_duration_seconds=5.0)
        words = [self._word("よそ見", "よそ見は", 10.0, 12.0), self._word("余所見", "余所見するな。", 30.0, 32.0)]

        assert self._mined(config, mock_services, tmp_path, words, self.CAP_ENTRIES) == ["余所見"]

    def test_control_without_a_shared_identity_the_late_alias_is_mined(self, test_config, mock_services, tmp_path):
        config = replace(test_config, merge_incomplete_cues=True, max_sentence_duration_seconds=5.0)
        words = [self._word("よそ見", "よそ見は", 10.0, 12.0), self._word("余所見", "余所見するな。", 30.0, 32.0)]

        mined = self._mined(config, mock_services, tmp_path, words, self.CAP_ENTRIES, shared_identity=False)

        assert mined == ["余所見"]

    def test_alias_dropped_by_the_merge_dedup_does_not_erase_the_surviving_alias(
        self, test_config, mock_services, tmp_path
    ):
        """鳥 and よそ見 merge into one sentence (鳥がよそ見して、飛んだ。); the re-dedup keeps 鳥,
        so the identity slot must go to 余所見, not to the dropped よそ見."""
        config = replace(test_config, merge_incomplete_cues=True, deduplicate_sentences=True)
        entries = [
            (10.0, 11.0, "鳥が"),
            (11.5, 12.5, "よそ見して、"),
            (13.0, 14.0, "飛んだ。"),
            (30.0, 32.0, "余所見するな。"),
        ]
        words = [
            self._word("鳥", "鳥が", 10.0, 11.0, reading="トリ"),
            self._word("よそ見", "よそ見して、", 11.5, 12.5),
            self._word("余所見", "余所見するな。", 30.0, 32.0),
        ]

        assert self._mined(config, mock_services, tmp_path, words, entries) == ["鳥", "余所見"]

    def test_forced_alias_keeps_the_slot_across_the_merge(self, test_config, mock_services, tmp_path):
        """Review Focus #3: the whitelisted 余所見 sits on an incomplete cue whose merge (30-40 s)
        exceeds the cap; BA-053 spares it, and forced words are prepended before the collapse,
        so it keeps the identity slot over the earlier よそ見 and the collapse still leaves one card."""
        whitelist = tmp_path / "wl.txt"
        whitelist.write_text("余所見\n", encoding="utf-8")
        service = WordListService(whitelist_path=whitelist)
        service.load()
        config = replace(test_config, merge_incomplete_cues=True, max_sentence_duration_seconds=5.0, use_whitelist=True)
        entries = [(10.0, 12.0, "よそ見だ。"), (30.0, 32.0, "余所見は"), (32.5, 40.0, "やめろ。")]
        words = [self._word("よそ見", "よそ見だ。", 10.0, 12.0), self._word("余所見", "余所見は", 30.0, 32.0)]

        mined = self._mined(config, mock_services, tmp_path, words, entries, word_list_service=service)

        assert mined == ["余所見"]

    def test_an_alias_the_collapse_drops_can_still_take_a_line_mates_merged_sentence(
        self, test_config, mock_services, tmp_path
    ):
        """Characterization of the accepted trade-off (judge F8). 余所見 loses its identity slot to
        the earlier よそ見, but the merge's re-dedup runs first: 余所見 is first on the merged
        sentence 余所見して、鳥が飛んだ。 and drops 鳥. Phase 2 has the same order between its own
        sentence dedup and the collapse. Before L2-001, 鳥 was mined here."""
        config = replace(test_config, merge_incomplete_cues=True, deduplicate_sentences=True)
        entries = [
            (5.0, 7.0, "よそ見だ。"),
            (10.0, 11.0, "余所見して、"),
            (11.5, 12.5, "鳥が"),
            (13.0, 14.0, "飛んだ。"),
        ]
        words = [
            self._word("よそ見", "よそ見だ。", 5.0, 7.0),
            self._word("余所見", "余所見して、", 10.0, 11.0),
            self._word("鳥", "鳥が", 11.5, 12.5, reading="トリ"),
        ]

        assert self._mined(config, mock_services, tmp_path, words, entries) == ["よそ見"]


class TestCuratorOccurrencesKeyOnCardFront:
    """Audit L3-005: the video path's Occurrences column reads count_fronts, so a card is not
    credited with its UniDic lemma-sibling's lines (賭ける and 掛ける share the lemma 掛ける)."""

    @staticmethod
    def _verb(front: str, start: float) -> TokenizedWord:
        return TokenizedWord(
            surface=front, lemma="掛ける", orth_base=front, reading="カケル", sentence=f"{front}。",
            start_time=start, end_time=start + 1.0, duration=1.0, pos="動詞", mined_form_override=front,
        )  # fmt: skip

    @staticmethod
    def _noun(surface: str, sentence: str, start: float) -> TokenizedWord:
        return TokenizedWord(
            surface=surface, lemma="余所見", reading="ヨソミ", sentence=sentence,
            start_time=start, end_time=start + 1.0, duration=1.0, pos="名詞",
        )  # fmt: skip

    @staticmethod
    def _curated(test_config, mock_services, tmp_path, words, *, identities=None):
        mock_services["subtitle_parser"].parse_subtitle_file_with_index.return_value = (list(words), [])
        mock_services["anki_service"].get_existing_vocabulary.return_value = set()
        ds = mock_services["definition_service"]
        ds.has_offline_definitions.side_effect = lambda forms: dict.fromkeys(forms, True)
        ds.offline_term_identities.side_effect = lambda pairs: identities(pairs) if identities else {}
        services = {**mock_services, "word_filter": WordFilterService(test_config)}
        processor = build_processor(config=test_config, presenter=NullPresenter(), **services)
        seen: dict[str, int] = {}

        def curate(curated):
            seen.update({word.mined_form: word.occurrence_count for word in curated})
            return None

        processor.process_episode(tmp_path / "v.mkv", tmp_path / "s.ass", curation_callback=curate)
        return seen

    def test_curator_sees_each_cards_own_count(self, test_config, mock_services, tmp_path):
        sp = mock_services["subtitle_parser"]
        sp.count_lemmas.return_value = {"掛ける": 6}
        sp.count_fronts.return_value = {"賭ける": 1, "掛ける": 5}
        words = [self._verb("賭ける", 1.0), self._verb("掛ける", 5.0)]

        seen = self._curated(test_config, mock_services, tmp_path, words)

        assert seen == {"賭ける": 1, "掛ける": 5}

    def test_a_collapsed_alias_counts_toward_the_card_it_merged_into(self, test_config, mock_services, tmp_path):
        """Judge F1: よそ見 and 余所見 are one dictionary word; the collapse keeps よそ見, so its
        column shows both spellings' lines (2 + 3), as the lemma count did before L3-005."""
        sp = mock_services["subtitle_parser"]
        sp.count_lemmas.return_value = {"余所見": 5}
        sp.count_fronts.return_value = {"よそ見": 2, "余所見": 3}
        words = [self._noun("よそ見", "よそ見だ。", 1.0), self._noun("余所見", "余所見するな。", 5.0)]

        seen = self._curated(
            test_config,
            mock_services,
            tmp_path,
            words,
            identities=lambda pairs: {pair: {("jmdict", 1, "よそみ")} for pair in pairs},
        )

        assert seen == {"よそ見": 5}


class TestSeasonMinePass:
    """Season Batch mines each episode with the season curator's subset (fixed_selection).

    The subset replaces phase 2's coverage picks on the re-parse, so the curated
    sentence and merge stand. But the known check (T3, R2) still applies, on the mine
    pass's own snapshot: an earlier episode's mine pass may have just carded a word.
    """

    @staticmethod
    def _word(lemma, sentence, start, *, surface=None, mined=None, pos="名詞"):
        return TokenizedWord(
            surface=surface or lemma, lemma=lemma, reading="", sentence=sentence, start_time=start,
            end_time=start + 2.0, duration=2.0, pos=pos, mined_form_override=mined,
        )  # fmt: skip

    def _run(self, config, mock_services, tmp_path, parsed, index, known, subset):
        from anki_miner.services.word_pool import fixed_selection

        parser = mock_services["subtitle_parser"]
        parser.parse_subtitle_file.return_value = parsed
        parser.parse_subtitle_file_with_index.return_value = (parsed, index)
        parser.parse_raw_entries.return_value = []
        mock_services["anki_service"].get_existing_vocabulary.return_value = set(known)
        definitions = mock_services["definition_service"]
        definitions.has_offline_definitions.side_effect = lambda terms: dict.fromkeys(terms, True)
        definitions.offline_term_identities.return_value = {}
        captured: list[TokenizedWord] = []
        mock_services["media_extractor"].extract_media_batch.side_effect = lambda _v, batch, *a, **k: (
            captured.extend(batch) or []
        )
        processor = build_processor(config=config, **{**mock_services, "word_filter": WordFilterService(config)})
        processor.process_episode(tmp_path / "b.mkv", tmp_path / "b.srt", curation_callback=fixed_selection(subset))
        return [(w.mined_form, w.sentence) for w in captured]

    def test_a_curated_word_this_pass_finds_known_is_not_mined(self, test_config, mock_services, tmp_path):
        """Audit L4-003: episode A's mine pass carded 分かる, so B's わかる (lemma 分かる) is known now."""
        config = replace(test_config, known_words_match_kana_variants=True, include_known_words=False)
        wakaru = self._word("分かる", "わかるよ。", 1.0, surface="わかる", mined="わかる", pos="動詞")
        hashiru = self._word("走る", "走るぞ。", 5.0, pos="動詞")

        mined = self._run(
            config, mock_services, tmp_path, [wakaru, hashiru], [], {"分かる"}, [replace(wakaru), replace(hashiru)]
        )

        assert mined == [("走る", "走るぞ。")]

    def test_a_curated_word_survives_an_empty_rerun_phase_two(self, test_config, mock_services, tmp_path):
        """Audit L4-004: W became known, i+1 moves X to the long line and the cap drops it,
        so the re-run phase 2 is empty. X on its curated short line is still valid."""
        long_line, short_line = "エックスとダブリューが一緒に出てくるとても長い台詞の行だよ。", "エックスだ。"
        config = replace(test_config, use_i_plus_one_filter=True, max_sentence_chars=20, include_known_words=False)
        parsed = [self._word("エックス", long_line, 3.0), self._word("ダブリュー", long_line, 3.0)]
        index = [
            LineLemmas(long_line, frozenset({"エックス", "ダブリュー"}), 3.0, 5.0, 2.0),
            LineLemmas(short_line, frozenset({"エックス"}), 10.0, 11.0, 1.0),
        ]

        mined = self._run(
            config, mock_services, tmp_path, parsed, index, {"ダブリュー"}, [self._word("エックス", short_line, 10.0)]
        )

        assert mined == [("エックス", short_line)]


class TestAutoMergeKeepsIPlusOne:
    """P5 (audit L4-001): under i+1 the automatic cue merge must not hand a card a merged
    sentence holding more than one unknown. The word keeps its i+1 fragment instead.

    昨日図書館で has no terminator, so it merges with 変な本を見つけた。; with 見つける
    also unknown that merged sentence is i+2.
    """

    ENTRIES = [(1.0, 2.0, "昨日図書館で"), (2.5, 4.0, "変な本を見つけた。")]
    INDEX = [
        LineLemmas("昨日図書館で", frozenset({"昨日", "図書館"}), 1.0, 2.0, 1.0),
        LineLemmas("変な本を見つけた。", frozenset({"変", "本", "見つける"}), 2.5, 4.0, 1.5),
    ]

    def _stamp(self, config, tmp_path, unknown, word_list_service=None):
        parser = MagicMock()
        parser.parse_raw_entries.return_value = list(self.ENTRIES)
        proc = build_processor(
            config=config,
            subtitle_parser=parser,
            word_filter=WordFilterService(config),
            word_list_service=word_list_service,
        )
        word = TokenizedWord(
            surface="図書館", lemma="図書館", reading="", sentence="昨日図書館で",
            start_time=1.0, end_time=2.0, duration=1.0, pos="名詞",
        )  # fmt: skip
        out = proc._auto_stamp_line_expansions(
            [word],
            tmp_path / "ep01.srt",
            line_index=self.INDEX,
            unknown_lemmas=set(unknown),
            unknown_fronts=set(unknown),
        )
        return [w.line_expansion for w in out]

    def test_merge_that_adds_a_second_unknown_is_not_stamped(self, test_config, tmp_path):
        config = replace(test_config, merge_incomplete_cues=True, use_i_plus_one_filter=True)
        assert self._stamp(config, tmp_path, {"図書館", "見つける"}) == [(0, 0)]

    def test_merge_that_stays_at_one_unknown_is_stamped(self, test_config, tmp_path):
        config = replace(test_config, merge_incomplete_cues=True, use_i_plus_one_filter=True)
        assert self._stamp(config, tmp_path, {"図書館"}) == [(0, 1)]

    def test_without_i_plus_one_the_merge_is_stamped(self, test_config, tmp_path):
        config = replace(test_config, merge_incomplete_cues=True)
        assert self._stamp(config, tmp_path, {"図書館", "見つける"}) == [(0, 1)]

    def test_up_to_i_plus_2_stamps_a_merge_with_two_unknowns(self, test_config, tmp_path):
        """Issue #156: the refusal follows the rule's cap, not a fixed one."""
        config = replace(
            test_config, merge_incomplete_cues=True, use_i_plus_one_filter=True, sentence_rule_max_unknown=2
        )
        assert self._stamp(config, tmp_path, {"図書館", "見つける"}) == [(0, 1)]

    def test_up_to_i_plus_2_refuses_a_merge_with_three_unknowns(self, test_config, tmp_path):
        config = replace(
            test_config, merge_incomplete_cues=True, use_i_plus_one_filter=True, sentence_rule_max_unknown=2
        )
        assert self._stamp(config, tmp_path, {"図書館", "見つける", "本"}) == [(0, 0)]

    def test_whitelist_force_include_still_merges(self, test_config, tmp_path):
        """Force-included words bypass i+1 in phase 2, so the merge's i+1 check spares them too."""
        config = replace(test_config, merge_incomplete_cues=True, use_i_plus_one_filter=True, use_whitelist=True)
        whitelist = MagicMock()
        whitelist.is_available.return_value = True
        whitelist.is_whitelisted.side_effect = lambda key: key == "図書館"
        assert self._stamp(config, tmp_path, {"図書館", "見つける"}, word_list_service=whitelist) == [(0, 1)]


def _tagger_token(surface, pos1, pos2, lemma=None, orth_base=None):
    """A fugashi-shaped token for a real SubtitleParserService under a mock tagger."""
    token = MagicMock()
    token.surface = surface
    token.feature.pos1 = pos1
    token.feature.pos2 = pos2
    token.feature.lemma = lemma if lemma is not None else surface
    token.feature.kana = surface
    token.feature.orthBase = orth_base if orth_base is not None else token.feature.lemma
    token.feature.lForm = None
    token.feature.kanaBase = None
    token.feature.cForm = None
    return token


class TestWhitelistRescuesParseGates:
    """R1 end to end: a whitelisted word the parse gates would drop reaches phase 2,
    is force-included past the coverage filters, and still answers to the integrity
    gates (R2). Real parser (mock tagger), real WordFilterService and WordListService."""

    _NAME_LINE = "太郎は猫を見る"

    def _tokens(self):
        return [
            _tagger_token("太郎", "名詞", "固有名詞"),
            _tagger_token("は", "助詞", "係助詞"),
            _tagger_token("猫", "名詞", "普通名詞"),
            _tagger_token("を", "助詞", "格助詞"),
            _tagger_token("見る", "動詞", "一般"),
        ]

    def _run(self, tmp_path, config, *, rescue, defined, known=frozenset()):
        wl = tmp_path / "wl.txt"
        wl.write_text("太郎\n", encoding="utf-8")
        wls = WordListService(whitelist_path=wl)
        wls.load()
        line = MagicMock(text=self._NAME_LINE, start=1000, end=3000)
        subs = MagicMock()
        subs.__iter__ = MagicMock(return_value=iter([line]))
        definitions = MagicMock()
        definitions.has_offline_definitions.side_effect = lambda terms: {t: t in defined for t in terms}
        definitions.offline_deinflection_terms_exist.return_value = set()
        definitions.offline_term_identities.return_value = {}
        anki = MagicMock()
        anki.get_existing_vocabulary.return_value = set(known)
        sub_file = tmp_path / "s.srt"
        sub_file.write_text("stub", encoding="utf-8")
        ctx = _EpisodeContext(0.0, "", "", "episode", "series", "")
        with (
            patch("anki_miner.services.subtitle_parser.pysubs2.load", return_value=subs),
            patch(
                "anki_miner.services.subtitle_parser.get_shared_tagger",
                return_value=MagicMock(return_value=self._tokens()),
            ),
        ):
            parser = SubtitleParserService(config, force_include=wls.is_whitelisted if rescue else None)
            processor = build_processor(
                config=config,
                subtitle_parser=parser,
                word_filter=WordFilterService(config),
                word_list_service=wls,
                definition_service=definitions,
                anki_service=anki,
            )
            words, line_index = processor._phase1_parse(ctx, sub_file)
            result = processor._phase2_filter(ctx, words, line_index, None)
        return [w.mined_form for w in result], ctx

    def test_a_rescued_proper_noun_reaches_the_phase_two_output(self, test_config, tmp_path):
        config = replace(test_config, use_whitelist=True)
        fronts, _ctx = self._run(tmp_path, config, rescue=True, defined={"太郎", "猫", "見る"})
        assert fronts[0] == "太郎"
        assert set(fronts) == {"太郎", "猫", "見る"}

    def test_an_undefined_rescued_name_is_dropped_and_reported_not_mined(self, test_config, tmp_path):
        # R2: offline-definition existence still beats the whitelist.
        config = replace(test_config, use_whitelist=True)
        fronts, ctx = self._run(tmp_path, config, rescue=True, defined={"猫", "見る"})
        assert "太郎" not in fronts
        assert ctx.whitelist_coverage is not None
        assert "太郎" in ctx.whitelist_coverage.missing

    def test_a_whitelisted_name_counts_as_unknown_in_its_line_for_i_plus_one(self, test_config, tmp_path):
        # Issue #74 basis: the learner wants 太郎, so it is an unknown on the line,
        # which makes the line i+2 for 猫. 太郎 itself bypasses i+1 (forced).
        config = replace(test_config, use_whitelist=True, use_i_plus_one_filter=True)
        defined = {"太郎", "猫", "見る"}
        rescued, _ = self._run(tmp_path, config, rescue=True, defined=defined, known=frozenset({"見る"}))
        plain, _ = self._run(tmp_path, config, rescue=False, defined=defined, known=frozenset({"見る"}))
        assert rescued == ["太郎"]
        assert plain == ["猫"]


def test_i_plus_one_basis_keys_on_card_fronts_not_lemmas(test_config):
    """P4 (audit L3-008): a KNOWN 掛ける must not count as unknown on its line because
    the unknown 賭ける shares its UniDic lemma. Real parser and filters."""
    from anki_miner.models.reading import ReadingUnit

    config = replace(
        test_config,
        use_i_plus_one_filter=True,
        include_known_words=False,
        use_known_words_db=False,
        deduplicate_sentences=False,
    )
    units = [
        ReadingUnit(text=t, index=i, location_label=f"p.{i}")
        for i, t in enumerate(["相棒に電話を掛ける。", "人生を賭ける。"])
    ]
    words, index, _counts = SubtitleParserService(config).parse_text_units(units, True)
    anki = MagicMock()
    anki.get_existing_vocabulary.return_value = {"電話", "掛ける", "人生"}
    definitions = MagicMock()
    definitions.has_offline_definitions.side_effect = lambda terms: dict.fromkeys(terms, True)
    definitions.offline_term_identities.return_value = {}
    processor = build_processor(
        config=config, anki_service=anki, word_filter=WordFilterService(config), definition_service=definitions
    )
    ctx = _EpisodeContext(0.0, "", "", "episode", "series", "")

    result = processor._phase2_filter(ctx, words, index)

    # 相棒's line holds one unknown card front (相棒): 電話 and 掛ける are known.
    assert {w.mined_form: w.sentence for w in result} == {"相棒": "相棒に電話を掛ける。", "賭ける": "人生を賭ける。"}
