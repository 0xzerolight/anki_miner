"""Season-wide curation pooling for batch mining.

Pure helpers (no Qt) behind the batch tab's one-curator-per-season flow:
a capture pre-pass grabs every episode's filtered words through the
existing curation hook, ``merge_pools`` folds them into one deduped list
for a single curator showing, and ``split_selection`` hands each episode
back its curated subset for the mine pass.
"""

from __future__ import annotations

import dataclasses
import logging
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from anki_miner.models.word import TokenizedWord
from anki_miner.services.stats_service import StatsService
from anki_miner.services.word_filter import _normalize_sentence

logger = logging.getLogger(__name__)


def stamp_episode(words: list[TokenizedWord], video: Path) -> None:
    """Mark ``words`` (and their candidates) as sourced from ``video``.

    ``TokenizedWord.video_file`` is the per-word episode carrier the
    season curator and ``split_selection`` key on.
    """
    for word in words:
        word.video_file = video
        for candidate in word.sentence_candidates:
            candidate.video_file = video


def _leaf_copy(word: TokenizedWord) -> TokenizedWord:
    # Candidate entries must be leaves (empty sentence_candidates — the
    # documented invariant _swap_word_to_line also enforces); inserting the
    # word itself would make the list self-referential.
    return dataclasses.replace(word, sentence_candidates=[])


def _contribution(word: TokenizedWord) -> list[TokenizedWord]:
    """One episode's leaf variants of ``word``, the one on its own line carrying its line merge.

    ``_swap_word_to_line`` builds every variant unmerged, and the automatic cue
    merge stamped only ``word`` itself, so without this the season pick would
    move a word onto that line as a fragment.
    """
    if not word.sentence_candidates:
        return [_leaf_copy(word)]
    leaves = [_leaf_copy(candidate) for candidate in word.sentence_candidates]
    for leaf in leaves:
        if leaf.sentence == word.sentence and abs(leaf.start_time - word.start_time) <= 1e-3:
            leaf.line_expansion = word.line_expansion
    return leaves


#: The season pool's best-sentence key (``word_filter.best_sentence_key``), lowest first.
SentenceKey = Callable[[TokenizedWord], tuple[bool, int, bool, int]]


def _line_of(word: TokenizedWord) -> tuple[Path | None, str]:
    """The line ``word`` would mine from, keyed as phase 2's one-card-per-sentence dedup keys it."""
    return word.video_file, _normalize_sentence(word.sentence)


def _clearest_primary(
    primary: TokenizedWord,
    contributions: list[TokenizedWord],
    best_sentence: SentenceKey,
    held: Counter[tuple[Path | None, str]] | None = None,
) -> TokenizedWord:
    """``primary`` moved to the clearest line any episode offered (F-07 across episodes, C6).

    ``contributions`` are every episode's leaf variants in episode order, then
    subtitle order. Only a strictly lower key moves the word, and ``min`` returns
    the first of equals, so a tie keeps the earlier episode's line: the per-episode
    pick's "earlier line wins". A primary stamped by the automatic cue merge keeps
    its line, as the merge's own re-dedup keeps a merged word's (L3a ruling 6). A
    primary that moves takes the stamp of the line it lands on (``_contribution``).

    The new primary is a copy of the winning leaf, the object the curator returns
    when the user picks that line, so ``split_selection`` mines it from that
    leaf's episode and the curator's picker opens on it. Only the season total
    ``occurrence_count`` is carried over.

    ``held`` (one card per sentence on) counts the lines the other words of the
    pool mine from: a line one of them holds is never picked, as phase 2's dedup
    never gives one line two cards. It stays listed for the curator.
    """
    if primary.line_expansion != (0, 0):
        return primary
    free = [c for c in contributions if held is None or not held[_line_of(c)]]
    if not free:
        return primary
    best = min(free, key=best_sentence)
    if best_sentence(best) >= best_sentence(primary):
        return primary
    return dataclasses.replace(best, occurrence_count=primary.occurrence_count)


def merge_pools(
    pools: list[list[TokenizedWord]],
    *,
    max_candidates: int | None = None,
    dedup_fold: Callable[[str], str] | None = None,
    best_sentence: SentenceKey | None = None,
    one_per_sentence: bool = False,
) -> list[TokenizedWord]:
    """Fold per-episode word lists into one deduped season pool.

    One row per ``mined_form`` under ``dedup_fold`` (the mining language's
    comparison fold, the identity known words and the within-run collapse
    use: de Essen/essen is one row); the first-seen episode's word is the
    primary, unless ``best_sentence`` is given (F-07 across episodes,
    OWNER-RULINGS C6): then the primary is the clearest of every episode's
    lines under that key (see ``_clearest_primary``), still listed among the
    candidates, and a tie keeps the first-seen word. Sentence candidates are
    the ordered concatenation of each
    episode's candidate set (a bare word contributes a leaf copy of
    itself); ``occurrence_count`` becomes the season total. A word seen
    once on a single line keeps its empty candidate list, so the
    curator's sentence picker stays hidden — matching the per-episode
    invariant that a non-empty list always holds the current pick plus
    at least one alternative.

    ``max_candidates`` is unbounded by default, matching
    ``WordFilterService.attach_sentence_candidates``: the picker scrolls,
    so a season word keeps every line it was mineable on. Merging builds
    no new variants (the per-episode pass already did), so the only cost
    of the concatenation is memory. Pass an int to bound the list.

    ``one_per_sentence`` is phase 2's "one card per sentence" (the Sentences
    rule, off under i+1): the pick then only moves a word to a line no other
    word of the pool holds, settled in pool order.
    """
    merged: dict[str, TokenizedWord] = {}
    candidates: dict[str, list[TokenizedWord]] = {}
    for pool in pools:
        for word in pool:
            key = word.mined_form if dedup_fold is None else dedup_fold(word.mined_form)
            contribution = _contribution(word)
            if key not in merged:
                merged[key] = word
                candidates[key] = contribution
            else:
                primary = merged[key]
                primary.occurrence_count += word.occurrence_count
                candidates[key].extend(contribution)
    held = Counter(_line_of(word) for word in merged.values()) if one_per_sentence else None
    for key in list(merged):
        primary = merged[key]
        if best_sentence is not None:
            if held is not None:
                held[_line_of(primary)] -= 1
            # Over the full list, before any max_candidates cut.
            primary = merged[key] = _clearest_primary(primary, candidates[key], best_sentence, held)
            if held is not None:
                held[_line_of(primary)] += 1
        cands = candidates[key] if max_candidates is None else candidates[key][:max_candidates]
        # Single-episode, single-line word: leave the picker off.
        primary.sentence_candidates = cands if len(cands) > 1 else []
    return list(merged.values())


def split_selection(
    selected: list[TokenizedWord],
) -> dict[Path | None, list[TokenizedWord]]:
    """Partition curated words by their episode (``video_file``).

    ``get_selected_words`` substitutes the chosen sentence variant, so
    each word's ``video_file`` names the episode it mines from. A word
    with no stamp (defensive; should not occur) joins the first group.
    """
    subsets: dict[Path | None, list[TokenizedWord]] = {}
    strays: list[TokenizedWord] = []
    for word in selected:
        if word.video_file is None:
            strays.append(word)
        else:
            subsets.setdefault(word.video_file, []).append(word)
    if strays:
        if subsets:
            first_key = next(iter(subsets))
            logger.warning(
                "%d curated word(s) missing episode stamp; mining from %s",
                len(strays),
                first_key,
            )
            subsets[first_key].extend(strays)
        else:
            subsets[None] = strays
    return subsets


class CaptureCurationCallback:
    """Curation callback for the season pre-pass.

    Stamps the incoming words with the current episode, records them,
    and returns ``[]`` so ``process_episode`` completes as a zero-card
    success (phases 3-5 skipped). ``suppress_curation_messages`` tells
    ``_run_curation`` to keep its per-episode info lines quiet — the
    worker narrates the pre-pass itself.
    """

    suppress_curation_messages = True

    def __init__(self, keep_candidates: bool = True) -> None:
        self.pools: list[list[TokenizedWord]] = []
        self._episode: Path | None = None
        self.keep_candidates = keep_candidates

    def set_episode(self, video: Path) -> None:
        self._episode = video

    def __call__(self, words: list[TokenizedWord]) -> list[TokenizedWord]:
        if not self.keep_candidates:
            for word in words:
                word.sentence_candidates = []
        if self._episode is not None:
            stamp_episode(words, self._episode)
        self.pools.append(words)
        return []


class FixedSelection:
    """Mine-pass curation callback carrying the season curator's ``fixed_subset``.

    ``EpisodeProcessor.process_episode`` mines ``fixed_subset`` in place of the
    re-parse's own coverage picks, so the curated objects (chosen sentence,
    merge, ``clip_override``, episode timings) pass to phases 3-5 untouched;
    only the known check of this pass applies to them (an earlier episode's
    mine pass may have just carded one). Called directly it returns the
    subset verbatim.
    """

    def __init__(self, subset: list[TokenizedWord]) -> None:
        self.fixed_subset = subset

    def __call__(self, words: list) -> list:
        del words
        return self.fixed_subset


def fixed_selection(subset: list[TokenizedWord]) -> FixedSelection:
    """The season mine pass's curation callback over ``subset``."""
    return FixedSelection(subset)


class MinePassStats(StatsService):
    """StatsService variant whose ``record_difficulty`` is a no-op.

    The season pre-pass already recorded one difficulty row per episode
    (the ``[]`` zero-card path records difficulty on success); the mine
    pass would insert a duplicate. An ``--api mine`` run forces
    ``include_known_words``, so every word counts as unknown and its score
    would always read 1.0. A subclass rather than a duck proxy:
    ``EpisodeProcessor.stats_service`` is annotated as the concrete
    ``StatsService``. Same sqlite file — ``_ensure_loaded`` lazy-inits.
    """

    def __init__(self, inner: StatsService) -> None:
        super().__init__(inner._db_path, language=inner.language)

    def record_difficulty(
        self,
        series_name: str,
        episode_name: str,
        total_words: int,
        unknown_words: int,
    ) -> None:
        del series_name, episode_name, total_words, unknown_words
