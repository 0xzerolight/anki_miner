"""Bulk-fill fields on existing miner cards from currently installed resources.

The Card Backfill tool (Utilities → Card Backfill) runs an enumerate → chunk →
``notesInfo`` → compute → ``updateNoteFields`` loop over a note type's cards:
after the user installs a pitch CSV, frequency sources, dictionaries, or an
audio pack, it proposes values for pitch graph/text, frequency display/sort,
definition, glossary, reading/furigana and word-audio fields that old cards are
missing, plus the extra card fields the active language's profile declares (zh
pinyin, measure word, traditional; ko hanja; …), rendered by that profile's own
hooks. Its Styling option refreshes the embedded ``<style>`` block of the
Definition/Glossary fields without touching their text (``_styling_changes``).

Word audio is the one proposal that is not a pure local lookup: it fetches
through ``config.expression_audio_chain`` during the scan, so the preview keeps
its promise that apply writes exactly what was previewed (a word no enabled
source has never becomes a row). Apply rewrites only media references: the
``[sound:...]`` ref of word audio and the ``src`` of dictionary images in
Definition/Glossary, because Anki confirms a media name only at
``storeMediaFile`` (content-addressed audio; a collision-safe rename for
dictionary images, as when mining).

Two phases, both GUI-free and cancellable:

- :func:`scan_backfill` (read-only) computes every proposed value into a
  :class:`BackfillPlan` — the preview table the user approves.
- :func:`apply_backfill` writes the plan's PRECOMPUTED values (what the user
  previewed is exactly what gets written — no recompute), with a per-chunk
  ``notesInfo`` staleness recheck, then tags touched notes ``anki-miner::backfill``.

Field computation mirrors the mining pipeline's canonical recipes in
``EpisodeProcessor`` (see per-field comments), down to running a language's own
render hooks for its own card fields, so a backfilled field carries the bytes a
freshly mined one would; the mined_form-primary +
whole-result lemma-fallback keying for frequency/definitions is load-bearing
(Issues #19/#5 — see ``_phase2_filter``/``_phase4_lookup`` in
``orchestration/episode_processor.py``; editing either recipe means updating
the mirror here).
"""

from __future__ import annotations

import html
import logging
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from anki_miner.exceptions import SetupError
from anki_miner.languages.registry import config_language, get_profile
from anki_miner.languages.tagger_provider import get_tagger

# Generic Anki-search escaper (backslash/quote/``*``/``_``): note-type and deck
# names need the identical escaping (``Core_2k`` would otherwise glob-match).
from anki_miner.services._ankiconnect import escape_anki_search as _escape_anki_search
from anki_miner.services.anki_media_store import _extract_dict_media_srcs, _rewrite_dict_media_srcs
from anki_miner.services.anki_note_builder import (
    _HTML_TAG_RE,
    _RAW_HTML_FIELD_KEYS,
    _SOUND_REF_RE,
    _strip_for_dedup,
    defuse_cloze,
    field_mapping_error,
    field_target_collision_message,
    missing_note_type_message,
)
from anki_miner.services.backfill_audio import word_audio_candidates
from anki_miner.services.definition_service import collect_dictionary_css_entries
from anki_miner.services.dictionary.card_style_block import (
    _MINER_MARKUP_TOKENS,
    attach_card_style_block,
    is_legacy_markup,
    refresh_style_block,
)
from anki_miner.services.frequency.multi_frequency_service import FreqSources, harmonic_rank
from anki_miner.services.frequency.render import render_frequency_html
from anki_miner.services.morphology import extract_lemma
from anki_miner.services.pitch_accent.render import (
    render_pitch_graph_field,
    render_pitch_text_field,
)
from anki_miner.services.subtitle_parser import _differs_by_okurigana_only
from anki_miner.services.tagger import get_shared_tagger
from anki_miner.utils.logging_ext import log_summary
from anki_miner.utils.text_utils import (
    _format_furigana,
    front_reading,
    generate_reading,
    is_kana_only,
    katakana_to_hiragana,
)
from anki_miner.utils.timing import timed_phase

if TYPE_CHECKING:
    from anki_miner.config import AnkiMinerConfig
    from anki_miner.languages.profile import CardFieldSpec, CardRenderHook
    from anki_miner.services.anki_service import AnkiService

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

BACKFILL_TAG = "anki-miner::backfill"
_CHUNK = 500

# UI checkbox groups → config.anki_fields keys. The reading group is pure
# cross-fill (one field derived from the other, never generated from a
# tokenizer guess), so its checkbox requires BOTH keys mapped; every other
# group enables when at least one key is mapped. A language's own extra card
# fields are NOT here: they come from its profile's ``extra_card_fields``, one
# single-key group each (see ``hook_field_groups``).
FIELD_GROUPS: dict[str, tuple[str, ...]] = {
    "pitch": ("pitch_graph", "pitch_text"),
    "frequency": ("frequency", "frequency_sort"),
    "definition": ("definition",),
    "glossary": ("glossary",),
    "reading": ("expression_reading", "expression_furigana"),
    "word_audio": ("expression_audio",),
}
# The Styling option. Not a field group: it fills nothing. Ticked, the scan
# refreshes the embedded <style> block of these carrier fields
# (refresh_style_block) and leaves their text alone, whatever Overwrite says.
# The tab lists it among the field groups under this name, which is how
# ``backfill_field_groups`` persists it, and gates it on these keys.
STYLING_GROUP = "styling"
STYLING_CARRIER_KEYS: tuple[str, ...] = ("definition", "glossary")
_PITCH_KEYS = frozenset(FIELD_GROUPS["pitch"])
_FREQ_KEYS = frozenset(FIELD_GROUPS["frequency"])
# Keys whose stored value is a media reference rather than text. _is_empty
# mirrors Anki's HTML/media-stripped dedup key and therefore strips
# ``[sound:...]``, so for these keys it reports a fully-populated field as
# empty — see _is_fillable, which is the only place that difference matters.
_MEDIA_KEYS = frozenset(FIELD_GROUPS["word_audio"])
# v2.7.8-v2.11.0 wrote this into the sort field for a word no source ranked.
# READ-ONLY now: nothing writes it, and `_is_fillable` treats a stored one as
# empty so a normal fill-only scan can replace it with a real rank.
_LEGACY_FREQ_MISS_SENTINEL = "9999999"
_OLD_DISPLAY_CAP = 200
# _display: elements whose text is never shown, and the tags that start or end
# a block of their own (one separator each; empty pieces between them drop).
_INERT_ELEMENT_RE = re.compile(r"<(style|script)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_BLOCK_BOUNDARY_RE = re.compile(
    r"<(?:br|hr|/?(?:p|div|li|ul|ol|dl|dt|dd|table|tr|td|th|h[1-6]|blockquote|details|summary))\b[^>]*>",
    re.IGNORECASE,
)

# One `kanji[reading]` furigana group as _format_furigana renders it: a run
# without brackets/spaces, then its bracketed kana. Used by the inverse scan.
_FURIGANA_GROUP_RE = re.compile(r"([^\[\]\s]+)\[([^\[\]]+)\]")


def hook_field_groups(specs: Iterable[CardFieldSpec]) -> dict[str, tuple[str, ...]]:
    """One single-key group per extra card field a profile declares.

    The group name IS the logical field key: a hook field is one field, so the
    two never diverge the way pitch's and frequency's do. Derived from the
    specs, so a language's field reaches the tool by being declared and nothing
    here names it.
    """
    return {spec.key: (spec.key,) for spec in specs}


def selected_hook_field_keys(config: AnkiMinerConfig, field_keys: Iterable[str]) -> frozenset[str]:
    """The active profile's own card fields among ``field_keys``."""
    specs = get_profile(config_language(config)).extra_card_fields
    return frozenset(spec.key for spec in specs) & frozenset(field_keys)


def mapped_field_keys(config: AnkiMinerConfig, field_keys: Iterable[str]) -> frozenset[str]:
    """``field_keys`` minus the ones this note type maps to no field name.

    The one actionable-selection rule: the scan drops an unmapped key (there is
    no ``""`` field to write to), so the worker's staleness gate has to read the
    same set or a key that proposes nothing can still abort the run.
    """
    return frozenset(key for key in field_keys if config.anki_fields.get(key))


def reconciles_attested_readings(config: AnkiMinerConfig) -> bool:
    """Whether a scan reads the dictionary chain for the reading ladder's tier (c).

    The condition ``_scan_backfill_impl`` batches ``offline_term_readings`` on,
    minus the service it needs: true for a profile whose reading support
    reconciles (zh today), and then for EVERY chunk of the scan, whatever fields
    were ticked. The worker's staleness gate reads it for that reason — an
    audio-only zh run still keys its filenames off the dictionary's answer.
    """
    return getattr(get_profile(config_language(config)).reading, "reconcile", None) is not None


def definition_lookup_keys(config: AnkiMinerConfig, field_keys: Iterable[str]) -> frozenset[str]:
    """``field_keys`` widened by the definition a hook field rides on.

    A hook field rides the definition lookup: zh's measure word parses the
    ``CL:`` marker out of the fetched gloss, so ticking that group alone has to
    fetch one. Nothing is proposed for the definition field itself unless the
    user picked it — this widens the lookup, never the writes. The scan and the
    worker's staleness gate both read it, so a hook-only run cannot reach a
    stale dictionary chain without being told to reimport.
    """
    keys = frozenset(field_keys)
    return keys | {"definition"} if selected_hook_field_keys(config, keys) else keys


@dataclass(frozen=True)
class BackfillOptions:
    """User selections for one scan: resolved anki_fields keys + scope.

    ``styling`` is the Styling option: refresh the embedded ``<style>`` block of
    the mapped ``STYLING_CARRIER_KEYS`` fields. It adds no field key and ignores
    ``overwrite`` (it only ever replaces an existing block).
    """

    field_keys: frozenset[str]
    deck: str | None = None
    overwrite: bool = False
    styling: bool = False


@dataclass(frozen=True)
class FieldChange:
    """One proposed write: preview row (old_display) + the exact value to write."""

    field_key: str
    field_name: str
    old_display: str
    new_value: str
    #: Local file backing a media field, carried from scan to apply. The final
    #: ``[sound:...]`` value cannot be built at scan time: Anki media names are
    #: content-addressed and only confirmed by ``storeMediaFile``, so
    #: ``new_value`` holds the pre-upload name for the preview row and apply
    #: substitutes the confirmed one. None for every text field.
    media_path: Path | None = None
    #: The exact stored value this change was computed from (Styling changes).
    #: Apply writes it only while the field still holds exactly that value,
    #: whatever Overwrite says: a refreshed block on a field edited since the
    #: scan would undo the edit. None for every fill/overwrite change.
    expected: str | None = None


@dataclass(frozen=True)
class NotePlan:
    note_id: int
    expression: str
    changes: tuple[FieldChange, ...]


@dataclass(frozen=True)
class BackfillPlan:
    """Scan output: everything the preview shows and apply writes."""

    options: BackfillOptions
    notes: tuple[NotePlan, ...]
    scanned: int
    skipped_no_identity: int
    unavailable_fields: tuple[str, ...]
    # Exact mapped field used to capture ``NotePlan.expression``. Apply uses
    # this scan-time name for its compare-before-write identity check.
    expression_field: str
    config_version: int = 0
    # Overwrite-mode fields skipped because the freshly computed value was
    # byte-identical to the stored one. Lets the summary distinguish "already
    # up to date" from "lookups found nothing" on an empty plan.
    identical_skips: int = 0
    # Overwrite-mode pitch fields left alone because the only reading available
    # was a context-free tokenizer guess. Surfaced so an overwrite run that
    # deliberately protects existing pitch does not read as "nothing found".
    guessed_reading_skips: int = 0
    # Selected field NAMES the preflight found are not on the note type — a
    # stale Settings → Anki mapping. Their keys are dropped before the scan,
    # so without this the whole group silently proposes nothing and the summary
    # reads as "already have values".
    absent_fields: tuple[str, ...] = ()
    # Styling fields left alone because they still carry the definition layout
    # from before the clean glossary shape (is_legacy_markup): the current sheet
    # cannot style it, so only rebuilding the field (Definitions/Glossary with
    # Overwrite) updates them.
    legacy_markup_skips: int = 0

    @property
    def total_field_changes(self) -> int:
        return sum(len(note.changes) for note in self.notes)


@dataclass(frozen=True)
class BackfillResult:
    """Apply outcome with confirmed writes separated from failed writes.

    ``notes_updated``, ``fields_filled``, and ``tagged`` count only note IDs
    confirmed by AnkiConnect. ``failed`` counts attempted note updates that
    were not confirmed. ``skipped_stale`` remains a field-change count.
    ``media_failed`` counts media-backed field changes (word audio, or a
    definition/glossary carrying dictionary images) dropped because a file
    could not be put into Anki's collection — the field is left alone rather
    than pointed at media that is not there.
    """

    notes_updated: int
    fields_filled: int
    tagged: int
    skipped_stale: int
    failed: int = 0
    media_failed: int = 0


def _is_empty(value: str) -> bool:
    """True iff a note field is empty for fill-only-empty purposes.

    Markup counts as FILLED: a pitch-graph SVG has no text nodes, so a
    text-only test would misread an existing graph as empty and let the
    default fill mode silently overwrite it. Sound refs alone don't count as
    content (matching ``_strip_for_dedup``); a lone ``<br>`` does — documented
    tradeoff, overwrite mode covers such fields.
    """
    text = _SOUND_REF_RE.sub("", value or "")
    if _HTML_TAG_RE.search(text):
        return False
    return _strip_for_dedup(value or "") == ""


def _is_legacy_freq_sentinel(field_key: str, value: str) -> bool:
    """True for a stored v2.7.8-v2.11.0 ``9999999`` placeholder in the sort field.

    Scoped to the one field that ever held it — the digits alone mean nothing
    anywhere else, and ``frequency`` stores rendered HTML, never a bare rank.
    """
    return field_key == "frequency_sort" and (value or "").strip() == _LEGACY_FREQ_MISS_SENTINEL


def _is_fillable(field_key: str, value: str) -> bool:
    """True when fill-only-empty mode may write ``field_key`` over ``value``.

    Empty is fillable, plus one legacy case: cards mined by v2.7.8-v2.11.0 carry
    a literal 9999999 in the sort field for words no source ranked. It is a
    placeholder, not a rank, so fill mode replaces it once a source ranks the
    word — otherwise those cards would be stuck at 9999999 forever, since
    ``_is_empty`` reads it as real content. Scoped to the one field that ever
    held it: every other field keeps plain ``_is_empty`` semantics.

    Media keys invert that adjustment. For them the ``[sound:...]`` ref IS the
    content, but ``_is_empty`` strips refs, so a fully-voiced field reads as
    empty there and fill-only mode would re-fetch and rewrite every card that
    already has audio. Any surviving ref means filled; whitespace and
    markup-only keep ``_is_empty`` semantics, so the branch narrows the
    predicate without widening it.
    """
    if field_key in _MEDIA_KEYS:
        return _is_empty(value) and not _SOUND_REF_RE.search(value or "")
    if _is_empty(value):
        return True
    return _is_legacy_freq_sentinel(field_key, value)


def _display(value: str) -> str:
    """Stripped, capped preview text for a field value (display only).

    ``_strip_for_dedup`` is Anki's duplicate key, not a reader: it keeps the
    text inside the trailing ``<style>`` block every styled field carries, and
    it glues block elements together ("to put in orderto tidy up"). So the
    preview drops style/script contents, splits at block boundaries, and joins
    the non-empty pieces with "; ".
    """
    pieces = (_strip_for_dedup(piece) for piece in _BLOCK_BOUNDARY_RE.split(_INERT_ELEMENT_RE.sub("", value or "")))
    text = "; ".join(piece for piece in pieces if piece)
    if len(text) > _OLD_DISPLAY_CAP:
        return text[:_OLD_DISPLAY_CAP] + "…"
    return text


def _reading_from_furigana(value: str) -> str | None:
    """Recover a contiguous hiragana reading from Anki ``kanji[reading]`` furigana.

    Inverse of ``_format_furigana``: a left-to-right scan where each
    ``kanji[reading]`` group contributes its bracket content and standalone
    kana runs pass through; the Anki separator spaces (which bind a bracket to
    its own kanji run) are dropped. NOT a split-on-space —
    ``入[い]り 口[ぐち]`` must yield ``いりぐち``, not ``いぐち``. Bracket
    content is katakana-folded so the result keys hiragana-folded lookups.
    Returns ``None`` for malformed input (unbalanced brackets, empty) and for
    anything that leaves non-kana behind — Yomitan's ``{furigana}`` HTML ruby
    (``<ruby>食<rt>た</rt></ruby>べる`` would read 食たべる) or bare kanji.
    """
    text = _HTML_TAG_RE.sub("", html.unescape(value or "")).strip()
    if not text:
        return None
    if text.count("[") != text.count("]"):
        return None
    out: list[str] = []
    pos = 0
    for match in _FURIGANA_GROUP_RE.finditer(text):
        plain = text[pos : match.start()]
        if "[" in plain or "]" in plain:
            return None
        out.append(plain.replace(" ", ""))
        out.append(match.group(2))
        pos = match.end()
    tail = text[pos:]
    if "[" in tail or "]" in tail:
        return None
    out.append(tail.replace(" ", ""))
    reading = katakana_to_hiragana("".join(out))
    return reading if is_kana_only(reading) else None


def _chunks(items: Sequence[_T], size: int) -> Iterator[Sequence[_T]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _field_value(fields: dict, name: str | None) -> str | None:
    """Defensive field read: None when absent/malformed."""
    if not name:
        return None
    entry = fields.get(name)
    if not isinstance(entry, dict):
        return None
    return entry.get("value", "") or ""


@dataclass(frozen=True)
class _NoteContext:
    """Per-note working set resolved before field computation."""

    note_id: int
    fields: dict
    mined_form: str
    reading: str  # hiragana; may be a tokenizer guess (see reading_guessed)
    reading_source: str  # "field" | "furigana" | "tokenizer"
    #: The tokenizer tier answered and no profile reconciled it — a context-free
    #: guess, good enough to key a lookup and never good enough to write.
    reading_guessed: bool
    lemma: str
    reading_failed: bool
    lemma_failed: bool


@dataclass(frozen=True)
class _AudioWord:
    """Word-like view of a note context for ``AudioDefaults.candidates``.

    The profile ladders read a mined word's ``mined_form`` and
    ``expression_reading``; a ``_NoteContext`` recovers the same identity but
    spells the reading ``reading``. Carries exactly the three values
    ``_resolve_context`` produced — no ``lemma_reading``, because deriving one
    is the Japanese ladder's own tagger work.
    """

    mined_form: str
    expression_reading: str
    lemma: str


@dataclass(frozen=True)
class _HookWord:
    """Word-like view of a note for the profile's card render hooks.

    Carries the four things a finished card still proves — the card front, the
    definition the scan just looked up, the reading the note carries or the
    profile derived (blank where ``_resolve_context`` could only guess one), and
    the sentence the note was mined from — under the names
    ``EpisodeProcessor._apply_render_hooks`` gives them, so the hooks run
    unchanged. A hook that reads a parse-time attribute instead (``pos``,
    ``morph``: the token's own tags, which no note records) finds none and
    renders nothing, and the empty-proposal rule drops it.
    """

    mined_form: str
    definition_html: str
    expression_reading: str
    sentence: str


def scan_backfill(
    anki_service: AnkiService,
    config: AnkiMinerConfig,
    services: Any,
    options: BackfillOptions,
    *,
    expression_audio_fetcher: Any = None,
    progress: Callable[[int, int], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> BackfillPlan:
    """Compute every proposed backfill value for the preview table.

    ``services`` is the ``Services`` bundle from ``create_services(config)``;
    only ``definition_service`` / ``pitch_accent_service`` /
    ``frequency_service`` are read. Read-only: nothing is written to Anki.
    """
    log_summary(
        logger,
        "Backfill scan start",
        note_type=config.anki_note_type,
        fields=len(options.field_keys),
        overwrite=options.overwrite,
        styling=options.styling,
        deck=options.deck,
    )
    with timed_phase("backfill-scan", logger):
        return _scan_backfill_impl(
            anki_service,
            config,
            services,
            options,
            expression_audio_fetcher=expression_audio_fetcher,
            progress=progress,
            is_cancelled=is_cancelled,
        )


def _scan_backfill_impl(
    anki_service: AnkiService,
    config: AnkiMinerConfig,
    services: Any,
    options: BackfillOptions,
    *,
    expression_audio_fetcher: Any = None,
    progress: Callable[[int, int], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> BackfillPlan:
    anki_fields = config.anki_fields
    word_field = anki_fields.get("word")
    if not word_field:
        raise ValueError("Expression field not mapped (anki_fields['word'])")

    # Only mapped keys are actionable; an unmapped selected key is dropped
    # (never write to a "" field name).
    selected = set(mapped_field_keys(config, options.field_keys))

    # Availability gating: `service is not None and is_available()` — the UI
    # enables checkboxes on field-mapping alone, so a mapped-but-service-None
    # state legitimately reaches the scan (mirrors episode_processor gates).
    unavailable: list[str] = []
    pitch_service = services.pitch_accent_service
    if selected & _PITCH_KEYS and not (pitch_service is not None and pitch_service.is_available()):
        unavailable.extend(sorted(selected & _PITCH_KEYS))
        selected -= _PITCH_KEYS
    frequency_service = services.frequency_service
    if selected & _FREQ_KEYS and not (frequency_service is not None and frequency_service.is_available()):
        unavailable.extend(sorted(selected & _FREQ_KEYS))
        selected -= _FREQ_KEYS
    definition_service = services.definition_service
    # Word audio has no is_available(): the chain is legal-but-empty when every
    # entry is disabled, so "did the caller build one" is the whole test. It is
    # an explicit parameter rather than a bundle attribute because the caller
    # owns its lifetime (it holds a live HTTP session and must be closed).
    if selected & _MEDIA_KEYS and expression_audio_fetcher is None:
        unavailable.extend(sorted(selected & _MEDIA_KEYS))
        selected -= _MEDIA_KEYS

    # The Styling option's carrier fields: preflighted like any selected field
    # (a stale mapping is reported, not silently skipped), never looked up.
    styling_keys = set(mapped_field_keys(config, STYLING_CARRIER_KEYS)) if options.styling else set()

    absent_fields = _preflight(anki_service, config, selected | styling_keys, word_field)
    selected -= {key for key in selected if anki_fields[key] in absent_fields}
    styling_keys -= {key for key in styling_keys if anki_fields[key] in absent_fields}

    query = f'note:"{_escape_anki_search(config.anki_note_type)}"'
    if options.deck:
        query += f' deck:"{_escape_anki_search(options.deck)}"'
    note_ids = anki_service.find_notes(query)

    # get_shared_tagger stays a module attribute: the pre-existing tests patch
    # THIS name, so the ja branch must keep calling it here. config_language,
    # never the raw field — a whitelisted code with no registered profile yet
    # (ko) would otherwise reach get_tagger's ValueError and kill the scan.
    # Only the field groups need a tagger (reading/lemma identity); Styling
    # alone reads nothing but the stored fields, so it never loads an engine.
    language = config_language(config)
    tagger = (get_shared_tagger() if language == "ja" else get_tagger(language)) if selected else None
    # The word-audio ladder, resolved once per scan like the tagger (mining's
    # 1B.9 shape: service_factory hands the same callable to
    # ChainedExpressionAudioFetcher). None is Japanese and keeps
    # backfill_audio.word_audio_candidates.
    profile = get_profile(language)
    audio_candidates = profile.audio.candidates
    # Tier (c) of the reading ladder, and whether it needs the dictionary.
    reading_support = profile.reading
    wants_attested_readings = definition_service is not None and reconciles_attested_readings(config)
    # S21: mining's rtl block rule, so backfilled bytes equal fresh-mine bytes.
    style_direction = profile.content_style.direction
    # The language's own card fields, filled by the same hooks mining runs.
    # Empty for Japanese, whose fields are all rendered inline in _phase5_create.
    hook_keys = selected_hook_field_keys(config, selected)
    # A mined hook value reaches the card through build_note, which inserts a
    # raw_html field verbatim and html.escape()s every other one. A backfilled
    # value goes straight into the note, so that pass has to happen here or the
    # two spellings of the same field diverge on the first ``&`` a gloss carries.
    raw_hook_keys = frozenset(_RAW_HTML_FIELD_KEYS) | {spec.key for spec in profile.extra_card_fields if spec.raw_html}

    # Style-block inputs, collected once per scan (registry/SQLite I/O).
    # Every proposed miner field gets its OWN trailing block — per-field
    # self-containment, matching EpisodeProcessor._phase5_create (the old
    # single-carrier "card-wide <style>" model broke JS note types that
    # render fields in isolation).
    want_styling = bool(selected & {"definition", "glossary"}) or bool(hook_keys) or bool(styling_keys)
    dict_css_entries = collect_dictionary_css_entries(config) if want_styling else []

    scanned = skipped_no_identity = identical_skips = 0
    guessed_reading_skips = legacy_markup_skips = 0
    tagger_failures = TaggerFailures()
    note_plans: list[NotePlan] = []

    for chunk in _chunks(note_ids, _CHUNK):
        if is_cancelled and is_cancelled():
            break

        identities: list[tuple[int, dict, str]] = []
        for info in anki_service.notes_info(list(chunk)):
            note_id = info.get("noteId")
            fields = info.get("fields")
            if not isinstance(note_id, int) or not isinstance(fields, dict):
                scanned += 1
                continue  # deleted ({}) / malformed
            scanned += 1
            raw_word = _field_value(fields, word_field)
            mined_form = _strip_for_dedup(raw_word) if raw_word is not None else ""
            if not mined_form:
                skipped_no_identity += 1
                continue
            identities.append((note_id, fields, mined_form))

        # Identity resolution and lookups serve the field groups only; a
        # Styling-only scan skips both, so a whole-collection styling refresh
        # stays seconds, not a tokenizer run per note. The same goes for a note
        # whose picked fields are all filled: nothing would be written to it.
        note_keys = [_writable_keys(fields, anki_fields, selected, options) for _id, fields, _f in identities]
        contexts: list[_NoteContext | None] = [None] * len(identities)
        definitions: list[str | None] = []
        glossaries: list[str | None] = []
        frequencies: list[FreqSources] = []
        if any(note_keys):
            # The chunk's attested readings as one batch, the prefetch-then-emit
            # shape mining uses — only for a profile whose reading tier asks for
            # them, so no other language pays for the call.
            attested_readings: dict[str, list[str]] = {}
            if wants_attested_readings:
                attested_readings = definition_service.offline_term_readings(
                    [form for (_id, _f, form), keys in zip(identities, note_keys, strict=True) if keys]
                )

            for idx, (note_id, fields, mined_form) in enumerate(identities):
                if not note_keys[idx]:
                    continue
                contexts[idx] = _resolve_context(
                    note_id,
                    fields,
                    mined_form,
                    anki_fields,
                    tagger,
                    tagger_failures,
                    reading_support=reading_support,
                    attested=tuple(attested_readings.get(mined_form) or ()),
                )

            definitions, glossaries = _chunk_definition_lookups(
                definition_service,
                contexts,
                [definition_lookup_keys(config, keys) for keys in note_keys],
                stacked_definition=profile.stacked_definition,
                is_cancelled=is_cancelled,
            )
            if selected & _FREQ_KEYS:
                frequencies = _chunk_frequency_lookups(
                    frequency_service,
                    [ctx if keys & _FREQ_KEYS else None for ctx, keys in zip(contexts, note_keys, strict=True)],
                )

        # Progress and cancellation are per NOTE, not per chunk. Every other
        # proposal is a local lookup, so a chunk-boundary tick was invisible;
        # word audio is a network round trip per note, which turns a 500-note
        # chunk into minutes of frozen bar and a Cancel that does nothing until
        # the chunk ends.
        base = scanned - len(identities)
        cancelled = False
        for idx, (note_id, fields, mined_form) in enumerate(identities):
            if is_cancelled and is_cancelled():
                cancelled = True
                break
            changes: list[FieldChange] = []
            settled: frozenset[str] = frozenset()
            ctx = contexts[idx]
            if ctx is not None:
                changes, note_identicals, note_guessed, settled = _compute_note_changes(
                    ctx,
                    config,
                    note_keys[idx],
                    options,
                    pitch_service=pitch_service,
                    frequency_sources=frequencies[idx] if frequencies else [],
                    definition=definitions[idx],
                    glossary=glossaries[idx],
                    dict_css_entries=dict_css_entries,
                    expression_audio_fetcher=expression_audio_fetcher,
                    tagger=tagger,
                    audio_candidates=audio_candidates,
                    style_direction=style_direction,
                    render_hooks=profile.render_hooks,
                    hook_keys=hook_keys & note_keys[idx],
                    raw_hook_keys=raw_hook_keys,
                    is_cancelled=is_cancelled,
                )
                identical_skips += note_identicals
                guessed_reading_skips += note_guessed
            if styling_keys:
                # A carrier the field-group pass already wrote (or found
                # identical) carries a fresh block; styling it again would
                # write it twice or count it twice.
                style_changes, style_identicals, style_legacy = _styling_changes(
                    fields,
                    anki_fields,
                    styling_keys - settled,
                    dict_css_entries,
                    direction=style_direction,
                )
                changes = [*changes, *style_changes]
                identical_skips += style_identicals
                legacy_markup_skips += style_legacy
            if changes:
                note_plans.append(NotePlan(note_id, mined_form, tuple(changes)))
            if progress:
                progress(base + idx + 1, len(note_ids))

        if cancelled:
            break

    log_tagger_failures(logger, tagger_failures)

    plan = BackfillPlan(
        options=options,
        notes=tuple(note_plans),
        scanned=scanned,
        skipped_no_identity=skipped_no_identity,
        unavailable_fields=tuple(unavailable),
        expression_field=word_field,
        config_version=config.config_version,
        identical_skips=identical_skips,
        guessed_reading_skips=guessed_reading_skips,
        absent_fields=absent_fields,
        legacy_markup_skips=legacy_markup_skips,
    )
    # The one line that tells a bug report which no-op this was: query matched
    # nothing, notes matched but every target was filled, or the mapping is
    # stale. Without it a scan that proposes nothing leaves no trace at all in
    # anki_miner.log, and every failure mode reads the same to a maintainer.
    log_summary(
        logger,
        "Backfill scan",
        query=query,
        matched=len(note_ids),
        scanned=scanned,
        notes=len(plan.notes),
        fields=plan.total_field_changes,
        word_audio=sum(1 for note in plan.notes for change in note.changes if change.media_path is not None),
        overwrite=options.overwrite,
        styling=options.styling,
        absent=absent_fields,
        unavailable=unavailable,
        skipped_no_identity=skipped_no_identity,
        identical=identical_skips,
        guessed_reading=guessed_reading_skips,
        legacy=legacy_markup_skips,
        reading_failures=tagger_failures.counts["reading"],
        lemma_failures=tagger_failures.counts["lemma"],
    )
    return plan


def _preflight(
    anki_service: AnkiService,
    config: AnkiMinerConfig,
    selected: set[str],
    word_field: str,
) -> tuple[str, ...]:
    """Check the note type and the selected field names before scanning.

    Deliberately NOT ``AnkiService.verify_card_target`` — that validates every
    configured field including the card-type marker field, so unrelated mapping
    drift would hard-fail a backfill that never touches those fields. Mapping
    collisions and the checks needed to identify notes are fatal; unrelated
    absent selected fields are reported:

    - Word or selected targets mapped more than once → ``SetupError``;
    - note type absent from the collection → ``SetupError``;
    - the Expression field absent from the note type → ``SetupError``, since no
      note can then carry the identity every lookup and the apply-time
      staleness recheck key on;
    - any other selected field absent → returned by name, its key dropped by
      the caller. The remaining groups still run.

    At most two AnkiConnect calls per scan, both before the note loop.
    """
    anki_fields = config.anki_fields
    targets = [word_field, *(anki_fields[key] for key in selected if anki_fields[key])]
    collision_error = field_target_collision_message(config.anki_note_type, targets)
    if collision_error:
        raise SetupError(collision_error)

    note_types = anki_service.note_type_names()
    if config.anki_note_type not in note_types:
        logger.warning(
            "Backfill preflight failed: note_type=%s available=%d",
            config.anki_note_type,
            len(note_types),
        )
        raise SetupError(missing_note_type_message(config.anki_note_type, note_types))

    ordered_actual = anki_service.ordered_note_type_field_names(config.anki_note_type)
    actual = set(ordered_actual)
    mapping_error = field_mapping_error(config.anki_note_type, ordered_actual, {word_field})
    if mapping_error:
        logger.warning(
            "Backfill preflight failed: note_type=%s field=%s fields=%d",
            config.anki_note_type,
            word_field,
            len(actual),
        )
        raise SetupError(mapping_error)

    return tuple(sorted({anki_fields[key] for key in selected if anki_fields[key] not in actual}))


#: How many distinct card fronts one ``Tagger failures:`` receipt names.
TAGGER_FAILURE_SAMPLE = 5


class TaggerFailures:
    """Accumulate tokenizer failures over one scan for a single receipt.

    An environmentally broken tagger (a missing MeCab dictionary, a language
    pack whose engine never loaded) fails on EVERY note, so a per-note record
    would write one line per row and bury the run that produced it. What
    actually separates "the tagger is gone" from "these four words are odd" is
    the count, the first exception, and a handful of the words it choked on --
    and those fit on one line. Shared with ``deck_filter``, whose scan runs the
    same two tagger calls over a premade deck.
    """

    __slots__ = ("counts", "first_exc", "sample_words")

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self.first_exc: str = ""
        self.sample_words: list[str] = []

    def record(self, kind: str, word: str, exc: BaseException) -> None:
        """Account one failure of *kind* (``"reading"`` / ``"lemma"``) on *word*."""
        self.counts[kind] += 1
        if not self.first_exc:
            # Type AND message: "RuntimeError" alone cannot name the dictionary
            # path or the symbol the engine could not find.
            self.first_exc = f"{type(exc).__name__}: {exc}"
        if word and word not in self.sample_words and len(self.sample_words) < TAGGER_FAILURE_SAMPLE:
            self.sample_words.append(word)

    def __bool__(self) -> bool:
        return bool(self.counts)


def log_tagger_failures(log: logging.Logger, failures: TaggerFailures) -> None:
    """Emit the one ``Tagger failures:`` receipt a finished scan owes.

    Silent when nothing failed. WARNING because both failures change what
    reaches the card: no reading, and a lemma that stays the surface form.
    """
    if not failures:
        return
    log_summary(
        log,
        "Tagger failures",
        level=logging.WARNING,
        reading=failures.counts["reading"],
        lemma=failures.counts["lemma"],
        first_exc=failures.first_exc,
        sample_words=failures.sample_words,
    )


def _resolve_context(
    note_id: int,
    fields: dict,
    mined_form: str,
    anki_fields: Mapping[str, str],
    tagger: Any,
    failures: TaggerFailures | None = None,
    *,
    reading_support: Any = None,
    attested: Sequence[str] = (),
) -> _NoteContext:
    """Recover the (reading, lemma) identity the lookup recipes key on.

    Reading ladder: (a) the stored expression_reading field; (b) parsed from
    the ExpressionFurigana brackets; (c) a context-free tokenizer reading —
    LOOKUP-ONLY, never persisted to the card (a homograph guess must not
    become durable data).

    ``reading_support`` is the active profile's, and ``attested`` that front's
    dictionary readings; both only reach tier (c), and ``attested`` only for a
    profile whose support reconciles. A reconciled tier (c) is the reading the
    mine itself would write, so it is the one the ``reading_guessed`` flag clears.
    """
    reading = ""
    reading_source = "tokenizer"
    reading_failed = False
    reading_guessed = False
    stored = _field_value(fields, anki_fields.get("expression_reading"))
    if stored and not _is_empty(stored):
        reading = katakana_to_hiragana(_strip_for_dedup(stored))
        reading_source = "field"
    else:
        furigana = _field_value(fields, anki_fields.get("expression_furigana"))
        if furigana and not _is_empty(furigana):
            parsed = _reading_from_furigana(furigana)
            if parsed:
                reading = parsed
                reading_source = "furigana"
    if not reading:
        # A support that reconciles derives the front's reading itself, settled
        # against the dictionary's attestation: the reading the mine writes, so
        # the expression-audio filename and the Pinyin field key where the
        # mine's did. Gated on the capability, NOT on "the profile has reading
        # support": this tier reads ONE token, and ja has a support that would
        # answer a multi-token front (気がする) with its FIRST token's reading.
        # A front the tagger does not read as one token is not a mined form
        # anyway. The fallback reads every token through the profile's support
        # (front_reading: ja kana, so 気がする stays きがする; zh pinyin; yue
        # jyutping), or through generate_reading for a profile with none. Either
        # is a context-free guess with no attestation behind it, so it is
        # flagged one and may key a lookup and nothing more.
        reconcile = getattr(reading_support, "reconcile", None)
        try:
            front_tokens = list(tagger(mined_form)) if reconcile is not None else []
            if reconcile is not None and len(front_tokens) == 1:
                reading = reconcile(mined_form, reading_support.word_reading(front_tokens[0]), attested)
            else:
                if reading_support is not None:
                    reading = front_reading(mined_form, tagger, reading_support)
                else:
                    reading = katakana_to_hiragana(generate_reading(mined_form, tagger))
                reading_guessed = True
        except Exception as exc:  # noqa: BLE001 - bucket A: counted, reported once at scan end
            reading = ""
            reading_failed = True
            if failures is not None:
                failures.record("reading", mined_form, exc)
        reading_source = "tokenizer"

    lemma = mined_form
    lemma_failed = False
    try:
        tokens = list(tagger(mined_form))
        # A bare front the tagger reads as a symbol (せい alone is セイ, 記号; in
        # its sentence it is 所為) was not recognised as a word, so that lemma
        # names no entry and would scope the lookup to a stranger (セイ "say").
        if len(tokens) == 1 and getattr(getattr(tokens[0], "feature", None), "pos1", None) != "記号":
            lemma = extract_lemma(tokens[0]) or mined_form
    except Exception as exc:  # noqa: BLE001 - bucket A: counted, reported once at scan end
        lemma_failed = True
        if failures is not None:
            failures.record("lemma", mined_form, exc)

    return _NoteContext(
        note_id,
        fields,
        mined_form,
        reading,
        reading_source,
        reading_guessed,
        lemma,
        reading_failed,
        lemma_failed,
    )


def _writable_keys(
    fields: dict,
    anki_fields: Mapping[str, str],
    selected: set[str],
    options: BackfillOptions,
) -> frozenset[str]:
    """The ``selected`` keys this scan may write on one note: in fill-empty mode, only the fillable ones.

    Overwrite keeps them all; :func:`_compute_note_changes` counts what it skips there.
    """
    if options.overwrite:
        return frozenset(selected)
    return frozenset(
        key
        for key in selected
        if (current := _field_value(fields, anki_fields.get(key))) is not None and _is_fillable(key, current)
    )


def _chunk_definition_lookups(
    definition_service: Any,
    contexts: Sequence[_NoteContext | None],
    lookups: Sequence[Collection[str]],
    *,
    stacked_definition: bool,
    is_cancelled: Callable[[], bool] | None = None,
) -> tuple[list[str | None], list[str | None]]:
    """Batch the chunk's definition/glossary lookups (the _phase4_lookup recipe).

    Both lookups carry the same mined_form → (lemma, None) fallback context,
    so a front the profile's miss ladder resolves gets a Glossary as well as a
    Definition. ``stacked_definition`` is the active profile's: a stacking
    profile (yue) fills the Definition the way the Glossary is built, every
    enabled dictionary's hit in chain order, and its Glossary reuses that
    Definition instead of walking the chain a second time.

    Unlike phase 4, no ``pos_context`` rides along: a note carries no token
    part of speech, only the rendered Pos label.

    ``lookups`` is, per context, which of the two to run: the note's writable
    keys plus the definition when a render hook needs a gloss to read — a lookup
    is not a write, and the caller still gates the proposal on the user's
    selection. A note with nothing to write has no context.
    """
    definitions: list[str | None] = [None] * len(contexts)
    glossaries: list[str | None] = [None] * len(contexts)
    if definition_service is None:
        return definitions, glossaries

    fallback_context: dict[str, tuple[str, str | None]] = {}
    lemma_context: dict[str, str] = {}
    for ctx in contexts:
        if ctx is None:
            continue
        fallback_context.setdefault(ctx.mined_form, (ctx.lemma, None))
        # Phase 4's Rule A′ scope: a kana front's lemma keeps its own word's rows
        # (とこ → 所) instead of the highest-scored homograph's (床). As there,
        # passed only when some front has one.
        if ctx.lemma and ctx.lemma != ctx.mined_form:
            lemma_context.setdefault(ctx.mined_form, ctx.lemma)
    token_kwargs: dict[str, dict[str, str]] = {"lemma_context": lemma_context} if lemma_context else {}

    def run(lookup_batch: Any, key: str, results: list[str | None], skip: Collection[int] = ()) -> list[int]:
        wanted = [
            (idx, (ctx.mined_form, ctx.reading or None))
            for idx, ctx in enumerate(contexts)
            if ctx is not None and key in lookups[idx] and idx not in skip
        ]
        if not wanted or (is_cancelled and is_cancelled()):
            return []
        found = lookup_batch(
            [pair for _idx, pair in wanted], None, fallback_context, is_cancelled=is_cancelled, **token_kwargs
        )
        for (idx, _pair), value in zip(wanted, found, strict=True):
            results[idx] = value
        return [idx for idx, _pair in wanted]

    glossaries_batch = definition_service.get_glossaries_batch
    definitions_batch = glossaries_batch if stacked_definition else definition_service.get_definitions_batch
    done = run(definitions_batch, "definition", definitions)
    reused = frozenset(done) if stacked_definition else frozenset()
    for idx in reused:
        glossaries[idx] = definitions[idx]
    run(glossaries_batch, "glossary", glossaries, skip=reused)

    return definitions, glossaries


def _compute_note_changes(
    ctx: _NoteContext,
    config: AnkiMinerConfig,
    selected: frozenset[str],
    options: BackfillOptions,
    *,
    pitch_service: Any,
    frequency_sources: FreqSources,
    definition: str | None,
    glossary: str | None,
    dict_css_entries: list[tuple[str, str, str]],
    expression_audio_fetcher: Any = None,
    tagger: Any = None,
    audio_candidates: Callable[[Any], list[tuple[str, str]]] | None = None,
    style_direction: str = "ltr",
    render_hooks: tuple[CardRenderHook, ...] = (),
    hook_keys: frozenset[str] = frozenset(),
    raw_hook_keys: frozenset[str] = frozenset(),
    is_cancelled: Callable[[], bool] | None = None,
) -> tuple[list[FieldChange], int, int, frozenset[str]]:
    """Emit FieldChanges for one note under the fill/overwrite policy.

    Returns ``(changes, identical_skips, guessed_reading_skips, settled)`` — the
    second element counts overwrite-mode fields skipped because the proposal
    matched the stored value byte-for-byte, the third those skipped because the
    pitch render would have come off a guessed reading (see the loop below),
    and ``settled`` is every key this pass wrote or found identical, which the
    Styling pass leaves alone.
    """
    anki_fields = config.anki_fields
    proposals: dict[str, str] = {}
    media_paths: dict[str, Path] = {}

    if selected & _PITCH_KEYS:
        proposals.update(_pitch_proposals(ctx, config, selected, pitch_service))

    if selected & _FREQ_KEYS:
        proposals.update(_frequency_proposals(selected, frequency_sources))

    if "definition" in selected and definition:
        proposals["definition"] = definition
    if "glossary" in selected and glossary:
        proposals["glossary"] = glossary

    # Reading group: pure cross-fill. expression_reading only from a
    # furigana-recovered reading; expression_furigana only from a stored
    # reading field. Tokenizer readings are never persisted.
    if "expression_reading" in selected and ctx.reading_source == "furigana":
        proposals["expression_reading"] = html.escape(ctx.reading)
    if "expression_furigana" in selected and ctx.reading_source == "field":
        proposals["expression_furigana"] = html.escape(_format_furigana(ctx.mined_form, ctx.reading))

    # Style block: every freshly-proposed miner field carries its OWN trailing
    # block, its base picked against that field alone and with its dict CSS
    # filtered to the dictionaries present in it — byte-identical to what
    # mining would write (attach_card_style_block enforces the trailing /
    # never-leading placement and no-ops on markup-less proposals). No
    # cross-field gate: the other field's styling is irrelevant to this one on
    # field-isolating note types, and a divergent block here would make the
    # Styling refresh churn backfilled cards forever.
    for key in ("definition", "glossary"):
        if key in proposals:
            proposals[key] = attach_card_style_block(
                proposals[key], dict_css_entries=dict_css_entries, direction=style_direction
            )

    # The language's own card fields, rendered by the profile's hooks — after
    # the style-block loop, because mining runs them on the card definition
    # (_phase5_create passes `card_definition`, block and all), and a hook that
    # parses the gloss has to see the same bytes here. Then build_note's own
    # escaping pass, since nothing downstream of a backfill applies it.
    # setdefault, not update: the pipeline's own value wins a collision, as it
    # does in mining.
    if hook_keys:
        card_definition = proposals.get("definition")
        if card_definition is None:
            # The definition field is not being filled this run, so build what
            # it WOULD have carried: mining attaches the block whenever that
            # field is mapped, whatever else the run is writing.
            card_definition = definition or ""
            if card_definition and anki_fields.get("definition"):
                card_definition = attach_card_style_block(
                    card_definition, dict_css_entries=dict_css_entries, direction=style_direction
                )
        rendered = _hook_proposals(ctx, config, hook_keys, render_hooks, card_definition, anki_fields)
        for key, value in rendered.items():
            proposals.setdefault(key, value if key in raw_hook_keys else html.escape(value))

    # Word audio, after the style-block loop (it carries no markup to stamp).
    # Fillability is checked HERE, before the fetch, rather than left to the
    # policy loop below: this is the only proposal that costs a network round
    # trip, so a card that already has audio must not pay for one in fill-only
    # mode. The policy loop still re-checks, so the gate is not load-bearing
    # for correctness — only for cost.
    if "expression_audio" in selected and expression_audio_fetcher is not None:
        audio_field = anki_fields.get("expression_audio")
        current_audio = _field_value(ctx.fields, audio_field) if audio_field else None
        if current_audio is not None and (options.overwrite or _is_fillable("expression_audio", current_audio)):
            audio_path = _audio_proposal(
                ctx,
                expression_audio_fetcher,
                tagger,
                is_cancelled,
                audio_candidates=audio_candidates,
            )
            if audio_path is not None:
                proposals["expression_audio"] = f"[sound:{audio_path.name}]"
                media_paths["expression_audio"] = audio_path

    # build_note's cloze pass, last as in mining (it runs on every field after
    # the style block and the hooks), so a dictionary's cloze markup lands
    # unwrapped here too and a mined card compares identical.
    proposals = {key: defuse_cloze(value) for key, value in proposals.items()}

    changes: list[FieldChange] = []
    settled: set[str] = set()
    identical_skips = 0
    guessed_reading_skips = 0
    for key in sorted(proposals):
        new_value = proposals[key]
        if not new_value:
            continue
        field_name = anki_fields.get(key)
        if not field_name:
            continue
        current = _field_value(ctx.fields, field_name)
        if current is None:
            continue  # field absent on this note-type instance
        if options.overwrite:
            if key in _PITCH_KEYS and ctx.reading_source == "tokenizer" and not _is_empty(current):
                # Pitch markup lays the accent position over THIS reading's
                # morae, so the reading decides the output even when the
                # position lookup is right. A tokenizer reading is a
                # context-free homograph guess (generate_reading("弾く") is ひく
                # where mining, with the sentence, read はじく) — which is why
                # _resolve_context calls it lookup-only, never persisted.
                # Overwriting a populated pitch field from one persists it, and
                # would silently replace a correct card with a wrong-homograph
                # one. Fill mode is unaffected: it only writes empty fields, so
                # a guess there still beats nothing.
                guessed_reading_skips += 1
                continue
            if new_value == current:
                identical_skips += 1
                settled.add(key)
                continue
        elif not _is_fillable(key, current):
            continue
        changes.append(FieldChange(key, field_name, _display(current), new_value, media_paths.get(key)))
        settled.add(key)

    # Erase a legacy 9999999 the lookup could not replace. Every other write
    # here is a value the code computed, so a word no source ranks proposes
    # nothing and the stored placeholder survives — in BOTH modes, since
    # _is_fillable only decides whether a write is *permitted*, never that one
    # happens. That left the sentinel unreachable: ranked words got a real rank,
    # unranked ones kept 9999999 forever. The empty new_value is a real write,
    # not a no-op to be filtered out (apply_backfill relies on that).
    #
    # Deliberately narrow. A genuine rank on a now-unranked word is left alone,
    # and so is the display field — Backfill does not wipe values the user has
    # just because the current chain no longer produces them. The scan's
    # is_available() gate above means an unloaded chain never reaches here.
    if "frequency_sort" in selected and "frequency_sort" not in proposals:
        sort_field = anki_fields.get("frequency_sort")
        current = _field_value(ctx.fields, sort_field) if sort_field else None
        if sort_field and current is not None and _is_legacy_freq_sentinel("frequency_sort", current):
            changes.append(FieldChange("frequency_sort", sort_field, _display(current), ""))

    return changes, identical_skips, guessed_reading_skips, frozenset(settled)


def _styling_changes(
    fields: dict,
    anki_fields: Mapping[str, str],
    keys: Iterable[str],
    dict_css_entries: list[tuple[str, str, str]],
    *,
    direction: str,
) -> tuple[list[FieldChange], int, int]:
    """The Styling option for one note: refresh each carrier field's block.

    Returns ``(changes, identical_skips, legacy_markup_skips)``. A field without
    miner markup (empty, hand-written, a genuine Yomitan export) is not ours to
    style and is skipped silently; one with the pre-clean-glossary layout is
    counted and left alone (``is_legacy_markup``); a malformed ``<style>``
    structure is left alone. Each change carries its stored value as
    ``expected`` so apply writes it only over exactly that value. Overwrite
    plays no part: there is nothing to fill, only a block to refresh.
    """
    changes: list[FieldChange] = []
    identical_skips = legacy_markup_skips = 0
    for key in sorted(keys):
        field_name = anki_fields.get(key)
        if not field_name:
            continue
        current = _field_value(fields, field_name)
        if not current or any(token not in current for token in _MINER_MARKUP_TOKENS):
            continue
        if is_legacy_markup(current):
            legacy_markup_skips += 1
            continue
        refreshed = refresh_style_block(current, dict_css_entries, direction=direction)
        if refreshed is None:
            continue
        if refreshed == current:
            identical_skips += 1
            continue
        changes.append(FieldChange(key, field_name, _display(current), refreshed, expected=current))
    return changes, identical_skips, legacy_markup_skips


def _pitch_proposals(
    ctx: _NoteContext,
    config: AnkiMinerConfig,
    selected: frozenset[str],
    pitch_service: Any,
) -> dict[str, str]:
    """Pitch graph/text values on mining's identity ladder (EpisodeProcessor._phase4).

    Keyed on mined_form + the stored reading first, then the UniDic lemma only
    when it differs by okurigana over the same kanji. A different-kanji lemma
    can name another word (呪言/じゅごん → 言祝ぎ/ことほぎ), so it never answers.
    """
    if not ctx.reading:
        return {}
    position: str | None
    key_used = ctx.mined_form
    position, _category = pitch_service.lookup_detailed(ctx.mined_form, ctx.reading, None, config.pitch_category_format)
    if (
        not position
        and ctx.lemma
        and ctx.lemma != ctx.mined_form
        and _differs_by_okurigana_only(ctx.mined_form, ctx.lemma)
    ):
        key_used = ctx.lemma
        position, _category = pitch_service.lookup_detailed(ctx.lemma, ctx.reading, None, config.pitch_category_format)
    if not position:
        return {}

    proposals: dict[str, str] = {}
    entry = pitch_service.lookup_entry(key_used, ctx.reading)
    nasal = entry.nasal if entry else ()
    devoice = entry.devoice if entry else ()
    if "pitch_graph" in selected:
        graph_html = render_pitch_graph_field(position, ctx.reading)
        if graph_html:
            proposals["pitch_graph"] = graph_html
    if "pitch_text" in selected:
        text_html = render_pitch_text_field(position, ctx.reading, nasal, devoice)
        if text_html:
            proposals["pitch_text"] = text_html
    return proposals


def _chunk_frequency_lookups(
    frequency_service: Any,
    contexts: Sequence[_NoteContext | None],
) -> list[FreqSources]:
    """Batch the chunk's per-source ranks (the _phase2 recipe); ``[]`` for a ``None`` context.

    Keyed on mined_form + hiragana reading with the WHOLE-RESULT miss-only
    lemma fallback (never per-source — Issues #19/#5; see the long rationale
    in EpisodeProcessor._phase2_filter, mirrored here).
    """
    results: list[FreqSources] = [[] for _ in contexts]
    wanted = [(idx, ctx) for idx, ctx in enumerate(contexts) if ctx is not None]
    if not wanted:
        return results
    found = frequency_service.lookup_all_many([(ctx.mined_form, ctx.reading) for _idx, ctx in wanted])
    for (idx, _ctx), sources in zip(wanted, found, strict=True):
        results[idx] = sources
    retry = [
        (idx, ctx)
        for idx, ctx in wanted
        if not results[idx]
        and ctx.lemma
        and ctx.lemma != ctx.mined_form
        and _differs_by_okurigana_only(ctx.mined_form, ctx.lemma)
    ]
    if retry:
        found = frequency_service.lookup_all_many([(ctx.lemma, ctx.reading) for _idx, ctx in retry])
        for (idx, _ctx), sources in zip(retry, found, strict=True):
            results[idx] = sources
    return results


def _frequency_proposals(selected: frozenset[str], sources: FreqSources) -> dict[str, str]:
    """Frequency display/sort values from one note's per-source ranks.

    A miss proposes NO sort value at all, mirroring mining: the field never
    claims a rank the word does not have.
    """
    proposals: dict[str, str] = {}
    if "frequency" in selected and sources:
        rendered = render_frequency_html(sources)
        if rendered:
            proposals["frequency"] = rendered
    if "frequency_sort" in selected:
        rank = harmonic_rank(sources)
        if rank is not None:
            proposals["frequency_sort"] = str(rank)
    return proposals


def _hook_proposals(
    ctx: _NoteContext,
    config: AnkiMinerConfig,
    keys: frozenset[str],
    render_hooks: tuple[CardRenderHook, ...],
    definition: str,
    anki_fields: Mapping[str, str],
) -> dict[str, str]:
    """Values for the language's own card fields, from its own render hooks.

    The one call site for the hooks, mirroring
    ``EpisodeProcessor._apply_render_hooks``: the same hooks, the same
    keyword-only config (zh's tone colour reaches a card no other way), and the
    same never-fatal contract — a raising hook is logged and skipped, because
    one bad hook must not sink a scan of thousands of notes. Only the selected
    keys are kept, so a hook that fills two fields can be taken one at a time.

    Values come back as the hook rendered them; the caller applies build_note's
    escaping, which is the half of the recipe that lives outside the hooks.
    """
    if not render_hooks:
        return {}
    # A guessed reading is withheld, keeping the ladder's lookup-only rule true
    # of the hooks too: zh's tone colour paints the syllables it is handed, and
    # the tokenizer fallback hands it the front's own hanzi. Empty is what a
    # hook reads for any word carrying no reading — it recomputes from the front.
    #
    # The sentence is stripped the way every other field value here is: a mined
    # card wraps it in a lang span, and zh's classifier reads the text for the
    # script it is written in, not the markup around it.
    word = _HookWord(
        ctx.mined_form,
        definition,
        "" if ctx.reading_guessed else ctx.reading,
        _strip_for_dedup(_field_value(ctx.fields, anki_fields.get("sentence")) or ""),
    )
    proposals: dict[str, str] = {}
    for hook in render_hooks:
        try:
            rendered = hook.render(word, config=config)
        except Exception:  # mining rule: log the hook, keep the run
            logger.warning("Render hook %s failed", type(hook).__name__, exc_info=True)
            continue
        for key, value in rendered.items():
            if value and key in keys:
                proposals.setdefault(key, value)
    return proposals


def _audio_proposal(
    ctx: _NoteContext,
    fetcher: Any,
    tagger: Any,
    is_cancelled: Callable[[], bool] | None,
    *,
    audio_candidates: Callable[[Any], list[tuple[str, str]]] | None = None,
) -> Path | None:
    """Resolve word audio for one note through the configured chain.

    Returns the local cached file, or None when no enabled source has this
    word. The fetcher protocol forbids raising, so there is no try/except here
    — the same contract the mining loop relies on (``AudioStage._per_item``).

    Deliberately no reading-provenance guard, unlike pitch: a tokenizer-guessed
    reading is allowed to fetch and to overwrite. JPod101 refuses a non-kana
    reading outright and a wrong kana reading misses rather than fetching a
    homograph; a synthetic source will voice the guess, which is the accepted
    cost of the feature.

    ``audio_candidates`` is the active profile's ladder builder
    (``AudioDefaults.candidates``); None is Japanese and keeps the kana ladder
    ``backfill_audio`` builds from the recovered (reading, lemma) pair, which
    is also the only branch that consults ``tagger``.
    """
    if audio_candidates is not None:
        candidates = audio_candidates(_AudioWord(ctx.mined_form, ctx.reading, ctx.lemma))
    else:
        candidates = word_audio_candidates(ctx.mined_form, ctx.reading, ctx.lemma, tagger)
    if not candidates:
        return None
    path: Path | None = fetcher.fetch_candidates(candidates, cancelled_check=is_cancelled)
    return path


def apply_backfill(
    anki_service: AnkiService,
    plan: BackfillPlan,
    *,
    tag: str = BACKFILL_TAG,
    progress: Callable[[int, int], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    on_updated: Callable[[int], None] | None = None,
) -> BackfillResult:
    """Write the plan's precomputed values, recheck staleness, tag touched notes.

    What the user previewed is exactly what gets written — values are never
    recomputed. Per chunk, one ``notesInfo`` recheck drops notes deleted since
    the scan, notes whose normalized Expression no longer matches the scanned
    identity, and (in fill-only-empty mode) changes whose target field is no
    longer empty. Overwrite mode may replace targets, but never bypasses the
    Expression identity check. Tags are added only to IDs whose field update
    AnkiConnect confirmed; a tag failure is logged and reflected in ``tagged``,
    never fatal.

    Cancellation is honored between chunks: committed chunks stay written and
    tagged; partial counts are returned. ``on_updated`` gets the running count
    of confirmed notes after each chunk's write, so a caller still has it when
    a later chunk raises.
    """
    log_summary(
        logger,
        "Backfill apply start",
        planned=len(plan.notes),
        fields=plan.total_field_changes,
        overwrite=plan.options.overwrite,
    )
    with timed_phase("backfill-apply", logger):
        return _apply_backfill_impl(
            anki_service,
            plan,
            tag=tag,
            progress=progress,
            is_cancelled=is_cancelled,
            on_updated=on_updated,
        )


def _apply_backfill_impl(
    anki_service: AnkiService,
    plan: BackfillPlan,
    *,
    tag: str = BACKFILL_TAG,
    progress: Callable[[int, int], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    on_updated: Callable[[int], None] | None = None,
) -> BackfillResult:
    overwrite = plan.options.overwrite
    total_notes = len(plan.notes)
    notes_updated = fields_filled = tagged = skipped_stale = failed = media_failed = 0
    written_so_far = 0

    for chunk in _chunks(plan.notes, _CHUNK):
        if is_cancelled and is_cancelled():
            break
        infos = {
            info.get("noteId"): info.get("fields")
            for info in anki_service.notes_info([note.note_id for note in chunk])
            if isinstance(info, dict) and isinstance(info.get("noteId"), int)
        }
        # Upload this chunk's media once, before any note is written. Restricted
        # to notes that survived the notesInfo recheck so a note deleted between
        # scan and apply cannot leave an unreferenced file in the collection.
        media_sources: dict[str, Path] = {}
        for note in chunk:
            if note.note_id not in infos:
                continue
            for change in note.changes:
                if change.media_path is None:
                    continue
                if not change.media_path.exists():
                    # Cached file deleted between scan and apply.
                    media_failed += 1
                    continue
                media_sources.setdefault(change.media_path.name, change.media_path)
        stored_names = anki_service.store_media_files(media_sources) if media_sources else {}
        # Dictionary images in proposed Definition/Glossary HTML, uploaded the
        # way mining uploads them. Styling changes are skipped: their images
        # already carry the names Anki confirmed when the field was written.
        dict_media_html = [
            change.new_value
            for note in chunk
            if note.note_id in infos
            for change in note.changes
            if change.expected is None and _extract_dict_media_srcs(change.new_value)
        ]
        dict_media_names = anki_service.upload_dict_media(dict_media_html) if dict_media_html else {}

        updates: list[tuple[int, dict[str, str]]] = []
        for note in chunk:
            fields = infos.get(note.note_id)
            if not isinstance(fields, dict):
                skipped_stale += len(note.changes)  # deleted since scan
                continue
            if plan.expression_field:
                current_expression = _field_value(fields, plan.expression_field)
                if current_expression is None or _strip_for_dedup(current_expression) != note.expression:
                    skipped_stale += len(note.changes)
                    continue
            payload: dict[str, str] = {}
            for change in note.changes:
                current = _field_value(fields, change.field_name)
                if current is None:
                    skipped_stale += 1
                    continue
                if change.expected is not None:
                    # A Styling change: compare-before-write, whatever Overwrite
                    # says — the refreshed block was computed from this value.
                    if current != change.expected:
                        skipped_stale += 1
                        continue
                elif not overwrite and not _is_fillable(change.field_key, current):
                    skipped_stale += 1
                    continue
                value = change.new_value
                if change.media_path is not None:
                    if not change.media_path.exists():
                        # Already counted by the pre-pass above; counting it
                        # again here would double-report the same file.
                        continue
                    # The [sound:...] name is only knowable after the upload
                    # confirms it (media names are content-addressed). An
                    # unconfirmed file must never be referenced — that is how a
                    # card ends up pointing at missing media.
                    confirmed = stored_names.get(change.media_path.name)
                    if confirmed is None:
                        media_failed += 1
                        continue
                    value = f"[sound:{confirmed}]"
                elif change.expected is None and (srcs := _extract_dict_media_srcs(value)):
                    if any(src not in dict_media_names for src in srcs):
                        media_failed += 1
                        continue
                    value = _rewrite_dict_media_srcs(value, dict_media_names)
                payload[change.field_name] = value
            if payload:
                updates.append((note.note_id, payload))
        written_so_far += len(chunk)
        if updates:
            successful_id_set = set(anki_service.update_notes_fields(updates))
            confirmed_updates = [(nid, payload) for nid, payload in updates if nid in successful_id_set]
            confirmed_ids = [nid for nid, _payload in confirmed_updates]
            notes_updated += len(confirmed_ids)
            if on_updated:
                on_updated(notes_updated)
            fields_filled += sum(len(payload) for _nid, payload in confirmed_updates)
            failed += len(updates) - len(confirmed_ids)
            if confirmed_ids:
                try:
                    anki_service.add_tags(confirmed_ids, tag)
                    tagged += len(confirmed_ids)
                except Exception as e:
                    logger.warning("Backfill tagging failed for %d note(s): %s", len(confirmed_ids), e)
        if progress:
            progress(written_so_far, total_notes)

    log_summary(
        logger,
        "Backfill apply",
        planned=total_notes,
        processed=written_so_far,
        notes=notes_updated,
        fields=fields_filled,
        tagged=tagged,
        stale=skipped_stale,
        failed=failed,
    )
    return BackfillResult(
        notes_updated=notes_updated,
        fields_filled=fields_filled,
        tagged=tagged,
        skipped_stale=skipped_stale,
        failed=failed,
        media_failed=media_failed,
    )
