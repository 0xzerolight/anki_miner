"""Service for filtering vocabulary words."""

from __future__ import annotations

import dataclasses
import logging
import sys
import unicodedata
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any, NamedTuple, TypedDict

from anki_miner.config import AnkiMinerConfig
from anki_miner.models import LineLemmas, TokenizedWord
from anki_miner.models.word import select_mined_form
from anki_miner.services.morphology import reread_in_context
from anki_miner.utils import (
    is_hiragana_only,
    is_kana_only,
    is_katakana_only,
    is_mixed_kana_only,
    wrap_target_plain,
)
from anki_miner.utils.ja_normalize import is_cjk_ideograph
from anki_miner.utils.text_utils import (
    _format_furigana,
    generate_furigana_from_tokens,
    generate_reading_from_tokens,
    wrap_target_furigana_from_tokens,
)

if TYPE_CHECKING:
    from anki_miner.languages.profile import MinedFormPolicy, ScriptSupport
    from anki_miner.services.word_list_service import WordListService
    from anki_miner.services.wordset_service import WordsetService

logger = logging.getLogger(__name__)

#: The JA script predicates, keyed by the option ids ``JaScriptSupport``
#: declares. Runs when no ``ScriptSupport`` was injected, so a caller with no
#: profile in scope keeps the pre-extraction behaviour verbatim.
_JA_SCRIPT_PREDICATES: dict[str, Callable[[str], bool]] = {
    "hiragana_only": is_hiragana_only,
    "katakana_only": is_katakana_only,
    "mixed_kana_only": is_mixed_kana_only,
}


def _ja_matches(option_id: str, form: str) -> bool:
    """``ScriptSupport.matches`` for Japanese, without importing ``languages``."""
    predicate = _JA_SCRIPT_PREDICATES.get(option_id)
    return False if predicate is None else predicate(form)


def _ja_expression_tracks_surface(word: TokenizedWord) -> bool:
    """Japanese: every POS but 動詞/形容詞 mines its surface as the card front."""
    return word.pos not in ("動詞", "形容詞")


def enabled_script_options(script: ScriptSupport, config: AnkiMinerConfig) -> frozenset[str]:
    """Option ids this *config* turns on for *script*.

    An option whose ``config_field`` is "" has no switch of its own and is
    implicit: it fires only when EVERY field-backed option is on. For ja that
    is ``mixed_kana_only`` when both booleans are set — the pre-extraction
    three-branch derivation, verbatim. ko's two options are both field-backed;
    zh declares none, so the set is always empty and the filter is skipped.
    """
    options = script.filter_options()
    field_backed = [opt for opt in options if opt.config_field]
    enabled = {opt.option_id for opt in field_backed if getattr(config, opt.config_field, False)}
    if field_backed and len(enabled) == len(field_backed):
        enabled.update(opt.option_id for opt in options if not opt.config_field)
    return frozenset(enabled)


class ScriptOptionsKwarg(TypedDict, total=False):
    """The ``enabled_options=`` keyword a filter call is splatted with."""

    enabled_options: frozenset[str]


def script_options_kwarg(options: frozenset[str], language: str) -> ScriptOptionsKwarg:
    """``{"enabled_options": options}``, or nothing at all for the "ja" default.

    ``filter_by_script_type``'s ``None`` path re-derives exactly this set from
    the two kana booleans, so a ja call site that spells the keyword out and one
    that omits it are equivalent — and omitting it is what keeps the
    pre-transition call byte-identical all the way down, including the test
    doubles that mirror the method's exact signature. Splat this instead of
    passing ``enabled_options=`` unconditionally. Same shape and same reason as
    ``services/_sqlite_index.language_kwarg``.
    """
    return {} if language == "ja" else {"enabled_options": options}


#: Joiner between merged cue texts (Issue #120 line expansion). A space
#: mirrors _clean_line_text's own physical-line flattening (" ".join), and the
#: curator preview concatenates with the same constant so the cell text and the
#: mined sentence stay byte-identical.
CUE_JOINER = " "


class MergedLineWindow(NamedTuple):
    """A run of adjacent subtitle cues merged into one sentence/media window."""

    start: float  # min start over the merged cues (entry timeline)
    end: float  # max end over the merged cues
    text: str  # CUE_JOINER.join of the cue texts, file order
    prefix_len: int  # chars prepended before the word's own line (incl. joiner)


def find_cue_index(
    entries: Sequence[tuple[float, float, str]],
    start_time: float,
    sentence: str,
    *,
    offset: float = 0.0,
    tolerance: float = 0.05,
) -> int | None:
    """Locate the cue a word was mined from.

    Text equality is the primary key (``_clean_line_text`` is shared by the
    mining parse and ``parse_raw_entries``, so the word's own cue matches
    verbatim); the nearest clamped time — ``max(0, start + offset)``, mirroring
    ``parse_raw_entries``'s own clamp — breaks duplicate-text ties (OP/ED
    lyrics). Falls back to time-only within ``tolerance`` when no text matches.
    Returns None when nothing lands within ``tolerance``.
    """

    def dist(i: int) -> float:
        return abs(max(0.0, entries[i][0] + offset) - start_time)

    text_hits = [i for i, (_, _, text) in enumerate(entries) if text == sentence]
    pool: Sequence[int] = text_hits or range(len(entries))
    best = min(pool, key=dist, default=None)
    if best is None or dist(best) > tolerance:
        return None
    return best


def _window_cues(
    entries: Sequence[tuple[float, float, str]],
    index: int,
    prev_count: int,
    next_count: int,
    skip: Collection[int],
) -> tuple[Sequence[tuple[float, float, str]], list[tuple[int, tuple[float, float, str]]]]:
    """The merged cues, and the ``(entry index, cue)`` pairs whose text the window keeps."""
    lo = max(0, index - prev_count)
    hi = min(len(entries) - 1, index + next_count)
    cues = entries[lo : hi + 1]
    return cues, [(i, cue) for i, cue in enumerate(cues, start=lo) if i - index not in skip]


def merge_cue_window(
    entries: Sequence[tuple[float, float, str]],
    index: int,
    prev_count: int,
    next_count: int,
    skip: Collection[int] = (),
) -> MergedLineWindow:
    """Merge ``entries[index - prev_count : index + next_count + 1]``.

    Counts clamp at the file edges. Times span min start to max end over the
    merged range (defensive against out-of-order ASS events). ``skip`` holds
    offsets from ``index`` (``-1`` the line before) whose text is left out
    while their time still counts: a line streaming subtitles repeat within
    the window (Z-26). An offset outside the merged range skips nothing.
    """
    cues, kept = _window_cues(entries, index, prev_count, next_count, skip)
    return MergedLineWindow(
        start=min(cue[0] for cue in cues),
        end=max(cue[1] for cue in cues),
        text=CUE_JOINER.join(cue[2] for _, cue in kept),
        prefix_len=sum(len(cue[2]) + len(CUE_JOINER) for i, cue in kept if i < index),
    )


def _normalize_sentence(text: str) -> str:
    """Normalize a sentence for dedup-key purposes only.

    NFKC fold (full/half-width punctuation, kana, digits) + whitespace
    collapse. The original sentence on each word is left untouched.
    """
    return " ".join(unicodedata.normalize("NFKC", text).split())


def within_sentence_caps(duration: float, text: str, max_duration: float, max_chars: int) -> bool:
    """Whether a sentence passes the Sentences page caps.

    ``0`` (or ``0.0``) disables a cap; both caps are inclusive. The one copy of
    the rule :meth:`WordFilterService.filter_by_sentence_length` applies, so a
    sentence picker that moves a word to another of its lines (F-06, F-07)
    never moves it onto a line the length filter would then drop.
    """
    if max_duration > 0.0 and duration > max_duration:
        return False
    return not (max_chars > 0 and len(text) > max_chars)


#: F-07's comfortable example-sentence length, ``(shortest, longest)``, inclusive.
#: Characters for a script written without spaces between words
#: (``SentenceRules.space_aware`` False: ja, zh, yue, th), whitespace-separated
#: words for the rest. A line outside the band loses to a line inside it before
#: length is compared. 10-50 characters are immersion-kit's search defaults;
#: 4-20 words is the same span for spaced scripts (L3a ruling 3).
BEST_SENTENCE_BAND_CHARS: tuple[int, int] = (10, 50)
BEST_SENTENCE_BAND_WORDS: tuple[int, int] = (4, 20)


def sentence_length(text: str, *, spaced: bool) -> int:
    """F-07's length of ``text``: words where the script spaces them, else non-space characters."""
    if spaced:
        return len(text.split())
    return sum(1 for char in text if not char.isspace())


def best_sentence_rank(unknown: int, text: str, *, spaced: bool) -> tuple[int, bool, int]:
    """F-07's order for one line, lowest first: unknown words, outside the band, length.

    The one definition both picks use: the phase-2 pick over index lines
    (:meth:`WordFilterService.pick_best_sentences`, which appends the line's
    position) and the season pool's pick across episodes (:func:`best_sentence_key`).
    """
    low, high = BEST_SENTENCE_BAND_WORDS if spaced else BEST_SENTENCE_BAND_CHARS
    length = sentence_length(text, spaced=spaced)
    return (unknown, not low <= length <= high, length)


def best_sentence_key(
    *, spaced: bool, max_duration: float = 0.0, max_chars: int = 0
) -> Callable[[TokenizedWord], tuple[bool, int, bool, int]]:
    """F-07's key for a word already on a line, lowest first (the season pool's pick, C6).

    The order :func:`best_sentence_rank` defines, read from the word because the
    season pool (``word_pool.merge_pools``) has no line index: the unknown count is
    ``line_unknown_count``, which ``EpisodeProcessor._run_curation`` stamps on every
    word and sentence variant of the season pre-pass from the bases
    :meth:`WordFilterService.pick_best_sentences` counts against. ``0`` there means
    "not computed" and sorts after every counted line, as the curator's column
    sorts it.

    A line over the Sentences caps sorts after every line inside them, and all
    such lines tie (L3a ruling 4: a word moves only to a line inside the caps), so
    the caller's tie rule keeps the word where it is.

    Args:
        spaced: Whether the mining language's script separates words with spaces
            (``SentenceRules.space_aware``).
        max_duration: The Sentences duration cap (``0.0`` = none).
        max_chars: The Sentences character cap (``0`` = none).
    """

    def key(word: TokenizedWord) -> tuple[bool, int, bool, int]:
        if not within_sentence_caps(word.duration, word.sentence, max_duration, max_chars):
            return (True, 0, False, 0)
        unknown = word.line_unknown_count if word.line_unknown_count > 0 else sys.maxsize
        count, outside, length = best_sentence_rank(unknown, word.sentence, spaced=spaced)
        return (False, count, outside, length)

    return key


def _is_on_line(word: TokenizedWord, line: LineLemmas) -> bool:
    """Whether ``word`` already carries ``line``: same text, same start within a millisecond."""
    return word.sentence == line.line_text and abs(word.start_time - line.start_time) <= 1e-3


def _line_unknowns(line: LineLemmas, lemmas: set[str], fronts: set[str]) -> int:
    """Distinct unknown words on ``line``: card fronts on a parsed line, lemmas on a hand-built one."""
    return len(line.fronts & fronts) if line.front_spans else len(line.lemmas & lemmas)


def lemma_names_front(front: str, lemma: str) -> bool:
    """Whether a word list entry for *lemma* names the card *front* too.

    True when every kanji the front writes is also in the lemma: a kana
    spelling (わかる for 分かる), a kana-mixed one (のみ込む for 飲み込む) or an
    okurigana variant (呼ばる for 呼ぶ). False when the front writes a kanji the
    lemma lacks: UniDic files distinct words under one lemma (帰る under 返る,
    撮る under 取る, 賭ける under 掛ける), and the front's kanji says which word
    the card is. With 返る on a whitelist and a tiny frequency band, 帰る was
    force-included. Always True for a script without kanji.
    """
    return all(char in lemma for char in front if is_cjk_ideograph(char))


def whitelisted_keys(front: str, lemma: str, word_list_service: WordListService) -> tuple[str, ...]:
    """The whitelist entries a word matches: its card front, then its lemma when that names it.

    The lemma counts only under :func:`lemma_names_front`. Kept in one place so
    the force-include split and the run-end coverage report can never disagree
    about what "on the whitelist" means. Strings rather than a
    ``TokenizedWord``: the processor's result funnel has only Anki's confirmed
    ``(mined_form, lemma)`` lists to hand it. The strings returned are the
    entries themselves (the file's own spelling), which is what the report
    prints back.

    Args:
        front: The card-front spelling (``TokenizedWord.mined_form``).
        lemma: The dictionary form.
        word_list_service: Service providing whitelist lookups.

    Returns:
        The matched entries, in ``(front, lemma)`` order; empty when neither is
        on the list.
    """
    keys = (front, lemma) if lemma_names_front(front, lemma) else (front,)
    return tuple(key for key in keys if word_list_service.is_whitelisted(key))


def whitelist_hits(pairs: Iterable[tuple[str, str]], word_list_service: WordListService) -> frozenset[str]:
    """Every whitelist entry at least one ``(front, lemma)`` pair matches."""
    return frozenset(key for front, lemma in pairs for key in whitelisted_keys(front, lemma, word_list_service))


def folded_pairs(pairs: Iterable[tuple[str, str]], fold: Callable[[str], str] | None) -> Iterator[tuple[str, str]]:
    """``(front, lemma)`` pairs under the language's comparison fold (identity for None).

    The run-end whitelist coverage compares folded list entries with these, so a
    folded list and an unfolded probe can never disagree about coverage.
    """
    for front, lemma in pairs:
        yield (front, lemma) if fold is None else (fold(front), fold(lemma))


class WordFilterService:
    """Filter vocabulary words based on various criteria (stateless service)."""

    def __init__(
        self,
        config: AnkiMinerConfig,
        tagger: Any | None = None,
        *,
        tagger_source: Callable[[], Any] | None = None,
        mined_form: MinedFormPolicy | None = None,
        script: ScriptSupport | None = None,
        dedup_fold: Callable[[str], str] | None = None,
        expression_tracks_surface: Callable[[TokenizedWord], bool] | None = None,
        sentence_annotation: bool = True,
        sentence_tokens: Callable[[str], list] | None = None,
    ):
        """Initialize the word filter service.

        Args:
            config: Configuration for filtering.
            tagger: Optional fugashi.Tagger used to rebuild bolded sentence
                fields after the i+1 filter swaps in a different example
                line. Required only when ``config.bold_target_in_sentence``
                is True AND ``filter_i_plus_one`` is called; otherwise the
                bolded-field recompute is skipped and the tagger is unused.
            tagger_source: Returns the engine at each use instead of ``tagger``
                (the parser's own accessor). Holding no engine reference lets
                the parser's ``release_tagger`` free it on a language switch
                (S23), and a reused processor re-acquires it through the parser.
            mined_form: The SAME card-front policy the parser emitted these
                words with (``languages.profile.MinedFormPolicy``). Read only
                by ``_line_preserves_mined_form``, which must recompute a
                candidate line's front with the policy that produced
                ``word.mined_form``. ``None`` runs the JA static verbatim.
                Duck-typed: ``services`` keeps no runtime import of
                ``languages``.
            script: The active language's ``languages.profile.ScriptSupport``,
                deciding each script-filter option id in
                ``filter_by_script_type``. ``None`` runs the JA predicates
                verbatim. Duck-typed, same as ``mined_form``.
            dedup_fold: The mining language's comparison fold
                (``LanguageProfile.dedup_fold``, S3), applied to every probe
                in ``filter_unknown``; the known sets arrive already folded
                (known-words DB, Anki boundary). ``None`` keeps raw membership.
            expression_tracks_surface: Whether a word's card front follows its
                surface when an i+1 swap moves it to another line. ``None``
                runs the Japanese literal (動詞/形容詞 keep ``orth_base``). A
                lemma-fronted language passes ``lambda w: False``: its front
                never changes with the surface and its reading fields are
                never regenerated from it.
            sentence_annotation: Whether a line expansion or a sentence swap
                regenerates ``sentence_furigana``/``sentence_reading``/
                ``sentence_furigana_bolded`` with the tagger. ``False`` for a
                language with no ``LanguageProfile.sentence_annotator``,
                matching its parser: those generators assume contiguous kana
                tokens.
            sentence_tokens: The parser's display stream for one stored line
                (``SubtitleParserService.sentence_display_tokens``), the tokens
                its card fields were built from. Regenerated annotations are
                built from it, line by line, so they keep the parser's tagger
                corrections and reading overrides. ``None`` tags the text with
                the bare tagger.
        """
        self.config = config
        self._tagger = tagger
        self._tagger_source = tagger_source
        self._mined_form = mined_form
        self._script = script
        self._dedup_fold = dedup_fold
        self._tracks_surface = expression_tracks_surface or _ja_expression_tracks_surface
        self._sentence_annotation = sentence_annotation
        self._sentence_tokens = sentence_tokens

    def _annotation_tokens(self, lines: Sequence[str]) -> list:
        """The tokens annotating ``CUE_JOINER.join(lines)``: each line's parser stream, else the bare tagger's."""
        if self._sentence_tokens is None:
            tagger = self.tagger
            assert tagger is not None  # every caller gates on a tagger
            return list(tagger(CUE_JOINER.join(lines)))
        return [token for line in lines for token in self._sentence_tokens(line)]

    @property
    def tagger(self) -> Any | None:
        """The engine for sentence annotation, resolved at use (see ``tagger_source``)."""
        return self._tagger_source() if self._tagger_source is not None else self._tagger

    def filter_unknown(
        self,
        all_words: list[TokenizedWord],
        existing_vocabulary: set[str],
    ) -> list[TokenizedWord]:
        """Filter out words that already exist in Anki collection.

        Comparison is by ``word.mined_form`` — the same string
        ``AnkiService.create_cards_batch`` writes to the card's Expression
        (first) field, and the same string Anki itself dedups on. This is
        POS-aware: verbs/adjectives use the source-orthography dictionary
        form (orth_base, falling back to lemma), nouns use surface (see
        ``TokenizedWord.mined_form``). Aligning the filter key with the
        stored field keeps the pipeline self-consistent and prevents the
        AnkiConnect duplicate error that surfaced when a noun's unidic
        lemma differed from its surface (e.g. 豪腕→剛腕; Issue #5).

        ``existing_vocabulary`` is populated from
        ``AnkiService.get_existing_vocabulary()``, which reads the
        dedup-normalized (HTML/media-stripped, NFC) first field of every
        note — i.e. the same ``mined_form`` strings.

        Legacy verb cards with surface-form Expressions still block their
        own surface (because their stored Expression IS the surface
        string) but will not block re-mining of the same verb under its
        lemma form — a known intentional consequence of switching to
        lemma-based mining for verbs; see CHANGELOG.

        Kana-variant fold (``config.known_words_match_kana_variants``, default
        on): a word whose ``mined_form`` is written entirely in kana ALSO
        counts as known when its dictionary ``lemma`` is in
        ``existing_vocabulary`` — a subtitle spelling うなずく (orthBase, kana)
        must not re-mine an existing 頷く (lemma) card. The fold is one-way and
        script-gated: a kanji ``mined_form`` never falls back to the lemma,
        because unidic's canonical lemma collapses kanji-variant homographs
        (殺る→遣る, Issue #19/#5) that a learner knows separately.

        Args:
            all_words: List of all discovered words.
            existing_vocabulary: Set of Expression-field values already in
                Anki (the ``mined_form`` of each note).

        Returns:
            List of unknown words (``mined_form`` not in existing vocabulary).
        """
        fold_kana = self.config.known_words_match_kana_variants
        fold = self._dedup_fold

        def _key(form: str) -> str:
            return form if fold is None else fold(form)

        def _is_known(word: TokenizedWord) -> bool:
            if _key(word.mined_form) in existing_vocabulary:
                return True
            return (
                fold_kana
                and word.lemma != word.mined_form
                and _key(word.lemma) in existing_vocabulary
                and is_kana_only(word.mined_form)
            )

        return [word for word in all_words if not _is_known(word)]

    def known_forms(self, forms: Iterable[str], existing_vocabulary: set[str]) -> set[str]:
        """Which bare card fronts ``existing_vocabulary`` holds, probed as :meth:`filter_unknown` probes.

        For fronts with no ``TokenizedWord`` behind them (the parse's turned-away
        tokens, named in the not-mined report), so there is no lemma and no
        kana-variant fold - only the front's own folded key.
        """
        fold = self._dedup_fold
        return {form for form in forms if (form if fold is None else fold(form)) in existing_vocabulary}

    def filter_by_frequency(
        self,
        words: list[TokenizedWord],
        max_rank: int | None = None,
        *,
        min_rank: int | None = None,
        keep_unranked: bool = False,
    ) -> list[TokenizedWord]:
        """Filter words to a frequency rank band (lower rank = more common).

        ``min_rank`` drops the common end of the band, ``max_rank`` the rare end.
        Either may be 0/None to leave that end open; with both open the list is
        returned untouched.

        Words without a frequency rank are excluded unless ``keep_unranked`` is
        True: if the user opts into a band, unindexed words are by definition not
        in the top N (Issue #34). ``keep_unranked`` exists because that reasoning
        only runs one way — an unranked word is not shown to be super-common
        either, so a min-only band usually wants to keep them. The choice is a
        checkbox next to the band in Settings, not something inferred here.

        Args:
            words: List of words to filter.
            max_rank: Rarest rank to keep (e.g. 10000 keeps ranks 1-10000).
                      None or 0 leaves the rare end open.
            min_rank: Most common rank to keep (e.g. 500 skips ranks 1-499).
                      None or 0 leaves the common end open.
            keep_unranked: Keep words whose ``frequency_rank`` is None.

        Returns:
            Filtered list of words.
        """
        low = min_rank if min_rank and min_rank > 0 else None
        high = max_rank if max_rank and max_rank > 0 else None
        if low is None and high is None:
            return words

        kept: list[TokenizedWord] = []
        for word in words:
            rank = word.frequency_rank
            if rank is None:
                if keep_unranked:
                    kept.append(word)
                continue
            if low is not None and rank < low:
                continue
            if high is not None and rank > high:
                continue
            kept.append(word)
        return kept

    def filter_by_word_lists(
        self,
        words: list[TokenizedWord],
        word_list_service: WordListService,
    ) -> list[TokenizedWord]:
        """Filter words using the user blacklist.

        Blacklist entries match against ``word.mined_form`` (the card-front
        spelling) OR ``word.lemma`` when the lemma names that front
        (:func:`lemma_names_front`). A word is dropped when either is
        blacklisted. UniDic collapses kanji variants
        (賭ける→掛ける) into one lemma, so keying on lemma alone let a blacklist
        entry for the card front (賭ける) be ignored; the same collapse is why a
        blacklisted 掛ける must not drop 賭ける. Users should enter dictionary forms in
        their list files (e.g. 食べる, not 食べた). The whitelist is NOT consulted
        here: whitelisted words are force-included by
        :meth:`partition_whitelisted` before this filter runs, so they never
        reach it.

        Args:
            words: List of words to filter.
            word_list_service: Service providing blacklist lookups.

        Returns:
            Filtered list of words.
        """
        return [
            word
            for word in words
            if not (
                word_list_service.is_blacklisted(word.mined_form)
                or (lemma_names_front(word.mined_form, word.lemma) and word_list_service.is_blacklisted(word.lemma))
            )
        ]

    def partition_whitelisted(
        self,
        words: list[TokenizedWord],
        word_list_service: WordListService,
        *,
        script_options: frozenset[str] = frozenset(),
    ) -> tuple[list[TokenizedWord], list[TokenizedWord]]:
        """Split words into ``(forced, rest)`` by user whitelist membership.

        Force-included words bypass every optional coverage filter — the caller
        runs the filter chain on ``rest`` only and merges ``forced`` back in
        before the within-run duplicate collapse. The integrity gates the
        whitelist does not override (known words, definition existence) have
        already run on ``words``. A word matches on ``word.mined_form`` (the
        card-front spelling) OR ``word.lemma`` when the lemma names that front,
        the convention shared with :meth:`filter_by_word_lists`: UniDic
        collapses kanji variants (賭ける→掛ける) into one lemma, so whitelisting
        the card front must force-include it even though its lemma differs, and
        whitelisting 掛ける must not force 賭ける (:func:`lemma_names_front`). A
        lemma entry still forces its kana spellings (分かる → わかる). ``words``
        is deduped on ``mined_form`` upstream (``SubtitleParserService``), so one
        entry can force several same-lemma fronts. The match itself lives in
        :func:`whitelisted_keys`, shared with the run-end coverage report.

        The one exception: a front matched only through its lemma, whose script
        ``script_options`` drops, goes to ``rest``. Listing 丁度 with kana-only
        words skipped asks for 丁度, not its kana spelling ちょうど; a kana front
        the list holds itself is still forced.

        Args:
            words: List of candidate words.
            word_list_service: Service providing whitelist lookups.
            script_options: The script-filter option ids the run applies
                (``enabled_script_options``). Empty forces every match.

        Returns:
            A ``(forced, rest)`` tuple preserving input order within each list.
        """
        forced: list[TokenizedWord] = []
        rest: list[TokenizedWord] = []
        for word in words:
            keys = whitelisted_keys(word.mined_form, word.lemma, word_list_service)
            lemma_only = bool(keys) and word.mined_form not in keys
            if keys and not (lemma_only and any(self._script_matches(oid, word.mined_form) for oid in script_options)):
                forced.append(word)
            else:
                rest.append(word)
        return forced, rest

    def _script_matches(self, option_id: str, form: str) -> bool:
        """Whether script-filter option *option_id* drops *form* in the active language."""
        return _ja_matches(option_id, form) if self._script is None else self._script.matches(option_id, form)

    def filter_by_script_type(
        self,
        words: list[TokenizedWord],
        exclude_hiragana_only: bool = False,
        exclude_katakana_only: bool = False,
        *,
        enabled_options: frozenset[str] | None = None,
    ) -> list[TokenizedWord]:
        """Drop words whose card form is written entirely in a single kana script.

        The test is applied to ``word.mined_form`` — the exact text that becomes
        the card's Expression field (POS-aware: verbs/adjectives use the
        source-orthography dictionary form, nouns and everything else use the
        surface). So 全部 written in the
        subtitle as ぜんぶ is excluded when ``exclude_hiragana_only`` is set, and
        katakana loanwords like コーヒー are excluded when ``exclude_katakana_only``
        is set. Mixed kana+kanji forms are never matched and are kept.

        Script-neutral kana marks (ー ・ ゝゞヽヾ) do not decide a word's script,
        so the colloquial long-vowel spellings すごーい / ずーっと count as
        hiragana-only. Words mixing BOTH kana scripts — the loanword verbs and
        adjectives ``morphology.should_include`` admits on purpose (サボる, ググる,
        ヤバい) — belong to neither script, so they are dropped only when both
        exclusions are on, which is the "kanji-only deck" request. Either flag
        alone leaves them mined.

        Args:
            words: Words to filter.
            exclude_hiragana_only: Drop words whose mined form is all hiragana.
            exclude_katakana_only: Drop words whose mined form is all katakana.
            enabled_options: The option ids to apply, already derived from the
                active profile by ``enabled_script_options``. ``None`` — the
                only shape a caller with no profile in scope can pass — falls
                back to the two booleans through the JA derivation below. An
                EMPTY set is not ``None``: it means "this language turns none
                of its options on" and drops nothing.

        Returns:
            Filtered list of words.
        """
        if enabled_options is None:
            # ja derivation, byte-identical to the pre-extraction body: mixed
            # kana is dropped only when BOTH exclusions are on.
            opts = set()
            if exclude_hiragana_only:
                opts.add("hiragana_only")
            if exclude_katakana_only:
                opts.add("katakana_only")
            if exclude_hiragana_only and exclude_katakana_only:
                opts.add("mixed_kana_only")
        else:
            opts = set(enabled_options)
        if not opts:
            return list(words)
        return [w for w in words if not any(self._script_matches(oid, w.mined_form) for oid in opts)]

    def filter_by_wordsets(
        self,
        words: list[TokenizedWord],
        wordset_service: WordsetService,
    ) -> list[TokenizedWord]:
        """Drop words on any enabled name wordset (Issue #59).

        Matches ``word.mined_form`` against the bundled proper-noun sets.
        The wordset data is JMnedict surface (``keb``) forms, and names are
        nouns whose card Expression is ``mined_form`` (= surface), so the
        exclusion key must be ``mined_form`` for parity with card creation,
        AnkiConnect dedup, the existing-vocab filter, and the script-type
        filter. (Keying on ``lemma`` here let a name slip through whenever
        unidic's noun lemma diverged from its surface form.)

        Whitelisted words never reach this filter: they are force-included by
        :meth:`partition_whitelisted` before the chain runs.

        Args:
            words: Words to filter.
            wordset_service: Loaded union of enabled name wordsets.

        Returns:
            Filtered list of words.
        """
        return [word for word in words if not wordset_service.is_excluded(word.mined_form)]

    def deduplicate_by_sentence(
        self,
        words: list[TokenizedWord],
        text_of: Callable[[TokenizedWord], str] | None = None,
        *,
        line_index: list[LineLemmas] | None = None,
        max_duration: float = 0.0,
        max_chars: int = 0,
    ) -> list[TokenizedWord]:
        """Keep one word per example sentence, moving a losing word when it can (F-06).

        First pass, unchanged since before F-06: for each unique sentence text
        the first word keeps it. The key is NFKC-normalized with whitespace
        collapsed, so punctuation and spacing variants do not slip through.

        Second pass, only with a ``line_index`` and no ``text_of``: each word
        that lost its sentence, in input order, moves to the first other line
        it appears on (:meth:`_compatible_lines`, subtitle order) whose text no
        word holds yet and that passes the Sentences caps
        (:func:`within_sentence_caps`). The move is :meth:`_swap_word_to_line`,
        the i+1 filter's. A word with no such line is dropped, as before.
        Because the keepers are settled first, every word the first pass keeps
        stays kept on its own line, and a loser never takes a line another word
        first appears on.

        Args:
            words: List of words to deduplicate.
            text_of: What to read the sentence from. ``None`` (the phase-2
                call) reads ``word.sentence``. The automatic cue merge passes
                the merged text a word is about to acquire, so two words on
                adjacent cues that converge on one sentence dedup against each
                other before the card exists — the same "one card per sentence"
                rule, applied to what the card will actually say. That call
                never reassigns: the word carries a merge stamp for its line.
            line_index: The run's per-line index; enables the second pass.
            max_duration: The Sentences duration cap a moved-to line must pass
                (``0.0`` = no cap).
            max_chars: The Sentences character cap a moved-to line must pass
                (``0`` = no cap).

        Returns:
            The kept words, in input order (a moved word in its original slot).
        """
        read = text_of if text_of is not None else (lambda word: word.sentence)
        seen_sentences: set[str] = set()
        kept: list[TokenizedWord | None] = []
        losers: list[int] = []
        for word in words:
            key = _normalize_sentence(read(word))
            if key in seen_sentences:
                losers.append(len(kept))
                kept.append(None)
            else:
                seen_sentences.add(key)
                kept.append(word)
        if losers and line_index and text_of is None:
            lines_by_front, lines_by_lemma = self._index_lines(line_index)
            for slot in losers:
                word = words[slot]
                for _position, line in self._compatible_lines(word, lines_by_front, lines_by_lemma):
                    key = _normalize_sentence(line.line_text)
                    if key in seen_sentences:
                        continue
                    if not within_sentence_caps(line.duration, line.line_text, max_duration, max_chars):
                        continue
                    seen_sentences.add(key)
                    kept[slot] = self._swap_word_to_line(word, line)
                    break
        return [item for item in kept if item is not None]

    def pick_best_sentences(
        self,
        words: list[TokenizedWord],
        line_index: list[LineLemmas],
        unknown_lemmas: set[str],
        unknown_fronts: set[str],
        *,
        spaced: bool,
        max_duration: float = 0.0,
        max_chars: int = 0,
        max_unknown: int = 0,
    ) -> list[TokenizedWord]:
        """Move each word to its clearest line (F-07, ruling R5).

        Among the lines a word can move to (:meth:`_compatible_lines`) that pass
        the Sentences caps, the lowest of this key wins, compared in order
        (D-017: an order, never a weighted score):

        1. unknown words on the line: card fronts on a parsed line, lemmas on a
           hand-built one, against ``unknown_fronts``/``unknown_lemmas`` with
           the words' own fronts and lemmas unioned in, exactly the count
           :meth:`filter_i_plus_one` and :meth:`attach_line_unknown_counts` use;
        2. whether the line's :func:`sentence_length` falls outside the band
           (:data:`BEST_SENTENCE_BAND_WORDS` when ``spaced``, else
           :data:`BEST_SENTENCE_BAND_CHARS`);
        3. that length;
        4. position in ``line_index`` (the earlier line).

        A word already on its best line, or with no line inside the caps, comes
        back as the same object; a moved word comes back from
        :meth:`_swap_word_to_line`, the i+1 filter's swap. The curator still
        offers every line within the same caps and unknown limit
        (:meth:`attach_sentence_candidates` runs at curation, from the same
        index).

        Args:
            words: The words phase 2 kept so far, in order.
            line_index: The run's per-line index.
            unknown_lemmas: Phase 2's pre-filter unknown snapshot, as lemmas.
            unknown_fronts: The same snapshot as card fronts.
            spaced: Whether the mining language's script separates words with
                spaces (``SentenceRules.space_aware``).
            max_duration: The Sentences duration cap (``0.0`` = none).
            max_chars: The Sentences character cap (``0`` = none).
            max_unknown: The most unknown words a moved-to line may hold
                (``0`` = no limit). An i+N run passes ``N`` so the pick
                stays among i+N lines: a word whose only i+N line breaks a cap
                must not move onto a line with more unknowns.

        Returns:
            The words in input order, each on its chosen line.
        """
        if not words or not line_index:
            return words
        lemmas = unknown_lemmas | {word.lemma for word in words}
        fronts = unknown_fronts | {word.mined_form for word in words}
        lines_by_front, lines_by_lemma = self._index_lines(line_index)

        def rank(entry: tuple[int, LineLemmas]) -> tuple[int, bool, int, int]:
            position, line = entry
            count, outside, length = best_sentence_rank(
                _line_unknowns(line, lemmas, fronts), line.line_text, spaced=spaced
            )
            return (count, outside, length, position)

        result: list[TokenizedWord] = []
        for word in words:
            usable = [
                (rank(entry), entry[1])
                for entry in self._compatible_lines(word, lines_by_front, lines_by_lemma)
                if within_sentence_caps(entry[1].duration, entry[1].line_text, max_duration, max_chars)
            ]
            if max_unknown > 0:
                usable = [item for item in usable if item[0][0] <= max_unknown]
            if not usable:
                result.append(word)
                continue
            _rank, best = min(usable, key=lambda item: item[0])
            result.append(word if _is_on_line(word, best) else self._swap_word_to_line(word, best))
        return result

    def filter_by_sentence_length(
        self,
        words: list[TokenizedWord],
        max_duration: float = 0.0,
        max_chars: int = 0,
        measure: Callable[[TokenizedWord], tuple[float, str]] | None = None,
    ) -> list[TokenizedWord]:
        """Drop words whose example sentence exceeds the configured caps.

        Each cap is independent: ``0`` (or ``0.0``) disables that dimension.
        Both caps are inclusive — a word at exactly the limit is kept.

        Args:
            words: List of words to filter.
            max_duration: Maximum allowed ``word.duration`` in seconds.
                ``0.0`` means no duration cap.
            max_chars: Maximum allowed ``len(word.sentence)``. ``0`` means
                no character cap.
            measure: What to read the ``(duration, sentence)`` from. ``None``
                (the phase-2 call) reads ``word.duration`` and ``word.sentence``.
                The automatic cue merge passes the merged window a word is
                about to acquire, so the caps judge what the card will
                actually carry rather than the fragment phase 2 measured.

        Returns:
            Filtered list of words.
        """
        if max_duration <= 0.0 and max_chars <= 0:
            return words

        read: Callable[[TokenizedWord], tuple[float, str]] = (
            measure if measure is not None else (lambda word: (word.duration, word.sentence))
        )
        return [word for word in words if within_sentence_caps(*read(word), max_duration, max_chars)]

    def filter_i_plus_one(
        self,
        mineable_unknowns: list[TokenizedWord],
        line_index: list[LineLemmas],
        all_unknown_lemmas: set[str] | None = None,
        all_unknown_fronts: set[str] | None = None,
        *,
        max_unknown: int = 1,
    ) -> list[TokenizedWord]:
        """Restrict mining to words covered by at least one i+N example sentence.

        An "i+1" line is a subtitle line containing exactly one UNKNOWN word
        — checked against the full unknown set — and that one unknown must
        also be a mineable target. Checking against the mineable set alone is
        wrong (Issue #74): unknowns removed by optional filters (frequency
        rank, blacklist, script type, name wordsets) are still unknown to the
        learner, so a line packed with them must not qualify. ``max_unknown``
        widens that to "up to i+N" (Issue #156): a line holding at most N
        unknowns serves each mineable target among them, so two words of one
        i+2 line both keep it. For each candidate word, the earliest such line
        in ``line_index`` order whose card front remains compatible wins the
        tie-break, whatever its count (the best-sentence pick, when on, ranks
        fewer unknowns first); words with no compatible line are dropped.

        A word is its card front (P4): a line that carries ``front_spans`` (every
        parsed line) is counted and matched on ``all_unknown_fronts``, so a
        known 取る never counts as unknown beside an unknown 撮る, and 撮る never
        takes a line holding only 取る, although UniDic gives both the lemma 取る.
        A hand-built line without fronts, or a caller passing only
        ``all_unknown_lemmas``, keeps the lemma count and the
        ``_line_preserves_mined_form`` guard.

        The returned words have their sentence/timing/sentence_furigana/
        sentence_reading swapped to those of the selected line. ``surface`` and
        ``surface_start``/``surface_end`` are also swapped to the matched
        lemma's morpheme on the new line (for bold placement and, for
        surface-mined POS, the Expression itself). For surface-mined POS
        (anything that is not 動詞/形容詞, whose ``mined_form`` IS the surface),
        ``expression_furigana``/``expression_reading`` are recomputed from the
        new surface so the Expression and its furigana/reading stay mutually
        consistent — but only when a tagger is available (production always
        supplies one); otherwise the originals are kept as a best-effort
        fallback. Verbs/adjectives mine as ``orth_base`` (their parse-time
        dictionary form, untouched by the swap), so their
        ``expression_furigana``/``expression_reading`` are unaffected by the
        surface swap and are preserved unchanged. ``lemma``, ``orth_base``,
        ``reading``, ``frequency_rank``, ``pos`` and ``video_file`` are
        preserved unchanged.

        Args:
            mineable_unknowns: Words remaining after blacklist, frequency,
                and word-list filters — the candidates eligible for mining.
            line_index: Per-line lemma index for the episode, in original
                subtitle order.
            all_unknown_lemmas: Every lemma the learner doesn't know,
                snapshotted BEFORE optional filters shrink the unknown set
                (the count basis for "exactly one unknown" on a line without
                fronts). ``None`` means "no unknowns beyond the targets" and
                degrades to checking against the mineable set only.
            all_unknown_fronts: The same snapshot as card fronts — the count
                basis on every line that carries fronts. ``None`` with
                ``all_unknown_lemmas`` given keeps those lines on the lemma
                count (a lemma-only caller).
            max_unknown: The most unknown words a qualifying line may hold
                (``config.sentence_rule_max_unknown``); ``1`` is i+1.

        Returns:
            Filtered list of words with the chosen line's sentence/timing
            swapped in, preserving the input order of ``mineable_unknowns``.
        """
        if not mineable_unknowns or not line_index:
            return []

        target_lemmas = {w.lemma for w in mineable_unknowns}
        target_fronts = {w.mined_form for w in mineable_unknowns}
        # Union defensively: a caller-supplied set that somehow misses a
        # target must not make that target unmatchable.
        unknown_lemmas = (all_unknown_lemmas | target_lemmas) if all_unknown_lemmas is not None else target_lemmas
        unknown_fronts = (all_unknown_fronts | target_fronts) if all_unknown_fronts is not None else target_fronts
        by_front = all_unknown_fronts is not None or all_unknown_lemmas is None

        # (position, line) per unknown target of a qualifying line, so the two
        # keyings merge back into subtitle order for the earliest-line
        # tie-break.
        lines_by_front: dict[str, list[tuple[int, LineLemmas]]] = {}
        lines_by_lemma: dict[str, list[tuple[int, LineLemmas]]] = {}
        for position, line in enumerate(line_index):
            if by_front and line.front_spans:
                keys, unknown, targets, lines = line.fronts, unknown_fronts, target_fronts, lines_by_front
            else:
                keys, unknown, targets, lines = line.lemmas, unknown_lemmas, target_lemmas, lines_by_lemma
            unknown_in_line = keys & unknown
            if len(unknown_in_line) <= max_unknown:
                for key in unknown_in_line & targets:
                    lines.setdefault(key, []).append((position, line))

        result: list[TokenizedWord] = []
        for word in mineable_unknowns:
            front_match = next(iter(lines_by_front.get(word.mined_form, ())), None)
            lemma_match = next(
                (
                    (position, line)
                    for position, line in lines_by_lemma.get(word.lemma, ())
                    if self._line_preserves_mined_form(word, line)
                ),
                None,
            )
            matches = [m for m in (front_match, lemma_match) if m is not None]
            if not matches:
                continue
            _, match = min(matches, key=lambda m: m[0])
            result.append(self._swap_word_to_line(word, match))
        return result

    def _line_preserves_mined_form(self, word: TokenizedWord, line: LineLemmas) -> bool:
        """Whether swapping to ``line`` keeps a surface-mined card front."""
        if not self._tracks_surface(word):
            return True
        surface = next(
            (surface for lemma, surface, *_ in line.lemma_spans if lemma == word.lemma),
            None,
        )
        if surface is None:
            # Legacy/hand-built indexes without spans keep the original surface
            # in _swap_word_to_line, so they cannot change the card front.
            return True
        # Thread the word's own pronunciation evidence (S4-01): omitting it takes
        # the no-evidence compatibility path, which folds lexical vowel-tail
        # nouns (舞い → 舞) and wrongly rejects every line for such words.
        #
        # Compare like with like: the candidate line's form must be recomputed by
        # the SAME policy that produced word.mined_form. Recomputing with the JA
        # table while the word carries a profile override rejects EVERY line for a
        # non-ja word — a Korean VV falls through to `return surface`, which is
        # never the override — emptying the curator's sentence picker silently.
        if self._mined_form is None:
            recomputed = select_mined_form(word.pos, word.orth_base, word.lemma, surface, word.pronunciation)
        else:
            recomputed = self._mined_form.mined_form(word.pos, word.orth_base, word.lemma, surface, word.pronunciation)
        return recomputed == word.mined_form

    def _swap_word_to_line(self, word: TokenizedWord, match: LineLemmas) -> TokenizedWord:
        """Rebuild ``word`` as if it had been mined from the ``match`` line.

        Shared by ``filter_i_plus_one`` (swap to the i+1 line) and
        ``attach_sentence_candidates`` (build one variant per candidate line).
        Swaps ``surface``/offsets/``sentence``/timing and the precomputed
        ``sentence_furigana``/``sentence_reading``/bolded variants to the
        matched line; recomputes ``expression_furigana``/``expression_reading``
        from the card front for surface-mined POS. The
        returned word's ``sentence_candidates`` is cleared so candidate
        variants stay leaves.
        """
        # Look up the lemma's morpheme position on the matched line so the
        # bold span (and the surface form, which may have a different
        # inflection on the new line) lands on the right token after the swap.
        # If the entry is missing for any reason (e.g. legacy index without
        # lemma_spans), fall back to the original surface/offsets — bold would
        # then point at the old sentence, so we also disable the bolded fields.
        # The word's own card front first: the lemma's first span may be a
        # UniDic sibling (取る beside 撮る on one line).
        span_entry = next(
            ((s, st, en, he) for (front, s, st, en, he) in match.front_spans if front == word.mined_form),
            None,
        ) or next(
            ((s, st, en, he) for (lemma_key, s, st, en, he) in match.lemma_spans if lemma_key == word.lemma),
            None,
        )
        if span_entry is not None:
            new_surface, new_start, new_end, new_highlight_end = span_entry
        else:
            new_surface, new_start, new_end, new_highlight_end = word.surface, -1, -1, -1

        if self.config.bold_target_in_sentence and span_entry is not None and self.tagger is not None:
            # Bold the full inflected form on the swapped-in line (same
            # highlight_end semantics as parse-time bolding; -1 sentinel in
            # hand-built indexes falls back to the surface span).
            tokens = self._annotation_tokens([match.line_text]) if self._sentence_annotation else None
            new_bolded, new_furi_bolded = self._bolded_pair(
                match.line_text, tokens, new_start, new_highlight_end, new_end
            )
        else:
            new_bolded = ""
            new_furi_bolded = ""

        # The swap above replaces ``surface``. For surface-mined POS (nouns and
        # everything that is not 動詞/形容詞), callers only select a surface
        # that resolves to the same card Expression. Its
        # ``expression_furigana``/``expression_reading`` (T-37) are read from
        # that front, never the new surface: a front can fold its spelling
        # (ワタシ → 私, 手ぇ → 手). ``reread_in_context`` is the parser's own
        # correction for a headword read alone (私 is わたし, not わたくし).
        # Verbs/adjectives mine as ``orth_base``, which dataclasses.replace
        # below preserves (it is not swapped), so their Expression fields stay
        # valid and are left untouched. Recompute
        # requires a tagger; production always supplies one (service_factory
        # wires the shared parser tagger). When absent (tagger-less unit setup),
        # the original values are kept as a best-effort fallback.
        expr_furigana = word.expression_furigana
        expr_reading = word.expression_reading
        surface_is_expression = self._tracks_surface(word)
        # The generators are Japanese (contiguous kana tokens): a language with
        # no sentence annotator keeps its parse-time values, as expand_word_lines
        # does (BA-054).
        if (
            surface_is_expression
            and new_surface != word.surface
            and self.tagger is not None
            and self._sentence_annotation
        ):
            front_tokens = reread_in_context(list(self.tagger(word.mined_form)))
            expr_furigana = generate_furigana_from_tokens(front_tokens, text=word.mined_form)
            expr_reading = generate_reading_from_tokens(front_tokens)

        return dataclasses.replace(
            word,
            surface=new_surface,
            surface_start=new_start,
            surface_end=new_end,
            highlight_end=new_highlight_end,
            sentence=match.line_text,
            start_time=match.start_time,
            end_time=match.end_time,
            duration=match.duration,
            expression_furigana=expr_furigana,
            expression_reading=expr_reading,
            sentence_furigana=match.sentence_furigana,
            sentence_reading=match.sentence_reading,
            sentence_bolded=new_bolded,
            sentence_furigana_bolded=new_furi_bolded,
            sentence_candidates=[],
            # The intent was counted against the cue this swap leaves behind
            # (the curator's ± line buttons, or the automatic cue merge's
            # stamp), so it cannot ride along: the curator re-derives it for
            # the cue that was actually picked.
            line_expansion=(0, 0),
        )

    def _bolded_pair(self, text: str, tokens: list | None, start: int, highlight_end: int, end: int) -> tuple[str, str]:
        """``(sentence_bolded, sentence_furigana_bolded)`` for a target span.

        Same highlight_end semantics as parse-time bolding: the -1 sentinel
        falls back to the surface span end. ``tokens`` annotate ``text``
        (:meth:`_annotation_tokens`); ``None`` where the language does not
        annotate. Caller guarantees ``config.bold_target_in_sentence``,
        tracked spans, and a tagger.
        """
        bold_end = highlight_end if highlight_end >= 0 else end
        furigana_bolded = wrap_target_furigana_from_tokens(text, tokens, start, bold_end) if tokens is not None else ""
        return (wrap_target_plain(text, start, bold_end), furigana_bolded)

    def word_on_line(
        self,
        word: TokenizedWord,
        line: tuple[float, float, str],
        span: tuple[int, int],
        *,
        reading: str | None = None,
    ) -> TokenizedWord:
        """``word`` rebuilt on one subtitle line at ``span`` (the ``--api`` word made from its line).

        ``line`` is a ``parse_raw_entries`` cue and ``span`` the word's ``[start, end)``
        in its text. The rebuild is :meth:`_swap_word_to_line`'s, the sentence
        picker's, over a one-line index made here, with the line's sentence
        annotations generated the way :meth:`expand_word_lines` generates them.
        ``reading`` replaces the word's readings, and its furigana in a language
        that annotates, after the swap (which regenerates a surface-tracked
        word's reading from its card front).
        """
        start_time, end_time, text = line
        start, end = span
        tokens = self._annotation_tokens([text]) if self.tagger is not None and self._sentence_annotation else None
        match = LineLemmas(
            line_text=text,
            lemmas=frozenset({word.lemma}),
            start_time=start_time,
            end_time=end_time,
            duration=end_time - start_time,
            sentence_furigana=generate_furigana_from_tokens(tokens, text=text) if tokens is not None else "",
            sentence_reading=generate_reading_from_tokens(tokens) if tokens is not None else "",
            front_spans=((word.mined_form, text[start:end], start, end, -1),),
            fronts=frozenset({word.mined_form}),
        )
        moved = self._swap_word_to_line(word, match)
        return self.with_reading(moved, reading) if reading else moved

    def with_reading(self, word: TokenizedWord, reading: str) -> TokenizedWord:
        """``word`` with ``reading`` as its readings, and its furigana in a language that annotates.

        The ``--api`` entry's ``reading`` (API.md): it chooses among dictionary
        entries in phase 4 and is the card's reading.
        """
        return dataclasses.replace(
            word,
            reading=reading,
            expression_reading=reading,
            lemma_reading=reading,
            resolved_reading="",
            expression_furigana=_format_furigana(word.mined_form, reading) if self._sentence_annotation else "",
        )

    def expand_word_lines(
        self,
        word: TokenizedWord,
        entries: Sequence[tuple[float, float, str]],
    ) -> TokenizedWord:
        """Materialize ``word.line_expansion`` against the full cue list (Issue #120).

        Merges the requested previous/next cues into the word's sentence and
        media window: sentence text joined with :data:`CUE_JOINER`, timings
        spanning first to last merged cue, surface/highlight offsets shifted by
        the prepended length (the ``sentence[surface_start:surface_end] ==
        surface`` invariant holds by construction), and
        ``sentence_furigana``/``sentence_reading``/bolded variants regenerated
        over the merged text — stale single-line values would be actively
        wrong, so without a tagger they are cleared, not kept. ``entries`` must
        come from ``parse_raw_entries`` on the same timeline as the word
        (``line_index`` drops zero-lemma lines and cannot supply neighbors).

        Returns ``word`` unchanged for the ``(0, 0)`` default and for a cue
        miss (pathological: the curator matched the same parse). The result's
        ``line_expansion`` resets to ``(0, 0)`` and its ``line_skip`` (the
        merged lines whose text the sentence leaves out) to ``()`` — the intent
        is absorbed, so a second pass cannot double-apply it. ``clip_override`` is preserved: the
        curator only lets an override exist that postdates the expansion.
        """
        prev_count, next_count = word.line_expansion
        if (prev_count, next_count) == (0, 0):
            return word
        index = find_cue_index(entries, word.start_time, word.sentence, tolerance=1e-3)
        if index is None:
            logger.warning(
                "line expansion: no cue matches %r at %.3fs; keeping the original line",
                word.sentence,
                word.start_time,
            )
            return word
        if entries[index][2] != word.sentence:
            logger.warning(
                "line expansion: cue at %.3fs reads %r, word expected %r; keeping the original line",
                word.start_time,
                entries[index][2],
                word.sentence,
            )
            return word
        window = merge_cue_window(entries, index, prev_count, next_count, word.line_skip)
        shift = window.prefix_len
        new_start = word.surface_start + shift if word.surface_start >= 0 else -1
        new_end = word.surface_end + shift if word.surface_end >= 0 else -1
        new_highlight = word.highlight_end + shift if word.highlight_end >= 0 else -1
        tokens = None
        if self.tagger is not None and self._sentence_annotation:
            _, kept = _window_cues(entries, index, prev_count, next_count, word.line_skip)
            tokens = self._annotation_tokens([cue[2] for _, cue in kept])
            new_furigana = generate_furigana_from_tokens(tokens, text=window.text)
            new_reading = generate_reading_from_tokens(tokens)
        else:
            new_furigana = new_reading = ""
        if self.config.bold_target_in_sentence and new_start >= 0 and self.tagger is not None:
            new_bolded, new_furi_bolded = self._bolded_pair(window.text, tokens, new_start, new_highlight, new_end)
        else:
            new_bolded = new_furi_bolded = ""
        return dataclasses.replace(
            word,
            sentence=window.text,
            start_time=window.start,
            end_time=window.end,
            duration=window.end - window.start,
            surface_start=new_start,
            surface_end=new_end,
            highlight_end=new_highlight,
            sentence_furigana=new_furigana,
            sentence_reading=new_reading,
            sentence_bolded=new_bolded,
            sentence_furigana_bolded=new_furi_bolded,
            sentence_candidates=[],
            line_expansion=(0, 0),
            line_skip=(),
        )

    @staticmethod
    def _index_lines(
        line_index: list[LineLemmas],
    ) -> tuple[dict[str, list[tuple[int, LineLemmas]]], dict[str, list[tuple[int, LineLemmas]]]]:
        """``(lines_by_front, lines_by_lemma)``: each line under every key it carries.

        A parsed line (``front_spans`` set) is keyed by its card fronts; a
        hand-built line without fronts by its lemmas. Each list holds
        ``(position, line)`` in ``line_index`` order.
        """
        lines_by_front: dict[str, list[tuple[int, LineLemmas]]] = {}
        lines_by_lemma: dict[str, list[tuple[int, LineLemmas]]] = {}
        for position, line in enumerate(line_index):
            if line.front_spans:
                for front in line.fronts:
                    lines_by_front.setdefault(front, []).append((position, line))
            else:
                for lemma in line.lemmas:
                    lines_by_lemma.setdefault(lemma, []).append((position, line))
        return lines_by_front, lines_by_lemma

    def _compatible_lines(
        self,
        word: TokenizedWord,
        lines_by_front: Mapping[str, list[tuple[int, LineLemmas]]],
        lines_by_lemma: Mapping[str, list[tuple[int, LineLemmas]]],
    ) -> list[tuple[int, LineLemmas]]:
        """Every ``(position, line)`` that can carry ``word``'s card, in subtitle order.

        A line holding the word's card front; on a hand-built line without
        fronts, its lemma with a surface that keeps the card front
        (:meth:`_line_preserves_mined_form`). A line holding only a UniDic
        lemma-sibling (取る for 撮る) is never one. Shared by the curator's
        sentence picker (:meth:`attach_sentence_candidates`), one card per
        sentence (F-06) and the best-sentence pick (F-07), so all three agree
        on where a word can go.
        """
        compatible = list(lines_by_front.get(word.mined_form, ())) + [
            (position, line)
            for position, line in lines_by_lemma.get(word.lemma, ())
            if self._line_preserves_mined_form(word, line)
        ]
        return sorted(compatible, key=lambda entry: entry[0])

    def attach_sentence_candidates(
        self,
        words: list[TokenizedWord],
        line_index: list[LineLemmas],
        max_candidates: int | None = None,
        *,
        max_duration: float = 0.0,
        max_chars: int = 0,
        unknown_lemmas: set[str] | None = None,
        unknown_fronts: set[str] | None = None,
        max_unknown: int = 0,
    ) -> None:
        """Populate ``word.sentence_candidates`` for words that repeat across lines.

        For each word, collects every ``line_index`` entry that carries its card
        front (a hand-built line without fronts: whose content lemmas include
        ``word.lemma`` and whose matched surface preserves the card front), in
        subtitle order. A line holding only a UniDic lemma-sibling (取る for
        撮る) is never offered. Only lines the run could mine the word from are
        kept: inside the Sentences caps (:func:`within_sentence_caps`) and, with
        ``max_unknown``, holding at most that many unknown words, counted as
        :meth:`pick_best_sentences` counts them. When a word has two or more such
        lines, builds one fully-swapped :class:`TokenizedWord` variant per line
        (earliest-first) via :meth:`_swap_word_to_line` and assigns the list —
        including the variant for the word's current sentence, so the curator can
        default-select it. Words left with a single line are left untouched
        (empty candidates ⇒ no picker).

        ``max_candidates`` is unbounded by default: the curator's picker scrolls,
        and a silent truncation there reads as "the word says it appears N times
        but offers fewer lines". Pass an int to bound the list. Cost is one
        :meth:`_swap_word_to_line` per compatible line (sub-millisecond, dominated
        by one furigana pass over the line), summed over words that repeat.

        Mutates ``words`` in place. Safe to call with an empty ``line_index``.

        Args:
            max_duration: The Sentences duration cap (``0.0`` = none).
            max_chars: The Sentences character cap (``0`` = none).
            unknown_lemmas: Phase 2's pre-filter unknown snapshot, as lemmas.
            unknown_fronts: The same snapshot as card fronts.
            max_unknown: The most unknown words an offered line may hold
                (``0`` = no limit). An i+N run passes ``N``.
        """
        if not line_index:
            return
        lines_by_front, lines_by_lemma = self._index_lines(line_index)
        lemmas = (unknown_lemmas or set()) | {word.lemma for word in words}
        fronts = (unknown_fronts or set()) | {word.mined_form for word in words}
        for word in words:
            lines = [
                line
                for _, line in self._compatible_lines(word, lines_by_front, lines_by_lemma)
                if within_sentence_caps(line.duration, line.line_text, max_duration, max_chars)
                and (max_unknown <= 0 or _line_unknowns(line, lemmas, fronts) <= max_unknown)
            ]
            if len(lines) < 2:
                continue
            if max_candidates is not None:
                lines = lines[:max_candidates]
            word.sentence_candidates = [self._swap_word_to_line(word, line) for line in lines]

    def _counts_for_words(self, words: list[TokenizedWord], counts: Mapping[str, int]) -> Mapping[str, int]:
        """Card-front→count mapping restated over the fronts ``words`` were mined under.

        The parser counts every occurrence under the card front it mines
        (``count_fronts`` / ``parse_text_units``, the T-38 parity), so a card is
        never credited with a lemma-sibling's lines: UniDic files 賭ける under
        掛ける's lemma, and they are two cards (audit L3-005).

        A spelling the language's fold merges can still arrive under a front of
        its own: zh As written cards 頭髮 and 头发 apart, and 裏面 and 裡面 both
        fold to 里面. A mined front therefore keeps its OWN count and collects
        the counts of spellings that fold onto it only when it is the ONLY mined
        front with that key. Summing the fold outright would double the corpus
        wherever the run kept both spellings as separate cards: each card would
        report the pair's total, and two cards that occur three times and once
        would both claim four. Crediting an unmined third spelling to two mined
        ones is that same double count one step further out, so it goes to
        neither.

        Folding happens HERE and never at the count site: the Counter keys stay
        the unfolded fronts. A language with no fold (ja/ko) gets its own
        mapping back untouched.
        """
        fold = self._dedup_fold
        if fold is None:
            return counts
        mined = {word.mined_form for word in words}
        # The one mined front holding each key, or None where two of them do.
        owner: dict[str, str | None] = {}
        for front in mined:
            key = fold(front)
            owner[key] = None if key in owner else front
        credit: dict[str, int] = {}
        for front, count in counts.items():
            if front in mined:
                continue
            claimant = owner.get(fold(front))
            if claimant is not None:
                credit[claimant] = credit.get(claimant, 0) + count
        if not credit:
            return counts
        return {front: counts.get(front, 0) + credit.get(front, 0) for front in mined}

    def attach_occurrence_counts(self, words: list[TokenizedWord], counts: Mapping[str, int]) -> None:
        """Set ``word.occurrence_count`` from in-document card-front counts (Issue #88).

        ``counts`` maps card front → occurrences (``SubtitleParserService.count_fronts``
        or ``parse_text_units``), restated over the mined fronts first, so a word
        whose spellings fold together gets the sum of both (see
        :meth:`_counts_for_words`). Fronts absent from the mapping get 0.
        Mutates ``words`` in place; display/sort-only data for the curator.
        """
        counts = self._counts_for_words(words, counts)
        for word in words:
            word.occurrence_count = counts.get(word.mined_form, 0)

    def attach_line_unknown_counts(
        self,
        words: list[TokenizedWord],
        line_index: list[LineLemmas],
        unknown_lemmas: set[str],
        unknown_fronts: set[str] | None = None,
    ) -> None:
        """Set ``line_unknown_count`` — distinct unknown words on the word's own line.

        ``unknown_lemmas``/``unknown_fronts`` must be the bases
        :meth:`filter_i_plus_one` counts against (the pre-optional-filter
        snapshot unioned with the mineable targets), or the curator's column
        disagrees with the filter: a count of 1 is exactly the i+1 condition,
        which is what makes sorting that column ascending i+1 without i+1's
        word loss. A line carrying fronts counts card fronts when
        ``unknown_fronts`` is given, exactly as the filter does.

        Lines are matched by TEXT, not by time. Both the mining parse and the
        i+1 swap set ``sentence`` to a line's cleaned text, and two lines with
        identical text necessarily carry identical lemma sets — so the
        duplicate-text case ``find_cue_index`` exists to disambiguate cannot
        change this count, and no timing tie-break is needed.

        Each word's ``sentence_candidates`` are stamped too: the curator
        repaints the column from the picked variant, and an unstamped variant
        would blank the cell on the first pick.

        Mutates ``words`` in place; display/sort-only data for the curator.
        Safe to call with an empty ``line_index``.
        """
        if not line_index:
            return
        lines_by_text = {line.line_text: line for line in line_index}
        for word in words:
            for variant in (word, *word.sentence_candidates):
                line = lines_by_text.get(variant.sentence)
                if line is None:
                    continue
                if unknown_fronts is not None and line.front_spans:
                    variant.line_unknown_count = len(line.fronts & unknown_fronts)
                else:
                    variant.line_unknown_count = len(line.lemmas & unknown_lemmas)

    def filter_by_episode_count(
        self,
        words: list[TokenizedWord],
        cross_episode_counts: dict[str, int],
        min_appearances: int,
    ) -> list[TokenizedWord]:
        """The Reading occurrence floor (``reading_min_occurrence``).

        Only keeps words that occur at least `min_appearances` times in the
        document. Counts are restated over the mined card fronts the same way
        :meth:`attach_occurrence_counts` restates them for the curator's
        Occurrences column. The floor runs in phase 2, before the within-run
        collapse knows dictionary identities, so a word written two ways that
        the collapse later merges (よそ見 / 余所見) is judged per spelling; the
        column, read after the collapse, shows the merged card the sum. (The
        parameter names predate the floor: they served the removed
        cross-episode filter.)

        Args:
            words: List of words to filter.
            cross_episode_counts: Mapping of card front to occurrences in the document.
            min_appearances: Minimum number of occurrences a word must have.

        Returns:
            Filtered list of words.
        """
        if min_appearances <= 1:
            return words

        counts = self._counts_for_words(words, cross_episode_counts)
        return [word for word in words if counts.get(word.mined_form, 0) >= min_appearances]
