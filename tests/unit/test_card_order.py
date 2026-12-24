"""Strict card creation order: words reach phase 3 in first-appearance order."""

from collections import Counter
from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

from anki_miner.config import AnkiMinerConfig
from anki_miner.models import TokenizedWord
from anki_miner.models.word import SentenceEdit
from anki_miner.orchestration.episode_processor import EpisodeProcessor
from anki_miner.presenters import NullPresenter


def _make_word(lemma, start_time=1.0):
    return TokenizedWord(
        surface=f"{lemma}た",
        lemma=lemma,
        reading="タベル",
        sentence=f"{lemma}のテスト",
        start_time=start_time,
        end_time=start_time + 2.0,
        duration=2.0,
    )


@pytest.fixture
def mock_services(mock_services):
    subtitle_parser = mock_services["subtitle_parser"]
    # Curation builds the line index too, so mirror parse_subtitle_file's
    # configured return through the with-index path (no candidates).
    subtitle_parser.parse_subtitle_file_with_index.side_effect = lambda f, offset=None: (
        subtitle_parser.parse_subtitle_file.return_value,
        [],
    )
    # The reading path passes occurrence_counts, which turns on the in-document
    # occurrence floor; left as a bare MagicMock it swallows the word list.
    mock_services["word_filter"].filter_by_episode_count.side_effect = lambda w, counts, minimum: w
    return mock_services


def _processor(test_config, mock_services, *, strict):
    return EpisodeProcessor(
        config=replace(test_config, strict_card_order=strict),
        presenter=NullPresenter(),
        **mock_services,
    )


def _run_with_curation(processor, mock_services, tmp_path, words, curated):
    mock_services["subtitle_parser"].parse_subtitle_file.return_value = words
    mock_services["anki_service"].get_existing_vocabulary.return_value = set()
    mock_services["word_filter"].filter_unknown.return_value = list(words)
    mock_services["media_extractor"].extract_media_batch.return_value = []
    processor.process_episode(
        tmp_path / "v.mkv",
        tmp_path / "s.ass",
        curation_callback=lambda _words: curated,
    )
    return [w.lemma for w in mock_services["media_extractor"].extract_media_batch.call_args[0][1]]


def test_strict_order_restores_appearance_order_after_curation(test_config, mock_services, tmp_path):
    words = [_make_word("食べる", 1.0), _make_word("走る", 5.0), _make_word("飲む", 9.0)]
    processor = _processor(test_config, mock_services, strict=True)

    extracted = _run_with_curation(processor, mock_services, tmp_path, words, [words[2], words[0]])

    assert extracted == ["食べる", "飲む"]


def test_default_is_appearance_order():
    assert AnkiMinerConfig().strict_card_order is True


def test_off_leaves_the_curated_order_alone(test_config, mock_services, tmp_path):
    words = [_make_word("食べる", 1.0), _make_word("走る", 5.0), _make_word("飲む", 9.0)]
    processor = _processor(test_config, mock_services, strict=False)

    extracted = _run_with_curation(processor, mock_services, tmp_path, words, [words[2], words[0]])

    assert extracted == ["飲む", "食べる"]


def test_helper_restores_a_force_include_prepend(test_config, mock_services):
    """The whitelist prepend (forced + rest) is undone by the same sort."""
    all_words = [_make_word("食べる", 1.0), _make_word("走る", 5.0), _make_word("飲む", 9.0)]
    prepended = [all_words[2], all_words[0], all_words[1]]
    processor = _processor(test_config, mock_services, strict=True)

    ordered = processor._apply_strict_card_order(prepended, all_words)

    assert [w.lemma for w in ordered] == ["食べる", "走る", "飲む"]


def test_helper_is_a_no_op_when_disabled(test_config, mock_services):
    all_words = [_make_word("食べる", 1.0), _make_word("走る", 5.0)]
    prepended = [all_words[1], all_words[0]]
    processor = _processor(test_config, mock_services, strict=False)

    assert processor._apply_strict_card_order(prepended, all_words) is prepended


def test_reading_path_sorts_too(test_config, mock_services, tmp_path):
    words = [_make_word("食べる", 0.0), _make_word("走る", 1.0), _make_word("飲む", 2.0)]
    mock_services["subtitle_parser"].parse_text_units.return_value = (words, None, Counter())
    mock_services["anki_service"].get_existing_vocabulary.return_value = set()
    mock_services["word_filter"].filter_unknown.return_value = list(words)
    processor = _processor(test_config, mock_services, strict=True)

    document = MagicMock()
    document.kind = "manga"
    document.series = "テスト"
    document.episode = "1巻"
    document.title = "テスト 1巻"
    document.units = []
    document.warnings = []

    with patch.object(processor, "_phase3_reading_media", return_value=[]) as phase3:
        processor.process_reading(document, curation_callback=lambda _words: [words[2], words[0]])

    assert [w.lemma for w in phase3.call_args[0][2]] == ["食べる", "飲む"]


def _retyped(word):
    """``word`` with a curator edit that gives it the front 直す, and the parse of that edit."""
    edited = replace(word, sentence_edit=SentenceEdit(text="直すのテスト", target_start=0, target_end=2))
    token = replace(_make_word("直す"), surface="直す", sentence="直すのテスト", surface_start=0, surface_end=2)
    return edited, token


def test_a_word_edited_to_a_new_front_keeps_its_place(test_config, mock_services, tmp_path):
    words = [_make_word("食べる", 1.0), _make_word("走る", 5.0), _make_word("飲む", 9.0)]
    edited, token = _retyped(words[0])
    mock_services["subtitle_parser"].parse_text_units.return_value = ([token], None, Counter())
    processor = _processor(test_config, mock_services, strict=True)

    extracted = _run_with_curation(processor, mock_services, tmp_path, words, [words[2], edited, words[1]])

    assert extracted == ["直す", "走る", "飲む"]


def test_a_word_edited_to_a_new_front_keeps_its_place_in_reading(test_config, mock_services):
    words = [_make_word("食べる", 0.0), _make_word("走る", 1.0), _make_word("飲む", 2.0)]
    edited, token = _retyped(words[0])
    mock_services["subtitle_parser"].parse_text_units.side_effect = [
        (words, None, Counter()),
        ([token], None, Counter()),
    ]
    mock_services["anki_service"].get_existing_vocabulary.return_value = set()
    mock_services["word_filter"].filter_unknown.return_value = list(words)
    processor = _processor(test_config, mock_services, strict=True)
    document = MagicMock(kind="manga", series="テスト", episode="1巻", title="テスト 1巻", units=[], warnings=[])

    with patch.object(processor, "_phase3_reading_media", return_value=[]) as phase3:
        processor.process_reading(document, curation_callback=lambda _words: [words[2], edited, words[1]])

    assert [w.lemma for w in phase3.call_args[0][2]] == ["直す", "走る", "飲む"]
