"""Orchestrator for processing a single episode."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PyQt6.QtCore import QT_TRANSLATE_NOOP, QCoreApplication

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import (
    AnkiBusyError,
    AnkiConnectionError,
    AnkiMinerException,
    OperationCancelled,
    SetupError,
    SubtitleParseError,
)
from anki_miner.interfaces import PresenterProtocol, ProgressCallback
from anki_miner.languages.registry import audio_track_language_name, config_language, get_profile
from anki_miner.models import (
    CANCELLED_ERROR,
    AnkiWriteState,
    CardPayload,
    MediaData,
    NotMinedReason,
    NotMinedReport,
    ProcessingResult,
    TokenizedWord,
    WhitelistCoverage,
    ZeroCardsReason,
)
from anki_miner.models.reading import ReadingUnit
from anki_miner.models.youtube import FetchedMedia, SubMode
from anki_miner.orchestration.audio_stage import AudioStage
from anki_miner.services import (
    AnkiService,
    DefinitionService,
    MediaExtractorService,
    SubtitleParserService,
    WordFilterService,
)
from anki_miner.services.anki_note_builder import CARD_TAGS_KEY, has_tag_tokens, render_card_tags
from anki_miner.services.anki_service import (
    BUSY_WAIT_S,
    is_anki_closed_error,
    is_transient_anki_transport_error,
)
from anki_miner.services.cue_merge import auto_line_expansion, merge_budget_seconds
from anki_miner.services.definition_service import preferred_dictionaries
from anki_miner.services.dictionary.card_style_block import attach_card_style_block
from anki_miner.services.frequency.multi_frequency_service import harmonic_rank, min_rank
from anki_miner.services.frequency.render import render_frequency_html
from anki_miner.services.known_word_db import collect_knowledge_forms
from anki_miner.services.pitch_accent.render import (
    render_pitch_graph_field,
    render_pitch_text_field,
)
from anki_miner.services.pitch_accent_service import pitch_position_field_value
from anki_miner.services.reading.images import ReadingImageArchiveError, ReadingImageMemberError, prepare_card_image
from anki_miner.services.resource_staleness import stale_resource_reimport_error
from anki_miner.services.secondary_subtitles import attach_translations, load_auto_translation
from anki_miner.services.sentence_edit import resolve_sentence_edit
from anki_miner.services.subtitle_cleaner import op_ed_skip_ranges
from anki_miner.services.subtitle_parser import _differs_by_okurigana_only
from anki_miner.services.word_filter import (
    MergedLineWindow,
    enabled_script_options,
    find_cue_index,
    folded_pairs,
    merge_cue_window,
    script_options_kwarg,
    whitelist_hits,
)
from anki_miner.services.word_list_service import active_whitelist
from anki_miner.services.youtube_postfetch import StepReport, align_fetched, transcribe_fetched
from anki_miner.utils import ensure_directory, katakana_to_hiragana
from anki_miner.utils.audio_track_detector import AudioStream
from anki_miner.utils.ffmpeg_resolver import resolve_ffprobe
from anki_miner.utils.i18n import tr_format
from anki_miner.utils.logging_ext import capped, log_summary, suppressed
from anki_miner.utils.timing import timed_phase
from anki_miner.utils.youtube_url import redact_youtube_url_for_log

logger = logging.getLogger(__name__)

#: The mining pipeline is exactly five stages long: parse, filter, media,
#: definitions, cards. Their *order* and *count* are the only whole-run
#: position knowable in advance -- their relative durations are not, which is
#: why no stage weight lives anywhere in this module any more.
PIPELINE_STAGE_COUNT = 5

#: The "Script-type filter" summary's kind name per ScriptFilterOption id, so
#: each language's own options read in the sentence (ko: hangul-only, not
#: hiragana-only). An id missing here falls back to the option's label.
_SCRIPT_FILTER_KINDS = {
    "hiragana_only": QT_TRANSLATE_NOOP("EpisodeProcessor", "hiragana-only"),
    "katakana_only": QT_TRANSLATE_NOOP("EpisodeProcessor", "katakana-only"),
    "hangul_only": QT_TRANSLATE_NOOP("EpisodeProcessor", "hangul-only"),
    "hanja_containing": QT_TRANSLATE_NOOP("EpisodeProcessor", "hanja-containing"),
}


def _log_reading_image_failure(ref: ImageRef, exc: BaseException) -> None:
    """Record which archive member failed to materialize, and why.

    The three handlers that call this each raise one translated presenter
    warning naming only ``ref.source.name`` or ``ref.entry``. Neither says where
    the archive lives nor what the failure actually was, which is the pair a
    "my manga cards have no images" report needs. Fires once per failing
    archive/ref, on the same memoized path as the warning it accompanies.
    """
    log_summary(
        logger,
        "Reading image failed",
        level=logging.WARNING,
        archive=ref.source,
        ref=ref.entry,
        exc=f"{type(exc).__name__}: {exc}",
    )


def _pipeline_outcome(result: ProcessingResult) -> str:
    """Classify a finished run for its ``Pipeline end`` receipt.

    Cancellation is checked FIRST: a cancelled result carries
    ``CANCELLED_ERROR`` in ``errors``, so ``success`` is already False for it
    and the two would otherwise be indistinguishable in the log — which is
    exactly the distinction a "0 cards" report needs.
    """
    if CANCELLED_ERROR in result.errors:
        return "cancelled"
    return "success" if result.success else "failed"


if TYPE_CHECKING:
    from PIL import Image

    from anki_miner.interfaces.expression_audio import ExpressionAudioFetcher
    from anki_miner.interfaces.sentence_audio import SentenceAudioFetcher
    from anki_miner.languages.profile import LanguageProfile
    from anki_miner.models import LineLemmas
    from anki_miner.models.reading import ImageRef, ReadingDocument
    from anki_miner.services.audio_packs.registry import AudioPackRegistry
    from anki_miner.services.dictionary.registry import DictionaryRegistry
    from anki_miner.services.frequency.multi_frequency_service import MultiFrequencyService
    from anki_miner.services.frequency.registry import FrequencySourceRegistry
    from anki_miner.services.known_word_db import KnownWordDB
    from anki_miner.services.pitch_accent.multi_pitch_service import MultiPitchAccentService
    from anki_miner.services.pitch_accent.registry import PitchSourceRegistry
    from anki_miner.services.stats_service import StatsService
    from anki_miner.services.word_list_service import WordListService
    from anki_miner.services.wordset_service import WordsetService
    from anki_miner.services.youtube_fetcher import YouTubeFetcherService


def _resolve_identity(override: str | None, default: str) -> str:
    """Return ``override`` when supplied (non-None), else ``default``.

    Preserves the historical ``is not None`` semantics so an explicit empty
    string is honored as-is.
    """
    return override if override is not None else default


def _format_timestamp(seconds: float) -> str:
    """Format a float-second offset as ``HH:MM:SS`` (negative clamps to zero)."""
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _position_label(seconds: float, unit_labels: Mapping[int, str] | None) -> str:
    """Where a word starting at *seconds* sits in the source, as one string.

    A reading run stamps the unit index as a dummy ``start_time`` and carries
    its own human labels, so a label wins there; a video run has none and falls
    back to the HH:MM:SS timestamp. A miss or an empty label falls back the same
    way, never a ``KeyError``.

    ONE formula, deliberately: the card's Source field and the curator's
    Position column both call it, so what the user sorted on is what the card
    gets (Issue #129).
    """
    label = unit_labels.get(int(seconds)) if unit_labels else None
    return label or _format_timestamp(seconds)


def _attach_position_labels(words: list[TokenizedWord], unit_labels: Mapping[int, str] | None) -> None:
    """Set ``position_label`` on ``words`` and on their sentence candidates.

    Must run AFTER :meth:`WordFilterService.attach_sentence_candidates`: a
    candidate is a ``dataclasses.replace`` of its parent onto ANOTHER line, so
    it inherits the parent's label and would print the wrong position the
    moment the user picked it. ``attach_line_unknown_counts`` stamps candidates
    for the same reason.

    Mutates in place; display/sort-only data for the curator (Issue #129).
    """
    for word in words:
        word.position_label = _position_label(word.start_time, unit_labels)
        for candidate in word.sentence_candidates:
            candidate.position_label = _position_label(candidate.start_time, unit_labels)


# Strips a contiguous trailing run of ``[...]`` groups and resolution parens such
# as ``(1080p)`` or ``(BD 1920x1080 HEVC)``, plus an optional ``-ReleaseGroup``
# suffix (Issue #83). ``[^\]]*`` / ``[^()]*`` (no nesting) confine the match to a
# *trailing* block, so mid-title brackets like ``[Blu-ray]`` and a year paren like
# ``(2019)`` survive. Labels are short (file stems), so the lookahead is cheap.
_ARR_METADATA_RE = re.compile(
    r"\s*(?:(?:\[[^\]]*\]|\((?=[^()]*(?<!\d)\d{3,4}(?:[pP]|[xX×]\d{3,4}))[^()]*\))\s*)+(?:-\S+)?\s*$"
)
# One leading fansub tag (``[SubsPlease] Title``). Applied after the trailing strip.
# Only a tag with no space: a bracket with words in it reads as a title such as
# ``[Oshi no Ko] 01``. Also skipped when nothing but a dash or nothing at all
# would follow it.
_LEADING_GROUP_RE = re.compile(r"^\s*\[[^\]\s]*\]\s*")

_OFFLINE_DICTIONARY_REQUIRED_MESSAGE = (
    "No usable offline dictionary is installed. Use Tools → Download Recommended Resources or Settings → Dictionaries."
)

_FFMPEG_REQUIRED_MESSAGE = "ffmpeg was not found. Install it, then mine again."
#: ``gui/utils/run_failure.py`` recognises these two by their words.
_NO_PICTURE_MESSAGE = "This file has no video picture."
_VIDEO_UNREADABLE_MESSAGE = "This video file cannot be read."


def wait_for_anki_sync(anki_service: AnkiService, presenter: PresenterProtocol, cancelled: Callable[[], bool]) -> None:
    """Wait for a sync Anki is running, and say so while waiting (I1-015).

    Raises:
        OperationCancelled: *cancelled* reported true during the wait.
        AnkiBusyError: Anki was still syncing after ``BUSY_WAIT_S``.
    """
    anki_service.wait_until_free(
        BUSY_WAIT_S,
        cancelled,
        on_wait=lambda: presenter.show_info(
            QCoreApplication.translate("EpisodeProcessor", "Waiting for Anki to finish syncing…")
        ),
    )
    if cancelled():
        raise OperationCancelled(CANCELLED_ERROR)


def verify_card_target_when_free(
    anki_service: AnkiService, presenter: PresenterProtocol, cancelled: Callable[[], bool]
) -> None:
    """``verify_card_target``, waiting first if Anki turns it away because it is syncing."""
    try:
        anki_service.verify_card_target()
    except AnkiBusyError:
        wait_for_anki_sync(anki_service, presenter, cancelled)
        anki_service.verify_card_target()


def require_usable_offline_provider(
    config: AnkiMinerConfig,
    definition_service: DefinitionService,
    *,
    bypass_skips: bool = True,
) -> None:
    """Fail standard mining when no non-empty offline dictionary can serve it.

    A ``bypass_optional_filters`` run skips this only while ``bypass_skips``
    holds (the golden contract). Deck Builder passes False: definition existence
    is an integrity gate (R2), so its builds need a dictionary too.
    """
    if config.bypass_optional_filters and bypass_skips:
        return
    if not definition_service.has_usable_offline_provider():
        raise SetupError(_OFFLINE_DICTIONARY_REQUIRED_MESSAGE)


def sanitize_source_label(label: str) -> str:
    """Remove release metadata from a source label, leaving the human-readable title.

    Drops the trailing *arr block (``[WEBRip-1080p][JA]-Trix``), a trailing
    resolution paren (``(1080p)``) and one leading fansub tag (``[SubsPlease]``).
    """
    label = _ARR_METADATA_RE.sub("", label).strip()
    rest = _LEADING_GROUP_RE.sub("", label, count=1)
    if rest and rest[0] not in "-–—":
        return rest
    return label


def _source_label(series: str, episode: str) -> str:
    """``series — episode`` for the Source field, each part sanitized on its own.

    The episode stem carries its own fansub tag, which would otherwise sit
    mid-label after the separator where the leading-tag strip cannot see it. A
    part that sanitizes to nothing is kept as written: a folder named only
    ``[Oshi no Ko]`` is a title, not release metadata.
    """
    parts = ((sanitize_source_label(part) or part.strip()) for part in (series, episode))
    return " — ".join(part for part in parts if part)


def _episode_tag_values(series: str, episode: str) -> dict[str, str]:
    """Tag-token values for a video, audiobook or subtitle source (F-03).

    Each part is cleaned like the Source label (:func:`_source_label`): release
    metadata stripped, and a part that cleans to nothing kept as written.
    """
    return {
        "series": sanitize_source_label(series) or series.strip(),
        "episode": sanitize_source_label(episode) or episode.strip(),
        "volume": "",
    }


def _document_tag_values(document: ReadingDocument) -> dict[str, str]:
    """Tag-token values for a reading source (F-03).

    A manga's mokuro volume is ``{volume}``. A book's, pasted text's or Anki
    deck's ``series`` is a constant ("Books", "Text") or repeats the title, so
    its title is ``{series}``. A subtitle file reads like a video.
    """
    if document.kind == "manga":
        return {"series": document.series.strip(), "episode": "", "volume": document.episode.strip()}
    if document.kind == "subtitle":
        return _episode_tag_values(document.series, document.episode)
    return {"series": document.episode.strip(), "episode": "", "volume": ""}


def reading_cleanup(document: ReadingDocument) -> bool:
    """Whether *document*'s units get the video path's annotation strip + regex filter.

    Only the per-cue kinds (subtitle files, an Anki deck's subtitle lines) do;
    manga/OCR and book text pass through. The ``subtitle_cleanup`` of
    ``parse_text_units`` and ``reading_entries``.
    """
    return document.kind in ("subtitle", "deck")


def _online_run_identity(site: str, video_id: str) -> tuple[str, str]:
    """(series, episode) a fetched video is recorded under in stats and receipts.

    YouTube keeps ``YouTube`` / ``YT:<id>``, the identity every recorded
    YouTube run already carries. Another site uses its own name, so a Bilibili
    run does not file under YouTube.
    """
    if site == "YouTube":
        return "YouTube", f"YT:{video_id}"
    return site, f"{site}:{video_id}"


def _build_lemma_context(words: list[TokenizedWord]) -> dict[str, str]:
    """Map each word's ``mined_form`` to its UniDic lemma for the definition /
    glossary batches' Rule A′ homograph scope.

    A kana front (mined_form ゆう, lemma 言う) resolves only through the
    dictionary's folded-reading scan, where score ranking prefers the wrong
    same-reading homograph (有/夕/結う over 言う); the lemma names the lexeme
    the tokenizer actually chose. Identity pairs carry no signal and an empty
    lemma (fully-OOV shapes) has nothing to point at, so both are skipped.
    First-seen wins for duplicate mined_forms, mirroring the batches' own
    first-reading-wins dedup.
    """
    context: dict[str, str] = {}
    for w in words:
        if w.lemma and w.lemma != w.mined_form:
            context.setdefault(w.mined_form, w.lemma)
    return context


def _note_dropped(
    drops: dict[str, NotMinedReason] | None,
    reason: NotMinedReason | Callable[[TokenizedWord], NotMinedReason],
    before: list[TokenizedWord],
    after: list[TokenizedWord],
) -> None:
    """Record, under ``reason``, every word ``before`` held that a filter's ``after`` lost.

    Compared by card front, never identity: i+1 and the cue merge hand back
    re-made words for the ones they keep, and phase 1 made fronts unique. The
    first reason a front gets stands. A stand-in filter (a test double) that
    returns no list records nothing rather than a wrong answer.
    """
    if drops is None or not isinstance(before, list) or not isinstance(after, list):
        return
    kept = {word.mined_form for word in after}
    for word in before:
        if word.mined_form not in kept:
            drops.setdefault(word.mined_form, reason if isinstance(reason, NotMinedReason) else reason(word))


def _log_sentence_moves(event: str, before: list[TokenizedWord], after: list[TokenizedWord]) -> None:
    """One receipt for the words a sentence picker moved to another of their lines (F-06, F-07).

    A moved word comes back re-made (``WordFilterService._swap_word_to_line``);
    a word left where it was comes back as the same object. A stand-in filter
    (a test double) that returns no list logs nothing.
    """
    if not isinstance(after, list):
        return
    unchanged = {id(word) for word in before}
    moved = sum(1 for word in after if id(word) not in unchanged)
    if moved:
        log_summary(logger, event, moved=moved, words=len(after))


#: ``last_word_drops`` / ``AnkiService.last_not_created`` states as not-mined reasons.
_WORD_DROP_REASONS = {"media_failed": NotMinedReason.MEDIA_FAILED, "no_definition": NotMinedReason.NO_DEFINITION}
_NOT_CREATED_REASONS = {
    "duplicate": NotMinedReason.ANKI_DUPLICATE,
    "refused": NotMinedReason.ANKI_FAILED,
    "uncertain": NotMinedReason.ANKI_FAILED,
}

#: MS-28 (ruling R21): the language check samples a run's first content words
#: (phase 1's first-appearance order), stays silent below a minimum sample, and
#: warns when fewer than this share of them have a dictionary entry. A correct
#: Japanese run sits near 98 % (the owner's 2026-09 logs: 1-15 no-definition
#: rejects per 255-1095 unique words); a file in another language falls far
#: below half.
_LANGUAGE_CHECK_SAMPLE = 200
_LANGUAGE_CHECK_MIN_WORDS = 30
_LANGUAGE_CHECK_FLOOR = 0.5

#: Seconds between looks while a reviewed run waits for Anki; also how long
#: Cancel can take to be noticed there.
_ANKI_WAIT_POLL_S = 1.0


def _build_pos_context(words: list[TokenizedWord]) -> dict[str, str]:
    """Map each word's ``mined_form`` to its token's part of speech for the
    definition / glossary batches' row rank (``DictKeyFolding.sense_rank``).

    wty rows of one headword differ only by part of speech and import order, so
    the POS is what opens a verb's card on its verb row. First-seen wins, like
    :func:`_build_lemma_context`; a token with no POS is skipped.
    """
    context: dict[str, str] = {}
    for w in words:
        if w.pos:
            context.setdefault(w.mined_form, w.pos)
    return context


@dataclass
class _EpisodeContext:
    """Mutable accumulator carried through the five phase helpers.

    Stores the immutable inputs every phase needs (timing, identity, file
    strings) plus a small set of accumulator fields that ``build_result``
    reads when constructing the final ``ProcessingResult``. Each phase
    helper returns its own outputs explicitly; ``ctx`` is intentionally a
    thin state holder, not a god-object.
    """

    start_time: float
    video_file_str: str
    subtitle_file_str: str
    episode_name: str
    series_name: str
    source_label: str

    # Reading-tab only (Issue: Reading tab): maps a unit index (= int of the
    # dummy start_time) to its human page/chapter/cue label ("p.42" / "1:23").
    # None on the video path (process_episode, where phase5 keeps the HH:MM:SS
    # timestamp format); set by process_reading for manga/novels/subtitles.
    unit_labels: dict[int, str] | None = None

    #: F-03: ``series`` / ``episode`` / ``volume`` for the tag tokens, taken
    #: from this item's source at construction. Empty on a context built by
    #: hand (tests), which renders every token empty.
    tag_values: dict[str, str] = field(default_factory=dict)

    #: Which entry point started this run ("episode" / "reading" / "youtube").
    #: Rendered on both halves of the run's ``Pipeline start``/``Pipeline end``
    #: receipt so a phase count can be tied back to the run that produced it.
    kind: str = "episode"
    #: Ordered ``Pipeline start`` fields, or ``None`` when an OUTER entry point
    #: (``process_youtube_url``) already logged this run's receipt and owns the
    #: matching ``Pipeline end``. ``None`` is what keeps a delegated run from
    #: stamping a second receipt.
    receipt: dict[str, Any] | None = None

    # Accumulator fields populated as phases progress.
    #: The user chose this run's words, so they are worth waiting for Anki.
    reviewed: bool = False
    errors: list[str] = field(default_factory=list)
    total_words_found: int = 0
    new_words_found: int = 0
    # Words that survived the known-vocabulary filter (the "%n new word(s) to
    # mine" count), snapshotted before the optional filters shrink the set. Lets
    # the terminal no-mineable-words message tell "already in Anki" (0 survivors)
    # apart from "removed by active filters" (survivors, then filtered out).
    candidate_words_found: int = 0
    comprehension_percentage: float = 0.0
    #: Phase 2 has computed ``comprehension_percentage``. Until then the item has
    #: no assessed words: its results report 0 found, so a Stop during parsing or
    #: a phase-2 failure does not count as 0% known in the run's View details.
    known_share_assessed: bool = False
    difficulty_total_words: int = 0
    difficulty_unknown_words: int = 0
    # Every lemma the learner doesn't know, snapshotted BEFORE the optional
    # filters shrink the set (Issue #74's basis). Phase 2 stamps it; the
    # curation step reads it to count unknowns per line. Empty on any path
    # that never reached phase 2.
    unknown_lemmas: set[str] = field(default_factory=set)
    # The same snapshot as card fronts: the key i+1 and the curator's unknowns
    # column count on (UniDic folds 撮る onto 取る's lemma; known-ness is per front).
    unknown_fronts: set[str] = field(default_factory=set)
    #: The fronts phase 2's exclusion left (every card in Anki). Equal to
    #: ``unknown_fronts`` unless F-01's reviewed-only box widens that scoring
    #: basis; the season mine pass re-checks its subset against this one, so
    #: a word with an unreviewed card is never mined twice.
    mineable_fronts: set[str] = field(default_factory=set)
    # Which whitelist entries this item reached (Settings -> Word Filters): phase
    # 2 stamps the entries and the already-known ones; None when no whitelist
    # is in effect. The mined ones are added at the result funnel
    # (_stamp_whitelist_coverage), not here - a cancelled result never comes
    # through build_result.
    whitelist_coverage: WhitelistCoverage | None = None
    #: Why each word this item saw made no card, filled in pipeline order (first
    #: reason wins); phases 3-5 are read at the run's exit by _stamp_not_mined.
    not_mined: dict[str, NotMinedReason] = field(default_factory=dict)
    #: Set where the run turns out to have nothing to card.
    zero_cards_reason: ZeroCardsReason | None = None

    def build_result(self, **overrides: Any) -> ProcessingResult:
        """Construct a ProcessingResult from accumulated state.

        ``overrides`` lets the caller stamp values that aren't part of the
        default accumulator (e.g. ``cards_created``, ``card_ids``) or
        override the accumulated defaults (e.g. force ``errors``).
        """
        defaults: dict[str, Any] = {
            "total_words_found": self.total_words_found if self.known_share_assessed else 0,
            "new_words_found": self.new_words_found if self.known_share_assessed else 0,
            "cards_created": 0,
            "errors": list(self.errors),
            "elapsed_time": time.time() - self.start_time,
            "comprehension_percentage": self.comprehension_percentage,
            "video_file": self.video_file_str,
            "subtitle_file": self.subtitle_file_str,
            "zero_cards_reason": self.zero_cards_reason,
        }
        defaults.update(overrides)
        return ProcessingResult(**defaults)


@dataclass
class _Phase2Counts:
    """Phase 2's per-run counters, in the order the ``Phase 2 filter`` summary logs them.

    Field order IS the log order: ``_phase2_filter`` splats ``asdict(counts)``
    into that summary, and tests read the line by field name. Each phase-2 step
    fills in its own fields; a step that never runs leaves them at 0.
    """

    frequency_ranked: int = 0
    known_hits: int = 0
    known_db_added: int = 0
    known_db_total: int = 0
    frequency_rejects: int = 0
    word_list_rejects: int = 0
    script_rejects: int = 0
    wordset_rejects: int = 0
    episode_rejects: int = 0
    duplicate_sentence_rejects: int = 0
    i_plus_one_rejects: int = 0
    sentence_length_rejects: int = 0
    whitelist_force_includes: int = 0
    no_definition_rejects: int = 0
    duplicate_expression_rejects: int = 0


class EpisodeProcessor:
    """Orchestrate processing of a single episode."""

    #: Backing store for :attr:`profile`. A CLASS attribute so it is readable on
    #: an instance built with ``EpisodeProcessor.__new__`` — a pre-existing test
    #: does that and hand-sets only the collaborators its phase needs, so
    #: ``__init__`` never runs and no instance attribute exists.
    _profile: LanguageProfile | None = None
    #: Whether a ``bypass_optional_filters`` run also skips the dictionary gates
    #: (definition viability and the offline-dictionary preflight). True keeps
    #: the golden contract's bypass path, where phase 5 is the skip point; Deck
    #: Builder sets False, because those are integrity gates (R2), not the
    #: optional filters a build ignores. Not a setting: the caller decides.
    bypass_skips_dictionary_gates: bool = True
    #: Whether a run that cuts media first makes sure ffmpeg is there. The --api
    #: sets False: it checks once per call, and its dry run cuts nothing.
    preflight_ffmpeg: bool = True

    def __init__(
        self,
        config: AnkiMinerConfig,
        subtitle_parser: SubtitleParserService,
        word_filter: WordFilterService,
        media_extractor: MediaExtractorService,
        definition_service: DefinitionService,
        anki_service: AnkiService,
        presenter: PresenterProtocol,
        pitch_accent_service: MultiPitchAccentService | None = None,
        frequency_service: MultiFrequencyService | None = None,
        known_word_db: KnownWordDB | None = None,
        word_list_service: WordListService | None = None,
        wordset_service: WordsetService | None = None,
        stats_service: StatsService | None = None,
        youtube_fetcher: YouTubeFetcherService | None = None,
        expression_audio_fetcher: ExpressionAudioFetcher | None = None,
        dictionary_registry: DictionaryRegistry | None = None,
        frequency_registry: FrequencySourceRegistry | None = None,
        pitch_registry: PitchSourceRegistry | None = None,
        audio_pack_registry: AudioPackRegistry | None = None,
        sentence_audio_fetcher: SentenceAudioFetcher | None = None,
        owns_lookup_services: bool = True,
        *,
        profile: LanguageProfile | None = None,
        run_temp_root: Path | None = None,
    ):
        """Initialize the episode processor.

        Args:
            config: Configuration
            subtitle_parser: Subtitle parsing service
            word_filter: Word filtering service
            media_extractor: Media extraction service
            definition_service: Definition lookup service
            anki_service: Anki integration service
            presenter: Output presenter
            pitch_accent_service: Optional pitch accent lookup service
            frequency_service: Optional word frequency lookup service
            known_word_db: Optional local known word database
            word_list_service: Optional word blacklist/whitelist service
            wordset_service: Optional bundled name wordset filter service (Issue #59)
            stats_service: Optional statistics recording service
            youtube_fetcher: Optional YouTube fetcher service. Required for
                ``process_youtube_url``; unused by ``process_episode``.
            expression_audio_fetcher: Optional pronunciation audio fetcher
                (Issue #73). Only consulted in Phase 3 when the
                ``expression_audio`` Anki field is mapped (non-empty).  ``None``
                is only valid for test construction; the service factory always
                provides a (possibly empty-chain) fetcher.
            dictionary_registry: Optional loaded registry backing the 4.0
                schema-staleness backstop (``check_resource_staleness``). The
                service factory injects the same handle that built the provider
                chain; ``None`` (test construction / callers that skip the gate)
                disables the backstop for dictionaries.
            frequency_registry: Optional loaded frequency registry, same role.
                ``None`` whenever frequency is inactive, which is also when it
                must not be gated.
            pitch_registry: Optional loaded pitch registry, same role and same
                inactive-means-ungated rule.
            audio_pack_registry: Optional loaded audio pack registry, same role.
                ``None`` whenever the expression_audio field is unmapped or no
                pack entry is enabled — the same inactive-means-ungated rule.
            sentence_audio_fetcher: Optional sentence-TTS fetcher. Consulted
                ONLY by ``process_reading`` phase 3' (reading sources have no
                source audio); video/YouTube/audiobook paths never touch it.
                Gated by ``_reading_tts_active``. ``None`` is only valid for
                test construction; the service factory always provides a
                (possibly empty-chain) fetcher.
            owns_lookup_services: When False, this processor was built over a
                worker-owned :class:`SharedLookupServices` bundle and must NOT
                close the definition/frequency sqlite handles in ``close()`` /
                ``release_dictionary_resources()`` — the sharing worker's
                ``finally`` owns that teardown (frequency providers do NOT
                lazily reopen after close, so a between-items close would
                silently kill frequency data for the rest of the run). Default
                True preserves the per-run ownership of every other caller.
            profile: Optional language profile driving the phase-2 probe's
                candidate ladder and the phase-5 render hooks. ``None``
                resolves it from ``config.language``, which is what every
                pre-existing construction site (and every test) gets.
            run_temp_root: Where each run's temp folder is created. ``None``
                (every caller but the ``--api`` runs) is the system temp dir;
                the API passes a folder inside its caller-owned run folder.
        """
        self.config = config
        self._run_temp_root = run_temp_root
        #: Per mined_form of this run's phase-3 words, the mapped cuts
        #: ("picture", "audio") that produced no file. Reset per run.
        self.last_media_missing: dict[str, list[str]] = {}
        #: This run's words the phase-2 offline-definition probe removed. Reset per run.
        self.last_definition_rejects: list[TokenizedWord] = []
        #: Per mined_form of this run's curated words that never reached
        #: create_cards_batch: "media_failed" (phase 3 kept none of its
        #: required cuts) or "no_definition" (phase 5 found no definition).
        #: The --api result's word statuses read both. Reset per run.
        self.last_word_drops: dict[str, str] = {}
        #: This run's phase-2 duplicate-expression losers, each with the card front
        #: it merged into, in source order. The --api result's `filter` reads it.
        #: Reset per run.
        self.last_collapsed: list[tuple[TokenizedWord, str]] = []
        #: F-04: the translation cues this processor picked per video when the
        #: user chose no file (None = looked, found nothing). Kept for the
        #: processor's life, so a season's pre-pass and mine pass pick once and
        #: the curator reads the same cues the cards get.
        self._auto_translations: dict[Path, list[tuple[float, float, str]] | None] = {}
        # Resolved, not required: every existing caller builds this positionally
        # or by the create_episode_processor kwargs, and ja is the only profile
        # until Stage 2.
        self.profile = profile if profile is not None else get_profile(config.language)
        self.subtitle_parser = subtitle_parser
        self.word_filter = word_filter
        self.media_extractor = media_extractor
        self.definition_service = definition_service
        self.anki_service = anki_service
        self.presenter = presenter
        self.pitch_accent_service = pitch_accent_service
        self.frequency_service = frequency_service
        self.known_word_db = known_word_db
        self.word_list_service = word_list_service
        self.wordset_service = wordset_service
        self.stats_service = stats_service
        self._youtube_fetcher = youtube_fetcher
        self.expression_audio_fetcher = expression_audio_fetcher
        self.sentence_audio_fetcher = sentence_audio_fetcher
        self._dictionary_registry = dictionary_registry
        self._frequency_registry = frequency_registry
        self._pitch_registry = pitch_registry
        self._audio_pack_registry = audio_pack_registry
        self.owns_lookup_services = owns_lookup_services
        self._cancelled = False
        # Per-run external cancel source (e.g. a worker's threading.Event
        # ``is_set``), installed/removed by process_episode around each run
        # when the caller passes ``cancel_event`` (queue workers do;
        # process_youtube_url forwards its own event down). Worker paths must
        # NOT set the sticky ``_cancelled`` flag: this processor instance is
        # reused across runs (the tabs build it once) and ``_cancelled`` is
        # only reset in __init__, so a sticky flag set on run N would poison
        # run N+1. Dropping the reference in a ``finally`` makes the bridge
        # per-run by construction.
        self._external_cancel: Callable[[], bool] | None = None
        #: The app's workers set this: a closed Anki after a word review is waited
        #: out, so the choices survive. Off for the command line, where nobody
        #: may be there to open Anki.
        self.waits_for_anki_after_review = False
        # What _parse_sentence passes as subtitle_cleanup: each entry point sets
        # it to what its own phase-1 parse used, so the curator's sentence editor
        # and _materialize_sentence_edits tokenise the way the run did.
        self._sentence_parse_cleanup = False
        # Expression/sentence-audio stage (the one seam the god-module keep
        # verdict sanctions). The processor still constructs and closes the
        # fetchers; AudioStage only orchestrates the fetch loops. It reads a
        # LIVE cancelled callable (``lambda: self.cancelled``) so it always
        # honors the current run's external-cancel bridge, never a snapshot.
        self._audio_stage = AudioStage(
            config=config,
            presenter=presenter,
            cancelled=lambda: self.cancelled,
            expression_audio_fetcher=expression_audio_fetcher,
            sentence_audio_fetcher=sentence_audio_fetcher,
        )

    @property
    def profile(self) -> LanguageProfile:
        """The run's language profile — the ONE place this processor answers
        "what language is this".

        Every phase reads this attribute; no phase re-resolves
        ``get_profile(self.config.language)`` for itself, which is how the
        phase-2 script filter used to disagree with the phase-2 probe and the
        phase-5 hook loop when a caller injected a profile.

        Lazy, because the fallback has to survive an instance that skipped
        ``__init__`` (see :attr:`_profile`).
        """
        profile = self._profile
        if profile is None:
            profile = self._profile = get_profile(self.config.language)
        return profile

    @profile.setter
    def profile(self, profile: LanguageProfile) -> None:
        self._profile = profile

    def cancel(self) -> None:
        """Request cancellation of processing."""
        self._cancelled = True

    @property
    def cancelled(self) -> bool:
        """Check if cancellation has been requested.

        True when :meth:`cancel` was called (sticky; file-based worker path)
        or when the active run's external cancel source — installed by
        :meth:`process_episode` from a caller-supplied ``cancel_event`` —
        reports set.
        """
        if self._cancelled:
            return True
        external = self._external_cancel
        return external is not None and external()

    def wait_for_anki(self, progress_callback: ProgressCallback | None = None) -> bool:
        """Wait until Anki answers. False when the run was cancelled first."""
        message = QCoreApplication.translate("EpisodeProcessor", "Anki is not running. Open Anki to continue.")
        self.presenter.show_warning(message)
        if progress_callback:
            progress_callback.on_start(0, message)
        while not self.cancelled:
            time.sleep(_ANKI_WAIT_POLL_S)
            if self.anki_service.collection_answers():
                return True
        return False

    def _create_cards(
        self, ctx: _EpisodeContext, card_data: list[CardPayload], progress_callback: ProgressCallback | None
    ) -> list[int]:
        """``create_cards_batch``, repeated once Anki is open again after a review.

        Only while no note was submitted: repeating after that could add cards twice.
        """
        while True:
            try:
                return self.anki_service.create_cards_batch(card_data, progress_callback)
            except AnkiConnectionError as e:
                if (
                    not (ctx.reviewed and self.waits_for_anki_after_review and is_anki_closed_error(e))
                    or self.anki_service.anki_write_state is not AnkiWriteState.NO_NOTE_WRITE
                ):
                    raise
                if not self.wait_for_anki(progress_callback):
                    return []

    @property
    def _reading_tts_active(self) -> bool:
        """Delegating alias for :attr:`AudioStage.reading_tts_active`.

        The gate logic (the four-part reading-TTS gate) lives on the audio
        stage; this property stays here because ``process_reading`` (band
        registration) and the tests reach it on the processor.
        """
        return self._audio_stage.reading_tts_active

    # ------------------------------------------------------------------
    # Dictionary-resource facade
    #
    # GUI callers (mining tabs, Settings → Remove dictionary) need exactly
    # two things from the dictionary stack: the offline lookup the curation
    # dialog calls, and a way to drop sqlite handles (Issue #30 file locks).
    # These wrappers keep that contract on the processor so tabs never reach
    # two levels deep into ``definition_service`` internals.
    # ------------------------------------------------------------------

    @property
    def offline_lookup_fn(self) -> Callable[..., list[tuple[str, str]]]:
        """Offline-dictionary lookup for interactive UI (curation dialog).

        Bound form of :meth:`DefinitionService.lookup_all_offline`: takes a
        word, returns ``(provider_name, html)`` per offline provider hit.
        """
        return self.definition_service.lookup_all_offline

    @property
    def parse_sentence_fn(self) -> Callable[[str], list[TokenizedWord]]:
        """Per-sentence mining parse for interactive UI (the curator's sentence editor).

        Bound form of :meth:`_parse_sentence`. Handed to the Word Curator the way
        ``offline_lookup_fn`` is, and used by :meth:`_materialize_sentence_edits`
        itself — one parser on both sides, so the words the editor offers are the
        words the card gets.
        """
        return self._parse_sentence

    def word_on_line(
        self,
        word: TokenizedWord,
        line: tuple[float, float, str],
        span: tuple[int, int],
        *,
        reading: str | None = None,
    ) -> TokenizedWord:
        """``word`` rebuilt on one subtitle line at ``span``, ranked again.

        The ``--api`` curation callback's word made from its line (API.md), called
        while this run is parked in its curation step, like :attr:`parse_sentence_fn`.
        Re-ranked for the reason :meth:`_materialize_sentence_edits` re-ranks:
        phase 2 never ranked it.
        """
        rebuilt = self.word_filter.word_on_line(word, line, span, reading=reading)
        self._attach_frequency([rebuilt])
        return rebuilt

    @property
    def expression_audio_curation_fn(self) -> Callable[[TokenizedWord, Callable[[], bool] | None], bool] | None:
        """The Word Curator's expression-audio prefetch, or None when inactive.

        Handed to the curator the way :attr:`offline_lookup_fn` and
        :attr:`parse_sentence_fn` are: a bound callable off this run's own
        services, read on the GUI thread while this processor's worker is
        parked in the curation gate. ``None`` hides the curator's Audio column.
        """
        return self._audio_stage.curation_fetch_fn

    def _parse_sentence(self, text: str) -> list[TokenizedWord]:
        """Tokenise one sentence into mineable words through the run's parser.

        ``parse_text_units`` over a single ``ReadingUnit``: the same normalisation,
        inclusion gate and emit path as a real parse, with dummy timing (index 0)
        that :func:`resolve_sentence_edit` overwrites from the original word.
        """
        units = [ReadingUnit(text=text, index=0, location_label="")]
        words, _line_index, _counts = self.subtitle_parser.parse_text_units(
            units, False, subtitle_cleanup=self._sentence_parse_cleanup
        )
        return words

    def release_dictionary_resources(self) -> None:
        """Close dictionary provider handles held by the definition service.

        Drops per-dict ``index.sqlite`` connections so Settings → Remove /
        Re-import can delete the folder (Issue #30, Win11 file-lock). The
        service re-opens the chain lazily on the next lookup, so calling
        this on an idle processor is always safe; callers are responsible
        for not invoking it mid-run.

        The per-run frequency sources hold their own ``index.sqlite`` handles,
        so they are released here too (idempotent; safe when absent).

        The expression-audio fetcher chain is closed unconditionally, even
        when the lookup services are worker-owned: ``SharedLookupServices``
        never holds an audio fetcher, so this processor is always the sole
        owner of its persistent audio-pack handles (PB3) — Settings → Word Audio
        panel's pack-removal ``rmtree`` needs them released regardless of
        ``owns_lookup_services``.

        The definition/frequency handles below are skipped when the lookup
        services are worker-owned (``owns_lookup_services=False``): only the
        owner closes those shared handles, in its end-of-run ``finally``.
        """
        if self.expression_audio_fetcher is not None:
            close = getattr(self.expression_audio_fetcher, "close", None)
            if callable(close):
                with suppressed(logger, "expression audio fetcher close"):
                    close()
        # S23: the parser holds the language's engine (Arabic's analyzer is ~400 MB), and this
        # processor is retained by the finished run's worker, so a language switch frees nothing
        # unless the reference goes here. Above the worker-owned return: the engine is per-parser,
        # never a shared lookup handle. getattr: most of the suite builds this processor with a
        # duck-typed parser.
        release_tagger = getattr(self.subtitle_parser, "release_tagger", None)
        if callable(release_tagger):
            release_tagger()
        if not self.owns_lookup_services:
            return
        self.definition_service.close()
        if self.frequency_service is not None:
            self.frequency_service.close()

    def close(self) -> None:
        """Release ALL per-run resources held by this processor.

        Closes the dictionary provider sqlite handles AND the expression-audio
        fetcher's ``requests.Session`` (when an audio fetcher is present).

        A fresh ``EpisodeProcessor`` is built for every mining run, but its
        resources were never released, so on Windows the leaked sqlite handles
        and audio Session sockets from run N accumulate and collide with run
        N+1's GUI-thread service construction — the app hard-freezes when a
        user mines single episodes back-to-back in one session. The mining tabs
        and the batch queue worker call this between sequential runs to drop
        those handles/sockets before any new ones are opened. Safe only on an
        idle processor; callers must not invoke it mid-run.
        """
        # DEBUG-logged so a Windows reporter can confirm whether close() (vs the
        # subsequent processor build) is where a back-to-back mine blocks.
        logger.debug("closing processor resources")
        # Worker-owned shared lookup services are NOT closed here — frequency
        # providers never reopen after close, so a between-items close would
        # strip frequency data from every later queue item. The owning worker
        # closes the bundle once, in its end-of-run finally.
        if self.owns_lookup_services:
            self.definition_service.close()
            if self.frequency_service is not None:
                self.frequency_service.close()
        if self.expression_audio_fetcher is not None:
            close = getattr(self.expression_audio_fetcher, "close", None)
            if callable(close):
                with suppressed(logger, "expression audio fetcher close"):
                    close()
        if self.sentence_audio_fetcher is not None:
            close = getattr(self.sentence_audio_fetcher, "close", None)
            if callable(close):
                with suppressed(logger, "sentence audio fetcher close"):
                    close()
        logger.debug("closed processor resources")

    def _allocate_run_temp_folder(self) -> Path:
        """Create an isolated temp directory for a single episode run.

        Each call returns a fresh, uniquely-named directory under the
        system temp root. If ANKI_MINER_KEEP_TEMP is set in the
        environment, the directory is created under
        self.config.media_temp_folder instead so the user can inspect
        intermediate files; in that case cleanup is also skipped by
        process_episode's finally block.
        """
        if os.environ.get("ANKI_MINER_KEEP_TEMP"):
            base = self.config.media_temp_folder
            ensure_directory(base)
            run_dir = base / f"run_{uuid.uuid4().hex[:8]}"
            run_dir.mkdir(parents=True, exist_ok=True)
            return run_dir

        # An API run keeps its temp media inside its own run folder, so a killed
        # call leaves nothing elsewhere; every other caller passes None (system temp).
        if self._run_temp_root is not None:
            self._run_temp_root.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="anki_miner_", dir=self._run_temp_root))

    def _make_cancelled_result(
        self,
        start_time: float,
        total_words_found: int = 0,
        new_words_found: int = 0,
        cards_created: int = 0,
        comprehension_percentage: float = 0.0,
    ) -> ProcessingResult:
        """Create a ProcessingResult for a cancelled operation."""
        return ProcessingResult(
            total_words_found=total_words_found,
            new_words_found=new_words_found,
            cards_created=cards_created,
            errors=[CANCELLED_ERROR],
            elapsed_time=time.time() - start_time,
            comprehension_percentage=comprehension_percentage,
        )

    def _cancelled_result_from_ctx(self, ctx: _EpisodeContext) -> ProcessingResult:
        """Cancellation result populated from the accumulator ctx.

        Carries phase 2's comprehension: View details aggregates each item's own
        known share, so a cancelled item reporting 0 would drag the run down.
        """
        return self._make_cancelled_result(
            ctx.start_time,
            total_words_found=ctx.total_words_found if ctx.known_share_assessed else 0,
            new_words_found=ctx.new_words_found if ctx.known_share_assessed else 0,
            comprehension_percentage=ctx.comprehension_percentage,
        )

    def _announce_stage(
        self,
        progress_callback: ProgressCallback | None,
        index: int,
        name: str,
    ) -> None:
        """Say which of the five pipeline stages this run has reached.

        The pipeline knows its stage position exactly, and knows nothing
        whatever about how the stages compare in duration. Stage weights used
        to supply that missing comparison as constants; because they were
        guesses the bar raced through short stages and then sat on a long one.
        Both channels therefore carry the position and nothing else: the
        presenter writes the log line, the per-run callback updates the run's
        own state.

        Args:
            progress_callback: The run's progress callback, if it has one.
            index: 1-based stage position.
            name: The stage's own name.
        """
        self.presenter.show_stage(index, PIPELINE_STAGE_COUNT, name)
        if progress_callback is not None:
            progress_callback.on_stage(index, PIPELINE_STAGE_COUNT, name)

    def _no_words_message(self, texts: Iterable[str], *, reading: bool = False) -> str:
        """The zero-word warning, naming a wrong-language subtitle when that is the cause.

        "No words found in subtitles" was the whole story of the first zh
        YouTube report (v3.0.0): the zh-Hans track carried no Chinese, the
        tokenizer rejected every token, and nothing said the track itself was
        the problem. When no line carries the mining language's script, say so
        - the one zero-word case the user can act on (another track, another
        file) without opening the log.

        ``reading`` swaps in the document wording: ``process_reading`` passes
        ``subtitle_file_str=""`` and parses a mokuro volume, an EPUB/txt book or
        a text paste, so a zero-word run there has no subtitles to blame.
        """
        lines = [text for text in texts if text]
        if lines:
            profile = get_profile(config_language(self.config))
            if not any(profile.script.contains_target_script(text) for text in lines):
                return tr_format(
                    (
                        QCoreApplication.translate("EpisodeProcessor", "This document contains no %1 text")
                        if reading
                        else QCoreApplication.translate("EpisodeProcessor", "Subtitles contain no %1 text")
                    ),
                    profile.display_name,
                )
        if reading:
            return QCoreApplication.translate("EpisodeProcessor", "No words found in this document")
        return QCoreApplication.translate("EpisodeProcessor", "No words found in subtitles")

    def _report_no_mineable_words(self, ctx: _EpisodeContext) -> None:
        """Emit the terminal message when no mineable words remain.

        Distinguishes the two ways the set empties: the known-vocabulary filter
        finding zero survivors ("already in Anki") versus survivors that the
        optional filters then removed entirely. The old code always said "already
        in Anki", which misattributed a frequency-cutoff wipe as a re-mine /
        known-words problem. Wording is filter-agnostic: the emptying filter
        varies by path (frequency, word list, script type, dedup, i+1, sentence
        length on the video path; reading occurrence floor on the reading path),
        so it does not enumerate a specific list.
        """
        if ctx.candidate_words_found > 0:
            ctx.zero_cards_reason = (
                ZeroCardsReason.NO_DEFINITION
                if len(self.last_definition_rejects) == ctx.candidate_words_found
                else ZeroCardsReason.FILTERED
            )
            self.presenter.show_warning(
                tr_format(
                    QCoreApplication.translate(
                        "EpisodeProcessor",
                        "All %1 new word(s) were removed by active filters — no cards created",
                    ),
                    ctx.candidate_words_found,
                )
            )
        else:
            # Never drop this line: Issue #20's reporter re-mined an episode and
            # took the silent zero-card run for a broken card option.
            # Kept byte-identical to ``gui.utils.result_copy.nothing_new_to_mine``
            # (D47-B). Orchestration must not import the GUI, so the sentence is
            # duplicated rather than shared; ``test_result_copy`` fails if the two
            # drift apart.
            ctx.zero_cards_reason = ZeroCardsReason.ALL_KNOWN
            self.presenter.show_info(
                QCoreApplication.translate("EpisodeProcessor", "No cards created. Every word is already known.")
            )

    def _season_subset_still_unknown(self, ctx: _EpisodeContext, subset: list[TokenizedWord]) -> list[TokenizedWord]:
        """The season curator's subset minus what this mine pass now knows (T3).

        ``ctx.mineable_fronts`` is this pass's post-known snapshot over the same
        file, so a curated word an earlier episode's mine pass just carded (or
        its kana spelling, under the kana-variant rule) drops out exactly as it
        would in per-pair Batch. Nothing else re-judges the subset. It is the
        exclusion snapshot, not the i+1 basis: with F-01's reviewed-only box on,
        a just-carded word is still unreviewed and must not be mined again.
        """
        kept = [word for word in subset if word.mined_form in ctx.mineable_fronts]
        ctx.new_words_found = len(kept)
        if len(kept) < len(subset):
            logger.info("season mine pass: %d curated word(s) known since the season curator", len(subset) - len(kept))
        if kept:
            self.presenter.show_info(
                QCoreApplication.translate("EpisodeProcessor", "Mining %n selected word(s)", "", len(kept))
            )
        else:
            ctx.zero_cards_reason = ZeroCardsReason.ALL_KNOWN
            self.presenter.show_info(
                QCoreApplication.translate("EpisodeProcessor", "No cards created. Every word is already known.")
            )
        return kept

    def _parse_rejects(self) -> dict[str, NotMinedReason]:
        """The parse just run's turned-away fronts (a copy: the curator re-parses)."""
        rejects = getattr(self.subtitle_parser, "last_parse_rejects", None)
        return dict(rejects) if isinstance(rejects, dict) else {}

    def _report_ambiguous_readings(self) -> None:
        """Emit one per-parse receipt for real-token reading mismatches."""
        count = getattr(self.subtitle_parser, "ambiguous_reading_count", 0)
        if type(count) is not int or count <= 0:
            return
        self.presenter.show_warning(
            tr_format(
                QCoreApplication.translate(
                    "EpisodeProcessor",
                    "%1 word(s) have more than one reading — the parsed reading was kept.",
                ),
                count,
            )
        )

    def _wants_line_index(self) -> bool:
        """Whether phase 2 reads the per-line index even with no curator in the run.

        i+1 picks each word's line from it, one card per sentence moves a word
        whose line is taken to another of its lines (F-06), and the
        best-sentence pick ranks a word's lines (F-07). Without the index each
        falls back silently (i+1 would drop every word). A curator asks for the
        index on its own (``want_line_index``).
        """
        config = self.config
        return bool(config.use_i_plus_one_filter or config.deduplicate_sentences or config.pick_best_sentence)

    def _phase1_parse(
        self,
        ctx: _EpisodeContext,
        subtitle_file: Path,
        progress_callback: ProgressCallback | None = None,
        want_line_index: bool = False,
        subtitle_offset: float | None = None,
    ) -> tuple[list[TokenizedWord], list[LineLemmas] | None]:
        """Phase 1: parse subtitles into tokenized words (and optionally a line index).

        Returns the raw parse output; mutates ``ctx.total_words_found``. The
        line index is built when phase 2 reads it (:meth:`_wants_line_index`)
        OR when a caller asks via ``want_line_index`` (interactive curation
        uses it to offer alternative example sentences per word).

        ``subtitle_offset`` is this run's offset; ``None`` leaves the parser on
        its own ``config.subtitle_offset``.
        """
        self._announce_stage(
            progress_callback,
            1,
            QCoreApplication.translate("EpisodeProcessor", "Parsing subtitles"),
        )
        self.presenter.show_info(
            tr_format(QCoreApplication.translate("EpisodeProcessor", "Subtitles: %1"), subtitle_file.name)
        )
        line_index: list[LineLemmas] | None = None
        if self._wants_line_index() or want_line_index:
            all_words, line_index = self.subtitle_parser.parse_subtitle_file_with_index(subtitle_file, subtitle_offset)
        else:
            all_words = self.subtitle_parser.parse_subtitle_file(subtitle_file, subtitle_offset)
        ctx.not_mined.update(self._parse_rejects())
        self._report_ambiguous_readings()
        self.presenter.show_success(
            QCoreApplication.translate("EpisodeProcessor", "Found %n unique word(s)", "", len(all_words))
        )
        ctx.total_words_found = len(all_words)
        represented_lines = len(self.subtitle_parser.parse_raw_entries(subtitle_file, subtitle_offset))
        produced_tokens = sum(self.subtitle_parser.count_lemmas(subtitle_file).values())
        log_summary(
            logger,
            "Phase 1 parse",
            lines=represented_lines,
            tokens=produced_tokens,
            unique=len(all_words),
        )
        return all_words, line_index

    def _register_op_ed_chapters(self, video_file: Path, subtitle_file: Path, subtitle_offset: float | None) -> None:
        """Tell the parser which of the video's chapters to leave out (F-08 step 2).

        Runs before phase 1 so the parse, the line index and line expansion
        read the same lines. The Word Curator builds its own parser for its
        context and registers the same ranges there (X, L3b README Post-merge
        item 6). Off with the switch (strict ``is True``, as for a test's
        MagicMock config). The video's chapters
        apply to an external subtitle file too: they are media time, and the
        run's offset puts the file's cues on that timeline. Audiobooks passes
        the audio file, which has no moving picture, so its chapters skip nothing.
        """
        if self.config.skip_opening_ending is not True:
            return
        ranges = op_ed_skip_ranges(video_file, resolve_ffprobe(self.config))
        offset = self.config.subtitle_offset if subtitle_offset is None else subtitle_offset
        self.subtitle_parser.set_skip_ranges(subtitle_file, ranges, offset=offset)
        if ranges:
            self.presenter.show_info(
                QCoreApplication.translate(
                    "EpisodeProcessor", "Skipping lines in %n opening, ending or preview chapter(s)", "", len(ranges)
                )
            )

    def _active_whitelist(self) -> WordListService | None:
        """The whitelist service when force-include is in effect for this run.

        The same gate the parser's rescue is built under (``active_whitelist``).
        """
        return active_whitelist(self.config, self.word_list_service)

    def _attach_frequency(self, words: list[TokenizedWord]) -> int:
        """Stamp frequency_sources / frequency_rank / frequency_harmonic_rank in place.

        Returns the number of words at least one source ranked. ``0`` (and no
        mutation) without an available frequency service. Phase 2 calls this over
        the whole parse; ``_materialize_sentence_edits`` calls it again over the
        rebuilt words only, since their rank belonged to the spelling the user
        replaced.

        Keyed on mined_form (the card-front spelling), NOT lemma: unidic's
        canonical lemma collapses kanji variants (懸ける/賭ける/架ける → 掛ける),
        so lemma-keyed lookups gave every variant the common spelling's rank.
        Per-spelling sources (JPDB) carry distinct rows per orthography — query
        the spelling the card actually shows. Reading-scope so homographs stop
        inheriting each other's ranks; hiragana-normalize so a katakana subtitle
        reading matches a hiragana-stored frequency reading. One batched
        per-source fetch for the whole word list (an IN-clause query per source
        instead of one query per word), then derive min + harmonic locally via
        the pure min_rank/harmonic_rank helpers — a single lookup_all_many feeds
        both scalars.
        """
        if not (self.frequency_service and self.frequency_service.is_available()):
            return 0
        pairs: list[tuple[str, str | None]] = [
            (
                word.mined_form,
                katakana_to_hiragana(word.expression_reading or word.lemma_reading or word.reading),
            )
            for word in words
        ]
        all_sources = self.frequency_service.lookup_all_many(pairs)
        # Whole-result miss-only lemma fallback (mirrors the JPod101
        # audio retry ladder): fires only when NO source attests the
        # spelling and the alternate differs by okurigana over the same
        # kanji stem. A different-kanji UniDic lemma may be another
        # homograph and must never supply this card's rank. Deliberately
        # NOT per-source: a per-source cascade would re-inject the lemma
        # rank from any source lacking the per-spelling row, and since
        # frequency_rank = min_rank(sources) gates the top-N filter,
        # that low lemma rank would keep a rare variant above the
        # max_frequency_rank cutoff it should now fall past. Known edge:
        # a spelling attested ONLY by a categorical source (JLPT band,
        # CATEGORICAL_RANK sentinel) counts as attested and suppresses the
        # numeric lemma fallback — accepted for breakdown uniformity;
        # unreachable for per-spelling numeric sources.
        fallback_indexes = [
            i
            for i, (word, sources) in enumerate(zip(words, all_sources, strict=True))
            if not sources
            and word.lemma
            and word.lemma != word.mined_form
            and _differs_by_okurigana_only(word.mined_form, word.lemma)
        ]
        if fallback_indexes:
            fallback_pairs: list[tuple[str, str | None]] = [
                (
                    words[i].lemma,
                    katakana_to_hiragana(words[i].lemma_reading or words[i].reading),
                )
                for i in fallback_indexes
            ]
            for i, sources in zip(
                fallback_indexes, self.frequency_service.lookup_all_many(fallback_pairs), strict=True
            ):
                all_sources[i] = sources
        for word, sources in zip(words, all_sources, strict=True):
            word.frequency_sources = sources
            word.frequency_rank = min_rank(sources)
            word.frequency_harmonic_rank = harmonic_rank(sources)
        return sum(1 for w in words if w.frequency_rank is not None)

    def _lookup_alternate(self, word: TokenizedWord) -> str:
        """The ``orth_base`` a lookup-miss ladder receives for *word* (phase-2 probe and phase-5 context).

        A mined-form policy may name it (``lookup_alternate``, read by getattr
        like ``expression_tracks_surface``): a lemma-fronted language hands the
        ladder the token SURFACE, the only place its surface rungs (casefolded
        surface, an enclitic strip) can start. Without the attribute - ja, ko,
        zh - this is the pre-existing safe alternate verbatim: the lemma when it
        equals the front or changes only trailing okurigana over the same kanji
        stem, else ``""`` (a different-kanji lemma can name another homograph).
        """
        policy_alternate = getattr(self.profile.mined_form, "lookup_alternate", None)
        if policy_alternate is not None:
            return str(policy_alternate(word) or "")
        lemma = word.lemma
        if lemma and (lemma == word.mined_form or _differs_by_okurigana_only(word.mined_form, lemma)):
            return lemma
        return ""

    def _phase2_filter(
        self,
        ctx: _EpisodeContext,
        all_words: list[TokenizedWord],
        line_index: list[LineLemmas] | None,
        progress_callback: ProgressCallback | None = None,
        occurrence_counts: dict[str, int] | None = None,
        min_occurrence: int = 1,
        *,
        collapse: bool = True,
    ) -> list[TokenizedWord]:
        """Phase 2: attach frequency data, filter against known vocab, apply optional filters.

        Mutates ``ctx.new_words_found`` and ``ctx.comprehension_percentage``.
        Stages difficulty stats for a successful terminal result.

        ``collapse=False`` leaves the within-run duplicate collapse to the caller:
        ``process_episode`` runs it after the automatic cue merge, whose caps and
        re-dedup are per-word droppers that must act before this lossy selector
        (P2, audit L2-001). The reading path and the golden contract keep it here.
        """
        counts = _Phase2Counts()

        # Attach frequency data if available (mutates words in-place). Each word
        # gets the per-source breakdown (frequency_sources) for the card display,
        # the min rank (frequency_rank) that drives the top-N filter, and the
        # harmonic-mean rank (frequency_harmonic_rank) that drives the sort field.
        if self.frequency_service and self.frequency_service.is_available():
            ranked_count = self._attach_frequency(all_words)
            counts.frequency_ranked = ranked_count
            self.presenter.show_info(
                tr_format(
                    QCoreApplication.translate("EpisodeProcessor", "Frequency data: %1/%2 words ranked"),
                    ranked_count,
                    len(all_words),
                )
            )

        # Filter against existing vocabulary.
        self._announce_stage(
            progress_callback,
            2,
            QCoreApplication.translate("EpisodeProcessor", "Filtering against known vocabulary"),
        )
        unknown_words = self._phase2_known_words(all_words, counts, drops=ctx.not_mined)
        _note_dropped(ctx.not_mined, NotMinedReason.KNOWN, all_words, unknown_words)
        self.presenter.show_success(
            QCoreApplication.translate("EpisodeProcessor", "%n new word(s) to mine", "", len(unknown_words))
        )
        # Snapshot the post-known-vocab survivor count before optional filters
        # shrink it, so the terminal message can distinguish "already in Anki"
        # from "removed by active filters".
        ctx.candidate_words_found = len(unknown_words)

        # Whitelist coverage (the run-end "not mined" report). Taken here -
        # after the known-vocab subtraction, BEFORE the definition-viability
        # filter and the force-include partition below - so an entry whose
        # every match was already known reads as known, and anything dropped
        # from here on (no dictionary entry, curator, Anki duplicate) reads as
        # not mined. Compared as entry strings, so object identity through the
        # filters is irrelevant.
        coverage_wls = self._active_whitelist()
        if coverage_wls is not None:
            entries = coverage_wls.whitelist_entries()
            if entries:
                fold = self.profile.dedup_fold
                present = whitelist_hits(folded_pairs(((w.mined_form, w.lemma) for w in all_words), fold), coverage_wls)
                candidate = whitelist_hits(
                    folded_pairs(((w.mined_form, w.lemma) for w in unknown_words), fold), coverage_wls
                )
                ctx.whitelist_coverage = WhitelistCoverage(entries, known=present - candidate)

        # Comprehension percentage.
        comprehension = ((len(all_words) - len(unknown_words)) / len(all_words)) * 100 if all_words else 0.0
        self.presenter.show_info(
            tr_format(
                QCoreApplication.translate("EpisodeProcessor", "Comprehension: %1% of words already known"),
                f"{comprehension:.1f}",
            )
        )
        ctx.comprehension_percentage = comprehension
        ctx.known_share_assessed = True

        # Issue #74: snapshot the full unknown-lemma set before optional
        # filters (frequency, word-list, script-type, wordset) shrink it.
        # The i+1 check must see ALL words the learner doesn't know, not
        # just the mineable ones.
        # F-01: with Word Filters → "Count a word as known only after its card
        # has been reviewed" on, a word whose card is still new counts as
        # unknown here (i+1, the curator's unknowns column) while the exclusion
        # above still keeps it from being mined again.
        scoring_words = self._phase2_scoring_unknown(all_words, unknown_words)
        all_unknown_lemmas = {w.lemma for w in scoring_words}
        # Parsed lines are counted by card front (P4): known-ness was decided
        # per front, so a known 取る must not count as unknown beside 撮る.
        all_unknown_fronts = {w.mined_form for w in scoring_words}
        # The curator's "Unknowns in line" column counts against this same
        # basis, so the column and the i+1 filter can never disagree.
        ctx.unknown_lemmas = all_unknown_lemmas
        ctx.unknown_fronts = all_unknown_fronts
        ctx.mineable_fronts = {w.mined_form for w in unknown_words}

        viable = self._phase2_definition_viability(unknown_words, counts)
        _note_dropped(ctx.not_mined, NotMinedReason.NO_DEFINITION, unknown_words, viable)
        unknown_words = viable

        # Whitelist force-include (partition-then-merge). A whitelisted lemma is
        # a true force-include: it bypasses every optional COVERAGE filter below
        # (frequency, blacklist, script-type, name-wordsets, reading
        # occurrence counts, dedup, i+1, sentence-length). Definition viability
        # already ran above, so force-included words remain subject to it. We
        # split them out here and merge them back just before the within-run
        # duplicate collapse.
        # Gated on bypass_optional_filters so a bypass run — which already
        # includes everything — is unchanged.
        # One exception: a kana spelling matched only through a listed lemma
        # (丁度 forcing ちょうど) stays subject to the script filter, so it goes
        # to the rest and is dropped there under SCRIPT_FILTER.
        forced_include: list[TokenizedWord] = []
        whitelist_service = self._active_whitelist()
        if whitelist_service is not None:
            forced_include, unknown_words = self.word_filter.partition_whitelisted(
                unknown_words,
                whitelist_service,
                script_options=enabled_script_options(self.profile.script, self.config),
            )
            counts.whitelist_force_includes = len(forced_include)

        unknown_words = self._phase2_coverage_filters(
            unknown_words,
            line_index,
            all_unknown_lemmas,
            all_unknown_fronts,
            occurrence_counts,
            min_occurrence,
            counts,
            drops=ctx.not_mined,
        )

        # Merge force-included whitelist words back in before within-run
        # duplicate collapse. Prepend so a forced word wins its mined_form slot in the
        # within-run duplicate collapse below (which keeps the first occurrence)
        # — this makes force-include hold even in the rare cross-lemma homograph
        # collision (a forced verb's orth_base equal to a distinct noun's
        # surface). The tradeoff is that the forced word keeps its own parse-time
        # sentence rather than the collided rest word's (possibly i+1-swapped)
        # one, which is correct for "mine this word as-is".
        if forced_include:
            unknown_words = forced_include + unknown_words
            self.presenter.show_info(
                QCoreApplication.translate(
                    "EpisodeProcessor",
                    "Whitelist: force-included %n word(s)",
                    "",
                    len(forced_include),
                )
            )

        if collapse:
            collapsed = self._phase2_collapse_duplicates(unknown_words, counts)
            _note_dropped(ctx.not_mined, NotMinedReason.SAME_CARD, unknown_words, collapsed)
            unknown_words = collapsed
        summary = asdict(counts)
        if not collapse:
            # The caller collapses later and logs its own receipt for it.
            del summary["duplicate_expression_rejects"]

        # Stage the pre-filter comprehension counts. ``_run_pipeline`` commits
        # them only after the body returns a successful terminal result.
        ctx.difficulty_total_words = len(all_words)
        ctx.difficulty_unknown_words = ctx.candidate_words_found
        ctx.new_words_found = len(unknown_words)
        log_summary(
            logger,
            "Phase 2 filter",
            **{"in": len(all_words), "out": len(unknown_words), **summary},
        )
        return unknown_words

    def _phase2_known_words(
        self,
        all_words: list[TokenizedWord],
        counts: _Phase2Counts,
        *,
        drops: dict[str, NotMinedReason] | None = None,
    ) -> list[TokenizedWord]:
        """Phase 2: drop the words the learner already knows; return the rest.

        Known means in Anki, in the known-words DB (synced from Anki first when
        that DB is on), or on the user ignore list. Fills ``counts.known_hits``
        and the two ``known_db_*`` counters. A front in ``drops`` (the parse's
        turned-away tokens) that is known is re-recorded as known: the known
        check outranks the whitelist, so whitelisting it would not mine it.
        """
        if self.config.include_known_words:
            # "Include everything" mode (set by the e2e harness's no-Anki
            # mode): skip known-words subtraction entirely — including the
            # Issue #42 user ignore list — and mine all words that passed
            # POS/subtype filtering. This intentionally re-cards words the
            # user already knows.
            self.presenter.show_info(QCoreApplication.translate("EpisodeProcessor", "Including words already known"))
            unknown_words = all_words
        else:
            # User-curated ignore list (Issue #42): always applied on the normal
            # mining path, regardless of the use_known_words_db toggle. The DB
            # object is always present now, but the file may not exist for users
            # who never added a word — is_available guards.
            # A locked/raising known_words.db (Manage-Known-Words dialog open, or a
            # second concurrent run holding the file) must NOT abort the run — the
            # same T-19 rationale as the guarded writes below. Each read is wrapped;
            # on failure we drop the user ignore list and fall back to Anki's
            # existing vocabulary, warning and continuing rather than bubbling the
            # sqlite3.OperationalError into process_episode's generic except.
            # Only the first failure loses words the user marked, so only it is said.
            user_words: set[str] = set()
            if self.known_word_db and self.known_word_db.is_available():
                try:
                    user_words = self.known_word_db.get_words_by_source("user")
                except (sqlite3.Error, OSError) as e:
                    logger.warning(
                        "Could not read the user ignore list from known_words.db (%s); proceeding without it this run.",
                        e,
                    )
                    self.presenter.show_warning(
                        QCoreApplication.translate(
                            "EpisodeProcessor",
                            "Your known-words list could not be read. "
                            "Words you marked as known may appear in this run.",
                        )
                    )

            if self.config.use_known_words_db and self.known_word_db and self.known_word_db.is_available():
                try:
                    known_words = self.known_word_db.get_known_words()
                    # Sync with Anki to keep DB up to date. Pass the pre-fetched
                    # ``known_words`` so the DB skips its internal scan; merge the
                    # diff in-memory below to avoid a post-sync re-read.
                    anki_vocab = self.anki_service.get_existing_vocabulary()
                    added, total = self.known_word_db.sync_with_anki(anki_vocab, existing=known_words)
                    counts.known_db_added = added
                    counts.known_db_total = total
                    if added > 0:
                        self.presenter.show_info(
                            tr_format(
                                QCoreApplication.translate(
                                    "EpisodeProcessor", "Known word DB synced: %1 new words (%2 total)"
                                ),
                                added,
                                total,
                            )
                        )
                        known_words = known_words | (anki_vocab - known_words)
                except (sqlite3.Error, OSError) as e:
                    logger.warning(
                        "Could not access known_words.db (%s); falling back to Anki's "
                        "existing vocabulary for this run.",
                        e,
                    )
                    known_words = self.anki_service.get_existing_vocabulary()
            else:
                known_words = self.anki_service.get_existing_vocabulary()

            vocabulary = known_words | user_words
            unknown_words = self._drop_known_card_fronts(
                self.word_filter.filter_unknown(all_words, vocabulary), vocabulary
            )
            counts.known_hits = len(all_words) - len(unknown_words)
            if drops:
                known = self.word_filter.known_forms(list(drops), vocabulary)
                if isinstance(known, set):
                    drops.update(dict.fromkeys(known, NotMinedReason.KNOWN))
        return unknown_words

    def _phase2_scoring_unknown(
        self, all_words: list[TokenizedWord], unknown_words: list[TokenizedWord]
    ) -> list[TokenizedWord]:
        """The words that count as unknown when scoring lines (F-01, owner ruling R3).

        ``unknown_words`` (phase 2's exclusion: every card in Anki) unless the
        reviewed-only box is on. Then the same subtraction runs again from
        ``all_words`` against the knowledge set — reviewed cards, the user list
        and the cache rows flagged reviewed — and this run flags the reviewed
        forms in the cache. A failed review query falls back to every card
        with one warning (``collect_knowledge_forms``). The "include known
        words" harness mode subtracts nothing either way.
        """
        if not self.config.known_from_reviewed_cards or self.config.include_known_words:
            return unknown_words
        knowledge = collect_knowledge_forms(
            self.known_word_db,
            self.config,
            self.anki_service.get_existing_vocabulary(),
            self.anki_service.get_reviewed_vocabulary,
            record_reviews=True,
        )
        return self._drop_known_card_fronts(self.word_filter.filter_unknown(all_words, knowledge), knowledge)

    def _drop_known_card_fronts(self, words: list[TokenizedWord], known: set[str]) -> list[TokenizedWord]:
        """``words`` minus those a render hook cards under a front already known (audit L1-004).

        ko writes an all-Hanja word (學校) under KRDICT's hangul headword (학교),
        so Anki's first field is not the ``mined_form`` ``filter_unknown``
        compared. A hook offering the optional ``card_front`` (see
        ``CardRenderHook``) names that front from an offline lookup, and asks
        for it only for a word it can move, so a profile without one (every
        one but ko) looks nothing up.

        ``lookup_all_offline`` lists each provider's exact hit before its
        fallback hits, and its fallback candidates come from the profile's
        lookup strategy, which for ko yields none without an orth_base: so
        ``hits[0]`` is the first offline provider's exact hit, the row phase 4
        renders when that provider leads the chain.
        """
        probes = [
            (type(hook).__name__, probe)
            for hook in self.profile.render_hooks
            if callable(probe := getattr(hook, "card_front", None))
        ]
        if not probes or not words:
            return words
        fold = self.profile.dedup_fold

        def offline_definition(word: TokenizedWord) -> str:
            hits = self.definition_service.lookup_all_offline(word.mined_form, word.lemma, word.pos)
            return hits[0][1] if hits else ""

        def front_is_known(word: TokenizedWord) -> bool:
            for name, probe in probes:
                try:
                    front = probe(word.mined_form, lambda: offline_definition(word))
                except Exception:
                    # As in phase 5's hook loop: one bad hook must not fail the run.
                    logger.warning("Render hook %s failed to name a card front", name, exc_info=True)
                    continue
                if front and (front if fold is None else fold(front)) in known:
                    return True
            return False

        return [word for word in words if not front_is_known(word)]

    def _phase2_definition_viability(
        self, unknown_words: list[TokenizedWord], counts: _Phase2Counts
    ) -> list[TokenizedWord]:
        """Phase 2: drop the words no offline dictionary can define; return the rest.

        Fills ``counts.no_definition_rejects``.
        """
        # Offline definition existence filter. Drops words with no entry in any
        # OFFLINE dictionary so the curation dialog never surfaces words that
        # can never become cards (they would otherwise be silently skipped at
        # Phase 5). Offline-only by design: matches the curator's no-network
        # def-pane. The probe itself is definition_viable.
        # Runs before every lossy sentence selector so an undefined first word
        # cannot erase a definition-backed sentence-mate. An integrity gate (R2):
        # a bypass_optional_filters run skips it only while
        # bypass_skips_dictionary_gates holds (the golden contract, where phase
        # 5 stays the skip point); Deck Builder keeps it, so its preview and
        # curator count only cardable words.
        if unknown_words and not (self.config.bypass_optional_filters and self.bypass_skips_dictionary_gates):
            viable = self.definition_viable(unknown_words)
            kept_words = [w for w, keep in zip(unknown_words, viable, strict=True) if keep]
            self.last_definition_rejects = [w for w, keep in zip(unknown_words, viable, strict=True) if not keep]
            dropped = [w.mined_form for w in self.last_definition_rejects]
            unknown_words = kept_words
            counts.no_definition_rejects = len(dropped)
            if dropped:
                # The presenter names ten; the log names fifty. Which words the
                # offline probe rejected is the whole diagnosis when a dictionary
                # is installed but indexed under the wrong spellings, and ten is
                # too few to see the pattern.
                log_summary(
                    logger,
                    "Definitions missing",
                    level=logging.DEBUG,
                    phase=2,
                    count=len(dropped),
                    words=capped(dropped),
                )
                preview = ", ".join(dropped[:10])
                more = f" (+{len(dropped) - 10} more)" if len(dropped) > 10 else ""
                self.presenter.show_warning(
                    tr_format(
                        QCoreApplication.translate(
                            "EpisodeProcessor",
                            "Skipped %1 words missing from your offline dictionaries: %2%3",
                        ),
                        len(dropped),
                        preview,
                        more,
                    )
                )
        return unknown_words

    def definition_viable(self, words: list[TokenizedWord]) -> list[bool]:
        """Per word, whether an offline dictionary defines it: phase 2's integrity probe (R2).

        Also the ``--api`` dry run's check for a word made from its line, which
        never went through phase 2.
        """
        # Probes mined_form plus only same-kanji, okurigana-only lemma
        # alternates; a different-kanji UniDic lemma may be another homograph.
        # Exact misses also use the same rules-validated deinflection candidates
        # as Phase 4, so 帰れる can qualify through 帰る without trusting 返る.
        safe_alternates = [self._lookup_alternate(w) for w in words]
        probe_terms = list(
            {
                term
                for w, alternate in zip(words, safe_alternates, strict=True)
                for term in (w.mined_form, alternate)
                if term
            }
        )
        has_def = self.definition_service.has_offline_definitions(probe_terms) or {}
        # Candidate ladder comes from the PROFILE, never from
        # definition_service: pre-existing tests stub that service with a
        # bare MagicMock and assert on this probe's contents, so routing
        # here through it would starve the probe. JaLookupStrategy is a
        # pure delegate to DefinitionService._fallback_candidates, so the
        # Japanese terms are byte-identical to the pre-profile static call.
        fallback_candidates = [
            (
                []
                if has_def.get(w.mined_form) or has_def.get(alternate)
                else self.profile.lookup.candidates(w.mined_form, alternate, None)
            )
            for w, alternate in zip(words, safe_alternates, strict=True)
        ]
        fallback_probe = list(
            dict.fromkeys(candidate for candidates in fallback_candidates for candidate in candidates)
        )
        deinflection_hits = (
            self.definition_service.offline_deinflection_terms_exist(fallback_probe) if fallback_probe else set()
        ) or set()
        viable = [
            bool(
                has_def.get(w.mined_form)
                or has_def.get(alternate)
                or any(term in deinflection_hits for term, _conditions in candidates)
            )
            for w, alternate, candidates in zip(
                words,
                safe_alternates,
                fallback_candidates,
                strict=True,
            )
        ]
        return viable

    def _warn_if_wrong_language(self, all_words: list[TokenizedWord]) -> None:
        """MS-28 (ruling R21): warn when few of the run's first words have a dictionary entry.

        A subtitle or text in another language than the one being mined parses
        into words the mining language's dictionaries mostly lack. The check
        probes the first :data:`_LANGUAGE_CHECK_SAMPLE` phase-1 words (known
        ones included) with phase 2's own probe, :meth:`definition_viable`, so
        "has an entry" means what the no-definition gate means, and warns in the
        Activity Log below :data:`_LANGUAGE_CHECK_FLOOR`. A warning only: the
        run goes on.

        Silent when fewer than :data:`_LANGUAGE_CHECK_MIN_WORDS` words were
        parsed (too few to judge), when no usable offline dictionary is loaded
        (nothing to measure against), and on a bypass run that skips the
        dictionary gates (the golden contract), like the no-definition gate.
        """
        if self.config.bypass_optional_filters and self.bypass_skips_dictionary_gates:
            return
        sample = all_words[:_LANGUAGE_CHECK_SAMPLE]
        if len(sample) < _LANGUAGE_CHECK_MIN_WORDS:
            return
        if not self.definition_service.has_usable_offline_provider():
            return
        hits = sum(self.definition_viable(sample))
        log_summary(logger, "Language check", sampled=len(sample), hits=hits, floor=_LANGUAGE_CHECK_FLOOR)
        if hits >= _LANGUAGE_CHECK_FLOOR * len(sample):
            return
        self.presenter.show_warning(
            tr_format(
                QCoreApplication.translate(
                    "EpisodeProcessor",
                    "Only %1% of the first %2 words have an entry in your dictionaries. "
                    "Is this file in the language you are mining?",
                ),
                round(hits * 100 / len(sample)),
                len(sample),
            )
        )

    def _check_picture(self, video_file: Path) -> None:
        """Fail before the word review when every card needs a picture the file cannot give.

        Not on an API run, which checks its video itself (and a dry run cuts nothing).
        """
        if not self.preflight_ffmpeg or not self.config.anki_fields.get("picture"):
            return
        has_picture = self.media_extractor.has_picture(video_file)
        if has_picture is None:
            raise AnkiMinerException(_VIDEO_UNREADABLE_MESSAGE)
        if has_picture is False:
            raise AnkiMinerException(_NO_PICTURE_MESSAGE)

    def _warn_if_other_audio(self, video_file: Path, audio_track_override: int | None) -> None:
        """Warn when the clips will come from a track not in the mining language (I1-012)."""
        if not self.config.anki_fields.get("audio"):
            return
        track = self.media_extractor.unmatched_audio_track(video_file, audio_track_override)
        if not isinstance(track, AudioStream):
            return
        language = self.profile.english_name
        if track.language_tag in (None, "und"):
            message = tr_format(
                QCoreApplication.translate("EpisodeProcessor", "No %1 audio track found. Using track %2."),
                language,
                track.audio_index + 1,
            )
        else:
            message = tr_format(
                QCoreApplication.translate("EpisodeProcessor", "No %1 audio track found. Using track %2 (%3)."),
                language,
                track.audio_index + 1,
                audio_track_language_name(track.language_tag),
            )
        self.presenter.show_warning(message)

    def _phase2_coverage_filters(
        self,
        unknown_words: list[TokenizedWord],
        line_index: list[LineLemmas] | None,
        all_unknown_lemmas: set[str],
        all_unknown_fronts: set[str],
        occurrence_counts: dict[str, int] | None,
        min_occurrence: int,
        counts: _Phase2Counts,
        *,
        drops: dict[str, NotMinedReason] | None = None,
    ) -> list[TokenizedWord]:
        """Phase 2: run the coverage filters in order; return the words they keep.

        Frequency band, word lists, script type, name wordsets, the reading
        occurrence floor, i+1, the best-sentence pick (F-07), sentence dedup,
        then sentence length. Dedup and i+1 never both run, so their order is
        free; the best-sentence pick sits after i+1 (it refines i+1's line) and
        before dedup (which then sees the chosen lines). Whitelist
        force-included words never reach here. Fills each filter's reject
        counter.
        """
        # Frequency rank band. Gate on an actually-loaded NUMERIC frequency
        # source — NOT just a configured bound, and NOT is_available(). With
        # no source (or only a categorical one, e.g. a JLPT-band dict whose rows
        # all carry CATEGORICAL_RANK), no word gets a numeric rank, so every word
        # keeps frequency_rank=None and filter_by_frequency drops every None-ranked
        # word (word_filter.py) — a configured cutoff would then silently wipe 100%
        # of words and produce zero cards. has_numeric_source() is True only when a
        # non-categorical source is loaded, which is the sole case the cutoff can
        # meaningfully apply.
        freq_low = self.config.min_frequency_rank
        freq_high = self.config.max_frequency_rank
        if (
            (freq_low > 0 or freq_high > 0)
            and self.frequency_service
            and self.frequency_service.has_numeric_source()
            and not self.config.bypass_optional_filters
        ):
            before = len(unknown_words)
            previous = unknown_words
            unknown_words = self.word_filter.filter_by_frequency(
                unknown_words,
                freq_high,
                min_rank=freq_low,
                keep_unranked=self.config.frequency_keep_unranked,
            )
            _note_dropped(
                drops,
                lambda word: NotMinedReason.UNRANKED if word.frequency_rank is None else NotMinedReason.FREQUENCY,
                previous,
                unknown_words,
            )
            filtered_out = before - len(unknown_words)
            counts.frequency_rejects = filtered_out
            if filtered_out > 0:
                self.presenter.show_info(self._frequency_filter_notice(filtered_out, freq_low, freq_high))
        elif (freq_low > 0 or freq_high > 0) and not self.config.bypass_optional_filters:
            # Band configured but no frequency source is loaded: skip it (it
            # would drop every word) and tell the user it is inert, so they add a
            # source instead of silently getting zero cards.
            #
            # ``sources`` is the half the user-facing text cannot carry: a chain
            # that loaded only a CATEGORICAL source reaches here too, and
            # "no frequency source is loaded" reads as a lie to someone looking
            # at their configured JLPT list.
            log_summary(
                logger,
                "Frequency cutoff ignored",
                level=logging.WARNING,
                low=freq_low,
                high=freq_high,
                sources=self._loaded_frequency_source_names(),
            )
            self.presenter.show_warning(
                QCoreApplication.translate(
                    "EpisodeProcessor",
                    "Frequency cutoff ignored — no ranked frequency source is loaded (Settings → Frequency).",
                )
            )

        # Word list (blacklist/whitelist) filter.
        if self.word_list_service and self.word_list_service.is_available() and not self.config.bypass_optional_filters:
            before = len(unknown_words)
            previous = unknown_words
            unknown_words = self.word_filter.filter_by_word_lists(unknown_words, self.word_list_service)
            _note_dropped(drops, NotMinedReason.BLACKLIST, previous, unknown_words)
            filtered_out = before - len(unknown_words)
            counts.word_list_rejects = filtered_out
            if filtered_out > 0:
                self.presenter.show_info(
                    tr_format(
                        QCoreApplication.translate("EpisodeProcessor", "Word list filter: removed %1 words"),
                        filtered_out,
                    )
                )

        # Script-type filter (for ja: hiragana-only / katakana-only). Issue #57.
        # For ja the guard is equivalent to the old two-boolean `or` — neither
        # box ticked derives an empty set, so the block is skipped exactly as
        # before — and the derived ids are the same three the old body applied.
        # The keyword is SPLATTED, not spelled out: ja omits it (the filter's
        # own None path re-derives the identical set from the two booleans), so
        # the ja call shape stays byte-identical down to the test doubles.
        script_options = enabled_script_options(self.profile.script, self.config)
        if script_options and not self.config.bypass_optional_filters:
            before = len(unknown_words)
            previous = unknown_words
            unknown_words = self.word_filter.filter_by_script_type(
                unknown_words,
                exclude_hiragana_only=self.config.exclude_hiragana_only_words,
                exclude_katakana_only=self.config.exclude_katakana_only_words,
                **script_options_kwarg(script_options, self.config.language),
            )
            _note_dropped(drops, NotMinedReason.SCRIPT_FILTER, previous, unknown_words)
            removed = before - len(unknown_words)
            counts.script_rejects = removed
            if removed > 0:
                kinds = [
                    QCoreApplication.translate("EpisodeProcessor", _SCRIPT_FILTER_KINDS.get(o.option_id, o.label))
                    for o in self.profile.script.filter_options()
                    if o.config_field and getattr(self.config, o.config_field, False)
                ]
                self.presenter.show_info(
                    tr_format(
                        QCoreApplication.translate("EpisodeProcessor", "Script-type filter: removed %1 %2 words"),
                        removed,
                        "/".join(kinds),
                    )
                )
        # Name wordset filter (Issue #59). Drops proper nouns (people/place
        # names) that slipped past the 固有名詞 POS filter because unidic-lite
        # mistagged them. Force-included whitelist words are partitioned out in
        # _phase2_filter before this helper runs, so they never reach here. Gated
        # like neighbors so the Deck Builder corpus preview
        # (bypass_optional_filters) stays in parity.
        if self.wordset_service and self.wordset_service.is_available() and not self.config.bypass_optional_filters:
            before = len(unknown_words)
            previous = unknown_words
            unknown_words = self.word_filter.filter_by_wordsets(unknown_words, self.wordset_service)
            _note_dropped(drops, NotMinedReason.NAME_LIST, previous, unknown_words)
            filtered_out = before - len(unknown_words)
            counts.wordset_rejects = filtered_out
            if filtered_out > 0:
                self.presenter.show_info(
                    tr_format(
                        QCoreApplication.translate("EpisodeProcessor", "Name wordset filter: removed %1 words"),
                        filtered_out,
                    )
                )

        # Reading-specific in-document occurrence floor. Runs BEFORE sentence
        # dedup: removing below-floor words first lets a qualifying sentence-mate
        # survive instead of losing the whole sentence to a below-floor first word.
        # Force-included whitelist words were partitioned out in _phase2_filter
        # and merge back there after these filters, so they continue to bypass
        # this coverage filter. Gated on bypass like every other coverage filter.
        if occurrence_counts is not None and not self.config.bypass_optional_filters:
            before = len(unknown_words)
            previous = unknown_words
            unknown_words = self.word_filter.filter_by_episode_count(unknown_words, occurrence_counts, min_occurrence)
            _note_dropped(drops, NotMinedReason.OCCURRENCE, previous, unknown_words)
            counts.episode_rejects += before - len(unknown_words)

        # i+N sentence filtering. Restricts mining to words with an i+N example
        # sentence (at most N unknowns overall, N = sentence_rule_max_unknown —
        # checked against the pre-filter snapshot, Issue #74 — and the word one
        # of them). Rescans lines and may swap the chosen sentence per word.
        # Drops words with no i+N coverage.
        if self.config.use_i_plus_one_filter and not self.config.bypass_optional_filters:
            before = len(unknown_words)
            previous = unknown_words
            unknown_words = self.word_filter.filter_i_plus_one(
                unknown_words,
                line_index or [],
                all_unknown_lemmas=all_unknown_lemmas,
                all_unknown_fronts=all_unknown_fronts,
                max_unknown=self.config.sentence_rule_max_unknown,
            )
            _note_dropped(drops, NotMinedReason.I_PLUS_ONE, previous, unknown_words)
            kept = len(unknown_words)
            counts.i_plus_one_rejects = before - kept
            pct = (kept / before * 100.0) if before else 0.0
            self.presenter.show_info(
                tr_format(
                    QCoreApplication.translate("EpisodeProcessor", "i+%1 filter: kept %2/%3 words (%4%)"),
                    self.config.sentence_rule_max_unknown,
                    kept,
                    before,
                    f"{pct:.0f}",
                )
            )

        # Best sentence (F-07, ruling R5). A word that appears on several lines
        # moves to its clearest one: fewest unknown words, then a length inside
        # the band, then the shorter, then the earlier line. After i+N, whose
        # pick it refines among i+N lines (every line holds the word itself, so
        # the fewest unknowns there is 1); before dedup, which then sees the
        # chosen lines. Lines over the length caps are never picked. Whether
        # length counts words or characters is the profile's
        # SentenceRules.space_aware.
        if self.config.pick_best_sentence and line_index and not self.config.bypass_optional_filters:
            previous = unknown_words
            unknown_words = self.word_filter.pick_best_sentences(
                unknown_words,
                line_index,
                all_unknown_lemmas,
                all_unknown_fronts,
                spaced=self.profile.sentence_rules.space_aware,
                max_duration=self.config.max_sentence_duration_seconds,
                max_chars=self.config.max_sentence_chars,
                # With i+N the pick stays among i+N lines.
                max_unknown=self.config.sentence_rule_max_unknown if self.config.use_i_plus_one_filter else 0,
            )
            _log_sentence_moves("Best sentence", previous, unknown_words)

        # Sentence deduplication (one card per sentence). The Sentence Rule picks
        # one of dedup and i+N, and a config holding both (from before the
        # combo) means i+N: the i+N filter does its own sentence picking. With
        # a line index, a word whose line an earlier word kept moves to another
        # of its lines that no word holds and that passes the length caps
        # (F-06); only a word with no such line is dropped. The one-argument
        # call without an index is the pre-F-06 first-wins rule.
        if (
            self.config.deduplicate_sentences
            and not self.config.use_i_plus_one_filter
            and not self.config.bypass_optional_filters
        ):
            before = len(unknown_words)
            previous = unknown_words
            if line_index:
                unknown_words = self.word_filter.deduplicate_by_sentence(
                    unknown_words,
                    line_index=line_index,
                    max_duration=self.config.max_sentence_duration_seconds,
                    max_chars=self.config.max_sentence_chars,
                )
            else:
                unknown_words = self.word_filter.deduplicate_by_sentence(unknown_words)
            _note_dropped(drops, NotMinedReason.ONE_PER_SENTENCE, previous, unknown_words)
            _log_sentence_moves("Sentence dedup", previous, unknown_words)
            deduped = before - len(unknown_words)
            counts.duplicate_sentence_rejects = deduped
            if deduped > 0:
                self.presenter.show_info(
                    tr_format(
                        QCoreApplication.translate(
                            "EpisodeProcessor", "Sentence deduplication: removed %1 duplicate-sentence words"
                        ),
                        deduped,
                    )
                )

        # Sentence length filter (Issue #33). Drops words whose FINAL example
        # sentence exceeds the configured audio-duration and/or character caps.
        # Runs AFTER i+1 because filter_i_plus_one swaps each word's sentence
        # (and duration) to its chosen i+1 line — applying the cap before that
        # swap would be silently bypassed by the swap target.
        if not self.config.bypass_optional_filters and (
            self.config.max_sentence_duration_seconds > 0.0 or self.config.max_sentence_chars > 0
        ):
            before = len(unknown_words)
            previous = unknown_words
            unknown_words = self.word_filter.filter_by_sentence_length(
                unknown_words,
                max_duration=self.config.max_sentence_duration_seconds,
                max_chars=self.config.max_sentence_chars,
            )
            _note_dropped(drops, NotMinedReason.SENTENCE_LENGTH, previous, unknown_words)
            filtered_out = before - len(unknown_words)
            counts.sentence_length_rejects = filtered_out
            self._report_sentence_length_rejects(filtered_out)
        return unknown_words

    def _report_sentence_length_rejects(self, removed: int) -> None:
        """Tell the user how many words the sentence-length caps removed, if any.

        Shared by phase 2 and the automatic cue merge's second pass, so both
        surface the one translated string.
        """
        if removed <= 0:
            return
        caps = []
        if self.config.max_sentence_duration_seconds > 0.0:
            caps.append(f"{self.config.max_sentence_duration_seconds:g}s")
        if self.config.max_sentence_chars > 0:
            caps.append(f"{self.config.max_sentence_chars} chars")
        self.presenter.show_info(
            tr_format(
                QCoreApplication.translate("EpisodeProcessor", "Sentence length filter: removed %1 words (cap: %2)"),
                removed,
                ", ".join(caps),
            )
        )

    def _phase2_collapse_duplicates(
        self, unknown_words: list[TokenizedWord], counts: _Phase2Counts
    ) -> list[TokenizedWord]:
        """Phase 2: keep the first word of each card identity; return the survivors.

        Fills ``counts.duplicate_expression_rejects``.
        """
        # Within-run duplicate collapse. mined_form collisions under the
        # language's comparison fold (profile.dedup_fold: de Essen/essen, zh
        # 頭髮/头发) are one card identity, as they are to known words, the word
        # lists, scanned-vocabulary admission and Anki's in-batch check, so they
        # collapse here too (P4); raw when the language has no fold. Orthographic aliases need a
        # dictionary identity instead: exact-term sequence + contextual reading,
        # scoped by dictionary. Never use the normal term-OR-reading lookup here;
        # it would falsely give reading-only junk such as いでる the identity of
        # 出でる. Keep the first source occurrence (stable order).
        #
        # Gated on allow_duplicate_cards: the golden contract (alongside
        # bypass_optional_filters) and the e2e harness's no-Anki mode set it
        # True to intentionally re-card duplicates, in which case Anki creates
        # both and showing both is correct — collapsing here would diverge
        # from that parity.
        if not self.config.allow_duplicate_cards and unknown_words:
            identity_pairs: list[tuple[str, str]] = [
                (
                    word.mined_form,
                    katakana_to_hiragana(word.expression_reading or word.lemma_reading or word.reading),
                )
                for word in unknown_words
            ]
            identities_by_pair = self.definition_service.offline_term_identities(identity_pairs)
            fold = self.profile.dedup_fold
            owner: dict[str, str] = {}  # comparison key -> the front kept for it
            identity_owner: dict[tuple[str, int, str], str] = {}
            collapsed: list[TokenizedWord] = []
            self.last_collapsed = []
            for word, pair in zip(unknown_words, identity_pairs, strict=True):
                identities = identities_by_pair.get(pair, set())
                key = word.mined_form if fold is None else fold(word.mined_form)
                winner = (
                    owner[key]
                    if key in owner
                    else next((identity_owner[i] for i in sorted(identities) if i in identity_owner), None)
                )
                if winner is not None:
                    self.last_collapsed.append((word, winner))
                    continue
                owner[key] = word.mined_form
                for identity in identities:
                    identity_owner.setdefault(identity, word.mined_form)
                collapsed.append(word)
            removed = len(unknown_words) - len(collapsed)
            unknown_words = collapsed
            counts.duplicate_expression_rejects = removed
            if removed:
                self.presenter.show_info(
                    tr_format(
                        QCoreApplication.translate("EpisodeProcessor", "Collapsed %1 duplicate-expression word(s)"),
                        removed,
                    )
                )
        return unknown_words

    @staticmethod
    def _frequency_filter_notice(removed: int, low: int, high: int) -> str:
        """Word the frequency-band report for whichever ends are actually set.

        The max-only string is kept verbatim so its existing translations survive;
        the band and min-only wordings are the only new strings here.
        """
        if low > 0 and high > 0:
            return tr_format(
                QCoreApplication.translate(
                    "EpisodeProcessor", "Frequency filter: removed %1 words outside ranks %2-%3"
                ),
                removed,
                low,
                high,
            )
        if low > 0:
            return tr_format(
                QCoreApplication.translate(
                    "EpisodeProcessor", "Frequency filter: removed %1 words more common than rank %2"
                ),
                removed,
                low,
            )
        return tr_format(
            QCoreApplication.translate("EpisodeProcessor", "Frequency filter: removed %1 words outside top %2"),
            removed,
            high,
        )

    def _phase3_extract(
        self,
        ctx: _EpisodeContext,
        video_file: Path,
        unknown_words: list[TokenizedWord],
        progress_callback: ProgressCallback | None,
        run_temp_folder: Path,
        audio_track_override: int | None = None,
        audio_only: bool = False,
    ) -> list[tuple[TokenizedWord, MediaData]]:
        """Phase 3: extract media (screenshots + audio; audio + cover art when
        ``audio_only``) for each unknown word."""
        self._announce_stage(
            progress_callback,
            3,
            QCoreApplication.translate("EpisodeProcessor", "Extracting media"),
        )

        # Resolve the animated screenshot format once and announce any fallback
        # in the Activity Log, then thread the same value into the batch so the
        # warning and the encode can never disagree. Only relevant when animated
        # screenshots are configured and we are not in audiobook (audio_only)
        # mode, where screenshots are skipped entirely; otherwise the batch's
        # own default resolves to the static path.
        picture_mapped = bool(self.config.anki_fields.get("picture"))
        audio_mapped = bool(self.config.anki_fields.get("audio"))
        extra_kwargs: dict[str, str | None] = {}
        if picture_mapped and self.config.screenshot_animated and not audio_only:
            animated_fmt = self.media_extractor.resolve_animated_format()
            extra_kwargs["animated_format"] = animated_fmt
            if animated_fmt == "webp" and self.config.screenshot_animated_format == "avif":
                self.presenter.show_warning(
                    QCoreApplication.translate(
                        "EpisodeProcessor",
                        "Using WebP for animated screenshots — this ffmpeg build has no AVIF encoder.",
                    )
                )
            elif animated_fmt is None:
                self.presenter.show_warning(
                    QCoreApplication.translate(
                        "EpisodeProcessor",
                        "Animated screenshots unavailable — this ffmpeg build has no AVIF or "
                        "WebP encoder (Settings → Card Media).",
                    )
                )

        dropped_media: dict[str, MediaData] = {}
        if picture_mapped or audio_mapped:
            media_results = self.media_extractor.extract_media_batch(
                video_file,
                unknown_words,
                progress_callback,
                cancelled_check=lambda: self.cancelled,
                temp_folder=run_temp_folder,
                audio_track_override=audio_track_override,
                audio_only=audio_only,
                include_screenshot=picture_mapped,
                include_audio=audio_mapped,
                dropped_media=dropped_media,
                **extra_kwargs,
            )
        else:
            media_results = [(word, MediaData()) for word in unknown_words]
        # Taken before the expression-audio fetch: a Stop during that fetch must
        # not turn the cuts that really failed into unattempted words.
        stopped_during_cuts = self.cancelled

        self._audio_stage.fetch_expression_audio(media_results, progress_callback)

        # Which mapped cut each word came out without (the API's per-word
        # media_missing), a word extract_media_batch dropped included.
        # Expression audio is not a cut: a word no source has is not "missing".
        produced = {word.mined_form: media for word, media in media_results}
        cuts = {**dropped_media, **produced}
        wants_picture = picture_mapped and not audio_only
        self.last_media_missing = {
            word.mined_form: [
                name
                for name, wanted, path in (
                    ("picture", wants_picture, getattr(cuts.get(word.mined_form), "screenshot_path", None)),
                    ("audio", audio_mapped, getattr(cuts.get(word.mined_form), "audio_path", None)),
                )
                if wanted and path is None
            ]
            for word in unknown_words
        }
        # A word extract_media_batch dropped never reaches Anki. After a Stop
        # during the cuts, the words it never got to are unattempted, not failed.
        if not stopped_during_cuts:
            self.last_word_drops.update(
                (word.mined_form, "media_failed") for word in unknown_words if word.mined_form not in produced
            )

        log_summary(
            logger,
            "Phase 3 extract",
            attempted=len(unknown_words),
            produced=len(media_results),
            failures=max(0, len(unknown_words) - len(media_results)),
        )
        return media_results

    def _phase4_lookup(
        self,
        ctx: _EpisodeContext,
        media_results: list[tuple[TokenizedWord, MediaData]],
        progress_callback: ProgressCallback | None,
    ) -> tuple[
        list[str | None],
        list[str | None],
        list[tuple[str | None, str | None]],
    ]:
        """Phase 4: look up definitions, optional glossaries, and pitch accents."""
        self._announce_stage(
            progress_callback,
            4,
            QCoreApplication.translate("EpisodeProcessor", "Fetching definitions"),
        )
        words_with_media = [word for word, _ in media_results]
        # Keyed on mined_form (the card-front spelling), NOT lemma: unidic's
        # canonical lemma collapses kanji variants (殺る → 遣る), so lemma-keyed
        # lookups returned the wrong homograph's definition for the spelling
        # the card shows. The sentence's contextual reading rides along as a
        # ranking BOOST (5.1): a homograph like 辛い(からい/つらい) leads with the
        # sense matching this occurrence's reading, the other survives below.
        # expression_reading (the mined form's own, context-disambiguated
        # reading; falling back to lemma/surface reading) hiragana-normalized
        # to match the folded stored readings.
        lookup_pairs: list[tuple[str, str | None]] = [
            (w.mined_form, katakana_to_hiragana(w.expression_reading or w.lemma_reading or w.reading))
            for w in words_with_media
        ]
        # Lookup-miss fallback context (5.2): mined_form → (safe lemma alternate,
        # cType). A non-identical lemma is admitted only when it changes trailing
        # okurigana over the same kanji stem; different-kanji canonicalization can
        # name another homograph. Unsafe alternates become empty, but the
        # candidate builder still emits kana-fold + deinflection hypotheses such
        # as 帰れる→帰る. cType is unavailable on TokenizedWord post-parse, so the
        # deinflection mask stays inert here and the rules-column POS check does
        # the gating. First-seen alternate wins, mirroring the batch's dedup.
        # The alternate comes from _lookup_alternate, shared with the phase-2 probe:
        # a mined-form policy may hand the ladder the token surface instead.
        fallback_context: dict[str, tuple[str, str | None]] = {}
        for w in words_with_media:
            fallback_context.setdefault(w.mined_form, (self._lookup_alternate(w), None))
        # Rule A′ lemma scope: a kana front's lemma names its lexeme so the
        # lookup keeps 言う's rows for ゆう instead of the highest-scored
        # same-reading homograph (有/夕/結う). Passed only when non-empty —
        # the same legacy-call-shape convention the service applies toward
        # providers, so kanji-only runs keep the pre-A′ call signature.
        lemma_context = _build_lemma_context(words_with_media)
        token_kwargs: dict[str, dict[str, str]] = {"lemma_context": lemma_context} if lemma_context else {}
        # The token's part of speech feeds the profile's row rank the same way
        # (a wty verb opens on its verb row), under the same convention.
        pos_context = _build_pos_context(words_with_media)
        if pos_context:
            token_kwargs["pos_context"] = pos_context
        # A stacking profile (yue) fills the Definition the way the Glossary is
        # built: every enabled dictionary's hit in chain order, same miss ladder.
        stacked = self.profile.stacked_definition
        lookup_batch = (
            self.definition_service.get_glossaries_batch if stacked else self.definition_service.get_definitions_batch
        )
        # F-10: a word the Word Curator pinned to a dictionary takes that
        # dictionary's entry. Passed only when a pick exists, so an untouched
        # run calls the lookup exactly as before; a stacking profile already
        # holds every dictionary in its Definition and ignores the pick.
        definition_kwargs: dict[str, dict[str, str]] = dict(token_kwargs)
        picks = preferred_dictionaries(words_with_media)
        if picks and not stacked:
            definition_kwargs["preferred_dictionaries"] = picks
        definitions = lookup_batch(
            lookup_pairs,
            progress_callback,
            fallback_context,
            is_cancelled=lambda: self.cancelled,
            **definition_kwargs,
        )
        self.presenter.show_success(
            QCoreApplication.translate(
                "EpisodeProcessor", "Found %n definition(s)", "", sum(1 for d in definitions if d)
            )
        )

        # Optional: fetch concatenated multi-dict glossary if the user mapped
        # the Glossary field. Skipped otherwise to avoid the extra chain walk
        # per word. It walks the Definition's miss ladder (fallback_context; for
        # ja the ladder opens on the same-kanji, okurigana-only lemma alternate),
        # so a ladder-resolved front never gets a Definition and a blank Glossary.
        glossaries: list[str | None] = [None] * len(words_with_media)
        if self.config.anki_fields.get("glossary"):
            glossaries = (
                list(definitions)
                if stacked
                else self.definition_service.get_glossaries_batch(
                    lookup_pairs,
                    progress_callback,
                    fallback_context,
                    is_cancelled=lambda: self.cancelled,
                    **token_kwargs,
                )
            )

        # Pitch follows the same identity ladder as definitions/audio: the card
        # front and its selected reading first, then only a same-kanji,
        # okurigana-only UniDic lemma on a miss. Different-kanji canonicalization
        # can name another word (呪言/じゅごん → 言祝ぎ/ことほぎ).
        # ``resolved_reading`` remains the lemma-fallback realignment for modern
        # じる fronts over archaic ずる lemmas.
        pitch_data: list[tuple[str | None, str | None]] = [(None, None)] * len(words_with_media)
        if self.pitch_accent_service and self.pitch_accent_service.is_available():
            primary_pitch_keys = [
                (
                    w.mined_form,
                    w.expression_reading or w.resolved_reading or w.lemma_reading or w.reading,
                    w.pos,
                )
                for w in words_with_media
            ]
            pitch_data = self.pitch_accent_service.lookup_batch_detailed(
                primary_pitch_keys,
                fmt=self.config.pitch_category_format,
            )
            retry_idx = [
                i
                for i, ((position, _), word) in enumerate(zip(pitch_data, words_with_media, strict=True))
                if not position
                and word.lemma != word.mined_form
                and _differs_by_okurigana_only(word.mined_form, word.lemma)
            ]
            if retry_idx:
                fallback_pitch_keys = [
                    (
                        words_with_media[i].lemma,
                        words_with_media[i].resolved_reading
                        or words_with_media[i].lemma_reading
                        or words_with_media[i].reading,
                        words_with_media[i].pos,
                    )
                    for i in retry_idx
                ]
                fallback_pitch_data = self.pitch_accent_service.lookup_batch_detailed(
                    fallback_pitch_keys,
                    fmt=self.config.pitch_category_format,
                )
                for i, fallback in zip(retry_idx, fallback_pitch_data, strict=True):
                    if fallback[0]:
                        pitch_data[i] = fallback
            found_count = sum(1 for pos, _ in pitch_data if pos)
            self.presenter.show_info(
                tr_format(
                    QCoreApplication.translate("EpisodeProcessor", "Pitch accent data: %1/%2 words"),
                    found_count,
                    len(words_with_media),
                )
            )

        definition_hits = sum(1 for definition in definitions if definition)
        log_summary(
            logger,
            "Phase 4 lookup",
            looked_up=len(words_with_media),
            definition_hits=definition_hits,
            definition_misses=max(0, len(words_with_media) - definition_hits),
            frequency_hits=sum(1 for word in words_with_media if word.frequency_sources),
            pitch_hits=sum(1 for position, _category in pitch_data if position),
            audio_hits=sum(1 for _word, media in media_results if media.audio_path is not None or media.audio_filename),
        )
        return definitions, glossaries, pitch_data

    def _apply_render_hooks(self, word: Any, definition: str, extra_fields: dict[str, str]) -> None:
        """Merge non-ja hook fields into ``extra_fields`` under LOGICAL keys.

        ``definition`` is phase 5's ``card_definition`` local, stashed onto the
        word BELOW the ja gate (never on a ja run) so a hook can read it —
        ``ZhMeasureWordHook`` parses the CC-CEDICT ``CL:`` marker out of it.

        JA's pitch, furigana, glossary and frequency fields are rendered inline
        in _phase5_create and must NEVER route through a hook — hence the gate.
        AnkiService maps a logical key to an Anki field name via
        config.anki_fields and skips any whose configured name is empty.
        THE PROCESSOR'S OWN VALUES WIN a collision: a hook may only fill a key
        the pipeline left unset. A raising hook is logged and skipped so one
        bad hook cannot fail the run.

        The config goes in keyword-only because a language-scoped setting whose
        only consumer is a hook — zh's ``reading_tone_color`` — is otherwise
        structurally unreachable, however correctly it is stored and switched.
        """
        if self.config.language == "ja":
            return
        word.definition_html = definition
        for hook in self.profile.render_hooks:
            try:
                rendered = hook.render(word, config=self.config)
            except Exception:
                logger.warning("Render hook %s failed", type(hook).__name__, exc_info=True)
                continue
            for key, value in rendered.items():
                if value and key not in extra_fields:
                    extra_fields[key] = value

    def _phase5_create(
        self,
        ctx: _EpisodeContext,
        media_results: list[tuple[TokenizedWord, MediaData]],
        definitions: list[str | None],
        glossaries: list[str | None],
        pitch_data: list[tuple[str | None, str | None]],
        progress_callback: ProgressCallback | None,
    ) -> tuple[int, list[int], list[str]]:
        """Phase 5: build CardPayloads and submit them to Anki.

        Returns ``(cards_created, created_note_ids, mined_forms)`` where
        ``mined_forms`` is the list of ``mined_form`` strings for the cards
        that were created — carried onto ``ProcessingResult`` so the Undo
        callback can revert ``source='mined'`` rows in known_words.db (OVH-030).
        """
        self._announce_stage(
            progress_callback,
            5,
            QCoreApplication.translate("EpisodeProcessor", "Creating Anki cards"),
        )
        card_data: list[CardPayload] = []
        # Self-contained PER-FIELD glossary styling: read the dictionary CSS
        # entries ONCE per episode off the already-loaded provider chain
        # (DefinitionService.css_entries — no registry rescan, no per-dict
        # SQLite I/O; PB1) but attach a <style> block to EVERY mapped styled
        # field inside the loop — its base regions picked by that field's own
        # HTML and its dict CSS filtered to the dictionaries present in it
        # (cheap substring checks over cached minified regions). Each
        # field must carry its own TRAILING block: JS-driven note types (Kiku)
        # keep fields in inert <template>s and re-inject them one at a time
        # through DOMParser→body.innerHTML, so a <style> in another field never
        # applies and a field-LEADING <style> is hoisted to <head> and dropped
        # (attach_card_style_block enforces both — the old single-carrier
        # "card-wide <style>" model broke every Kiku page). Skipping the read
        # when neither field is mapped keeps the no-styling path work-free.
        glossary_mapped = bool(self.config.anki_fields.get("glossary"))
        definition_mapped = bool(self.config.anki_fields.get("definition"))
        styling_on = glossary_mapped or definition_mapped
        episode_dict_css_entries = self.definition_service.css_entries() if styling_on else []
        # S21: an rtl language's blocks carry the example-sentence rule; the
        # profile says which (card_style_block.RTL_GLOSSARY_CSS).
        style_direction = self.profile.content_style.direction
        # F-03: {series} / {episode} / {volume} in the tag string render once
        # per item from its source. A tag string without tokens stamps nothing,
        # so those notes stay byte-identical (Review Focus 1).
        card_tags = (
            " ".join(render_card_tags(self.config.anki_tags, ctx.tag_values))
            if has_tag_tokens(self.config.anki_tags)
            else None
        )
        for (word, media), definition, glossary, (pitch_position, pitch_category) in zip(
            media_results, definitions, glossaries, pitch_data, strict=True
        ):
            if not definition:
                continue

            extra_fields: dict[str, str] = {}
            if pitch_position:
                # Numeric downsteps for the field only; the renderers below
                # keep the raw pattern, which carries the full H/L contour.
                extra_fields["pitch_position"] = pitch_position_field_value(pitch_position)
                # Inline pitch graph / overline (6.3): rendered self-contained
                # SVG/HTML, gated on the field being mapped so the default config
                # stays byte-identical. Uses the SAME reading the pitch lookup
                # used for the morae, and the entry's
                # per-mora nasal/devoice positions. One extra dict lookup only for
                # a pitched word with the field mapped (both off by default).
                want_graph = bool(self.config.anki_fields.get("pitch_graph"))
                want_text = bool(self.config.anki_fields.get("pitch_text"))
                if (want_graph or want_text) and self.pitch_accent_service:
                    reading = word.expression_reading or word.resolved_reading or word.lemma_reading or word.reading
                    entry = self.pitch_accent_service.lookup_entry(word.mined_form, reading)
                    if (
                        entry is None
                        and word.lemma != word.mined_form
                        and _differs_by_okurigana_only(word.mined_form, word.lemma)
                    ):
                        fallback_reading = word.resolved_reading or word.lemma_reading or word.reading
                        entry = self.pitch_accent_service.lookup_entry(word.lemma, fallback_reading)
                        if entry is not None:
                            reading = fallback_reading
                    nasal = entry.nasal if entry else ()
                    devoice = entry.devoice if entry else ()
                    if want_graph:
                        graph_html = render_pitch_graph_field(pitch_position, reading)
                        if graph_html:
                            extra_fields["pitch_graph"] = graph_html
                    if want_text:
                        text_html = render_pitch_text_field(pitch_position, reading, nasal, devoice)
                        if text_html:
                            extra_fields["pitch_text"] = text_html
            if pitch_category:
                extra_fields["pitch_category"] = pitch_category
            if word.frequency_sources:
                extra_fields["frequency"] = render_frequency_html(word.frequency_sources)
            # Numeric sort column: the harmonic mean of the per-source ranks
            # (Yomitan getFrequencyHarmonic). A word no source ranks gets NOTHING
            # written — the field must never claim a rank the word does not have.
            # v2.7.8-v2.11.0 wrote a 9999999 "missing" sentinel here so unranked
            # words sorted last; it read as a real (absurd) rank on the card, and
            # because the write was gated only on the mapping, a user with a
            # preset-mapped FreqSort and no frequency source got it on EVERY card.
            # `frequency_harmonic_rank` is set only inside the source-gated block
            # in _phase2_filter, so a None here covers all three misses: no source
            # loaded, source loaded but no row, and categorical-only attestation.
            if self.config.anki_fields.get("frequency_sort") and word.frequency_harmonic_rank is not None:
                extra_fields["frequency_sort"] = str(word.frequency_harmonic_rank)
            if glossary:
                extra_fields["glossary"] = (
                    attach_card_style_block(
                        glossary, dict_css_entries=episode_dict_css_entries, direction=style_direction
                    )
                    if glossary_mapped
                    else glossary
                )
            # Stamp the source unconditionally; AnkiService gates the write on a
            # non-empty configured field name (anki_fields["source"]). Reading-tab
            # runs carry a per-unit page/chapter label ("… @ p.42"); a miss
            # (synthetic/rounded start_time) falls back to the timestamp format,
            # never a KeyError. ctx.unit_labels is None on the video path.
            # Same formula the curator's Position column shows, by construction.
            extra_fields["source"] = f"{ctx.source_label} @ {_position_label(word.start_time, ctx.unit_labels)}"
            if card_tags is not None:
                extra_fields[CARD_TAGS_KEY] = card_tags

            # Per-field self-containment: the definition field carries its OWN
            # trailing block whenever it's mapped — regardless of the glossary
            # field, which JS note types never render alongside it.
            card_definition = definition
            if definition_mapped:
                card_definition = attach_card_style_block(
                    definition, dict_css_entries=episode_dict_css_entries, direction=style_direction
                )

            self._apply_render_hooks(word, card_definition, extra_fields)

            card_data.append(
                CardPayload(
                    word=word,
                    media=media,
                    definition=card_definition,
                    extra_fields=extra_fields if extra_fields else None,
                )
            )

        # Name the mined_form (the lookup key / card front), not the lemma, so
        # the warning lists the spelling that actually missed.
        skipped_words = [
            word.mined_form for (word, _), definition in zip(media_results, definitions, strict=True) if not definition
        ]
        self.last_word_drops.update(dict.fromkeys(skipped_words, "no_definition"))
        if skipped_words:
            log_summary(
                logger,
                "Definitions missing",
                level=logging.DEBUG,
                phase=5,
                count=len(skipped_words),
                words=capped(skipped_words),
            )
            preview = ", ".join(skipped_words[:10])
            more = f" (+{len(skipped_words) - 10} more)" if len(skipped_words) > 10 else ""
            self.presenter.show_warning(
                tr_format(
                    QCoreApplication.translate("EpisodeProcessor", "Skipped %1 words with no definition found: %2%3"),
                    len(skipped_words),
                    preview,
                    more,
                )
            )

        self.anki_service.set_cancelled_check(lambda: self.cancelled)
        try:
            created_note_ids = self._create_cards(ctx, card_data, progress_callback)
        finally:
            self.anki_service.set_cancelled_check(None)
        cards_created = len(created_note_ids)
        if card_data and not created_note_ids:
            ctx.zero_cards_reason = ZeroCardsReason.ANKI_REFUSED
        confirmed_mined_forms = list(self.anki_service.last_created_mined_forms)
        if self.cancelled and CANCELLED_ERROR not in ctx.errors:
            ctx.errors.append(CANCELLED_ERROR)

        self.presenter.show_success(
            QCoreApplication.translate("EpisodeProcessor", "Created %n card(s)", "", cards_created)
        )
        media_failures = self.anki_service.last_media_store_failures
        if isinstance(media_failures, int) and media_failures > 0:
            self.presenter.show_warning(
                QCoreApplication.translate(
                    "EpisodeProcessor",
                    "%n media file(s) could not be stored in Anki — those cards have no audio or screenshot",
                    "",
                    media_failures,
                )
            )
        skipped_duplicates = self.anki_service.last_skipped_duplicates
        if isinstance(skipped_duplicates, int) and skipped_duplicates > 0:
            self.presenter.show_warning(
                QCoreApplication.translate(
                    "EpisodeProcessor",
                    "Skipped %n word(s) already in Anki",
                    "",
                    skipped_duplicates,
                )
            )

        # Collect mined_forms from the cards Anki confirmed created.
        # Stored as mined_form (POS-aware) to match what Anki records in the
        # Expression field (Issue #5). Returned to the caller so process_episode
        # The known-words transaction receipt below remains the separate value
        # stamped onto ProcessingResult.mined_forms for Undo (OVH-030).
        mined_words = set(confirmed_mined_forms)

        mined_forms_for_undo = self._record_mined_receipt(mined_words)

        media_failure_count = media_failures if isinstance(media_failures, int) and media_failures > 0 else 0
        duplicate_count = skipped_duplicates if isinstance(skipped_duplicates, int) and skipped_duplicates > 0 else 0
        log_summary(
            logger,
            "Phase 5 create",
            attempted=len(card_data),
            created=cards_created,
            duplicates=duplicate_count,
            failures=max(0, len(card_data) - cards_created - duplicate_count),
            no_definition=len(skipped_words),
            media_failures=media_failure_count,
        )
        return cards_created, created_note_ids, mined_forms_for_undo

    def _record_mined_receipt(self, mined_words: set[str]) -> list[str]:
        """Insert Anki-confirmed fronts as 'mined' known words; return Undo's receipt.

        Shared by :meth:`_phase5_create` and :meth:`_partial_failure_result`: cards
        Anki confirmed before a run failed are recorded like any other created card.
        """
        # Add newly mined words to known word DB.
        # Store mined_form so the local DB matches what Anki stores in the
        # word field (POS-aware via mined_form); Issue #5.
        #
        # The cards already exist in Anki at this point. A locked DB (Anki or a
        # parallel run holding known_words.db) raises OperationalError here; do
        # NOT let it bubble into process_episode's generic except, which would
        # report cards_created=0 with no note IDs — a successful run reported as
        # a failure (T-19). The cache is additive and self-heals on the next
        # run, so dropping this one write is safe; warn and keep the result.
        #
        # Undo must revert only the 'mined' rows THIS session inserted. Default
        # empty: any DB failure must be fail-safe and never authorize deletion
        # of a pre-existing row. The insert returns its exact transaction-owned
        # receipt, avoiding a racy before/after snapshot.
        mined_forms_for_undo: list[str] = []
        if self.known_word_db and self.known_word_db.is_available() and mined_words:
            try:
                mined_forms_for_undo = sorted(self.known_word_db.add_words_with_receipt(mined_words, source="mined"))
            except (sqlite3.Error, OSError) as e:
                logger.warning(
                    "Could not record %d mined words in known_words.db (%s); "
                    "the cards were still created. The cache will re-sync next run.",
                    len(mined_words),
                    e,
                )
        return mined_forms_for_undo

    def _loaded_frequency_source_names(self) -> list[str]:
        """Names of the frequency providers this run actually loaded.

        Reads the service's private provider list defensively: the orchestration
        tests stand the frequency service up as a bare ``MagicMock``, whose every
        attribute is another mock, so the ``list`` check is what keeps a receipt
        field from rendering a mock repr. No public accessor exists, and the
        alternative — reporting only a boolean — cannot answer the one question
        an ignored cutoff raises ("which sources DID load, then?").
        """
        service = self.frequency_service
        if service is None:
            return []
        providers = getattr(service, "_providers", None)
        if not isinstance(providers, list):
            return []
        return capped([getattr(provider, "name", "?") for provider in providers])

    def _active_filter_names(self) -> list[str]:
        """Name the optional filters this run will apply, in phase-2 order.

        The receipt records the CONFIGURED intent, not the outcome: the per-filter
        reject counts already ride ``Phase 2 filter``, and what a zero there cannot
        say is whether the filter ran at all. ``bypass_optional_filters`` collapses
        the optional filters to a single ``bypass`` token; the known-words DB is
        not one of them (bypass never skips known words), so it is named first.
        ``include_known_words`` does skip known words, so it is not named then.
        """
        config = self.config
        names: list[str] = []
        if config.use_known_words_db and not config.include_known_words:
            names.append("known-db")
        if config.bypass_optional_filters:
            return [*names, "bypass"]
        if config.min_frequency_rank > 0 or config.max_frequency_rank > 0:
            names.append("frequency")
        if self.word_list_service is not None:
            names.append("word-list")
        # The script-type filter is deliberately absent: naming it would mean
        # calling ``enabled_script_options`` (and through it the profile's
        # ``ScriptSupport.filter_options``) a second time per run, and
        # ``test_phase2_probe_dispatch`` counts that call to prove phase 2 reads
        # the HELD profile. ``Phase 2 filter``'s ``script_rejects`` already
        # reports whether it fired.
        if self.wordset_service is not None:
            names.append("wordsets")
        if config.deduplicate_sentences and not config.use_i_plus_one_filter:
            names.append("dedup")
        if config.use_i_plus_one_filter:
            names.append(f"i+{config.sentence_rule_max_unknown}")
        if config.max_sentence_duration_seconds > 0.0 or config.max_sentence_chars > 0:
            names.append("sentence-length")
        return names

    def _run_receipt_fields(
        self,
        *,
        kind: str,
        episode: str,
        series: str,
        video: str,
        subtitle: str,
        secondary: str,
        offset: object,
        curation: bool,
    ) -> dict[str, Any]:
        """Ordered ``Pipeline start`` fields shared by every entry point.

        The five-stage phase summaries carry counts but no run identity, so a
        "0 cards" report could never say which files, deck, note type, language,
        offset or filter set produced them. Everything here is known before the
        first phase runs, which is what lets the receipt survive a run that dies
        in stage one.
        """
        return {
            "kind": kind,
            "episode": episode,
            "series": series,
            "video": video,
            "subtitle": subtitle,
            "secondary": secondary,
            "deck": self.config.anki_deck_name,
            "note_type": self.config.anki_note_type,
            "language": config_language(self.config),
            "offset": offset,
            "curation": curation,
            "filters": self._active_filter_names(),
        }

    def _reset_run_write_state(self) -> None:
        """Clear Anki write provenance before any preflight for a new run."""
        self.anki_service.last_created_note_ids = []
        self.anki_service.anki_write_state = AnkiWriteState.NO_NOTE_WRITE
        # The whitelist and not-mined stamps at the run's funnel read these. On
        # a shared Batch AnkiService an item that never reaches phase 5
        # (cancelled, zero mineable words) would otherwise inherit the previous
        # item's confirmed forms and refusals and report them here.
        self.anki_service.last_created_mined_forms = []
        self.anki_service.last_created_lemmas = []
        self.anki_service.last_not_created = {}
        self.anki_service.last_refusal_reasons = {}

    def _run_pipeline(
        self,
        ctx: _EpisodeContext,
        cancel_event: threading.Event | None,
        body: Callable[[Callable[[], Path]], ProcessingResult],
    ) -> ProcessingResult:
        """Stamp the run receipt around :meth:`_run_pipeline_body`.

        The receipt is a matched pair and this is the only place that emits it
        for an episode or reading run: ``Pipeline start`` before the pre-flight
        gates (so a run that dies in ``check_resource_staleness`` still has an
        identity), ``Pipeline end`` in a ``finally`` (so a propagating
        ``SetupError`` closes the pair instead of leaving a dangling start).

        ``ctx.receipt is None`` means an OUTER entry point — only
        ``process_youtube_url`` — already logged the receipt for this run and
        owns the matching end, so this call emits neither half. That is what
        keeps a YouTube run at exactly one receipt rather than nesting a second
        ``kind=episode`` one inside it.
        """
        if ctx.receipt is None:
            return self._run_pipeline_body(ctx, cancel_event, body)
        log_summary(logger, "Pipeline start", **ctx.receipt)
        outcome = "failed"
        cards = 0
        try:
            result = self._run_pipeline_body(ctx, cancel_event, body)
            outcome = _pipeline_outcome(result)
            cards = result.cards_created
            return result
        finally:
            log_summary(
                logger,
                "Pipeline end",
                kind=ctx.kind,
                outcome=outcome,
                cards=cards,
                elapsed=f"{time.time() - ctx.start_time:.2f}",
            )

    def _run_pipeline_body(
        self,
        ctx: _EpisodeContext,
        cancel_event: threading.Event | None,
        body: Callable[[Callable[[], Path]], ProcessingResult],
    ) -> ProcessingResult:
        """Shared run skeleton for :meth:`process_episode` / :meth:`process_reading`.

        Owns ONLY the machinery both entry points share verbatim: the pre-flight
        gates (staleness backstop, card-target verify, offline dictionary, then ffmpeg),
        all *outside* the main try so a ``SetupError``/``AnkiConnectionError``
        propagates instead of collapsing into a "completed" result), the per-run
        temp folder, the partial-IDs reset, the per-run ``_external_cancel``
        bridge, and the try/except/finally tail (partial-card harvest on failure;
        bridge drop + definition-service run-cache clear + temp cleanup in
        ``finally``). A narrower try wraps the pre-flight network step
        (card-target verify): any ``AnkiMinerException`` it raises still
        propagates raw (unchanged contract), but a genuinely unexpected exception
        is converted to a structured ``ProcessingResult`` via
        :meth:`_unexpected_exception_result` instead of escaping with no result
        at all (Task 15 / SM7).

        ``body`` receives ``temp_folder``, which creates this run's temp folder
        on its first call and returns the same folder after that. A phase calls
        it when it is about to write media, which is after the word review: a
        folder made before parse would sit empty in the system temp dir through
        a curator wait of any length, and a temp cleaner that removes it there
        fails every cut of the run. An ``OSError`` from ``mkdtemp`` is caught by
        the main try and still becomes a structured result. ``body`` returns
        this run's ``ProcessingResult``; it may early-return at phase boundaries
        and may raise (caught here). Everything path-specific — identity/ctx
        construction, the video-only audio-stream-cache invalidation, the
        occurrence counts the reading path hands phase 2's floor — lives in the
        caller's ``body`` closure.
        """
        # Reset the run-scoped Anki accumulators FIRST — before the pre-flight
        # gates, which can raise SetupError straight out of this method. A
        # caller that catches that raise still needs the truth about THIS run:
        # on a shared processor/service (Batch mines every pair through one
        # AnkiService) the previous item's confirmed write would otherwise still
        # be standing, and its ids would be attributed to an item that never got
        # as far as Anki.
        #
        # * last_created_note_ids: the except handlers harvest ONLY IDs created
        #   during THIS run (OVH-008).
        # * anki_write_state: nothing has been submitted yet, so the honest
        #   answer is NO_NOTE_WRITE. create_cards_batch escalates it from here
        #   and never resets it, so this reset is the mining-pipeline boundary (D30).
        self._reset_run_write_state()
        self.last_media_missing = {}
        self.last_definition_rejects = []
        self.last_word_drops = {}
        self.last_collapsed = []

        self.check_resource_staleness()
        try:
            self._preflight_card_target(lambda: self.cancelled or (cancel_event is not None and cancel_event.is_set()))
            self.check_offline_dictionary()
            if ctx.kind != "reading":
                self._check_ffmpeg()
        except OperationCancelled:
            return self._cancelled_result_from_ctx(ctx)
        except AnkiMinerException:
            # SetupError (bad note type/field mapping, no offline dictionary) and
            # AnkiConnectionError (AnkiConnect unreachable) are the documented,
            # test-pinned contract above: they propagate raw out of
            # _run_pipeline instead of collapsing into a ProcessingResult.
            raise
        except MemoryError:
            raise
        except Exception as e:
            # _preflight_card_target reaches AnkiConnect — an OSError or other
            # bug here used to escape as a raw exception with no
            # ProcessingResult, bypassing MiningOutcome classification entirely
            # (Task 15 / SM7). Reuse the same conversion the pipeline body's
            # catch-all uses below.
            return self._unexpected_exception_result(ctx, e)
        keep_temp = bool(os.environ.get("ANKI_MINER_KEEP_TEMP"))
        # At most one folder; empty while the run has written no media.
        allocated: list[Path] = []

        def temp_folder() -> Path:
            if not allocated:
                allocated.append(self._allocate_run_temp_folder())
            return allocated[0]

        # Bridge the caller's cancel_event into this run's cancellation
        # checkpoints for the duration of this call only: the phase checkpoints
        # and the media extractor's cancelled_check consult self.cancelled, which
        # folds this source in. See __init__ for why the sticky self._cancelled
        # flag must NOT be used here (shared processor reuse across runs); the
        # finally below drops the reference so the bridge is per-run by construction.
        if cancel_event is not None:
            self._external_cancel = cancel_event.is_set
        try:
            result = body(temp_folder)
            if result.success:
                self._record_difficulty(ctx)
            return self._stamp_not_mined(ctx, self._stamp_whitelist_coverage(ctx, self._stamp_write_provenance(result)))
        except AnkiMinerException as e:
            # No traceback: a typed AnkiMinerException is a diagnosed, expected
            # terminal outcome (bad field mapping, unreachable AnkiConnect), and
            # its stack says nothing the type and message do not. What the old
            # bare "EpisodeProcessor: <msg>" lacked was the run it belonged to,
            # which is why the identity fields are here.
            log_summary(
                logger,
                "EpisodeProcessor run failed",
                level=logging.WARNING,
                kind=ctx.kind,
                episode=ctx.episode_name,
                exc=f"{type(e).__name__}: {e}",
            )
            ctx.errors.append(str(e))
            partial_ids = list(self.anki_service.last_created_note_ids)
            self.presenter.show_error(tr_format(QCoreApplication.translate("EpisodeProcessor", "%1"), str(e)))
            return self._stamp_not_mined(
                ctx,
                self._stamp_whitelist_coverage(
                    ctx, self._stamp_write_provenance(self._partial_failure_result(ctx, partial_ids), failure=e)
                ),
            )
        except MemoryError:
            raise
        except Exception as e:
            return self._unexpected_exception_result(ctx, e)
        finally:
            if cancel_event is not None:
                self._external_cancel = None
            # Bound DefinitionService's per-run attest-quality cache to this
            # item: a shared processor (SharedLookupServices) keeps one
            # DefinitionService alive across a whole multi-item batch, so
            # without this the cache would grow across every item instead of
            # just the one that just finished.
            self.definition_service.clear_run_cache()
            for run_temp_folder in allocated:
                if keep_temp:
                    logger.info(
                        "ANKI_MINER_KEEP_TEMP set; leaving run temp folder at %s",
                        run_temp_folder,
                    )
                else:
                    shutil.rmtree(run_temp_folder, ignore_errors=True)

    def _run_curation(
        self,
        ctx: _EpisodeContext,
        unknown_words: list[TokenizedWord],
        line_index: list[LineLemmas] | None,
        occurrence_counts: Mapping[str, int],
        curation_callback: Callable[[list], list | None],
    ) -> list[TokenizedWord] | ProcessingResult:
        """Shared interactive-curation step for both mining paths.

        Attaches the per-word sentence candidates and per-line unknown counts
        (when a line index exists) plus the occurrence counts the curator dialog
        needs, then invokes the callback.
        Preserves the trichotomy of the inline blocks it replaces:

        * cancelled/rejected (callback returns ``None``) → returns a cancelled
          ``ProcessingResult`` (caller returns it);
        * confirmed with nothing selected (empty list) → returns a completed
          zero-card ``ProcessingResult`` (caller returns it) — an intentional
          "card nothing this run", NOT a cancellation, so stats/batch status stay
          accurate;
        * a non-empty selection → returns the curated word list (caller continues).

        The caller distinguishes the two outcomes with ``isinstance(..., ProcessingResult)``.
        """
        if line_index is not None:
            # The targets are unioned in exactly as filter_i_plus_one does: a
            # snapshot that somehow misses a mineable word must not make its
            # line look emptier than it is.
            unknown_lemmas = ctx.unknown_lemmas | {w.lemma for w in unknown_words}
            unknown_fronts = ctx.unknown_fronts | {w.mined_form for w in unknown_words}
            # Attach alternative example sentences so the curator can offer a
            # per-word sentence picker (no-op for words on a single line). The
            # picker offers only lines phase 2 could have mined the word from:
            # inside the length caps and, under i+N, i+N lines. Whitelist
            # force-includes bypassed those filters, so they keep every line.

            # The API only needs alternatives for possible matches. Keep
            # all words in the i+N counts above and in the callback below.
            needs_candidates = getattr(curation_callback, "needs_sentence_candidates", None)
            candidate_words = (
                [word for word in unknown_words if needs_candidates(word)]
                if needs_candidates is not None
                else unknown_words
            )
            if self.config.bypass_optional_filters:
                self.word_filter.attach_sentence_candidates(candidate_words, line_index)
            else:
                forced: list[TokenizedWord] = []
                rest = candidate_words
                whitelist_service = self._active_whitelist()
                if whitelist_service is not None:
                    forced, rest = self.word_filter.partition_whitelisted(candidate_words, whitelist_service)
                self.word_filter.attach_sentence_candidates(forced, line_index)
                self.word_filter.attach_sentence_candidates(
                    rest,
                    line_index,
                    max_duration=self.config.max_sentence_duration_seconds,
                    max_chars=self.config.max_sentence_chars,
                    unknown_lemmas=unknown_lemmas,
                    unknown_fronts=unknown_fronts,
                    max_unknown=self.config.sentence_rule_max_unknown if self.config.use_i_plus_one_filter else 0,
                )
            # Per-word i+1 signal for the curator's "Unknowns in line" column.
            # Runs after the candidates, which it stamps too.
            self.word_filter.attach_line_unknown_counts(
                unknown_words,
                line_index,
                unknown_lemmas,
                unknown_fronts=unknown_fronts,
            )
        # Attach per-run occurrence counts for the curator's "Occurrences"
        # column/sort (Issue #88). They are per card front, and a spelling the
        # collapse merged into another card is that card's: its count moves to
        # the winner (moved, not copied, so the filter's fold restating cannot
        # credit a fold-twin twice).
        column_counts: Mapping[str, int] = occurrence_counts
        if self.last_collapsed:
            merged = dict(occurrence_counts)
            for loser, winner in self.last_collapsed:
                count = merged.pop(loser.mined_form, 0)
                merged[winner] = merged.get(winner, 0) + count
            column_counts = merged
        self.word_filter.attach_occurrence_counts(unknown_words, column_counts)
        # Where each word sits in the source, for the curator's Position column
        # (Issue #129) — the same string the card's Source field will carry.
        # After the candidates, which it stamps too.
        _attach_position_labels(unknown_words, ctx.unit_labels)
        # Zero-network probe of the run's audio chain for the curator's Audio
        # column: local caches and pack indexes only, on the worker thread,
        # before the callback, on both mining paths. No-op when the run maps no
        # expression-audio field.
        self._audio_stage.attach_expression_audio_probe(unknown_words)
        # A callback carrying suppress_curation_messages=True (the season
        # pre-pass capture) asks for a quiet run: its [] return is a capture
        # artifact, not a user decision, so the per-episode info lines would
        # only mislead. The worker narrates the season flow itself.
        quiet = getattr(curation_callback, "suppress_curation_messages", False)
        curated = curation_callback(unknown_words)
        if curated is None:
            # The user cancelled/rejected the curation dialog.
            return self._cancelled_result_from_ctx(ctx)
        ctx.reviewed = True
        ctx.new_words_found = len(curated)
        if not curated:
            if not quiet:
                self.presenter.show_info(
                    QCoreApplication.translate("EpisodeProcessor", "No words selected for card creation")
                )
            return ctx.build_result(new_words_found=0)
        if not quiet:
            self.presenter.show_info(
                QCoreApplication.translate("EpisodeProcessor", "Mining %n selected word(s)", "", len(curated))
            )
        return curated

    def _auto_stamp_line_expansions(
        self,
        words: list[TokenizedWord],
        subtitle_file: Path,
        subtitle_offset: float | None = None,
        *,
        line_index: list[LineLemmas] | None = None,
        unknown_lemmas: set[str] | None = None,
        unknown_fronts: set[str] | None = None,
        drops: dict[str, NotMinedReason] | None = None,
    ) -> list[TokenizedWord]:
        """Stamp the automatic cue merge onto words still at ``(0, 0)``.

        Runs BEFORE curation, so the curator opens on the merged sentence and
        its ± line buttons extend from there; the merge itself is left to
        :meth:`_materialize_line_expansions` afterwards, from the same intent
        the curator stamps by hand — this pass adds no merging code of its own.
        ``parse_raw_entries`` is re-parsed at the offset the words carry, the
        SAME call the materialiser makes, so ``find_cue_index`` sees one
        timeline on both sides. The guard returns before the parse, so a run
        with the setting off is unchanged down to the parse count.

        A word whose cue cannot be located keeps its fragment: the curator
        resolves the cue with the same function against the same texts, and a
        guess here would put the two out of step.

        Sentence dedup and the sentence-length caps run again here, on the
        sentence and window the card is ABOUT to carry: phase 2 judged the raw
        cue, two words on adjacent cues converge on one merged sentence (exactly
        the duplicate ``deduplicate_by_sentence`` exists to drop), and a
        fragment that passed the caps can grow past them. Both run before
        curation on purpose — dropping a word after the user has reviewed and
        kept it would be worse than not merging at all — and under phase 2's
        own gates, so a run that skipped a filter there skips it here too.

        Under i+N a merge is refused, not filtered: a window whose cues carry
        more than N unknown words (``line_index`` against phase 2's
        ``unknown_lemmas``/``unknown_fronts`` snapshot) would hand an i+N card
        a sentence over its limit, so the word keeps its i+N fragment (P5).
        Force-included words bypass i+N in phase 2 and merge freely here.
        """
        if not self.config.merge_incomplete_cues:
            return words
        entries = self.subtitle_parser.parse_raw_entries(subtitle_file, subtitle_offset)
        rules = get_profile(config_language(self.config)).sentence_rules
        budget = merge_budget_seconds(self.config.audio_padding)
        # Whitelist force-includes bypass phase 2's coverage filters (i+1,
        # dedup, the caps), so they bypass this pass's checks too (BA-053).
        forced_ids: set[int] = set()
        whitelist_service = self._active_whitelist()
        if whitelist_service is not None:
            forced, _rest = self.word_filter.partition_whitelisted(words, whitelist_service)
            forced_ids = {id(word) for word in forced}
        keep_i_plus_one = bool(
            line_index and self.config.use_i_plus_one_filter and not self.config.bypass_optional_filters
        )
        lines_by_text = {line.line_text: line for line in line_index or ()}
        i1_lemmas = (unknown_lemmas or set()) | {w.lemma for w in words}
        i1_fronts = (unknown_fronts or set()) | {w.mined_form for w in words}

        def window_unknowns(index: int, prev_count: int, next_count: int) -> int:
            """Distinct unknown words across the cues a merge would join (i+N's own count)."""
            found: set[str] = set()
            for _start, _end, text in entries[max(0, index - prev_count) : index + next_count + 1]:
                line = lines_by_text.get(text)
                if line is not None:
                    found |= line.fronts & i1_fronts if line.front_spans else line.lemmas & i1_lemmas
            return len(found)

        stamped: list[TokenizedWord] = []
        # Merged window per stamped word, keyed by identity — every object is
        # alive in `stamped` for as long as the filters below need it.
        merged: dict[int, MergedLineWindow] = {}
        for word in words:
            index = (
                None
                if word.line_expansion != (0, 0)
                else find_cue_index(entries, word.start_time, word.sentence, tolerance=1e-3)
            )
            if index is None or entries[index][2] != word.sentence:
                stamped.append(word)
                continue
            expansion = auto_line_expansion(entries, index, rules, max_seconds=budget)
            if expansion == (0, 0) or (
                keep_i_plus_one
                and id(word) not in forced_ids
                and window_unknowns(index, *expansion) > self.config.sentence_rule_max_unknown
            ):
                stamped.append(word)
                continue
            merged_word = replace(word, line_expansion=expansion)
            merged[id(merged_word)] = merge_cue_window(entries, index, *expansion)
            if id(word) in forced_ids:
                forced_ids.add(id(merged_word))
            stamped.append(merged_word)
        if not merged:
            return words
        logger.info("automatic cue merge: %d of %d word(s) stamped", len(merged), len(words))
        dedup = (
            self.config.deduplicate_sentences
            and not self.config.use_i_plus_one_filter
            and not self.config.bypass_optional_filters
        )
        length_caps = not self.config.bypass_optional_filters and (
            self.config.max_sentence_duration_seconds > 0.0 or self.config.max_sentence_chars > 0
        )
        if not (dedup or length_caps):
            return stamped

        def card_sentence(word: TokenizedWord) -> tuple[float, str]:
            window = merged.get(id(word))
            return (word.duration, word.sentence) if window is None else (window.end - window.start, window.text)

        # Force-included words (partitioned above) are spared: only the other
        # words are filtered, among themselves, and every word keeps its place.
        candidates = [word for word in stamped if id(word) not in forced_ids]
        if dedup:
            kept = self.word_filter.deduplicate_by_sentence(candidates, lambda word: card_sentence(word)[1])
            _note_dropped(drops, NotMinedReason.ONE_PER_SENTENCE, candidates, kept)
            if len(kept) != len(candidates):
                logger.info(
                    "automatic cue merge: %d word(s) dropped as duplicate sentences", len(candidates) - len(kept)
                )
            candidates = kept
        if length_caps:
            kept = self.word_filter.filter_by_sentence_length(
                candidates,
                max_duration=self.config.max_sentence_duration_seconds,
                max_chars=self.config.max_sentence_chars,
                measure=card_sentence,
            )
            _note_dropped(drops, NotMinedReason.SENTENCE_LENGTH, candidates, kept)
            removed = len(candidates) - len(kept)
            if removed:
                logger.info("automatic cue merge: %d word(s) dropped by the sentence-length caps", removed)
                self._report_sentence_length_rejects(removed)
            candidates = kept
        kept_ids = {id(word) for word in candidates}
        return [word for word in stamped if id(word) in forced_ids or id(word) in kept_ids]

    def _materialize_line_expansions(
        self,
        words: list[TokenizedWord],
        subtitle_file: Path,
        subtitle_offset: float | None = None,
    ) -> list[TokenizedWord]:
        """Rebuild curator-expanded words against the episode's full cue list (Issue #120).

        Runs between curation and phase 3 so the merged sentence/timings feed
        media extraction, lookups and card creation alike. ``parse_raw_entries``
        is the neighbor source — it is the complete ordered list (``line_index``
        drops zero-lemma lines) and must be re-parsed at the SAME
        ``subtitle_offset`` the words carry, or the two sides land on different
        timelines. The all-zero fast path skips the re-parse entirely (every run
        without an expansion).
        """
        if all(word.line_expansion == (0, 0) for word in words):
            return words
        entries = self.subtitle_parser.parse_raw_entries(subtitle_file, subtitle_offset)
        return [
            self.word_filter.expand_word_lines(word, entries) if word.line_expansion != (0, 0) else word
            for word in words
        ]

    def _materialize_reading_expansions(
        self, words: list[TokenizedWord], document: ReadingDocument
    ) -> list[TokenizedWord]:
        """:meth:`_materialize_line_expansions` for a reading run: neighbouring units merged.

        The neighbours are ``reading_entries``, the units' card sentences at the
        unit index the words carry as their time. A merged word keeps its own
        unit's index as its time (``expand_word_lines`` would move it to the
        first merged unit): phase 3' maps that index to the picture or manga
        crop, and phase 5 to the Source location, so both stay the named
        unit's while the sentence is the merged one. Only the ``--api`` callback
        stamps an expansion here; the Word Curator builds no expansion buttons
        on a reading run, so its runs take the all-zero fast path.
        """
        if all(word.line_expansion == (0, 0) for word in words):
            return words
        entries = self.subtitle_parser.reading_entries(document.units, subtitle_cleanup=reading_cleanup(document))
        merged: list[TokenizedWord] = []
        for word in words:
            if word.line_expansion == (0, 0):
                merged.append(word)
                continue
            expanded = self.word_filter.expand_word_lines(word, entries)
            merged.append(replace(expanded, start_time=word.start_time, end_time=word.end_time, duration=word.duration))
        return merged

    def _materialize_sentence_edits(self, words: list[TokenizedWord]) -> list[TokenizedWord]:
        """Rebuild curator-edited words through the run's own parser.

        Runs after :meth:`_materialize_line_expansions` on both mining paths, so
        the edit (seeded in the curator from the already-merged line) is the
        last word on the sentence while the merged timing stays the media
        window. Rebuilt words are re-ranked here because phase 2 ranked the
        spelling the user replaced. The all-None fast path is every run where
        nobody opened the editor.

        An edit can turn a word into another selected word's card front after
        phase 2's within-run collapse ran. AnkiConnect's addNotes rejects and
        rolls back a whole request holding two notes with one first field, so
        the first of each ``mined_form`` is kept, under phase 2's own
        ``allow_duplicate_cards`` gate (BA-020). Fronts compare under the
        language's comparison fold, the identity phase 2's collapse uses.
        """
        if all(word.sentence_edit is None for word in words):
            return words
        rebuilt = [
            resolve_sentence_edit(word, self._parse_sentence) if word.sentence_edit is not None else word
            for word in words
        ]
        edited = [new for new, old in zip(rebuilt, words, strict=True) if old.sentence_edit is not None]
        self._attach_frequency(edited)
        logger.info("sentence edits materialised: %d word(s) rebuilt", len(edited))
        if self.config.allow_duplicate_cards:
            return rebuilt
        fold = self.profile.dedup_fold
        seen: set[str] = set()
        unique: list[TokenizedWord] = []
        for word in rebuilt:
            key = word.mined_form if fold is None else fold(word.mined_form)
            if key in seen:
                logger.info("sentence edit: dropped a second card for %r in this run", word.mined_form)
                continue
            seen.add(key)
            unique.append(word)
        return unique

    def _load_secondary_entries(self, secondary_subtitle_file: Path | None) -> list[tuple[float, float, str]] | None:
        """Raw cues of the secondary-language track at a ZERO offset, or None without one.

        The same ``parse_raw_entries`` the curator context uses, so both see
        identical cues; the track's own offset is applied by
        ``attach_translations`` (and by the curator's column), never baked into
        the times here. The second track skips the mining language's decode
        ladder -- it's not in that language -- and goes through BOM detection
        then charset detection instead; the user's subtitle regex filter still
        runs like the primary. A track that cannot be decoded raises
        ``SubtitleParseError`` and fails the run.
        """
        if secondary_subtitle_file is None:
            return None
        try:
            entries = self.subtitle_parser.parse_raw_entries(
                secondary_subtitle_file, 0.0, encodings=(), translation=True
            )
        except SubtitleParseError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                raise  # "not found" already names the file, and its format is not the problem
            # Two subtitle files are in play: say which one.
            raise SubtitleParseError(
                f"The translation file {secondary_subtitle_file.name} could not be read. Check the file format."
            ) from exc
        logger.info("secondary subtitle: %d cue(s) from %s", len(entries), secondary_subtitle_file.name)
        return entries

    def _auto_secondary_entries(self, video_file: Path, temp_dir: Path) -> list[tuple[float, float, str]] | None:
        """F-04: the translation track picked for ``video_file`` when the user chose none, or None.

        Picked once per video for this processor's life and named in the
        Activity Log on that first pick (R15). Finding nothing is only a log
        line: a run without a translation stays as quiet as it always was.
        """
        if video_file in self._auto_translations:
            return self._auto_translations[video_file]
        picked = load_auto_translation(
            video_file, self.config, self.subtitle_parser, temp_dir, is_cancelled=lambda: self.cancelled
        )
        if picked is None and self.cancelled:
            return None  # not an answer: a later run looks again
        if picked is None:
            self._auto_translations[video_file] = None
            logger.info("secondary subtitle: no translation track found for %s", video_file.name)
            return None
        self._auto_translations[video_file] = picked.entries
        if picked.candidate.sidecar is not None:
            template = QCoreApplication.translate("EpisodeProcessor", "Translation subtitles picked automatically: %1")
        else:
            template = QCoreApplication.translate(
                "EpisodeProcessor", "Translation subtitles picked automatically: embedded track %1"
            )
        self.presenter.show_info(tr_format(template, picked.candidate.label))
        logger.info(
            "secondary subtitle: auto-picked %s for %s, %d cue(s)",
            picked.candidate.label,
            video_file.name,
            len(picked.entries),
        )
        return picked.entries

    def auto_translation_entries(self, video_file: Path) -> list[tuple[float, float, str]]:
        """The cues :meth:`_auto_secondary_entries` picked for ``video_file``; [] when none was picked.

        Read by the curation context builders while the worker is parked in
        the curator, so the Translation column shows what the cards will get.
        """
        return list(self._auto_translations.get(video_file) or [])

    def _apply_strict_card_order(
        self,
        words: list[TokenizedWord],
        all_words: list[TokenizedWord],
    ) -> list[TokenizedWord]:
        """Re-sort ``words`` into first-appearance order when the setting is on.

        ``all_words`` is the phase-1 parse output, which is already appearance
        order and mined_form-deduped on both entrypoints (``parse_subtitle_file``
        and ``parse_text_units``), so ``mined_form`` is a stable key that
        survives every phase-2 filter, the i+1 sentence swap and the curator's
        sentence-variant substitution — none of which change the card front.
        A curator sentence edit can, so this runs before
        :meth:`_materialize_sentence_edits`, which keeps the list order.

        This is the ONLY site that restores order, which is why it runs after
        curation: from here to ``addNotes`` every stage is strictly positional
        (phase 4's three result lists are index-parallel, phase 5 zips them,
        ``create_cards_batch`` only ever subtracts), so this sort is the order
        Anki receives and therefore the new-card positions it assigns. Running
        last also means it deliberately overrides all three upstream
        reorderings: the whitelist force-include prepend, the Word Curator's
        clicked column sort, and the season-mode merged pool order. ``sorted``
        is stable, so a word with no phase-1 slot (should not occur) keeps its
        relative position at the end rather than being dropped.
        """
        if not self.config.strict_card_order:
            return words
        order = {word.mined_form: index for index, word in enumerate(all_words)}
        return sorted(words, key=lambda word: order.get(word.mined_form, len(order)))

    def process_episode(
        self,
        video_file: Path,
        subtitle_file: Path,
        progress_callback: ProgressCallback | None = None,
        curation_callback: Callable[[list], list | None] | None = None,
        episode_name_override: str | None = None,
        series_name_override: str | None = None,
        audio_track_override: int | None = None,
        source_label_override: str | None = None,
        audio_only: bool = False,
        cancel_event: threading.Event | None = None,
        subtitle_offset: float | None = None,
        secondary_subtitle_file: Path | None = None,
        secondary_subtitle_offset: float = 0.0,
        _outer_kind: str | None = None,
    ) -> ProcessingResult:
        """Process a single episode and create Anki cards.

        Orchestrates the five phase helpers: parse → filter → extract media →
        lookup definitions/pitch → create cards. Each phase is a small method
        on this class; this entrypoint owns only the phase body (cancellation
        checkpoints and early-return paths), while the shared run skeleton
        (pre-flight, temp allocation, cancel bridge, cleanup) lives in
        :meth:`_run_pipeline`.

        Args:
            video_file: Path to video file.
            subtitle_file: Path to subtitle file.
            progress_callback: Optional progress callback.
            curation_callback: Optional callback for word curation. Receives
                filtered words. Returns the user-selected subset (an empty list
                means "confirmed with nothing selected" → a completed run with
                zero new cards), or ``None`` if the user cancelled/rejected the
                dialog → a cancelled result.
            episode_name_override: Optional override for the episode identity
                passed to stats_service. When ``None`` (default) the identity
                is derived from ``video_file.stem`` (preserves current file-based
                flow). Used by ``process_youtube_url`` to record
                ``YT:<video_id>``.
            series_name_override: Optional override for the series identity
                passed to stats_service. When ``None`` the identity is derived
                from ``video_file.parent.name``.
            audio_track_override: Optional 0-indexed audio track to extract instead of
                auto-detecting Japanese. None (default) preserves existing JP auto-detect behavior.
            source_label_override: Optional override for the card "source" field
                origin. When ``None`` (default) the origin is built from the
                resolved series/episode identity as ``"<series> — <episode>"``
                (em dash, U+2014). Used by ``process_youtube_url`` to stamp the
                actual video title instead of the synthetic ``YT:<video_id>``.
            audio_only: If True (audiobook mining), media extraction skips
                per-word screenshots and reuses the file's embedded cover art
                instead. False (default) preserves existing video behavior.
            cancel_event: Optional threading event set by a worker on
                cancellation. When provided it is bridged into this run's
                phase checkpoints and the media extractor's cancelled_check
                (via :attr:`cancelled`) for the duration of this call only —
                workers must use this instead of the sticky :meth:`cancel`,
                which poisons shared processors across runs (see __init__).
            subtitle_offset: Seconds to shift subtitle timings by for THIS call
                only. ``None`` (default) leaves the parser on its own
                ``config.subtitle_offset``. The batch queue runs one processor
                over items with different offsets and passes each item's here,
                so a per-item config copy (and the per-item service rebuild it
                forced) is no longer needed.
            secondary_subtitle_file: A second subtitle file in another language
                (F7). Parsed once at a ZERO offset; each surviving word gets the
                cues overlapping its final sentence window as
                ``sentence_translation``. None (every path but Video -> Single
                with the feature on) leaves the field "".
            secondary_subtitle_offset: Seconds to shift that track by, applied
                at match time so the curator, which holds the same zero-offset
                cues, can move the offset without a re-parse.
            _outer_kind: Private seam for ``process_youtube_url``: the run's
                ``Pipeline start``/``Pipeline end`` receipt was already stamped
                by that outer entry point (which owns the fetch stage this call
                cannot see), so this call stamps none and only inherits the
                ``kind`` for the terminal failure line. ``None`` — every other
                caller — makes this call the receipt owner.

        Returns:
            ProcessingResult with statistics.

        Raises:
            SetupError: note type / field mapping is misconfigured, no usable
                offline dictionary is installed, or ffmpeg is missing.
            AnkiConnectionError: AnkiConnect is unreachable.
        """
        # Cues: the closest match to _clean_line_text (annotation strip + regex
        # filter). Its markup strip is not applied — text typed into the editor
        # carries no ASS/SRT markup.
        self._sentence_parse_cleanup = True
        series_name = _resolve_identity(series_name_override, video_file.parent.name)
        episode_name = _resolve_identity(episode_name_override, video_file.stem)
        ctx = _EpisodeContext(
            start_time=time.time(),
            video_file_str=str(video_file),
            subtitle_file_str=str(subtitle_file),
            episode_name=episode_name,
            series_name=series_name,
            source_label=source_label_override or _source_label(series_name, episode_name),
            kind=_outer_kind or "episode",
            tag_values=_episode_tag_values(series_name, episode_name),
            receipt=(
                None
                if _outer_kind is not None
                else self._run_receipt_fields(
                    kind="episode",
                    episode=episode_name,
                    series=series_name,
                    video=str(video_file),
                    subtitle=str(subtitle_file),
                    secondary=str(secondary_subtitle_file) if secondary_subtitle_file is not None else "",
                    offset=self.config.subtitle_offset if subtitle_offset is None else subtitle_offset,
                    curation=curation_callback is not None,
                )
            ),
        )

        def _body(temp_folder: Callable[[], Path]) -> ProcessingResult:
            # Invalidate the per-file audio stream cache before extraction so that
            # cross-run file replacement (re-encode, swap, restore) cannot strand
            # the resolver on stale ffprobe output. Within this run the cache will
            # repopulate on the first probe and protect against double-probes
            # (the 2e0cc13 perf win). Video-only — omitted on the reading path.
            self.media_extractor.invalidate_audio_stream_cache(video_file)
            # F-08 step 2: the video's opening/ending chapters, before anything parses.
            self._register_op_ed_chapters(video_file, subtitle_file, subtitle_offset)

            # Interactive curation offers a per-word sentence picker, which needs
            # the line index (all lines each lemma appears on). Build it for that
            # path too — not just the i+1 filter.
            want_line_index = curation_callback is not None
            with timed_phase("parse", logger):
                all_words, line_index = self._phase1_parse(
                    ctx,
                    subtitle_file,
                    progress_callback,
                    want_line_index=want_line_index,
                    subtitle_offset=subtitle_offset,
                )
            if self.cancelled:
                return self._cancelled_result_from_ctx(ctx)
            # Parsed here, not lazily: a second file that will not parse should
            # fail the run before filtering and curation spend their time.
            secondary_entries = self._load_secondary_entries(secondary_subtitle_file)
            # The --api callback (cli/api/lines.py WordSelection) can make a named
            # word from its named line, so an empty parse, phase 2 or merge stamp
            # does not end its run: it gets whatever is left, possibly nothing.
            makes_words = getattr(curation_callback, "makes_words", False)
            if not all_words:
                entries = self.subtitle_parser.parse_raw_entries(subtitle_file, subtitle_offset)
                self.presenter.show_warning(self._no_words_message(text for _start, _end, text in entries))
                ctx.zero_cards_reason = ZeroCardsReason.NO_WORDS
                if not makes_words:
                    return ctx.build_result()
                unknown_words: list[TokenizedWord] = []
            else:
                # MS-28: before phase 2, so the warning leads the filter lines.
                # Not on the season mine pass: its pre-pass already checked this file.
                if getattr(curation_callback, "fixed_subset", None) is None:
                    self._warn_if_wrong_language(all_words)
                with timed_phase("filter", logger):
                    unknown_words = self._phase2_filter(ctx, all_words, line_index, progress_callback, collapse=False)
                if self.cancelled:
                    return self._cancelled_result_from_ctx(ctx)
            fixed_subset = getattr(curation_callback, "fixed_subset", None)
            if fixed_subset is not None:
                # The season mine pass: the season curator already chose these
                # words, sentences and merges, so this re-parse's coverage picks
                # (and an empty phase 2) do not override them. Only the known
                # check (T3) applies, on this pass's own snapshot: an earlier
                # episode's mine pass may have just carded one of them.
                # The pre-pass already reported this file's parse and filter drops;
                # this pass's own phase 2 picked nothing (the season curator did).
                ctx.not_mined.clear()
                ctx.reviewed = True
                unknown_words = self._season_subset_still_unknown(ctx, fixed_subset)
                if not unknown_words:
                    return ctx.build_result(new_words_found=0)
            elif not unknown_words:
                if all_words:  # an empty parse has said so already
                    self._report_no_mineable_words(ctx)
                if not makes_words:
                    return ctx.build_result(new_words_found=0)
            else:
                # Before curation on purpose: the curator opens on the merged
                # sentence and treats the stamp as what its ± line buttons extend
                # from. A no-op unless the setting is on. Its sentence-length pass
                # can drop every word, so the phase-2 guard repeats here.
                unknown_words = self._auto_stamp_line_expansions(
                    unknown_words,
                    subtitle_file,
                    subtitle_offset,
                    line_index=line_index,
                    unknown_lemmas=ctx.unknown_lemmas,
                    unknown_fronts=ctx.unknown_fronts,
                    drops=ctx.not_mined,
                )
                # The collapse keeps one word per card identity. It runs after the
                # merge's caps and re-dedup, so an alias they drop cannot take the
                # slot its surviving alias needed (P2, audit L2-001). Forced words
                # are still first, so they keep winning their slot (R2). The
                # converse is phase 2's own order between its dedup and the
                # collapse: an alias the collapse drops can still be the first
                # word on a merged sentence and drop a line-mate in the re-dedup.
                collapse_counts = _Phase2Counts()
                collapsed = self._phase2_collapse_duplicates(unknown_words, collapse_counts)
                _note_dropped(ctx.not_mined, NotMinedReason.SAME_CARD, unknown_words, collapsed)
                unknown_words = collapsed
                log_summary(
                    logger,
                    "Within-run collapse",
                    out=len(unknown_words),
                    duplicate_expression_rejects=collapse_counts.duplicate_expression_rejects,
                )
                if not unknown_words:
                    self._report_no_mineable_words(ctx)
                    if not makes_words:
                        return ctx.build_result(new_words_found=0)
                # The merge's caps and dedup can drop words; a curator re-stamps
                # this from its selection, a run without one reports it as is.
                ctx.new_words_found = len(unknown_words)

            if fixed_subset is None and not audio_only:  # the season's pre-pass already checked
                self._check_picture(video_file)

            # F-04: the feature is on and no file was chosen, so the run picks a
            # translation itself (a sidecar named for the video or a text track
            # inside it). That track sits on the video's own timeline: the
            # offset the caller passed belongs to a chosen file, not to it.
            # Audiobooks and the YouTube inner run have no translation input;
            # --api runs turn the switch off in resolve_run_config (the caller
            # names its own track). Only once there is something to mine: an
            # embedded track is read out of the whole video file. Before
            # curation: the curator's Translation column shows the pick.
            translation_offset = secondary_subtitle_offset
            if (
                secondary_entries is None
                and self.config.secondary_subtitle_enabled
                and not audio_only
                and _outer_kind is None
            ):
                # A scratch folder of its own, gone before the word review: the
                # run's media folder is made only when phase 3 needs it (see
                # _run_pipeline_body), and this one must not wait through the
                # review either.
                scratch = self._allocate_run_temp_folder()
                try:
                    secondary_entries = self._auto_secondary_entries(video_file, scratch)
                finally:
                    shutil.rmtree(scratch, ignore_errors=True)
                if self.cancelled:
                    return self._cancelled_result_from_ctx(ctx)
                translation_offset = 0.0

            if fixed_subset is None:  # the season's pre-pass already said it
                # Before the review, so a Cancel there costs no picks.
                self._warn_if_other_audio(video_file, audio_track_override)

            if curation_callback is not None and fixed_subset is None:
                # count_fronts reuses the phase-1 parse cache, so no second MeCab pass.
                outcome = self._run_curation(
                    ctx,
                    unknown_words,
                    line_index,
                    self.subtitle_parser.count_fronts(subtitle_file),
                    curation_callback,
                )
                if isinstance(outcome, ProcessingResult):
                    return outcome
                unknown_words = outcome
            # Outside the curation branch: the merge can now be stamped with no
            # curator in the loop (Review words off, batch). Both
            # calls fast-path out when nothing was stamped or edited, so an
            # untouched run pays nothing for standing here.
            unknown_words = self._materialize_line_expansions(unknown_words, subtitle_file, subtitle_offset)
            # Before the edits: one can give a word a front the parse never saw.
            unknown_words = self._apply_strict_card_order(unknown_words, all_words)
            unknown_words = self._materialize_sentence_edits(unknown_words)

            if secondary_entries is not None:
                # After curation and expansion materialisation on purpose: a
                # sentence pick or a +line has already moved the window this
                # matches against. The curator painted its column from the same
                # cues with the same function, so the card agrees with it.
                attach_translations(unknown_words, secondary_entries, offset=translation_offset)

            with timed_phase("extract", logger):
                media_results = self._phase3_extract(
                    ctx,
                    video_file,
                    unknown_words,
                    progress_callback,
                    temp_folder(),
                    audio_track_override,
                    audio_only=audio_only,
                )
            if self.cancelled:
                return self._cancelled_result_from_ctx(ctx)
            if not media_results:
                self.presenter.show_warning(
                    QCoreApplication.translate(
                        "EpisodeProcessor", "Could not extract media for any word — no cards created"
                    )
                )
                return ctx.build_result(errors=["Media extraction failed for all words"])
            self.presenter.show_success(
                QCoreApplication.translate("EpisodeProcessor", "Extracted media for %n word(s)", "", len(media_results))
            )

            with timed_phase("lookup", logger):
                definitions, glossaries, pitch_data = self._phase4_lookup(ctx, media_results, progress_callback)
            if self.cancelled:
                return self._cancelled_result_from_ctx(ctx)

            with timed_phase("cards", logger):
                cards_created, created_note_ids, mined_forms = self._phase5_create(
                    ctx, media_results, definitions, glossaries, pitch_data, progress_callback
                )
            result = ctx.build_result(
                cards_created=cards_created,
                card_ids=created_note_ids,
                mined_forms=mined_forms,
                mined_forms_language=config_language(self.config),
            )
            self._record_session(ctx, result)
            return result

        return self._run_pipeline(ctx, cancel_event, _body)

    def _stamp_write_provenance(
        self,
        result: ProcessingResult,
        *,
        failure: BaseException | None = None,
    ) -> ProcessingResult:
        """Record what this run can prove about Anki note writes (D30).

        The single funnel: every ``ProcessingResult`` :meth:`_run_pipeline`
        hands back — success, early phase return, cancellation, partial failure —
        passes through here, so none can escape still carrying the dataclass
        default. Automatic retry consumes these two fields; the pipeline is the
        last place that can see the live service state and the raised exception
        before both are flattened into ``errors`` strings.
        :meth:`_stamp_whitelist_coverage` rides the same funnel, for the same
        reason.

        Fail closed on the write state: a service whose ``anki_write_state`` is
        not a real :class:`AnkiWriteState` (a stub, a mock, a string) has proved
        nothing, so it reports the unsafe answer rather than the retryable one.
        """
        state = getattr(self.anki_service, "anki_write_state", None)
        result.anki_write_state = state if isinstance(state, AnkiWriteState) else AnkiWriteState.NOTE_WRITE_UNCERTAIN
        result.failure_is_transient = failure is not None and is_transient_anki_transport_error(failure)
        return result

    def _stamp_not_mined(self, ctx: _EpisodeContext, result: ProcessingResult) -> ProcessingResult:
        """Attach why this item's words made no card to whatever result leaves the pipeline.

        Same funnel and reasoning as :meth:`_stamp_whitelist_coverage`. Parse and
        phase-2 reasons come from ``ctx``; phases 3 and 4 from
        ``last_word_drops`` and Anki's refusals from ``last_not_created`` (the
        channels ``--api`` reads), overwriting: a word that reached phase 3
        passed every gate before it. Mined is Anki's own confirmation list. A
        stub service contributes nothing.
        """
        drops = dict(ctx.not_mined)
        for front, state in self.last_word_drops.items():
            if state in _WORD_DROP_REASONS:
                drops[front] = _WORD_DROP_REASONS[state]
        not_created = getattr(self.anki_service, "last_not_created", None)
        if isinstance(not_created, dict):
            for front, state in not_created.items():
                if state in _NOT_CREATED_REASONS:
                    drops[front] = _NOT_CREATED_REASONS[state]
        forms = getattr(self.anki_service, "last_created_mined_forms", None)
        refusals = getattr(self.anki_service, "last_refusal_reasons", None)
        result.not_mined = NotMinedReport.from_drops(
            drops,
            mined=frozenset(forms) if isinstance(forms, list) else frozenset(),
            refusals=refusals if isinstance(refusals, dict) else None,
        )
        return result

    def _stamp_whitelist_coverage(self, ctx: _EpisodeContext, result: ProcessingResult) -> ProcessingResult:
        """Attach the run's whitelist coverage to whatever result leaves the pipeline.

        Sits beside :meth:`_stamp_write_provenance` at the one funnel every
        result passes - success, early phase return, cancel, partial failure -
        so a cancelled result (built outside ``build_result``) keeps the
        entries and known words phase 2 established, and a run that failed
        after Anki confirmed some cards still counts them as mined. Mined is
        read from the service's own confirmation lists, reset per run in
        :meth:`_reset_run_write_state`, never from the payloads we sent: a
        duplicate Anki refused or a batch cut short by a cancel is not mined.

        A service whose confirmation lists are not real aligned lists (a stub,
        a mock) contributes no mined words rather than a wrong answer.
        """
        coverage = ctx.whitelist_coverage
        wls = self._active_whitelist()
        if coverage is None or wls is None:
            return result
        forms = getattr(self.anki_service, "last_created_mined_forms", None)
        lemmas = getattr(self.anki_service, "last_created_lemmas", None)
        if not isinstance(forms, list) or not isinstance(lemmas, list) or len(forms) != len(lemmas):
            result.whitelist_coverage = coverage
            return result
        result.whitelist_coverage = replace(
            coverage, mined=whitelist_hits(folded_pairs(zip(forms, lemmas, strict=True), self.profile.dedup_fold), wls)
        )
        return result

    def _unexpected_exception_result(self, ctx: _EpisodeContext, e: Exception) -> ProcessingResult:
        """Convert a non-``AnkiMinerException`` failure into a structured ``ProcessingResult``.

        Shared by :meth:`_run_pipeline`'s own catch-all and its pre-flight wrapper
        (``_preflight_card_target``, Task 15 / SM7)
        so both routes produce the identical failure shape instead of one of them
        letting the exception escape raw with no ``ProcessingResult`` at all.
        """
        # logger.error(..., exc_info=e), not logger.exception()/exc_info=True:
        # this helper is called from more than one except block, and ruff's
        # LOG004/LOG014 rules flag both of those forms as lexically outside a
        # handler even though the traceback is genuinely live here. Passing
        # the caught exception object itself sidesteps both checks while
        # logging the identical traceback.
        logger.error("EpisodeProcessor unhandled exception", exc_info=e)
        ctx.errors.append(f"Unexpected error: {e}")
        partial_ids = list(self.anki_service.last_created_note_ids)
        self.presenter.show_error(
            tr_format(QCoreApplication.translate("EpisodeProcessor", "Unexpected error: %1"), str(e))
        )
        return self._stamp_not_mined(
            ctx,
            self._stamp_whitelist_coverage(
                ctx, self._stamp_write_provenance(self._partial_failure_result(ctx, partial_ids), failure=e)
            ),
        )

    def _partial_failure_result(self, ctx: _EpisodeContext, partial_ids: list[int]) -> ProcessingResult:
        """Shared except-handler tail: note any partial cards and build the failure result.

        Cards Anki confirmed before the failure are recorded like any created card:
        their 'mined' known-words receipt (for Undo) and the run's stats session.
        """
        if not partial_ids:
            return ctx.build_result(cards_created=0, card_ids=[])
        ctx.errors.append(
            QCoreApplication.translate(
                "EpisodeProcessor",
                "Run failed after creating %n card(s); they remain in Anki and can be undone.",
                "",
                len(partial_ids),
            )
        )
        mined_forms = self._record_mined_receipt(set(self.anki_service.last_created_mined_forms))
        result = ctx.build_result(
            cards_created=len(partial_ids),
            card_ids=partial_ids,
            mined_forms=mined_forms,
            mined_forms_language=config_language(self.config),
        )
        self._record_session(ctx, result)
        return result

    def _phase3_reading_media(
        self,
        ctx: _EpisodeContext,
        document: ReadingDocument,
        unknown_words: list[TokenizedWord],
        progress_callback: ProgressCallback | None,
        run_temp_folder: Path,
    ) -> list[tuple[TokenizedWord, MediaData]]:
        """Phase 3' (reading): materialize each word's page/cover image, then fetch
        expression audio. No ffmpeg. Sentence audio is the unit's own clip (an
        Anki deck card, which also brings its translation line) or TTS.

        Each surviving word maps back to its source unit via
        ``int(word.start_time)`` (the parser stamps the unit index as the dummy
        start; an i+1 swap re-stamps it to the chosen line's unit, so the image
        and page label always match the card's sentence). Unique ``ImageRef``s
        materialize once (a page shared by many words, or a book cover shared by
        every word, converts a single time). Image failures never abort the
        volume — it keeps mining imageless (the image band is still consumed
        unconditionally):

        * A ``SetupError`` from an unsafe archive is caught per-archive: one
          warning, the archive is skipped for every remaining ref.
        * A ``zipfile.BadZipFile`` means the whole archive is corrupt/unusable —
          same per-archive skip-and-warn-once handling.
        * A ``PIL.UnidentifiedImageError`` / ``OSError`` (corrupt or undecodable
          page, or a missing codec in a frozen bundle) is per-ref: one warning
          naming the page, that word goes imageless, the rest of the archive
          stays readable.

        Warnings fire once per failing archive/ref (``failed_archives`` /
        ``failed_refs`` memos) even when the ref is shared by many words.
        """
        # Label-only kind split: manga cards carry a distinct page image each,
        # while a book attaches one cover to every card (txt and subtitles have
        # none, an Anki deck card brings its own picture) — so the image-stage
        # wording differs. Only the text varies.
        # Derived once here, used at the two sites below.
        is_book = document.kind in ("book", "subtitle", "deck")
        image_stage_desc = (
            QCoreApplication.translate("EpisodeProcessor", "Preparing card images")
            if is_book
            else QCoreApplication.translate("EpisodeProcessor", "Preparing page images")
        )
        image_item_template = (
            QCoreApplication.translate("EpisodeProcessor", "Card image: %1")
            if is_book
            else QCoreApplication.translate("EpisodeProcessor", "Page image: %1")
        )
        self._announce_stage(progress_callback, 3, image_stage_desc)
        images_dir = run_temp_folder / "images"
        units_by_index = {unit.index: unit for unit in document.units}
        picture_mapped = bool(self.config.anki_fields.get("picture"))
        audio_mapped = bool(self.config.anki_fields.get("audio"))

        # YOU own the per-run bookkeeping: a unique-ref → materialized-path memo,
        # a set of archives whose safety gate failed or that are corrupt (skip
        # their remaining refs, warn once each), and a set of individual refs
        # whose page failed to decode (skip re-attempt, warn once each even when
        # the page/cover is shared by many words).
        # Keyed by (page, block box), not the page alone (F-11): with manga crop
        # on, two words on one page with different blocks need two pictures.
        # With crop off every key's box is None, which is the per-page memo of old.
        ref_cache: dict[tuple[ImageRef, tuple[int, int, int, int] | None], Path] = {}
        failed_archives: set[Path] = set()
        failed_refs: set[ImageRef] = set()
        # One open ZipFile per archive for the whole phase (a manga volume's
        # refs share a handful of archives across hundreds of pages) instead of
        # re-parsing the central directory on every prepare_card_image call.
        archive_handles: dict[Path, zipfile.ZipFile] = {}
        # The page decoded last: words come in reading order, so the next crop is
        # usually cut from the same page.
        page_cache: dict[ImageRef, Image.Image] = {}

        media_results: list[tuple[TokenizedWord, MediaData]] = []

        # on_start fires even for text-only volumes with zero image refs, so the
        # stage still declares its true denominator (which is then legitimately
        # zero) rather than going silent.
        if progress_callback is not None:
            progress_callback.on_start(
                len(unknown_words),
                image_stage_desc,
            )
        try:
            for i, word in enumerate(unknown_words):
                # Honor cancel WITHIN the loop (mirrors AudioStage._run_stage): a
                # large mokuro volume can hold hundreds of pages, and without this a
                # cancel would only take effect after every page is materialized. Break
                # and return the partial results — the audio fetchers below and the
                # phase-boundary check in process_reading each re-check cancelled.
                if self.cancelled:
                    break
                media = MediaData()
                unit = units_by_index.get(int(word.start_time))
                ref = unit.image_ref if unit is not None else None
                crop_box = unit.block_box if unit is not None and self.config.crop_manga_to_text else None
                if picture_mapped and ref is not None and ref.source not in failed_archives and ref not in failed_refs:
                    image_path = ref_cache.get((ref, crop_box))
                    if image_path is None:
                        try:
                            # No crop keeps the pre-F-11 call exactly, so a crop-off run is unchanged.
                            if crop_box is None:
                                image_path = prepare_card_image(ref, images_dir, archive_handles)
                            else:
                                image_path = prepare_card_image(
                                    ref, images_dir, archive_handles, block_box=crop_box, page_cache=page_cache
                                )
                        except SetupError as exc:
                            # Appending to document.warnings here would be lost (the
                            # up-front drain already ran) — surface directly, once
                            # per archive.
                            failed_archives.add(ref.source)
                            _log_reading_image_failure(ref, exc)
                            self.presenter.show_warning(
                                tr_format(
                                    QCoreApplication.translate(
                                        "EpisodeProcessor",
                                        "Skipped unsafe image archive %1 — its cards have no page image",
                                    ),
                                    ref.source.name,
                                )
                            )
                            image_path = None
                        except ReadingImageArchiveError as exc:
                            failed_archives.add(ref.source)
                            _log_reading_image_failure(ref, exc)
                            self.presenter.show_warning(
                                tr_format(
                                    QCoreApplication.translate(
                                        "EpisodeProcessor",
                                        "Could not open image archive %1 — its cards have no page image",
                                    ),
                                    ref.source.name,
                                )
                            )
                            image_path = None
                        except (
                            ReadingImageMemberError,
                            OSError,
                            ValueError,
                            zipfile.BadZipFile,
                            RuntimeError,
                            NotImplementedError,
                            EOFError,
                        ) as exc:
                            # An image failure must never abort the volume (the plan's
                            # degradation policy: keep mining imageless). A BadZipFile
                            # (NOT an OSError subclass) means the whole archive is
                            # corrupt → skip its remaining refs, warn once, like the
                            # unsafe-archive gate. A PIL UnidentifiedImageError / bare
                            # OSError (undecodable page, missing codec in a frozen
                            # bundle) is per-ref → warn once naming the page, drop this
                            # word's image, leave the rest of the archive readable.
                            _log_reading_image_failure(ref, exc)
                            if ref.entry is not None and isinstance(exc, zipfile.BadZipFile):
                                failed_archives.add(ref.source)
                                self.presenter.show_warning(
                                    tr_format(
                                        QCoreApplication.translate(
                                            "EpisodeProcessor",
                                            "Skipped corrupt image archive %1 — its cards have no page image",
                                        ),
                                        ref.source.name,
                                    )
                                )
                            else:
                                failed_refs.add(ref)
                                self.presenter.show_warning(
                                    tr_format(
                                        QCoreApplication.translate(
                                            "EpisodeProcessor",
                                            "Skipped unreadable page image %1 — its card has no picture",
                                        ),
                                        ref.entry if ref.entry is not None else ref.source.name,
                                    )
                                )
                            image_path = None
                        else:
                            ref_cache[(ref, crop_box)] = image_path
                    if image_path is not None:
                        media.screenshot_path = image_path
                        media.screenshot_filename = image_path.name
                if unit is not None:
                    # kind="deck": the card brought its own recording and
                    # translation line. Every other kind leaves both empty.
                    if audio_mapped and unit.audio_ref is not None:
                        media.audio_path = unit.audio_ref
                        media.audio_filename = unit.audio_ref.name
                    if unit.translation:
                        word.sentence_translation = unit.translation
                media_results.append((word, media))
                if progress_callback is not None:
                    progress_callback.on_progress(
                        i + 1,
                        tr_format(image_item_template, word.mined_form),
                    )
        finally:
            page_cache.clear()  # tens of MB, not needed through the audio stages
            for zf in archive_handles.values():
                # Isolate each close(): one archive's OSError must not skip
                # closing the rest of the still-open handles.
                with contextlib.suppress(OSError):
                    zf.close()
        if progress_callback is not None:
            progress_callback.on_complete()

        self._audio_stage.fetch_expression_audio(media_results, progress_callback)

        self._audio_stage.fetch_sentence_audio(media_results, progress_callback)

        log_summary(
            logger,
            "Phase 3 reading media",
            attempted=len(unknown_words),
            produced=len(media_results),
            failures=max(0, len(unknown_words) - len(media_results)),
            images=len(ref_cache),
            degradations=len(failed_archives) + len(failed_refs),
            archive_failures=len(failed_archives),
            ref_failures=len(failed_refs),
        )
        return media_results

    def process_reading(
        self,
        document: ReadingDocument,
        *,
        progress_callback: ProgressCallback | None = None,
        curation_callback: Callable[[list], list | None] | None = None,
        cancel_event: threading.Event | None = None,
        source_label_override: str | None = None,
        series_name_override: str | None = None,
        episode_name_override: str | None = None,
    ) -> ProcessingResult:
        """Mine a loaded reading document (manga volume / novel) into Anki cards.

        Mirrors :meth:`process_episode`'s skeleton over ``ReadingDocument``:
        text-unit parse (phase 1') → filter (phase 2) → image materialization +
        expression audio (phase 3') → definitions (phase 4) → cards (phase 5).
        Video-only steps (ffmpeg extraction, audio-stream cache invalidation)
        are omitted. Each ``document.warnings`` entry (text-only volume, unusable
        cover, unmatched pages) is surfaced up front via
        ``presenter.show_warning`` so load-time degradations stay visible.

        Args:
            document: The loaded document to mine.
            progress_callback: Optional progress callback; wraps only phases
                3'/4/5 in a single weighted sweep.
            curation_callback: Optional per-word curation callback; same
                semantics as :meth:`process_episode`, ``makes_words`` included.
                A curated ``line_expansion`` merges the neighbouring units
                (:meth:`_materialize_reading_expansions`).
            cancel_event: Optional worker cancel event, bridged into this run's
                checkpoints for its duration only (see __init__).
            source_label_override: The card Source's text before ``@ <location>``
                instead of the document's (the ``--api`` episode's own).
            series_name_override, episode_name_override: The document's series
                and episode for the Source label, tags and stats (``None`` keeps
                the loader's; an explicit empty string is honoured).

        Returns:
            ProcessingResult with statistics.

        Raises:
            SetupError: note type / field mapping misconfigured, a stale dict
                index needs reimport, or no usable offline dictionary is installed.
            AnkiConnectionError: AnkiConnect is unreachable.
        """
        # Per-cue kinds: subtitle files, and an Anki deck's subtitle lines.
        self._sentence_parse_cleanup = reading_cleanup(document)
        if series_name_override is not None or episode_name_override is not None:
            document = replace(
                document,
                series=_resolve_identity(series_name_override, document.series),
                episode=_resolve_identity(episode_name_override, document.episode),
            )
        # Manga and subtitle sources carry a meaningful series (mokuro title /
        # parent folder), so prefix it; books use the bare episode title, and
        # an Anki deck its name (episode), which is its whole identity.
        if source_label_override:
            source_label = source_label_override
        elif document.kind in ("manga", "subtitle"):
            source_label = _source_label(document.series, document.episode)
        else:
            source_label = document.episode
        ctx = _EpisodeContext(
            start_time=time.time(),
            video_file_str="",
            subtitle_file_str="",
            episode_name=document.episode,
            series_name=document.series,
            source_label=source_label,
            unit_labels={unit.index: unit.location_label for unit in document.units},
            kind="reading",
            tag_values=_document_tag_values(document),
            receipt={
                # A reading run has neither file, so both slots render "-"; the
                # document identity rides the two trailing fields instead.
                **self._run_receipt_fields(
                    kind="reading",
                    episode=document.episode,
                    series=document.series,
                    video="",
                    subtitle="",
                    secondary="",
                    offset=None,
                    curation=curation_callback is not None,
                ),
                "title": document.title,
                "doc_kind": document.kind,
                "units": len(document.units),
            },
        )

        # Surface load-time degradations before anything else (the loaders hand
        # plain strings; emit them verbatim).
        for warning in document.warnings:
            self.presenter.show_warning(warning)
        if document.warnings:
            # The presenter text above reaches a surface the user may have
            # closed; the log is where a support report reads them back. Capped
            # because an unmatched-page warning fires per page.
            log_summary(
                logger,
                "Reading document warnings",
                level=logging.WARNING,
                count=len(document.warnings),
                warnings=capped(document.warnings),
            )

        def _body(temp_folder: Callable[[], Path]) -> ProcessingResult:
            # D4: fuse the triggers for building the line index. The episode
            # path splits this across caller (curation) and callee
            # (_wants_line_index); here we call parse_text_units directly, so a
            # Mine run whose phase 2 reads the index (i+1, one card per
            # sentence, best sentence) must set want_line_index itself —
            # otherwise i+1 gets an empty index and silently drops every word.
            want_line_index = self._wants_line_index() or curation_callback is not None
            self._announce_stage(
                progress_callback,
                1,
                QCoreApplication.translate("EpisodeProcessor", "Parsing text"),
            )
            self.presenter.show_info(
                tr_format(
                    QCoreApplication.translate("EpisodeProcessor", "Text: %1"),
                    document.title,
                )
            )
            with timed_phase("parse", logger):
                # Only the per-cue kinds (subtitle files, an Anki deck's lines)
                # get the video path's annotation strip + regex filter;
                # manga/OCR and book text pass it through.
                all_words, line_index, counts = self.subtitle_parser.parse_text_units(
                    document.units, want_line_index, subtitle_cleanup=reading_cleanup(document)
                )
                log_summary(
                    logger,
                    "Phase 1 parse",
                    lines=len(document.units),
                    tokens=sum(counts.values()),
                    unique=len(all_words),
                )
            ctx.not_mined.update(self._parse_rejects())
            self._report_ambiguous_readings()
            self.presenter.show_success(
                QCoreApplication.translate("EpisodeProcessor", "Found %n unique word(s)", "", len(all_words))
            )
            ctx.total_words_found = len(all_words)
            if self.cancelled:
                return self._cancelled_result_from_ctx(ctx)
            # The --api callback (cli/api/lines.py WordSelection) can make a named
            # word from its named unit, so an empty parse or phase 2 does not end
            # its run: it gets whatever is left, possibly nothing (as in process_episode).
            makes_words = getattr(curation_callback, "makes_words", False)
            if not all_words:
                self.presenter.show_warning(
                    self._no_words_message((unit.text for unit in document.units), reading=True)
                )
                ctx.zero_cards_reason = ZeroCardsReason.NO_WORDS
                if not makes_words:
                    return ctx.build_result()
                unknown_words: list[TokenizedWord] = []
            else:
                # MS-28: before phase 2, so the warning leads the filter lines.
                self._warn_if_wrong_language(all_words)
                with timed_phase("filter", logger):
                    unknown_words = self._phase2_filter(
                        ctx,
                        all_words,
                        line_index,
                        progress_callback,
                        occurrence_counts=counts,
                        min_occurrence=self.config.reading_min_occurrence,
                    )
                if self.cancelled:
                    return self._cancelled_result_from_ctx(ctx)
                if not unknown_words:
                    self._report_no_mineable_words(ctx)
                    if not makes_words:
                        return ctx.build_result(new_words_found=0)

            if curation_callback is not None:
                outcome = self._run_curation(ctx, unknown_words, line_index, counts, curation_callback)
                if isinstance(outcome, ProcessingResult):
                    return outcome
                unknown_words = self._materialize_reading_expansions(outcome, document)

            # Before the edits: one can give a word a front the parse never saw.
            unknown_words = self._apply_strict_card_order(unknown_words, all_words)
            unknown_words = self._materialize_sentence_edits(unknown_words)

            with timed_phase("reading-media", logger):
                media_results = self._phase3_reading_media(
                    ctx, document, unknown_words, progress_callback, temp_folder()
                )
            if self.cancelled:
                return self._cancelled_result_from_ctx(ctx)

            with timed_phase("lookup", logger):
                definitions, glossaries, pitch_data = self._phase4_lookup(ctx, media_results, progress_callback)
            if self.cancelled:
                return self._cancelled_result_from_ctx(ctx)

            with timed_phase("cards", logger):
                cards_created, created_note_ids, mined_forms = self._phase5_create(
                    ctx, media_results, definitions, glossaries, pitch_data, progress_callback
                )
            result = ctx.build_result(
                cards_created=cards_created,
                card_ids=created_note_ids,
                mined_forms=mined_forms,
                mined_forms_language=config_language(self.config),
            )
            self._record_session(ctx, result)
            return result

        return self._run_pipeline(ctx, cancel_event, _body)

    def _record_difficulty(self, ctx: _EpisodeContext) -> None:
        """Commit staged difficulty counts after a successful terminal result."""
        if not self.stats_service or ctx.difficulty_total_words == 0:
            return
        try:
            self.stats_service.record_difficulty(
                series_name=ctx.series_name,
                episode_name=ctx.episode_name,
                total_words=ctx.difficulty_total_words,
                unknown_words=ctx.difficulty_unknown_words,
            )
        except (sqlite3.Error, OSError) as e:
            logger.warning(
                "Could not record difficulty for %s in stats.db (%s); the run will continue.",
                ctx.episode_name,
                e,
            )

    def _record_session(self, ctx: _EpisodeContext, result: ProcessingResult) -> None:
        """Record a mining session in the stats service if one is configured."""
        if not self.stats_service:
            return
        from anki_miner.models.stats import MiningSession

        # The cards already exist in Anki at this point. A locked stats.db
        # raises OperationalError here; do NOT let it bubble into
        # process_episode's generic except, which would report
        # cards_created=0 with no note IDs — a successful run reported as a
        # failure. Same exposure the known_words.db write fixed (T-19);
        # dropping one stats row is safe, so warn and keep the result.
        try:
            self.stats_service.record_session(
                MiningSession(
                    series_name=ctx.series_name,
                    episode_name=ctx.episode_name,
                    total_words=result.total_words_found,
                    unknown_words=result.new_words_found,
                    cards_created=result.cards_created,
                    elapsed_time=result.elapsed_time,
                    # AI-16: Analytics can show or delete this run's cards later.
                    # card_ids holds note ids (see _phase5_create's caller).
                    note_ids=list(result.card_ids),
                    mined_forms=list(result.mined_forms),
                )
            )
        except (sqlite3.Error, OSError) as e:
            logger.warning(
                "Could not record mining session for %s in stats.db (%s); the cards were still created.",
                ctx.episode_name,
                e,
            )

    def _preflight_card_target(self, cancelled: Callable[[], bool]) -> None:
        """Fail fast on a misconfigured Anki target (Issue #52), waiting out a running sync."""
        verify_card_target_when_free(self.anki_service, self.presenter, cancelled)

    def check_offline_dictionary(self) -> None:
        """Fail fast when standard filtering has no usable offline provider."""
        require_usable_offline_provider(
            self.config, self.definition_service, bypass_skips=self.bypass_skips_dictionary_gates
        )

    def _check_ffmpeg(self) -> None:
        """Fail before the parse and the word review when no picture or audio could be cut."""
        fields = self.config.anki_fields
        if not self.preflight_ffmpeg or not (fields.get("picture") or fields.get("audio")):
            return
        if not self.media_extractor.ffmpeg_available():
            raise SetupError(_FFMPEG_REQUIRED_MESSAGE)

    def check_resource_staleness(self) -> None:
        """Raise SetupError if any enabled indexed slot needs reimport (4.0).

        The single-episode backstop for the schema-bump migration gate, across
        all four indexed families: consults each injected registry's per-slot
        ``schema_ok`` (NOT the built chains, which silently drop stale slots) so
        a user who upgraded and mines before reimporting gets one actionable
        error instead of a silent zero-card run, an unfiltered flood of rare
        words, a blank pitch field, or cards quietly falling back to the online
        audio sources.

        Queue workers front-run this with their own pre-loop check so a batch
        aborts once rather than per item; this covers the direct single-episode
        caller (the Single Episode tab), which has no such pre-loop gate.

        A family whose registry was not injected is skipped — for frequency,
        pitch and audio packs that is the normal state when the user has not
        configured them, and it is what keeps all three optional.
        """
        message = stale_resource_reimport_error(
            self.config,
            dictionary_registry=self._dictionary_registry,
            frequency_registry=self._frequency_registry,
            pitch_registry=self._pitch_registry,
            audio_registry=self._audio_pack_registry,
            families=frozenset(
                kind
                for kind, registry in (
                    ("dictionary", self._dictionary_registry),
                    ("frequency", self._frequency_registry),
                    ("pitch", self._pitch_registry),
                    ("audio", self._audio_pack_registry),
                )
                if registry is not None
            ),
        )
        if message is not None:
            raise SetupError(message)

    def _fetch_step_report(self, fetch_progress_cb: Callable[[str, float | None], None] | None) -> StepReport | None:
        """The fetch callback, fed this processor's translated names for the post-fetch steps."""
        if fetch_progress_cb is None:
            return None
        labels = {
            "extracting": QCoreApplication.translate("EpisodeProcessor", "Extracting audio"),
            "transcribing": QCoreApplication.translate("EpisodeProcessor", "Transcribing"),
            "aligning": QCoreApplication.translate("EpisodeProcessor", "Aligning subtitles"),
        }
        return lambda step, frac: fetch_progress_cb(labels[step], frac)

    def _transcribe_fetched(
        self,
        fetched: FetchedMedia,
        workspace: Path,
        cancel_event: threading.Event,
        fetch_progress_cb: Callable[[str, float | None], None] | None,
    ) -> FetchedMedia:
        """``youtube_postfetch.transcribe_fetched``, its steps named for ``fetch_progress_cb``."""
        return transcribe_fetched(
            self.config,
            self.media_extractor,
            fetched,
            workspace,
            cancel_event,
            self._fetch_step_report(fetch_progress_cb),
        )

    def _align_fetched(
        self,
        fetched: FetchedMedia,
        workspace: Path,
        cancel_event: threading.Event,
        fetch_progress_cb: Callable[[str, float | None], None] | None,
        sub_mode: SubMode,
    ) -> FetchedMedia | None:
        """``youtube_postfetch.align_fetched``, its step named for ``fetch_progress_cb``."""
        return align_fetched(
            self.config,
            fetched,
            workspace,
            cancel_event,
            self._fetch_step_report(fetch_progress_cb),
            sub_mode=sub_mode,
        )

    def process_youtube_url(
        self,
        url: str,
        video_id: str,
        workspace: Path,
        sub_mode: SubMode,
        *,
        cancel_event: threading.Event,
        progress_callback: ProgressCallback | None = None,
        fetch_progress_cb: Callable[[str, float | None], None] | None = None,
        curation_callback: Callable[[list], list | None] | None = None,
        on_fetched: Callable[[FetchedMedia], None] | None = None,
        source_label: str | None = None,
        fallback_allowed: bool = False,
        align_captions: bool = False,
        site: str = "YouTube",
    ) -> ProcessingResult:
        """Fetch a YouTube video + subs then run the standard mining pipeline.

        The ``workspace`` directory is owned by the caller (the worker) — this
        method only writes into it via the fetcher; cleanup (``rmtree``) is the
        caller's responsibility, typically in a ``try/finally``.

        Episode identity recorded to stats_service is ``YT:<video_id>`` with
        series ``YouTube`` for YouTube, and ``<site>:<video_id>`` with series
        ``<site>`` for another site (``VideoInfo.site``), so online rows never
        collide with file-based folders that share a stem.

        Args:
            url: YouTube video URL (or anything yt-dlp accepts).
            video_id: Pre-extracted video_id; must match the ID yt-dlp will
                write file names with (the worker takes it from probe_metadata).
            workspace: Pre-created, caller-owned directory that yt-dlp writes
                the video and subtitle files into.
            sub_mode: "manual_only", "auto_only", "auto_dub" or "transcribe" —
                resolved from what probe_metadata reported as available and what
                subtitle source the run asked for ("auto_dub" pairs the
                machine-translated ja captions with the Japanese auto-dub audio
                track; "transcribe" downloads no captions and generates the
                subtitle locally from the video's audio).
            fallback_allowed: Forwarded to the fetcher. When True (the worker
                passes ``VideoInfo.has_auto_ja_subs``), a ``manual_only`` fetch may
                fall back to the video's *native* auto-captions if the listed manual
                track is unavailable at download time. Gated on the probe's verdict
                so the fallback can never reach a machine-translated track.
            cancel_event: Threading event set by the worker on cancellation;
                forwarded to the fetcher so in-flight yt-dlp can be killed,
                and passed through to ``process_episode``, which bridges it
                into the mining pipeline's cancellation checkpoints (via
                :attr:`cancelled`) for the duration of this run only.
            progress_callback: Optional ``ProgressCallback`` forwarded to
                ``process_episode`` for mining-phase reporting (media extract,
                definitions, card creation).
            fetch_progress_cb: Optional ``(label, frac)`` callable forwarded
                to ``YouTubeFetcherService.fetch_video`` for download-phase
                reporting. ``frac`` is in [0.0, 1.0] or ``None`` for
                indeterminate stages (merging, post-processing).
            curation_callback: Optional callback for word curation. Forwarded
                unchanged to ``process_episode``; see its docstring for semantics.
            on_fetched: Optional callback invoked with the ``FetchedMedia``
                result after download completes, before the mining pipeline
                starts. Called on the calling thread (the worker thread).
            align_captions: Retime *fetched* captions against the video's audio
                before mining (the tab's per-run checkbox). Ignored in
                "transcribe" mode, where the subtitle already came from that
                audio. Best-effort: a failed alignment keeps the original file.
            site: Where the video lives (``VideoInfo.site``): "YouTube", or
                another site's name ("Bilibili"). Names the run's identity.
            source_label: Optional origin string for the card "source" field
                (typically the YouTube video title). Forwarded to
                ``process_episode`` as ``source_label_override``. The stats/dedup
                identity (``YT:<video_id>`` / ``YouTube``) is unaffected.

        Returns:
            ProcessingResult from the mining pipeline, with episode identity
            overridden to the online identity above (``YT:<video_id>`` on YouTube).

        Raises:
            RuntimeError: if no YouTubeFetcherService was injected.
            SetupError: note type / field mapping is misconfigured, no usable
                offline dictionary is installed, or ffmpeg is missing.
            AnkiConnectionError: AnkiConnect is unreachable.
            Any fetcher exception propagates unchanged (no workspace cleanup
            happens here — the worker handles it).
        """
        if self._youtube_fetcher is None:
            raise RuntimeError("YouTube mining is unavailable.")
        # Bound to a local because the guard above cannot narrow the attribute
        # inside the nested fetch closure below.
        fetcher = self._youtube_fetcher
        series, episode = _online_run_identity(site, video_id)

        self._reset_run_write_state()
        self.last_media_missing = {}
        self.last_definition_rejects = []
        self.last_word_drops = {}
        self.last_collapsed = []
        start_time = time.time()
        receipt = self._run_receipt_fields(
            kind="youtube",
            episode=episode,
            series=series,
            video="",
            subtitle="",
            secondary="",
            offset=self.config.subtitle_offset,
            curation=curation_callback is not None,
        )
        # The fetch stage runs BEFORE process_episode, so the receipt is stamped
        # here rather than inside it: a run that dies downloading (or in
        # transcription, or on a cancel between the two) leaves an identified
        # start/end pair instead of nothing at all. The delegated
        # process_episode is told not to stamp a second one.
        receipt.update(
            url=redact_youtube_url_for_log(url),
            video_id=video_id,
            sub_mode=sub_mode,
            workspace=workspace,
            align_captions=align_captions,
        )

        def _fetch_and_mine() -> ProcessingResult:
            """Fetch stage plus the delegated mining run.

            A function, not an inline block, so every cancellation early-return
            below funnels through one call site and the receipt's ``outcome``
            can be classified from the result each of them produces.
            """
            if cancel_event.is_set():
                return self._make_cancelled_result(start_time)

            # Deliberate early check: fail before the video download rather than
            # after.  process_episode re-runs the same pre-flight post-fetch;
            # that double-check is intentional — cheap idempotent localhost calls.
            # The staleness backstop is likewise cheap and fails before the
            # download when an enabled index needs reimport.
            self.check_resource_staleness()
            try:
                self._preflight_card_target(lambda: self.cancelled or cancel_event.is_set())
            except OperationCancelled:
                return self._make_cancelled_result(start_time)
            self.check_offline_dictionary()
            self._check_ffmpeg()

            # The fetch stage consults cancel_event directly (fetch_video gets it
            # verbatim and the post-fetch check below polls it); the mining stage
            # gets it via process_episode's cancel_event keyword, which installs
            # and removes the per-run self._external_cancel bridge itself.
            with timed_phase("youtube-fetch", logger):
                fetched = fetcher.fetch_video(
                    url,
                    video_id,
                    workspace,
                    sub_mode,
                    progress_cb=fetch_progress_cb,
                    cancel_event=cancel_event,
                    fallback_allowed=fallback_allowed,
                )

            # Transcribe mode fetched no captions: fill the hole from local ASR
            # before anything downstream (the curator preview included) sees the
            # media. This is the stage that collapses the user's old three-step
            # Download -> Generate -> Video/Single workaround into one run.
            if fetched.subtitle_file is None:
                if cancel_event.is_set():
                    return self._make_cancelled_result(start_time)
                with timed_phase("youtube-transcribe", logger):
                    fetched = self._transcribe_fetched(fetched, workspace, cancel_event, fetch_progress_cb)
                if fetched.subtitle_file is None:
                    # Cancelled mid-transcription. A result, not a raise: the queue
                    # worker's post-fetch contract expects item_finished to fire.
                    return self._make_cancelled_result(start_time)
            elif align_captions:
                # elif, not if: a locally transcribed track already came from this
                # audio, so retiming it against the same audio is pointless work.
                if cancel_event.is_set():
                    return self._make_cancelled_result(start_time)
                with timed_phase("youtube-align", logger):
                    aligned = self._align_fetched(fetched, workspace, cancel_event, fetch_progress_cb, sub_mode)
                if aligned is None:
                    return self._make_cancelled_result(start_time)
                fetched = aligned

            # Both branches above guarantee it: a caption fetch resolves one, and a
            # transcribe fetch either fills it or returned a cancelled result.
            subtitle_file = fetched.subtitle_file
            assert subtitle_file is not None

            if on_fetched is not None:
                on_fetched(fetched)

            if cancel_event.is_set():
                # Cancel landed as the fetch completed (the fetcher only
                # raises for cancels it observed itself): stop before parsing.
                return self._make_cancelled_result(start_time)

            return self.process_episode(
                fetched.video_file,
                subtitle_file,
                progress_callback=progress_callback,
                curation_callback=curation_callback,
                episode_name_override=episode,
                series_name_override=series,
                source_label_override=source_label,
                cancel_event=cancel_event,
                _outer_kind="youtube",
            )

        log_summary(logger, "Pipeline start", **receipt)
        outcome = "failed"
        cards = 0
        try:
            result = _fetch_and_mine()
            outcome = _pipeline_outcome(result)
            cards = result.cards_created
            return result
        finally:
            log_summary(
                logger,
                "Pipeline end",
                kind="youtube",
                outcome=outcome,
                cards=cards,
                elapsed=f"{time.time() - start_time:.2f}",
            )
