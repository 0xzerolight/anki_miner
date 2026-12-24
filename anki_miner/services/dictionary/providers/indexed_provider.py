"""SQLite-backed dictionary provider implementing DictionaryProvider Protocol."""

from __future__ import annotations

import contextlib
import html
import logging
import sqlite3
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from anki_miner.languages.profile import ROW_READING_ATTR
from anki_miner.services.dictionary.dict_css_scope import scope_dict_css
from anki_miner.services.dictionary.grammar_tags import GRAMMAR_ATTR, encode_grammar_tags
from anki_miner.services.dictionary.sense_presentation import present_sense
from anki_miner.services.dictionary.storage import (
    COMMON_TAG_CATEGORIES,
    SCHEMA_VERSION,
    TagMeta,
    ensure_sequence_index,
    open_dictionary,
    read_meta,
    read_tags,
    row_is_common,
)
from anki_miner.services.dictionary.storage import (
    attest_detail as storage_attest_detail,
)
from anki_miner.services.dictionary.storage import (
    exact_term_sequences as storage_exact_term_sequences,
)
from anki_miner.services.dictionary.storage import (
    lookup as storage_lookup,
)
from anki_miner.services.dictionary.storage import (
    lookup_many as storage_lookup_many,
)
from anki_miner.services.dictionary.storage import (
    lookup_with_rules as storage_lookup_with_rules,
)
from anki_miner.services.dictionary.storage import (
    row_reading as storage_row_reading,
)
from anki_miner.services.dictionary.storage import (
    term_rows as storage_term_rows,
)
from anki_miner.services.dictionary.storage import (
    terms_exist as storage_terms_exist,
)
from anki_miner.services.dictionary.storage import (
    terms_readings as storage_terms_readings,
)

if TYPE_CHECKING:
    from anki_miner.languages.profile import DictKeyFolding

logger = logging.getLogger(__name__)

# Rendered senses shown per dictionary hit, applied AFTER content-dedup,
# sequence grouping and the drop of senses that present empty
# (dedup-before-cap, plan item 5.1). Storage fetches a larger
# candidate pool (storage._LOOKUP_LIMIT) so duplicate-content rows can't consume
# a display slot before dedup runs.
_DISPLAY_LIMIT = 5


class IndexedDictProvider:
    """SQLite-backed implementation of the DictionaryProvider Protocol.

    Threading: the underlying read-only SQLite connection is opened with
    check_same_thread=False, so a single provider instance is safe to share
    across threads for lookups. sqlite3 serializes concurrent reads
    internally via the GIL + sqlite library mutex.
    """

    def __init__(
        self,
        dict_id: str,
        db_path: Path,
        display_name: str | None = None,
        *,
        keys: DictKeyFolding | None = None,
    ):
        self.dict_id = dict_id
        self._db_path = db_path
        self._display_name = display_name or dict_id
        # Import/query key folding for this index. ``None`` = the Japanese pair
        # every committed index was written with. MUST be the same folding the
        # importer used: a mismatch returns zero rows and raises nothing.
        self._keys = keys
        self._conn: sqlite3.Connection | None = None
        # Guards load()'s check-then-set on ``_conn``: PrewarmWorker and the
        # first mining run can both call load() on a never-loaded provider,
        # and without this a losing thread's own open connection is silently
        # discarded (never closed) once the other thread's assignment wins.
        self._load_lock = threading.Lock()
        # Lazy per-provider tag-metadata cache (Yomitan _tagCache analog):
        # ``{tag_name: TagMeta}`` from the schema-v3 ``tags`` table, populated on
        # first render. ``None`` until then; ``{}`` for a dict that shipped no
        # tag_bank / legacy tagMeta (no tag then reaches ``data-am-grammar``).
        self._tag_cache: dict[str, TagMeta] | None = None
        # Same check-then-set shape as _load_lock, for the same reason: two
        # renders racing the first _tag_meta() call would otherwise both hit
        # the tags table.
        self._tag_cache_lock = threading.Lock()
        # This dictionary's own styles.css, scoped to its glossary markup
        # (Issue #87), as a bare CSS string (no <style> wrapper). Empty unless
        # the dict shipped a styles.css that survived scoping; computed in
        # load(). Filtered per field by filter_dict_css_entries and emitted in
        # each field's trailing <style> block by attach_card_style_block (for
        # mining, at the EpisodeProcessor._phase5_create seam).
        self._scoped_css = ""

    @property
    def name(self) -> str:
        return self._display_name

    @property
    def dictionary_css(self) -> str:
        """This dictionary's scoped styles.css (bare CSS, no <style> wrapper).

        Empty for JMdict and dicts imported before styles.css capture.
        Filtered per field by ``filter_dict_css_entries`` and emitted in each
        field's trailing ``<style>`` block by ``attach_card_style_block``; only
        valid after a successful ``load()``.
        """
        return self._scoped_css

    def is_available(self) -> bool:
        return self._conn is not None

    def load(self) -> bool:
        if self._conn is not None:
            return True
        with self._load_lock:
            if self._conn is not None:  # a racing thread already finished
                return True
            if not self._db_path.exists():
                logger.warning("Dictionary index missing: %s", self._db_path)
                return False
            try:
                meta = read_meta(self._db_path)
            except sqlite3.DatabaseError as e:
                logger.warning("Dictionary index unreadable (%s): %s", self._db_path, e)
                return False

            try:
                version = int(meta.get("schema_version", "0"))
            except ValueError:
                version = 0
            if version != SCHEMA_VERSION:
                logger.warning(
                    "Dictionary %s has schema_version=%s, expected %s — needs reimport",
                    self.dict_id,
                    version,
                    SCHEMA_VERSION,
                )
                return False

            try:
                self._conn = open_dictionary(self._db_path)
            except sqlite3.DatabaseError as e:
                logger.warning("Failed to open %s: %s", self._db_path, e)
                return False

            # Indexes imported before redirect resolution (F1) lack idx_sequence,
            # so the redirect-batch query would table-scan on every run. Backfill
            # it once via a separate writable connection (this one is read-only),
            # then reopen. Best-effort: a failed backfill just keeps the scan path.
            has_seq = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_sequence'"
            ).fetchone()
            if has_seq is None:
                self._conn.close()
                self._conn = None
                try:
                    ensure_sequence_index(self._db_path)
                except Exception as e:  # noqa: BLE001 — backfill is best-effort; scan stays correct
                    logger.warning("idx_sequence backfill failed for %s: %s", self.dict_id, e)
                try:
                    self._conn = open_dictionary(self._db_path)
                except sqlite3.DatabaseError as e:
                    # This guard must not RAISE: service_factory.py calls p.load()
                    # unwrapped inside list comprehensions, so an exception here
                    # would kill the whole provider-chain build, not just this
                    # dictionary — degrade to unavailable instead.
                    logger.warning("Failed to reopen %s after backfill: %s", self._db_path, e)
                    return False

            # Scope the dict's own styles.css (Issue #87) once. Stored bare (no
            # <style> wrapper) and exposed via `dictionary_css`; filter_dict_css_entries
            # picks it per field for that field's trailing <style> block. Absent for
            # JMdict and for dicts imported before styles.css capture.
            self._scoped_css = scope_dict_css(meta.get("styles_css", ""), self.dict_id, self._display_name)
            return True

    def lookup(self, word: str) -> str | None:
        if self._conn is None:
            return None
        try:
            return self._render(storage_lookup(self._conn, word, keys=self._keys), word)
        except sqlite3.DatabaseError as e:
            logger.warning(
                "Dictionary '%s' (%s) raised DatabaseError during lookup; treating as miss: %s",
                self.dict_id,
                self._db_path,
                e,
            )
            return None

    def lookup_many(
        self,
        pairs: list[tuple[str, str | None]],
        scope_homographs: bool = True,
        lemmas: dict[str, str] | None = None,
        pos: dict[str, str] | None = None,
    ) -> dict[str, str | None]:
        """Batch lookup over ``(word, reading | None)`` pairs. Each word's
        contextual reading boosts that word's own ranking (``None`` = wildcard).
        Runs one IN-clause query per dictionary (chunked), then renders each
        word's HTML through the SAME ``_render`` path as :meth:`lookup`, so single
        and batch results are byte-identical. Keyed by word (duplicate words
        collapse).

        ``scope_homographs`` forwards to :func:`storage.lookup_many`: ``True``
        (default) applies the render-path Rule A/A′/B homograph scope; ``False``
        keeps the unfiltered term-OR-reading semantics for the existence/attestation
        probes (see ``DefinitionService.has_offline_definitions``). ``lemmas``
        (word → token lemma) feeds the Rule A′ kana-front scope; ``pos`` (word →
        token part of speech) feeds the profile's row rank."""
        if self._conn is None:
            return {w: None for w, _ in pairs}
        try:
            rows_by_word = storage_lookup_many(
                self._conn, pairs, scope_homographs=scope_homographs, lemmas=lemmas, keys=self._keys, pos=pos
            )
        except sqlite3.DatabaseError as e:
            logger.warning(
                "Dictionary '%s' (%s) raised DatabaseError during lookup_many; treating as all-miss: %s",
                self.dict_id,
                self._db_path,
                e,
            )
            return {w: None for w, _ in pairs}
        # storage_lookup_many keys by unique requested words; re-expand to every
        # requested word (preserving duplicates) for caller convenience.
        return {w: self._render(rows_by_word.get(w, []), w) for w, _ in pairs}

    def lookup_fallback(self, word: str, conditions: int, pos: str | None = None) -> str | None:
        """Rules-validated lookup for a deinflection/variant fallback candidate.

        Ported from Yomitan ``Translator._matchEntriesToDeinflections``
        (ext/js/language/translator.js, upstream e2ed450): each candidate row is
        kept only when its stored ``rules`` (mapped to condition flags) is
        compatible with the hypothesis ``conditions`` — upstream's
        ``partsOfSpeechFilter`` POS check. ``conditions`` is the deinflection
        hypothesis's condition bitmask (0 for a pure spelling/kana variant, which
        then passes unconditionally). A row with EMPTY ``rules`` (older imports,
        rule-less dicts) is accepted unconditionally so the column degrades
        gracefully. Surviving rows render through the SAME ``_render`` path as
        :meth:`lookup`, so a validated fallback hit is byte-identical to a direct
        hit. Optional method (probed via ``getattr`` like ``lookup_many`` /
        ``has_terms``); never raises — a corrupt index degrades to a miss.
        ``pos`` is the part of speech of the token the candidate came from, for
        the profile's splice test (see ``storage.lookup_with_rules``).
        """
        if self._conn is None:
            return None
        # Lazy import: keeps the deinflection rule table off this module's import
        # path (mirrors find_highlight_end's lazy pull) and avoids a cycle.
        from anki_miner.services.deinflection import condition_flags_from_rules, conditions_match

        try:
            rows = storage_lookup_with_rules(self._conn, word, keys=self._keys, pos=pos)
        except sqlite3.DatabaseError as e:
            logger.warning(
                "Dictionary '%s' (%s) raised DatabaseError during lookup_fallback; treating as miss: %s",
                self.dict_id,
                self._db_path,
                e,
            )
            return None
        kept: list[tuple[str, str, int | None]] = [
            (content, tags, sequence)
            for content, tags, sequence, rules in rows
            if not rules or conditions_match(conditions, condition_flags_from_rules(rules))
        ]
        return self._render(kept, word)

    def has_terms(self, terms: list[str]) -> set[str]:
        """Batch exact-term existence probe (compound matching).

        Returns the subset of ``terms`` that exist as headwords (``entries.term``)
        in this dictionary. Reading-only matches do not count. Never raises:
        unavailable or corrupt index degrades to an empty set (all-miss).
        """
        if self._conn is None:
            return set()
        try:
            return storage_terms_exist(self._conn, terms, keys=self._keys)
        except sqlite3.DatabaseError as e:
            logger.warning(
                "Dictionary '%s' (%s) raised DatabaseError during has_terms; treating as all-miss: %s",
                self.dict_id,
                self._db_path,
                e,
            )
            return set()

    def term_rows(self, terms: list[str]) -> dict[str, list[tuple[str, str]]]:
        """Batch exact-headword row probe (R36 form lookup).

        Maps each of ``terms`` that exists as a headword to its ``(content, tags)`` rows, best
        entry first. A term with no rows is ABSENT from the map, not mapped to ``[]``: the chain
        walk in ``DefinitionService`` reads that absence as "ask the next provider". Mirrors
        :meth:`has_terms`: never raises; unavailable or corrupt index degrades to an empty map.
        """
        if self._conn is None:
            return {}
        try:
            return storage_term_rows(self._conn, terms, keys=self._keys)
        except sqlite3.DatabaseError as e:
            logger.warning(
                "Dictionary '%s' (%s) raised DatabaseError during term_rows; treating as all-miss: %s",
                self.dict_id,
                self._db_path,
                e,
            )
            return {}

    def terms_readings(self, terms: list[str]) -> dict[str, list[str]]:
        """Batch attested-readings probe (merged-compound reading attestation).

        Maps each of ``terms`` that exists as a headword with a non-empty
        reading to its readings, best entry first (``entries.score`` DESC,
        hiragana-folded as stored). Mirrors :meth:`has_terms`: never raises;
        unavailable or corrupt index degrades to an empty map (all-miss).
        """
        if self._conn is None:
            return {}
        try:
            return storage_terms_readings(self._conn, terms)
        except sqlite3.DatabaseError as e:
            logger.warning(
                "Dictionary '%s' (%s) raised DatabaseError during terms_readings; treating as all-miss: %s",
                self.dict_id,
                self._db_path,
                e,
            )
            return {}

    def exact_term_sequences(
        self,
        pairs: list[tuple[str, str | None]],
    ) -> dict[tuple[str, str], set[int]]:
        """Batch exact ``(term, reading)`` identity probe.

        Returns non-NULL dictionary sequences keyed by normalized exact pairs.
        Unlike lookup, this never accepts a reading-only match. Unavailable or
        corrupt indexes degrade to an empty map.
        """
        if self._conn is None:
            return {}
        try:
            return storage_exact_term_sequences(self._conn, pairs, keys=self._keys)
        except sqlite3.DatabaseError as e:
            logger.warning(
                "Dictionary '%s' (%s) raised DatabaseError during exact_term_sequences; treating as all-miss: %s",
                self.dict_id,
                self._db_path,
                e,
            )
            return {}

    @property
    def commonness_aware(self) -> bool:
        """True iff this dictionary's ``tags`` table defines at least one tag in
        :data:`COMMON_TAG_CATEGORIES` — the precondition for ``attest_quality``'s
        ``common_rules`` to carry meaning (U10 infra).

        Category-based, NOT table-presence: a jmdict-style tags table
        ('partOfSpeech'/'name'/'') and an empty monolingual tags table both stay
        unaware. Reads through the lazy :meth:`_tag_meta` cache, which degrades a
        read failure to an empty map — so this never raises and an
        unloaded/corrupt index reports unaware.
        """
        return any(m.category in COMMON_TAG_CATEGORIES for m in self._tag_meta().values())

    def attest_quality(self, words: list[str], include_readings: bool) -> dict[str, dict[str, frozenset[str]]]:
        """Per-word attestation quality for the commonness/deinflection probes
        (U10 infra; no reader lands in this unit).

        Returns ``{word: {"term_rules": frozenset, "common_rules": frozenset}}``:

        * ``term_rules`` — the ``rules`` column values of the word's term-exact
          rows (a term-attested noun contributes ``""``; a non-empty set thus
          means "attested as a headword", the raw string means "with these POS
          rules").
        * ``common_rules`` — the ``rules`` values of the word's COMMON rows
          (:func:`row_is_common`) within the queried scope (term rows always;
          reading rows when ``include_readings``). Non-empty ⇒ a common row
          exists; empty on an unaware dict (no commonness tags).

        Every requested word is present (deduped; empty frozensets when
        unattested). Never raises: an unloaded/corrupt index degrades to
        all-empty, like :meth:`has_terms`.
        """
        deduped = list(dict.fromkeys(words))
        empty = {"term_rules": frozenset[str](), "common_rules": frozenset[str]()}
        if self._conn is None:
            return {w: dict(empty) for w in deduped}
        try:
            detail = storage_attest_detail(self._conn, deduped, include_readings, keys=self._keys)
        except sqlite3.DatabaseError as e:
            logger.warning(
                "Dictionary '%s' (%s) raised DatabaseError during attest_quality; treating as all-miss: %s",
                self.dict_id,
                self._db_path,
                e,
            )
            return {w: dict(empty) for w in deduped}
        tag_meta = self._tag_meta()
        result: dict[str, dict[str, frozenset[str]]] = {}
        for w in deduped:
            term_rules: set[str] = set()
            common_rules: set[str] = set()
            for row in detail.get(w, []):
                if row.match_kind == "term":
                    term_rules.add(row.rules)
                if row_is_common(row.tags, tag_meta):
                    common_rules.add(row.rules)
            result[w] = {"term_rules": frozenset(term_rules), "common_rules": frozenset(common_rules)}
        return result

    def _tag_meta(self) -> dict[str, TagMeta]:
        """Lazily load and cache this dictionary's ``tags`` table.

        Yomitan ``_tagCache`` analog: the per-dictionary tag-metadata map is
        read once on first render and reused. A read failure (or an unloaded
        connection) degrades to an empty map, so the render carries no
        ``data-am-grammar`` — never raising into a lookup.
        """
        if self._tag_cache is not None:
            return self._tag_cache
        if self._conn is None:
            return {}
        with self._tag_cache_lock:
            if self._tag_cache is not None:  # a racing thread already finished
                return self._tag_cache
            try:
                self._tag_cache = read_tags(self._conn)
            except sqlite3.DatabaseError as e:
                logger.warning(
                    "Dictionary '%s' (%s) raised DatabaseError reading tags; no grammar tags: %s",
                    self.dict_id,
                    self._db_path,
                    e,
                )
                self._tag_cache = {}
            return self._tag_cache

    def _reading_attr(self, word: str, content: str) -> str:
        """The envelope's ``data-am-reading`` for the row *word*'s definition opens on, or ``""``.

        Written only where the profile's optional ``front_in_reading`` asks for
        that row's reading (ko: 學校, whose hangul KRDICT 2.0.0 keeps in the
        reading column). Never raises: a corrupt index costs the attribute.
        """
        wanted = getattr(self._keys, "front_in_reading", None)
        if self._conn is None or wanted is None or not wanted(word, content):
            return ""
        try:
            reading = storage_row_reading(self._conn, word, content, keys=self._keys)
        except sqlite3.DatabaseError as e:
            logger.warning(
                "Dictionary '%s' (%s) raised DatabaseError reading a row's reading; leaving it out: %s",
                self.dict_id,
                self._db_path,
                e,
            )
            return ""
        return f' {ROW_READING_ATTR}="{html.escape(reading, quote=True)}"' if reading else ""

    def _render(self, rows: list[tuple[str, str, int | None]], word: str) -> str | None:
        """Assemble the card's definition HTML from *word*'s (content, tags, sequence) rows.
        Returns None when no sense survives. Shared by lookup and lookup_many to
        guarantee byte-identical output.

        Definitions only: one ``<li data-dictionary>`` envelope (Lapis/Senren
        dictionary-toggle CSS keys on it) holding the bare body of a single sense,
        or a numbered ``gloss-list`` for several. No tag chips, no attribution
        label. A sense whose tags include ``forms`` (the alternative-spellings
        row) is dropped before the cap, and so is a sense that ``present_sense``
        reshapes to nothing (a references-only row). Each kept row is reshaped by
        ``present_sense``; a dictionary that ships its own styles.css keeps its
        row markup. Gender and aspect tags of the kept senses reach the grammar
        hook as the envelope's ``data-am-grammar`` attribute, present only when
        one is set. A profile that reads the card front off a row's reading gets
        the first sense's as ``data-am-reading`` (:meth:`_reading_attr`).

        Sequence grouping. Ported from Yomitan ``Translator._getRelatedDictionary
        Entries`` + ``_createGroupedDictionaryEntry`` (ext/js/language/translator.js,
        upstream e2ed450): rows that share a dictionary ``sequence`` belong to one
        lexeme, so they are ordered together — first-seen group order, then
        within-group order — and flattened into the one list. A row with no
        sequence (``None``) is its own group.

        Deduplication before the cap (OVH-026, plan item 5.1): some dictionaries
        double-key the same entry — once under a kanji term with a kana reading,
        and again under the kana term alone. Both rows carry identical ``content``.
        We keep the first-seen row for each unique content blob (unioning the tags
        from every duplicate so nothing is lost) and only THEN apply the display
        cap, so duplicate rows can no longer consume a display slot ahead of a
        real sense — storage over-fetches a pool for exactly this reason.
        """
        if not rows:
            return None

        # Content-dedup into ordered "senses": first-seen content wins, tags from
        # every duplicate content row union into that sense, and the first-seen
        # sequence is the sense's group key.
        sense_order: list[str] = []
        sense_seq: dict[str, int | None] = {}
        sense_tags: dict[str, set[str]] = {}
        for content, tags, sequence in rows:
            if content not in sense_seq:
                sense_order.append(content)
                sense_seq[content] = sequence
                sense_tags[content] = set()
            if tags:
                sense_tags[content].update(tag for tag in tags.split(" ") if tag)

        # Group senses by sequence (None = its own group), preserving first-seen
        # group order and within-group sense order. A ``forms`` sense never joins.
        groups: list[list[str]] = []
        group_index_by_seq: dict[int, int] = {}
        for content in sense_order:
            if "forms" in sense_tags[content]:
                continue
            seq = sense_seq[content]
            if seq is None:
                groups.append([content])
                continue
            idx = group_index_by_seq.get(seq)
            if idx is None:
                group_index_by_seq[seq] = len(groups)
                groups.append([content])
            else:
                groups[idx].append(content)

        # Flatten the groups in order, present each sense, and apply the display
        # cap AFTER dedup + grouping + the forms drop + the empty-body drop: a
        # sense that presents empty (a references-only row) takes no slot, and
        # its tags never reach the grammar attribute.
        styled = bool(self._scoped_css)
        kept: list[str] = []
        bodies: list[str] = []
        for content in (content for group in groups for content in group):
            body = present_sense(content, styled=styled)
            if not body:
                continue
            kept.append(content)
            bodies.append(body)
            if len(bodies) == _DISPLAY_LIMIT:
                break
        if not bodies:
            return None
        if len(bodies) == 1:
            inner = bodies[0]
        else:
            inner = '<ol class="gloss-list">' + "".join(f'<li class="gloss-item">{b}</li>' for b in bodies) + "</ol>"

        tag_meta = self._tag_meta()
        kept_tags = {tag for content in kept for tag in sense_tags[content]}
        grammar = encode_grammar_tags(tag_meta[t] for t in kept_tags if t in tag_meta)
        grammar_attr = f' {GRAMMAR_ATTR}="{grammar}"' if grammar else ""
        reading_attr = self._reading_attr(word, kept[0])

        escaped_attr = html.escape(self._display_name, quote=True)
        escaped_id = html.escape(self.dict_id, quote=True)
        return (
            '<div class="yomitan-glossary">'
            '<ol data-count="1">'
            f'<li data-dictionary="{escaped_attr}" data-dictionary-id="{escaped_id}"{grammar_attr}{reading_attr}>'
            f"{inner}"
            "</li>"
            "</ol>"
            "</div>"
        )

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()
