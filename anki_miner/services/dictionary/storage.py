"""SQLite storage layer for indexed dictionaries.

This module owns the schema and all low-level read/write primitives.
Importers populate; providers query.

Note on connection idiom: This module deliberately uses explicit ``try/finally
conn.close()`` rather than ``with sqlite3.connect()`` as a context manager.
Reason: the sqlite3 ``with`` block commits/rolls back but does NOT close the
connection — we close explicitly so the db file is not held open across the
importer's staging-dir cleanup (matters on Windows where open file handles
block directory deletion).
"""

from __future__ import annotations

import itertools
import re
import sqlite3
import unicodedata
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, NamedTuple, TypeVar, cast

import anki_miner.services._sqlite_index as _sqlite_index
from anki_miner.exceptions import OperationCancelled
from anki_miner.languages._spaced.form_of import form_targets, is_lemma_row
from anki_miner.services._sqlite_index import open_readonly as open_readonly
from anki_miner.services._sqlite_index import read_meta as read_meta
from anki_miner.utils.text_utils import (
    _is_kana_only,
    _is_kanji,
    is_hiragana_only,
    is_katakana_only,
    katakana_to_hiragana,
)

if TYPE_CHECKING:
    from anki_miner.languages.profile import DictKeyFolding

# v6: no table change — bumped to force a one-time reimport with NFC-normalized
# term and reading keys.
# v7: ``entries.content`` holds the glossary HTML deflated against the slot's
# own preset dictionary (``content_dict``); readers decode it with the codec
# of a connection from :func:`open_dictionary`. About a tenth of the bytes.
# Stale (< SCHEMA_VERSION) indexes are dropped and the startup Reimport-All
# prompt + pre-run gate act on schema_ok; reimport is the migration.
SCHEMA_VERSION = 7

# Lone UTF-16 surrogates (U+D800–U+DFFF) have no valid UTF-8 encoding, so sqlite3
# raises ``UnicodeEncodeError: surrogates not allowed`` the moment such text is
# bound to a query. ``json.loads`` combines valid surrogate *pairs* into real code
# points, so anything left in this range is unpaired — typically corruption from a
# hand-converted dictionary (Issue #67). Scrub to U+FFFD at every write seam.
_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def _scrub_surrogates(value: str | None) -> str | None:
    """Replace lone UTF-16 surrogates with U+FFFD so the value is UTF-8-encodable.

    Fast path: most strings encode cleanly and return unchanged; the regex only
    runs on the rare offending string.
    """
    if value is None:
        return None
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return _SURROGATE_RE.sub("�", value)


# Deflate reaches back 32 KiB at most, so a longer preset dictionary is dead
# weight. Rows in one dictionary share most of their markup (class names, list
# wrappers, tag spans), which is what the preset dictionary carries: with it a
# row shrinks about tenfold, without it about threefold.
_CONTENT_DICT_BYTES = 32 * 1024
# Rows bulk_insert reads ahead to build a preset dictionary for importers that
# do not bring one.
_CONTENT_DICT_SAMPLE_ROWS = 2000
_CONTENT_LEVEL = 6
# Raw deflate: no zlib header, dictionary id or checksum on every row.
_CONTENT_WBITS = -15


def build_content_dict(samples: Sequence[str]) -> bytes:
    """A preset dictionary from sample rows: evenly spaced rows, about 32 KiB of them."""
    encoded = [(_scrub_surrogates(sample) or "").encode("utf-8") for sample in samples if sample]
    if not encoded:
        return b""
    average = sum(map(len, encoded)) / len(encoded)
    wanted = max(1, int(_CONTENT_DICT_BYTES / max(average, 1.0)))
    return b"".join(encoded[:: max(1, len(encoded) // wanted)])[-_CONTENT_DICT_BYTES:]


class ContentCodec:
    """Deflates ``entries.content`` against one dictionary's preset dictionary."""

    def __init__(self, content_dict: bytes) -> None:
        self._content_dict = content_dict
        # Priming a compressor with the dictionary costs more than the row it
        # compresses; copying a primed one does not.
        self._primed = zlib.compressobj(
            _CONTENT_LEVEL, zlib.DEFLATED, _CONTENT_WBITS, zlib.DEF_MEM_LEVEL, zlib.Z_DEFAULT_STRATEGY, content_dict
        )

    def encode(self, content: str) -> bytes:
        compressor = self._primed.copy()
        data = (_scrub_surrogates(content) or "").encode("utf-8")
        return compressor.compress(data) + compressor.flush()

    def decode(self, blob: bytes) -> str:
        decompressor = zlib.decompressobj(_CONTENT_WBITS, self._content_dict)
        return (decompressor.decompress(blob) + decompressor.flush()).decode("utf-8")


class DictionaryConnection(sqlite3.Connection):
    """A read-only dictionary connection that carries its index's :class:`ContentCodec`."""

    codec: ContentCodec


def open_dictionary(db_path: Path) -> DictionaryConnection:
    """:func:`open_readonly` for a dictionary index, carrying the codec its content is read with.

    An index with no preset dictionary row has no rows either:
    :func:`bulk_insert` writes it with the first batch.
    """
    conn = cast(DictionaryConnection, open_readonly(db_path, factory=DictionaryConnection))
    try:
        stored = conn.execute("SELECT data FROM content_dict").fetchone()
        conn.codec = ContentCodec(stored[0] if stored is not None else b"")
    except BaseException:
        conn.close()
        raise
    return conn


def _glossed(conn: sqlite3.Connection, rows: list[Any], column: int) -> list[tuple[Any, ...]]:
    """``rows`` with their ``content`` column (at ``column``) decoded.

    Decoded here, after the fetch, never through a Python function registered
    in SQLite: one called mid-query deadlocks two threads sharing the
    connection (each holds what the other waits for, the connection mutex and
    the GIL), and providers share one connection across worker threads. A
    connection not from :func:`open_dictionary` has no codec and fails here.
    """
    decode = cast(DictionaryConnection, conn).codec.decode
    return [(*row[:column], decode(row[column]), *row[column + 1 :]) for row in rows]


_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS entries (
    id        INTEGER PRIMARY KEY,
    term      TEXT NOT NULL,
    reading   TEXT,
    content   BLOB NOT NULL,
    tags      TEXT NOT NULL DEFAULT '',
    rules     TEXT NOT NULL DEFAULT '',
    score     INTEGER DEFAULT 0,
    sequence  INTEGER
);

CREATE TABLE IF NOT EXISTS tags (
    name     TEXT PRIMARY KEY,
    category TEXT,
    ord      INTEGER,
    notes    TEXT,
    score    REAL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS content_dict (
    data BLOB NOT NULL
);
"""

# The lookup indexes every reader needs. Split out of the table DDL so an
# importer can populate first and build them once, instead of maintaining the
# B-trees across every one of a million inserts. ``idx_sequence`` serves the
# redirect-row resolution (_fetch_rows_for_sequences); pre-existing indexes
# without it are still correct — the resolution query just falls back to a
# table scan, so no schema bump / forced reimport.
_LOOKUP_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_term     ON entries(term);
CREATE INDEX IF NOT EXISTS idx_reading  ON entries(reading);
CREATE INDEX IF NOT EXISTS idx_sequence ON entries(sequence);
"""

_SCHEMA_SQL = _TABLES_SQL + _LOOKUP_INDEXES_SQL

# Candidate-pool size fetched per word BEFORE the provider runs content-dedup,
# sequence grouping, and the display cap (indexed_provider._DISPLAY_LIMIT). Raised
# from the old flat 5 so duplicate-content rows (OVH-026) and lower-ranked
# homograph senses can no longer consume display slots ahead of dedup — the
# "dedup before cap" invariant (plan item 5.1). The provider caps the *rendered*
# senses; storage only bounds the pool.
#
# The pool cap is applied in PYTHON (``[:_LOOKUP_LIMIT]``) AFTER the render-path
# homograph scope (Rule A/B, U2) filters rows, in both ``lookup`` and
# ``lookup_many``. Neither one caps rows in SQL: capping there would truncate
# before scoping and could hide a survivor ranked past the cap, so
# ``lookup_many`` is row-for-row identical to ``lookup`` on every input, not
# merely on inputs below some threshold. A hyper-common kana reading attesting
# thousands of full-content rows is paid for in memory instead; the chunk size
# (``_LOOKUP_MANY_CHUNK``) is what bounds how many such words can land in one
# fetchall().
_LOOKUP_LIMIT = 20

# Reading-boost ranking. Ported from Yomitan
# ``Translator._sortTermDictionaryEntries`` (ext/js/language/translator.js,
# upstream e2ed450): ``matchPrimaryReading`` is the FIRST key of that ranking
# cascade — a sort BOOST, never a row filter. Here term-exact priority stays the
# leading key (unchanged 4.6 behavior); then rows whose stored (hiragana-folded)
# reading equals the token's contextual reading sort ahead of the other
# homograph's senses, while every non-matching row still survives below (boost,
# not filter). ``score DESC, sequence, id`` remain the lower tiebreaks.
#
# NULL-binding semantics: with no reading bound (wildcard), ``(reading = NULL)``
# is NULL for every row and ``COALESCE`` makes it 0, so the key is inert and the
# ordering collapses to the pre-boost cascade — the ``reading=None`` path is
# byte-identical to 4.6 output.
# A row with no reading of its own is a non-match like any other: ``COALESCE``
# turns its NULL into 0, where plain ``DESC`` would sort it after every row whose
# reading merely differs. wty-ro-en stores readings on its form-of rows only, so
# that NULL-last put "lucra lucra lucra" ahead of "to work" (ROM-05).
#
# Explicit ``, id`` tiebreak makes single-word ordering fully deterministic (rows
# with equal priority/score and equal/NULL ``sequence`` would otherwise come back
# in unspecified query-plan order). This is what the batch ``lookup_many`` path
# reproduces with its final ``row_id`` sort, so keeping the tiebreak here
# guarantees ``lookup`` and ``lookup_many`` agree.
# ``term`` is projected (last column) so the render-path homograph scope (Rule
# A/B, U2) can classify each row term-exact vs reading-only in Python. No SQL
# LIMIT: the pool cap moves to Python AFTER scoping (see _LOOKUP_LIMIT note).
# ``reading`` trails ``term`` so the optional sense-rank re-sort (see
# _sense_rank_fn) can rebuild this ORDER BY's two leading keys in Python and
# reorder only INSIDE one of their groups.
_LOOKUP_SQL = (
    "SELECT content, tags, sequence, term, reading FROM entries "
    "WHERE term = ? OR reading = ? "
    "ORDER BY (term = ?) DESC, COALESCE(reading = ?, 0) DESC, score DESC, sequence, id"
)

# Same shape as _LOOKUP_SQL but also returns the ``rules`` column and takes no
# reading boost (fallback candidates carry no contextual reading). The lookup-miss
# fallback (plan item 5.2) needs each candidate row's rules to run Yomitan's POS
# check before rendering, so this is the schema-v3 ``rules`` column's first reader.
# ``term`` trails ``rules`` for the same U2 homograph-scope classification.
_LOOKUP_RULES_SQL = (
    "SELECT content, tags, sequence, rules, term FROM entries "
    "WHERE term = ? OR reading = ? "
    "ORDER BY (term = ?) DESC, score DESC, sequence, id"
)


@dataclass(frozen=True)
class DictRow:
    """One importable row. Mirrors the entries table schema."""

    term: str
    reading: str | None
    #: Glossary HTML, or bytes a :class:`ContentCodec` built on the same
    #: preset dictionary already encoded (the Yomitan importer's workers).
    content: str | bytes
    tags: str = ""
    # Yomitan term-bank ``ruleIdentifiers`` (entry[3]): space-separated
    # deinflection condition flags (e.g. "v5 vs"). Stored for the schema-v3
    # deinflector-fallback consumer (plan item 5.2); no reader in 4.6.
    rules: str = ""
    score: int = 0
    sequence: int | None = None


@dataclass(frozen=True)
class TagMeta:
    """One tag-metadata row. Mirrors the ``tags`` table schema.

    Ported from Yomitan ``DictionaryImporter._convertTagBankEntry``
    (ext/js/dictionary/dictionary-importer.js, upstream e2ed450): a tag-bank
    5-tuple ``[name, category, order, notes, score]`` — ``order`` is stored in
    the ``ord`` column (SQL keyword clash) and drives chip sorting.
    """

    name: str
    category: str
    ord: int
    notes: str
    score: float


# Tag-bank ``category`` values (TagMeta.category) that mark an entry as a
# common/frequent headword. A dictionary is "commonness-aware" iff its tags
# table defines at least one tag in one of these categories; a row is "common"
# iff it carries such a tag. Category-based, NOT table-presence: jitendex uses
# 'frequent'/'popular', and so does the Yomitan JMdict build (⭐ → 'popular';
# news·k/ichi/spec/gai → 'frequent'). The legacy XML-derived jmdict import
# writes no commonness categories ('partOfSpeech'/'name'/'' only → unaware),
# and a monolingual dict ships an empty tags table (also unaware). Single
# source of truth shared by ``row_is_common`` and the provider's
# ``commonness_aware`` property (U10 infra).
COMMON_TAG_CATEGORIES = frozenset({"frequent", "popular"})


class AttestRow(NamedTuple):
    """One attesting row for the commonness/quality probes (U10 infra).

    ``match_kind`` is ``'term'`` (row's ``term`` equals the queried word) or
    ``'reading'`` (row's hiragana-folded ``reading`` equals the folded word).
    ``rules``/``tags`` are the row's raw columns so the provider can classify
    POS (rules) and commonness (tags, via :func:`row_is_common`) without a
    second query.
    """

    match_kind: str
    rules: str
    tags: str


def row_is_common(tags_str: str, tag_meta: dict[str, TagMeta]) -> bool:
    """True iff any of ``tags_str``'s tags is categorized as common/frequent.

    ``tags_str`` is an entry row's space-separated ``tags`` column; each token
    is a full tag name looked up in ``tag_meta`` (the dict's ``tags`` table).
    Split on ASCII space ONLY — Yomitan tag NAMES may contain an internal
    non-breaking space (e.g. ``'priority form'``), so a token stays whole
    and matches its ``tags``-table key. A tag with no table row, or a category
    outside :data:`COMMON_TAG_CATEGORIES`, does not mark the row common.
    """
    if not tags_str:
        return False
    for tag in tags_str.split(" "):
        if not tag:
            continue
        meta = tag_meta.get(tag)
        if meta is not None and meta.category in COMMON_TAG_CATEGORIES:
            return True
    return False


def _fold_reading(reading: str | None) -> str | None:
    """Hiragana-fold a stored reading (katakana → hiragana), preserving None.

    Readings are stored hiragana-normalized so a katakana loanword reading and
    its hiragana equivalent collate to one key; lookup folds the query side to
    match (schema v3, plan item 5.1 match-by-kana invariant).
    """
    return katakana_to_hiragana(unicodedata.normalize("NFC", reading)) if reading is not None else None


def _homograph_keep_mask(word: str, rows: list[tuple[str, str]], lemma: str | None = None) -> list[bool]:
    """Render-path homograph scope (U2): a keep-mask aligned to ``rows``.

    ``rows`` are ``(term, content)`` pairs for the rows a lookup fetched for
    ``word`` (each already matched ``term = word`` OR the folded reading), so a
    row is *term-exact* iff its term equals ``word`` and *reading-only* otherwise.
    Three rules drop wrong-homograph reading matches from the RENDERED definition
    (existence/attestation probes bypass this — see ``lookup_many``'s
    ``scope_homographs`` flag):

    * **Rule A** — at least one term-exact row exists ⇒ keep the term-exact rows
      and drop reading-only homographs whose gloss (``content``) is NOT already
      contributed by a term-exact row (レイド keeps its raid senses and drops 零度
      "zero degrees"). The content carve-out preserves the dedup-before-cap tag
      union (OVH-026): a dictionary that double-keys ONE entry under both a kanji
      term (日本語, reading にほんご) and the bare kana term (にほんご) still unions
      both rows' tags on a kana query — that reading-only row is the SAME gloss,
      not a wrong homograph.
    * **Rule A′** — the caller supplied the token's lemma and at least one
      row's term equals it ⇒ keep the lemma-exact rows (plus same-content
      duplicates, the Rule A carve-out). The tokenizer already chose the
      lexeme, so its lemma names the right rows: mined_form ゆう (lemma 言う)
      resolves purely through the folded-reading scan, where every ゆう-reading
      homograph qualifies and score ranking buries 言う under 有/夕/結う.

      For a hiragana front this rule runs BEFORE Rule A: an unrelated entry
      that happens to be spelled the same (かつ "cutlet", こと the particle)
      would otherwise shadow the word in the sentence (且つ, 事). A term-exact
      row of the lemma's own entry shares its content and survives through the
      carve-out. For any other front it runs only when no term-exact row
      exists: UniDic gives a katakana token a native lemma as often wrongly
      (サイコ → 柴胡, ノリ → 乗り) as rightly, so the spelling stays the better
      evidence there. Kanji fronts can't reach this rule: a kanji query fetches
      no reading matches, so it either has term-exact rows (Rule A) or zero
      rows (miss → 5.2 fallback).
    * **Rule B** — kana-only query with NO term-exact (or lemma-exact) row ⇒
      keep only reading matches whose term carries at least one kanji (しゃべる
      keeps 喋る, drops the kana-term シャベル). May legitimately empty a junk
      kana front (accepted). Same-script kanji-vs-kanji ordering (汁 vs 知る)
      is out of scope.

      A katakana query also keeps a term in Latin letters: JMdict lists some
      loanwords only that way (アウト under ＯＵＴ, ワイシャツ under Ｙシャツ).
      Unless the tagger's lemma is another script, the word is that loanword
      and the kanji rows are its homographs (オン is ＯＮ, not 恩), so they go.
      No lemma means the same: callers pass one only when it differs from the
      front, and オン's lemma is オン.

    Rules A and A′ always keep the rows they matched on, so neither can empty a
    word. Any other case (kanji query with no term-exact row — reading matches
    against a kanji query are impossible) leaves the set intact.
    """
    term_exact = [term == word for term, _ in rows]
    lemma_exact = [term == lemma for term, _ in rows] if lemma and lemma != word else []
    if any(lemma_exact) and (is_hiragana_only(word) or not any(term_exact)):
        return _with_same_content(rows, lemma_exact)
    if any(term_exact):
        return _with_same_content(rows, term_exact)
    if _is_kana_only(word):
        kanji = [any(_is_kanji(c) for c in term) for term, _ in rows]
        if not is_katakana_only(word):
            return kanji
        latin = [not has_kanji and not _is_kana_only(term) for (term, _), has_kanji in zip(rows, kanji, strict=True)]
        if any(latin) and (not lemma or is_katakana_only(lemma)):
            return latin
        return [a or b for a, b in zip(kanji, latin, strict=True)]
    return [True] * len(rows)


def _with_same_content(rows: list[tuple[str, str]], matched: list[bool]) -> list[bool]:
    """``matched`` widened to every row whose content a matched row already carries."""
    contents = {content for (_, content), hit in zip(rows, matched, strict=True) if hit}
    return [hit or content in contents for (_, content), hit in zip(rows, matched, strict=True)]


def _nfc(value: str) -> str:
    """Term-key fold for Japanese: NFC only (schema v6)."""
    return unicodedata.normalize("NFC", value)


# The key-folding seam. Every import/query helper below takes a keyword-only
# ``keys: DictKeyFolding | None``; ``None`` selects the Japanese pair above, which
# is what every existing caller and every committed index was built with. Folding
# is a strategy, NEVER stored schema — the index stays at SCHEMA_VERSION 6
# whichever folding wrote it.
#
# The two halves must be SYMMETRIC: an index written with one folding and queried
# with another silently returns zero rows (no exception, no log line), so the
# import site and the provider must always be handed the same profile's
# ``dict_keys``.
def _folders(
    keys: DictKeyFolding | None,
) -> tuple[Callable[[str], str], Callable[[str | None], str | None]]:
    """Resolve the (term, reading) folding pair once per call."""
    if keys is None:
        return _nfc, _fold_reading
    return keys.fold_term, keys.fold_reading


def _keep_mask_fn(
    keys: DictKeyFolding | None,
) -> Callable[[str, list[tuple[str, str]], str | None], list[bool]]:
    """Resolve the render-path homograph scope once per call."""
    return _homograph_keep_mask if keys is None else keys.homograph_keep_mask


def _sense_rank_fn(keys: DictKeyFolding | None) -> Callable[[str, str, str | None], int] | None:
    """Resolve the profile's optional row rank once per call.

    Optional profile capability, probed like ``term_variants``, and called as
    ``sense_rank(content, tags, pos)``: the row's content and tags, and the
    part of speech of the token being defined (``None`` when no token is in
    hand). A language whose dictionary carries rows stating no live sense of
    their own — zh's CC-CEDICT surname, archaic-only and cross-reference rows —
    ranks them after the rows that do; a wty language ranks the rows of the
    token's own part of speech first and its proper-name rows last. Either way
    it reorders only among the rows already sharing a term/reading priority.
    ``None`` (the Japanese pair and every profile without the method) leaves
    the SQL cascade untouched.
    """
    return None if keys is None else getattr(keys, "sense_rank", None)


def _term_rows_match_reading(keys: DictKeyFolding | None) -> bool:
    """Whether the profile's form lookup (:func:`term_rows`) also matches the reading column.

    Optional profile capability, probed like ``sense_rank``. wty-ro-en keys its
    form rows without diacritics and stores the real spelling as the reading
    (``lasa`` / ``lasă`` -> ``lăsa``), so those rows answer only through that
    column, as they do on the definition lookup (``_LOOKUP_SQL``). ``False`` for
    the Japanese pair and every profile without the attribute: their passes read
    exact headwords.
    """
    return bool(getattr(keys, "term_rows_match_reading", False))


def _splice_row_fits(keys: DictKeyFolding | None, pos: str | None) -> Callable[[str], bool] | None:
    """The test a spliced target lemma row's ``tags`` must pass for one token, or ``None`` to splice every row.

    Optional profile capability, probed like ``sense_rank`` and called as
    ``splice_row_fits(tags, pos)``: whether the form-row splice may read a
    target lemma row with these tags for a token of this part of speech.
    wty-sl-en files ``mȃma`` as a form of the verb ``imeti``, and a noun card
    must not read "to have" (``SlovenianDictKeys``). ``None`` with no token
    part of speech in hand (the curator, a backfill without a stored Pos) and
    for every profile without the method.
    """
    fits = getattr(keys, "splice_row_fits", None)
    if fits is None or pos is None:
        return None
    return lambda tags: bool(fits(tags, pos))


def _connect_for_bulk_write(db_path: Path) -> sqlite3.Connection:
    """Open *db_path* tuned for a one-shot bulk load.

    Importers write into a staging database that is renamed into place only
    after the whole import succeeds, so durability during the load buys nothing:
    a crash leaves staging bytes that are discarded, never a promoted index. The
    defaults (rollback journal, ``synchronous=FULL``) cost an fsync per batch
    and a journal write per page for exactly that discarded state.
    """
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-16000")
    return conn


def create_index(db_path: Path, *, with_lookup_indexes: bool = True) -> None:
    """Create a fresh dictionary index at db_path. Idempotent (uses IF NOT EXISTS).

    ``with_lookup_indexes=False`` creates the tables only, leaving ``idx_term``
    and ``idx_reading`` to :func:`create_lookup_indexes` after the rows land.
    Importers use it; every other caller gets the fully indexed database the
    default has always produced.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        conn.executescript(_SCHEMA_SQL if with_lookup_indexes else _TABLES_SQL)
        conn.commit()
    finally:
        conn.close()


def create_lookup_indexes(db_path: Path) -> None:
    """Build the ``entries`` lookup indexes. Idempotent (uses IF NOT EXISTS).

    Building once over a populated table is markedly cheaper than maintaining
    the same two B-trees across every insert, so importers defer to this.
    """
    conn = _connect_for_bulk_write(db_path)
    try:
        conn.executescript(_LOOKUP_INDEXES_SQL)
        conn.commit()
    finally:
        conn.close()


def ensure_sequence_index(db_path: Path) -> None:
    """Create any missing lookup index (notably ``idx_sequence``) on an
    existing index file. v6 indexes imported before redirect resolution lack
    ``idx_sequence`` and pay a full table scan per redirect batch; this
    backfills it once, without a schema bump (the data is correct). Refreshes
    the ``meta.json`` sidecar mtime so the fast path is not invalidated by the
    write.

    Raises on failure (read-only filesystem, locked DB) — this function does
    NOT swallow; the caller (``IndexedDictProvider.load()``) catches and logs
    so the scan fallback stays correct instead of failing the whole load."""
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(_LOOKUP_INDEXES_SQL)
        conn.commit()
    finally:
        conn.close()
    sidecar = db_path.parent / "meta.json"
    if sidecar.is_file():
        sidecar.touch()


def bulk_insert(
    db_path: Path,
    rows: Iterable[DictRow],
    batch_size: int = 5000,
    *,
    progress: Callable[[int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    keys: DictKeyFolding | None = None,
    content_dict: bytes | None = None,
) -> int:
    """Insert rows in batched transactions. Returns total inserted.

    ``progress`` receives the cumulative inserted-row count after each
    ``executemany``. ``cancel_check`` is polled before each batch and aborts
    with ``OperationCancelled("Import cancelled")`` when true.

    ``keys`` folds the term/reading key columns; ``None`` is the Japanese pair
    (NFC term, hiragana-folded reading) every committed index was written with.
    Whatever writes an index MUST be queried with the same folding — see
    :func:`_folders`.

    ``content`` is stored deflated against the index's one preset dictionary
    (``content_dict``), fixed by the first insert: ``content_dict`` when the
    caller built it, else one sampled from the first
    ``_CONTENT_DICT_SAMPLE_ROWS`` rows. A row whose content is already bytes
    was encoded against ``content_dict`` and is stored as it is.

    The sqlite3 `with` context manager commits/rolls back but does NOT close
    the connection — we close explicitly so the db file is not held open
    across the importer's staging-dir cleanup (matters on Windows).
    """
    fold_t, fold_r = _folders(keys)
    total = 0
    conn = _connect_for_bulk_write(db_path)
    try:
        stored = conn.execute("SELECT data FROM content_dict").fetchone()
        if stored is not None:
            if content_dict is not None and content_dict != stored[0]:
                raise ValueError(f"{db_path} already holds rows deflated against another preset dictionary")
            content_dict = cast(bytes, stored[0])
        else:
            if content_dict is None:
                rows = iter(rows)
                head = list(itertools.islice(rows, _CONTENT_DICT_SAMPLE_ROWS))
                content_dict = build_content_dict([row.content for row in head if isinstance(row.content, str)])
                rows = itertools.chain(head, rows)
            conn.execute("INSERT INTO content_dict (data) VALUES (?)", (content_dict,))
        codec = ContentCodec(content_dict)
        batch: list[tuple] = []

        def flush_batch() -> None:
            nonlocal total
            if not batch:
                return
            if cancel_check is not None and cancel_check():
                raise OperationCancelled("Import cancelled")
            conn.executemany(
                "INSERT INTO entries (term, reading, content, tags, rules, score, sequence) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                batch,
            )
            total += len(batch)
            batch.clear()
            if progress is not None:
                progress(total)

        for row in rows:
            # reading is stored hiragana-folded so katakana/hiragana readings
            # collate to one key (schema v3); lookup folds the query side too.
            batch.append(
                (
                    _scrub_surrogates(fold_t(row.term)),
                    _scrub_surrogates(fold_r(row.reading)),
                    row.content if isinstance(row.content, bytes) else codec.encode(row.content),
                    _scrub_surrogates(row.tags),
                    _scrub_surrogates(row.rules),
                    row.score,
                    row.sequence,
                )
            )
            if len(batch) >= batch_size:
                flush_batch()
        flush_batch()
        conn.commit()
    finally:
        conn.close()
    return total


def write_tags(db_path: Path, tags: Iterable[TagMeta]) -> int:
    """Insert tag-metadata rows into the ``tags`` table. Returns total written.

    Uses ``INSERT OR REPLACE`` on the ``name`` primary key so a tag appearing in
    more than one ``tag_bank_*.json`` (or duplicated between a tag bank and the
    legacy ``index.json`` ``tagMeta``) collapses to its last-seen definition
    rather than raising. Text fields are surrogate-scrubbed like every other
    write seam (Issue #67).
    """
    total = 0
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO tags (name, category, ord, notes, score) VALUES (?, ?, ?, ?, ?)",
            (
                (
                    _scrub_surrogates(t.name),
                    _scrub_surrogates(t.category),
                    t.ord,
                    _scrub_surrogates(t.notes),
                    t.score,
                )
                for t in tags
            ),
        )
        total = conn.total_changes
        conn.commit()
    finally:
        conn.close()
    return total


def read_tags(conn: sqlite3.Connection) -> dict[str, TagMeta]:
    """Return all tag-metadata rows keyed by tag name.

    Consumed by the provider's lazy per-dictionary tag cache, which feeds the
    envelope's grammar attribute (``grammar_tags.encode_grammar_tags``) and the
    commonness checks (``row_is_common``, ``commonness_aware``). A dictionary
    with no ``tag_bank`` / legacy ``tagMeta`` simply yields an empty dict (no
    tag then reaches the grammar attribute, and no row reads as common).
    """
    result: dict[str, TagMeta] = {}
    for name, category, ord_, notes, score in conn.execute("SELECT name, category, ord, notes, score FROM tags"):
        result[name] = TagMeta(
            name=name,
            category=category if category is not None else "",
            ord=ord_ if ord_ is not None else 0,
            notes=notes if notes is not None else "",
            score=float(score) if score is not None else 0.0,
        )
    return result


def write_meta(db_path: Path, items: dict[str, str]) -> None:
    """Upsert meta rows, surrogate-scrubbing each value (Issue #67), and refresh
    the ``meta.json`` sidecar so the next ``read_meta_cached`` avoids re-opening
    SQLite. Thin wrapper over the shared meta writer."""
    _sqlite_index.write_meta(db_path, items, value_transform=_scrub_surrogates)


def read_meta_cached(db_path: Path) -> dict[str, str]:
    """Read meta rows via the ``meta.json`` sidecar when fresh, falling back to
    :func:`read_meta` when the sidecar is missing/stale/corrupt.

    Used by ``DictionaryRegistry.load()`` to skip the SQLite open on startup when
    nothing changed since the last run. Passes the module-level ``read_meta`` so
    tests patching ``...dictionary.storage.read_meta`` observe the fall-through.
    """
    return _sqlite_index.read_meta_cached(db_path, read_meta)


# ---------------------------------------------------------------------------
# Redirect ("pointer") rows — the yomidevs / Jitendex JMdict-family exports.
#
# Those dictionaries emit JMdict search-only spellings (sK/sk keys, e.g.
# お互いさま) as dedicated pointer rows whose whole glossary is "⟶ お互い様"
# (Jitendex 4.7 "redirections"). Their convention, verified exact on both
# catalog dicts (Jitendex 2026-06-06: 136,905/432,643 rows; JMdict 2026-06-28:
# 19,796/523,745): a redirect row's ``sequence`` is the NEGATION of the
# canonical entry's sequence, its content carries the U+27F6 arrow, and no
# real row has either marker. An arrow rendered into a card's definition field
# is junk (nothing to click on a card), so the read paths below splice each
# surviving redirect row's canonical rows in at the redirect's own rank.
# One hop only — targets are positive and a positive row is never a redirect.
# A redirect whose target is absent contributes nothing, so a fully-redirect
# result collapses to a miss and the provider chain (other dicts, deinflection
# fallback) gets its shot.
#
# Both predicate halves are required: a foreign dictionary using negative
# sequences for real content (no arrow) must pass through untouched.
_REDIRECT_ARROW = "⟶"  # ⟶


def _is_redirect_row(content: str, sequence: int | None) -> bool:
    return sequence is not None and sequence < 0 and _REDIRECT_ARROW in content


def _fetch_rows_for_sequences(
    conn: sqlite3.Connection, sequences: list[int]
) -> dict[int, list[tuple[str, str, int | None, str]]]:
    """(content, tags, sequence, rules) rows per requested sequence, each list
    in ``score DESC, sequence, id`` order so a resolved stand-in keeps the
    canonical entry's own internal ranking. Pre-``idx_sequence`` indexes serve
    this with a table scan — batched by the callers and only paid when a
    redirect row actually survived scoping."""
    grouped: dict[int, list[tuple[tuple[int, int], tuple[int, int], int, str, str, int | None, str]]] = {}
    for start in range(0, len(sequences), _EXIST_CHUNK):
        chunk = sequences[start : start + _EXIST_CHUNK]
        placeholders = ", ".join("?" for _ in chunk)
        rows = _glossed(
            conn,
            conn.execute(
                f"SELECT id, content, tags, rules, score, sequence FROM entries WHERE sequence IN ({placeholders})",
                chunk,
            ).fetchall(),
            1,
        )
        for row_id, content, tags, rules, score, sequence in rows:
            grouped.setdefault(sequence, []).append(
                (
                    _score_key(score),
                    _seq_key(sequence),
                    row_id,
                    content,
                    tags if tags is not None else "",
                    sequence,
                    rules if rules is not None else "",
                )
            )
    return {
        seq: [(content, tags, sequence, rules) for _s, _q, _i, content, tags, sequence, rules in sorted(entries)]
        for seq, entries in grouped.items()
    }


def _substitute_redirect_rows(
    conn: sqlite3.Connection,
    rows: list[tuple[str, str, int | None]] | list[tuple[str, str, int | None, str]],
    resolved_by_seq: dict[int, list[tuple[str, str, int | None, str]]] | None = None,
    *,
    with_rules: bool = False,
) -> list[tuple[str, str, int | None]] | list[tuple[str, str, int | None, str]]:
    """Splice each redirect row's canonical rows in at the redirect's own rank.

    ``rows`` are one word's projected, scoped, sorted result tuples —
    ``(content, tags, sequence)`` or, with ``with_rules``,
    ``(content, tags, sequence, rules)`` — BEFORE the ``_LOOKUP_LIMIT`` cap.
    Non-redirect rows keep their positions; a target already spliced for this
    word is not spliced twice. No redirect rows ⇒ input returned as-is, so the
    hot path pays no query. ``resolved_by_seq`` lets ``lookup_many`` share one
    batch-wide fetch; ``None`` fetches for just these rows."""
    targets = list(dict.fromkeys(-row[2] for row in rows if row[2] is not None and _is_redirect_row(row[0], row[2])))
    if not targets:
        return rows
    if resolved_by_seq is None:
        resolved_by_seq = _fetch_rows_for_sequences(conn, targets)
    out: list[tuple[str, str, int | None]] | list[tuple[str, str, int | None, str]] = []
    spliced: set[int] = {
        row[2] for row in rows if row[2] is not None and row[2] > 0 and not _is_redirect_row(row[0], row[2])
    }
    for row in rows:
        if row[2] is None or not _is_redirect_row(row[0], row[2]):
            out.append(row)  # type: ignore[arg-type]
            continue
        target = -row[2]
        if target in spliced:
            continue
        spliced.add(target)
        for content, tags, sequence, rules in resolved_by_seq.get(target, []):
            out.append((content, tags, sequence, rules) if with_rules else (content, tags, sequence))  # type: ignore[arg-type]
    return out


# ---------------------------------------------------------------------------
# Form-of rows — the Wiktionary-derived exports (wty-*, opr-ru-en).
#
# Those dictionaries file every inflected or variant form they know as a row
# tagged ``non-lemma`` whose glossary is a Yomitan deinflection pair
# ``[target, [rules]]``, which the importer stores as the bare target
# (``yomitan_renderer.render_glossary_entry``). As a definition that is a bare
# word, often ANOTHER word (uk зараз -> "зараза", ru потом -> "пот"), under a
# "non-lemma" chip; a form with no other row (vi cảm ơn -> "cám ơn", id dibawa
# -> "bawa") gets no meaning at all. So, over one dictionary's scoped rows for
# one word, the render read paths below:
#
# * drop each form row beside a lemma row, unless the profile's ``sense_rank``
#   puts it strictly AHEAD of every lemma row: the profile has then chosen the
#   form's meaning for this token. With no rank every row ties, so a lemma row
#   always wins. The reading boost does not count: uk and ro file readings on
#   their form rows only, so the boost is what put the form row first.
# * replace each form row still there by the LEMMA rows of the terms it names,
#   at its own rank. One hop, never a target's own form rows (wty also files
#   the reverse pointers, menjual -> dijual, cám ơn -> cảm ơn), each target
#   once. A target the dictionary does not file as a headword adds nothing, so
#   a hit whose targets are all absent collapses to a miss and the profile's
#   variant ladder gets its turn. A profile may also splice only the target
#   rows that fit the token's part of speech (see :func:`_splice_row_fits`);
#   a target with none of those adds nothing either.
#
# Nothing is re-imported: stored rows are read as they are, with the same
# ``form_targets`` the front repair uses. ``term_rows`` (the R36 form lookup)
# stays raw, since its readers need exactly these rows. Only the ``non-lemma``
# tag triggers any of this; JMdict, Jitendex, CC-CEDICT and the CC-Canto
# dictionaries carry none. The importer adds the tag to a row of deinflection
# pairs that ships without it (KRDICT 2.0.0's variant spellings, 케찹 -> 케첩).
_RowRank = Callable[[str, str], int]
#: One projected result row: ``(content, tags, sequence)``, or with ``rules`` appended.
_Row = TypeVar("_Row", tuple[str, str, int | None], tuple[str, str, int | None, str])


def _bound_rank(sense_rank: Callable[[str, str, str | None], int] | None, pos: str | None) -> _RowRank | None:
    """The profile's row rank for one token's part of speech, over ``(content, tags)``."""
    if sense_rank is None:
        return None
    return lambda content, tags: sense_rank(content, tags, pos)


def _drop_shadowed_form_rows(rows: list[_Row], rank: _RowRank | None) -> list[_Row]:
    """Drop the form rows a lemma row shadows (see the section comment); input as-is when none."""
    lemma = [is_lemma_row(row[1]) for row in rows]
    if all(lemma) or not any(lemma):
        return rows
    if rank is None:
        return [row for row, is_lemma in zip(rows, lemma, strict=True) if is_lemma]
    best = min(rank(row[0], row[1]) for row, is_lemma in zip(rows, lemma, strict=True) if is_lemma)
    return [row for row, is_lemma in zip(rows, lemma, strict=True) if is_lemma or rank(row[0], row[1]) < best]


def _form_row_targets(rows: list[_Row], fold_term: Callable[[str], str]) -> list[str]:
    """The folded terms the form rows among ``rows`` name, first-seen order, deduped."""
    return list(
        dict.fromkeys(fold_term(target) for row in rows if not is_lemma_row(row[1]) for target in form_targets(row[0]))
    )


def _fetch_lemma_rows_for_terms(
    conn: sqlite3.Connection, terms: list[str]
) -> dict[str, list[tuple[str, str, int | None, str]]]:
    """(content, tags, sequence, rules) LEMMA rows per exact (already folded) term,
    each list in ``score DESC, sequence, id`` order. A term with none is absent."""
    found: dict[str, list[tuple[str, str, int | None, str]]] = {}
    for start in range(0, len(terms), _EXIST_CHUNK):
        chunk = terms[start : start + _EXIST_CHUNK]
        placeholders = ", ".join("?" for _ in chunk)
        rows = _glossed(
            conn,
            conn.execute(
                f"SELECT term, content, tags, sequence, rules FROM entries WHERE term IN ({placeholders}) "
                "ORDER BY score DESC, sequence, id",
                chunk,
            ).fetchall(),
            1,
        )
        for term, content, tags, sequence, rules in rows:
            tags_val = tags if tags is not None else ""
            if is_lemma_row(tags_val):
                found.setdefault(term, []).append((content, tags_val, sequence, rules if rules is not None else ""))
    return found


def _splice_form_rows(
    conn: sqlite3.Connection,
    rows: list[_Row],
    lemma_rows_by_term: dict[str, list[tuple[str, str, int | None, str]]] | None = None,
    *,
    fold_term: Callable[[str], str],
    rank: _RowRank | None,
    row_fits: Callable[[str], bool] | None = None,
) -> list[_Row]:
    """Replace each form row by its targets' lemma rows (see the section comment).

    Same contract as :func:`_substitute_redirect_rows`: no form row ⇒ input
    returned as-is with no query; ``lemma_rows_by_term`` lets ``lookup_many``
    share one batch-wide fetch. A spliced row takes the shape of ``rows`` (its
    ``rules`` only when they carry theirs). The targets of a run of form rows
    are ranked together under the token's own ``rank``, target then index order
    inside a rank, as one lookup of them would be: uk ``мене`` (PRON) names
    ``Мен`` before ``я``, and the pronoun must still lead. ``row_fits`` (from
    :func:`_splice_row_fits`) keeps only the target rows whose tags pass it;
    ``None`` keeps them all."""
    targets = _form_row_targets(rows, fold_term)
    if not targets:
        return rows
    if lemma_rows_by_term is None:
        lemma_rows_by_term = _fetch_lemma_rows_for_terms(conn, targets)

    def ranked(run: list[_Row]) -> list[_Row]:
        return run if rank is None else sorted(run, key=lambda r: rank(r[0], r[1]))

    out: list[_Row] = []
    run: list[_Row] = []
    spliced: set[str] = set()
    for row in rows:
        if is_lemma_row(row[1]):
            out += ranked(run) + [row]
            run = []
            continue
        for target in dict.fromkeys(fold_term(name) for name in form_targets(row[0])):
            if target in spliced:
                continue
            spliced.add(target)
            run.extend(
                cast(_Row, target_row[: len(row)])
                for target_row in lemma_rows_by_term.get(target, [])
                if row_fits is None or row_fits(target_row[1])
            )
    return out + ranked(run)


def lookup(
    conn: sqlite3.Connection,
    word: str,
    reading: str | None = None,
    lemma: str | None = None,
    *,
    keys: DictKeyFolding | None = None,
    pos: str | None = None,
) -> list[tuple[str, str, int | None]]:
    """Return up to ``_LOOKUP_LIMIT`` (content, tags, sequence) triples matching
    word (term or folded reading), reading-boosted then ranked.

    ``reading`` is the token's contextual kana reading (e.g. ``w.lemma_reading``)
    and acts as a ranking BOOST only: rows whose stored reading equals it sort
    first, the rest survive below. ``None`` = wildcard (no boost) = 4.6 behavior.

    ``lemma`` is the token's UniDic lemma; it feeds the Rule A′ homograph scope
    (see :func:`_homograph_keep_mask`) so a kana front (ゆう, lemma 言う) keeps
    its own lexeme's rows instead of every same-reading homograph. ``None``
    keeps pre-A′ behavior.

    ``pos`` is the token's part of speech (``TokenizedWord.pos``), handed to the
    profile's optional row rank (see :func:`_sense_rank_fn`) and its optional
    splice test (see :func:`_splice_row_fits`); inert without either.

    Readings are stored hiragana-folded, so the reading-match WHERE clause binds
    the folded query word and the boost binds the folded contextual reading,
    while the term comparison (and the ``(term = ?)`` priority tiebreak) binds the
    raw word — a katakana query still matches a kanji headword's folded reading
    (schema v3, touch point a).

    ``keys`` folds both key spaces; ``None`` is the Japanese pair this index was
    written with (see :func:`_folders`).
    """
    fold_t, fold_r = _folders(keys)
    word = fold_t(word)
    folded_word = fold_r(word)
    folded_boost = fold_r(reading)
    normalized_lemma = fold_t(lemma) if lemma else None
    rows = _glossed(conn, conn.execute(_LOOKUP_SQL, (word, folded_word, word, folded_boost)).fetchall(), 0)
    # rows: (content, tags, sequence, term, reading). Scope homographs (Rule
    # A/A′/B) over the ORDER BY-sorted candidate set, THEN apply the pool cap —
    # matching the filter-before-cap order ``lookup_many`` uses. Row-for-row
    # equal to ``lookup_many`` on every input: neither fetch caps rows in SQL
    # (see the ``_LOOKUP_LIMIT`` comment above).
    keep = _keep_mask_fn(keys)(word, [(row[3], row[0]) for row in rows], normalized_lemma)
    kept = [row for row, k in zip(rows, keep, strict=True) if k]
    sense_rank = _sense_rank_fn(keys)
    if sense_rank is not None:
        # Stable re-sort on the ORDER BY's own two leading keys plus the rank,
        # so score/sequence/id order survives untouched and a row can only
        # move among the rows sharing its term/reading priority.
        kept.sort(
            key=lambda row: (
                0 if row[3] == word else 1,
                _reading_priority(fold_r(row[4]), folded_boost),
                sense_rank(row[0], row[1], pos),
            )
        )
    # Form-of and redirect substitution BEFORE the pool cap (matching
    # lookup_many) so a resolved entry can't be truncated by its own pointer row.
    rank = _bound_rank(sense_rank, pos)
    rows3 = _drop_shadowed_form_rows([(row[0], row[1], row[2]) for row in kept], rank)
    rows3 = _splice_form_rows(conn, rows3, fold_term=fold_t, rank=rank, row_fits=_splice_row_fits(keys, pos))
    projected = _substitute_redirect_rows(conn, rows3)
    return projected[:_LOOKUP_LIMIT]  # type: ignore[return-value]


def lookup_with_rules(
    conn: sqlite3.Connection, word: str, *, keys: DictKeyFolding | None = None, pos: str | None = None
) -> list[tuple[str, str, int | None, str]]:
    """Return (content, tags, sequence, rules) rows matching ``word`` by term or
    folded reading, ranked like :func:`lookup` (no reading boost).

    The lookup-miss fallback (plan item 5.2) probes deinflection/variant
    candidates through this so it can POS-check each row's ``rules`` before
    rendering. A NULL/absent ``rules`` column normalises to ``""`` (accept
    unconditionally at the caller). Katakana folding matches ``lookup``: a
    katakana candidate still matches a kanji headword's hiragana-folded reading.

    ``pos`` is the part of speech of the token the candidate was derived from,
    handed only to the profile's optional splice test (see
    :func:`_splice_row_fits`): sl ``mamo`` (a form of the verb ``imeti``) must
    not read "to have" for the noun ``mama``. The row rank stays the no-token
    one. ``None`` (the curator, a backfill) splices every target row.

    ``keys`` folds both key spaces; ``None`` is the Japanese pair (see
    :func:`_folders`).
    """
    fold_t, fold_r = _folders(keys)
    word = fold_t(word)
    folded_word = fold_r(word)
    rows = _glossed(conn, conn.execute(_LOOKUP_RULES_SQL, (word, folded_word, word)).fetchall(), 0)
    # rows: (content, tags, sequence, rules, term). Render-side, so scope
    # homographs (Rule A/B) then apply the pool cap, mirroring ``lookup``.
    keep = _keep_mask_fn(keys)(word, [(row[4], row[0]) for row in rows], None)
    kept = [row for row, k in zip(rows, keep, strict=True) if k]
    sense_rank = _sense_rank_fn(keys)
    if sense_rank is not None:
        # Same rank as ``lookup``, over this SQL's one leading key (it binds no
        # reading boost): a card reached through the variant fallback opens on
        # the same row a direct hit with no token in hand would.
        kept.sort(key=lambda row: (0 if row[4] == word else 1, sense_rank(row[0], row[1], None)))
    rank = _bound_rank(sense_rank, None)
    rows4 = _drop_shadowed_form_rows(
        [(row[0], row[1], row[2], row[3] if row[3] is not None else "") for row in kept], rank
    )
    rows4 = _splice_form_rows(conn, rows4, fold_term=fold_t, rank=rank, row_fits=_splice_row_fits(keys, pos))
    projected = _substitute_redirect_rows(conn, rows4, with_rules=True)
    return projected[:_LOOKUP_LIMIT]  # type: ignore[return-value]


# sqlite's default SQLITE_MAX_VARIABLE_NUMBER is 999. attest_detail's
# term-only arm (include_readings=False) binds each word ONCE (a single
# ``term IN (...)`` clause), so a chunk of _BIND_CHUNK words stays
# comfortably under the cap even with room to spare. The reading-inclusive
# arm binds each word twice (term IN + reading IN) and uses the smaller
# _ATTEST_READING_CHUNK instead — see that constant.
_BIND_CHUNK = 450

# lookup_many binds 3 placeholders per word (req_idx, term, folded term) into
# ONE UNION ALL statement, so the 999-variable cap is not the binding
# constraint here. The chunk stays deliberately small because each word's
# subquery is UNBOUNDED (see lookup_many): fewer words per round trip is what
# bounds how many hyper-common-reading collisions can compound into one
# fetchall() of full-content rows.
_LOOKUP_MANY_CHUNK = 150

# attest_detail must see EVERY attesting row per word (commonness/quality
# verdicts need completeness, unlike lookup_many's _LOOKUP_LIMIT display
# pool). Batching fewer words per round trip bounds how many separate
# common-reading collisions can compound into one fetchall() — the term-only
# arm keeps _BIND_CHUNK since an exact headword repeating at that scale is far
# rarer.
_ATTEST_READING_CHUNK = 100


def lookup_many(
    conn: sqlite3.Connection,
    pairs: list[tuple[str, str | None]],
    scope_homographs: bool = True,
    lemmas: dict[str, str] | None = None,
    *,
    keys: DictKeyFolding | None = None,
    pos: dict[str, str] | None = None,
) -> dict[str, list[tuple[str, str, int | None]]]:
    """Batch variant of :func:`lookup`.

    ``pairs`` is a list of ``(word, reading | None)`` — each word's contextual
    reading boosts *that word's own bucket* (``None`` = wildcard, no boost).
    Runs ONE query per chunk — a ``UNION ALL`` of one ``_LOOKUP_SQL``-shaped
    subquery per word — instead of one query per word, then reproduces
    ``_LOOKUP_SQL``'s ordering and the pool cap in Python so each per-word
    result is byte-identical, row-for-row, to ``lookup(conn, word, reading)``
    on every input. The per-word fetch is unbounded on purpose: see the
    ``_LOOKUP_LIMIT`` comment for why a SQL row cap cannot preserve that
    parity.

    ``lemmas`` optionally maps a requested word to its token's UniDic lemma,
    threaded into the Rule A′ homograph scope per word (see
    :func:`_homograph_keep_mask`); inert when ``scope_homographs`` is False.
    ``pos`` likewise maps a requested word to its token's part of speech, handed
    to the profile's row rank and splice test per word (see :func:`lookup`).

    ``scope_homographs`` (default ``True``) applies the render-path Rule A/B
    homograph scope (:func:`_homograph_keep_mask`) per word before the sort/cap,
    matching ``lookup``. Set it ``False`` for the existence/attestation probes
    (``has_offline_definitions`` and the kana-recovery attest path) that must keep
    the historical unfiltered term-OR-reading semantics — otherwise a kana-front
    card attested only via a kana-term reading row would silently vanish. With it
    ``False`` this function is byte-identical to its pre-U2 behavior.

    Returns a dict keyed by every requested word (duplicate words collapse to the
    first reading seen). A word with no matches maps to ``[]``, mirroring
    ``lookup``'s empty-result case.

    ``keys`` folds both key spaces; ``None`` is the Japanese pair (see
    :func:`_folders`).
    """
    fold_t, fold_r = _folders(keys)
    keep_mask = _keep_mask_fn(keys)
    sense_rank = _sense_rank_fn(keys)
    # Preserve first-seen order; collapse duplicate words to one bucket (first
    # reading wins, matching the caller's own word-level dedup).
    unique_pairs: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for word, reading in pairs:
        if word not in seen:
            seen.add(word)
            unique_pairs.append((word, reading))

    result: dict[str, list[tuple[str, str, int | None]]] = {w: [] for w, _ in unique_pairs}
    if not unique_pairs:
        return result

    normalized_by_word = {word: fold_t(word) for word, _ in unique_pairs}

    # Per-word folded boost reading (hiragana-folded to match stored readings);
    # None keeps the wildcard (no-boost) ordering for that word.
    boost_by_word: dict[str, str | None] = {w: fold_r(r) for w, r in unique_pairs}
    pos_by_word = pos or {}
    unique_words = [w for w, _ in unique_pairs]

    for start in range(0, len(unique_words), _LOOKUP_MANY_CHUNK):
        chunk = unique_words[start : start + _LOOKUP_MANY_CHUNK]

        # One _LOOKUP_SQL-shaped subquery per word, tagged with its position in
        # ``chunk`` (req_idx) so each fetched row can be routed back to its own
        # word without any reverse-mapping: a row satisfies exactly the
        # subquery that fetched it, term match or reading match, collapsed to
        # one row per word by SQL's own ``OR`` (matching _LOOKUP_SQL's
        # "term=? OR reading=?" semantics — a dual-match row still appears
        # once). The fetch is deliberately unbounded, exactly as ``lookup``'s
        # is: a SQL row cap would truncate BEFORE homograph scoping and could
        # hide a survivor ranked past it. Ordering is reproduced in Python
        # below, so no ORDER BY is needed here either.
        subqueries: list[str] = []
        params: list[object] = []
        for idx, w in enumerate(chunk):
            normalized = normalized_by_word[w]
            # Readings are stored hiragana-folded, so the reading-match bind
            # must be the folded query word (touch point b) — a katakana
            # requested word still fetches the row whose folded reading it
            # matches.
            folded_term = fold_r(normalized)
            subqueries.append(
                "SELECT ? AS req_idx, id, term, reading, content, tags, score, sequence FROM entries "
                "WHERE term = ? OR reading = ?"
            )
            params.extend([idx, normalized, folded_term])
        sql = " UNION ALL ".join(subqueries)
        rows = _glossed(conn, conn.execute(sql, params).fetchall(), 4)

        # Bucket each fetched row under its own req_idx-tagged word. Each entry
        # carries the sort keys that reproduce _LOOKUP_SQL's
        # "ORDER BY (term=?) DESC, COALESCE(reading=?, 0) DESC, score DESC, sequence", plus a
        # final ``id`` tiebreak:
        #   * term_priority: 0 when this row's term equals the word (DESC puts
        #     term matches first), else 1.
        #   * reading_priority: mirrors the reading boost
        #     ``COALESCE(reading=?, 0) DESC`` against THIS word's contextual
        #     reading (0 match / 1 differ or NULL; constant when the word has no
        #     boost). See _reading_priority.
        #   * sense_rank: the profile's optional row rank over this row's
        #     content and tags and THIS word's token POS (see _sense_rank_fn);
        #     constant 0 without one, so the cascade is unchanged for every
        #     profile that has none.
        #   * score_key: (is_null, -score) mirrors ``score DESC`` with NULL last.
        #   * _seq_key(sequence): NULL-aware ascending sequence tiebreak.
        #   * row_id: SQLite resolves equal (priority, score, sequence) ties by
        #     rowid ascending under the single-word query's MULTI-INDEX OR plan;
        #     replaying it here keeps lookup_many byte-identical to lookup.
        buckets: dict[
            str, list[tuple[int, int, int, tuple[int, int], tuple[int, int], int, str, str, str, int | None]]
        ] = {w: [] for w in chunk}
        for req_idx, row_id, term, reading, content, tags, score, sequence in rows:
            w = chunk[req_idx]
            tags_val = tags if tags is not None else ""
            folded_reading = fold_r(reading)
            seq_key = _seq_key(sequence)
            score_key = _score_key(score)
            term_priority = 0 if term == normalized_by_word[w] else 1
            reading_priority = _reading_priority(folded_reading, boost_by_word[w])
            rank = sense_rank(content, tags_val, pos_by_word.get(w)) if sense_rank is not None else 0
            buckets[w].append(
                (term_priority, reading_priority, rank, score_key, seq_key, row_id, term, content, tags_val, sequence)
            )

        pending: dict[str, list[tuple[str, str, int | None]]] = {}
        for w, entries in buckets.items():
            if scope_homographs:
                # Filter BEFORE sort/cap: order-independent per-row predicate, so
                # scoping then sorting equals ``lookup``'s scope-the-sorted-set.
                # e[6]=term, e[7]=content (see the entry tuple above).
                raw_lemma = (lemmas or {}).get(w)
                normalized_lemma = fold_t(raw_lemma) if raw_lemma else None
                keep = keep_mask(normalized_by_word[w], [(e[6], e[7]) for e in entries], normalized_lemma)
                entries = [e for e, k in zip(entries, keep, strict=True) if k]
            entries.sort(key=lambda e: (e[0], e[1], e[2], e[3], e[4], e[5]))
            pending[w] = _drop_shadowed_form_rows(
                [(content, tags, seq) for *_keys, content, tags, seq in entries],
                _bound_rank(sense_rank, pos_by_word.get(w)),
            )

        # Form-of substitution BEFORE the pool cap, sharing ONE lemma-row fetch
        # across the chunk; per-word splice order matches ``lookup``'s.
        form_targets_in_chunk = list(
            dict.fromkeys(target for rows3 in pending.values() for target in _form_row_targets(rows3, fold_t))
        )
        lemma_rows_by_term = _fetch_lemma_rows_for_terms(conn, form_targets_in_chunk) if form_targets_in_chunk else {}
        for w, rows3 in pending.items():
            pending[w] = _splice_form_rows(
                conn,
                rows3,
                lemma_rows_by_term,
                fold_term=fold_t,
                rank=_bound_rank(sense_rank, pos_by_word.get(w)),
                row_fits=_splice_row_fits(keys, pos_by_word.get(w)),
            )

        # Redirect substitution BEFORE the pool cap, sharing ONE target fetch
        # across the whole chunk (a table scan on pre-idx_sequence indexes must
        # not repeat per word). Per-word splice order matches ``lookup``'s, so
        # the lookup == lookup_many parity invariant survives.
        chunk_targets = list(
            dict.fromkeys(
                -row[2]
                for rows3 in pending.values()
                for row in rows3
                if row[2] is not None and _is_redirect_row(row[0], row[2])
            )
        )
        resolved_by_seq = _fetch_rows_for_sequences(conn, chunk_targets) if chunk_targets else {}
        for w, rows3 in pending.items():
            substituted = _substitute_redirect_rows(conn, rows3, resolved_by_seq)
            result[w] = substituted[:_LOOKUP_LIMIT]  # type: ignore[assignment]

    return result


# terms_exist binds each term ONCE (single-column IN), so the chunk can be
# larger than _BIND_CHUNK while staying under sqlite's default
# SQLITE_MAX_VARIABLE_NUMBER of 999.
_EXIST_CHUNK = 900


def terms_exist(conn: sqlite3.Connection, terms: list[str], *, keys: DictKeyFolding | None = None) -> set[str]:
    """Return the subset of ``terms`` present as an exact ``entries.term`` match.

    Reading-column matches deliberately do NOT count: the compound matcher
    asks "is this string a dictionary headword", not "can this kana string
    be looked up somehow". Matching on reading would attest every kana
    sequence that happens to be some entry's reading and cause spurious
    token merges.

    ``keys`` folds the term key; ``None`` is the Japanese pair (see
    :func:`_folders`).
    """
    fold_t, _fold_r = _folders(keys)
    unique = list(dict.fromkeys(terms))
    normalized = {term: fold_t(term) for term in unique}
    requested_by_term: dict[str, list[str]] = {}
    for requested, term in normalized.items():
        requested_by_term.setdefault(term, []).append(requested)
    canonical_terms = list(requested_by_term)
    found: set[str] = set()
    for start in range(0, len(canonical_terms), _EXIST_CHUNK):
        chunk = canonical_terms[start : start + _EXIST_CHUNK]
        placeholders = ", ".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT DISTINCT term FROM entries WHERE term IN ({placeholders})",
            chunk,
        ).fetchall()
        for (term,) in rows:
            found.update(requested_by_term.get(term, ()))
    return found


def term_rows(
    conn: sqlite3.Connection, terms: list[str], *, keys: DictKeyFolding | None = None
) -> dict[str, list[tuple[str, str]]]:
    """``(content, tags)`` rows for each exact ``entries.term`` match, best entry first.

    Companion to :func:`terms_exist` for the R36 form lookup (spec Appendix F.2): "what does the
    dictionary say under this exact headword". Reading-column matches deliberately do NOT count,
    the same rule and for the same reason as :func:`terms_exist`. No homograph scope and no display
    cap: this is a read for a language's morphology pass, not for a card, and a form row the scope
    would drop is exactly the row the pass needs.

    A term with NO rows is ABSENT from the result, exactly as :func:`terms_readings` leaves an
    unattested term out. That absence is load-bearing: ``DefinitionService``'s chain walk subtracts
    the answered terms from its remaining list, so an empty-list entry would mark the term answered
    and every provider after the first would be skipped.

    Keys that declare ``term_rows_match_reading`` (see :func:`_term_rows_match_reading`) also get the
    rows whose reading equals the folded term, after its term matches and each row once: the
    ``term = ? OR reading = ?`` of ``_LOOKUP_SQL``. When a form row is spelt as the term (its reading,
    or its key when it has none), the form rows spelt otherwise are left out: wty-ro-en keys ``păștile``
    as ``pastile``, which is another word.

    ``keys`` folds the term key; ``None`` is the Japanese pair (see :func:`_folders`).
    """
    fold_t, fold_r = _folders(keys)
    unique = list(dict.fromkeys(terms))
    requested_by_term: dict[str, list[str]] = {}
    for requested in unique:
        requested_by_term.setdefault(fold_t(requested), []).append(requested)
    if _term_rows_match_reading(keys):
        return _term_or_reading_rows(conn, requested_by_term, fold_r)
    canonical_terms = list(requested_by_term)
    found: dict[str, list[tuple[str, str]]] = {}
    for start in range(0, len(canonical_terms), _EXIST_CHUNK):
        chunk = canonical_terms[start : start + _EXIST_CHUNK]
        placeholders = ", ".join("?" for _ in chunk)
        rows = _glossed(
            conn,
            conn.execute(
                f"SELECT term, content, tags FROM entries WHERE term IN ({placeholders}) "
                "ORDER BY score DESC, sequence, id",
                chunk,
            ).fetchall(),
            1,
        )
        for term, content, tags in rows:
            for requested in requested_by_term.get(term, ()):
                found.setdefault(requested, []).append((content, tags or ""))
    return found


def _term_or_reading_rows(
    conn: sqlite3.Connection,
    requested_by_term: dict[str, list[str]],
    fold_reading: Callable[[str | None], str | None],
) -> dict[str, list[tuple[str, str]]]:
    """:func:`term_rows` for keys that declare the reading column: term matches first, then reading matches."""
    #: Each term match with whether it is a form row spelt as the term; ``None`` for a lemma row.
    by_term: dict[str, list[tuple[tuple[str, str], bool | None]]] = {}
    by_reading: dict[str, list[tuple[str, str]]] = {}
    canonical_terms = list(requested_by_term)
    # Two binds per term (term IN + reading IN), so _BIND_CHUNK terms stay under sqlite's 999 cap.
    for start in range(0, len(canonical_terms), _BIND_CHUNK):
        chunk = canonical_terms[start : start + _BIND_CHUNK]
        readings = [fold_reading(term) for term in chunk]
        requested_by_reading: dict[str, list[str]] = {}
        for term, reading in zip(chunk, readings, strict=True):
            if reading is not None:
                requested_by_reading.setdefault(reading, []).extend(requested_by_term[term])
        placeholders = ", ".join("?" for _ in chunk)
        rows = _glossed(
            conn,
            conn.execute(
                f"SELECT term, reading, content, tags FROM entries "
                f"WHERE term IN ({placeholders}) OR reading IN ({placeholders}) ORDER BY score DESC, sequence, id",
                (*chunk, *readings),
            ).fetchall(),
            2,
        )
        in_chunk = set(chunk)
        for term, reading, content, tags in rows:
            row = (content, tags or "")
            term_hits = requested_by_term[term] if term in in_chunk else []
            spelt = None if is_lemma_row(row[1]) else (reading or term) == term
            for requested in term_hits:
                by_term.setdefault(requested, []).append((row, spelt))
            for requested in requested_by_reading.get(reading, []) if reading is not None else []:
                if requested not in term_hits:
                    by_reading.setdefault(requested, []).append(row)
    found: dict[str, list[tuple[str, str]]] = {}
    for requested in {**by_term, **by_reading}:
        hits = by_term.get(requested, [])
        exact = any(spelt for _row, spelt in hits)
        found[requested] = [row for row, spelt in hits if not exact or spelt is not False]
        found[requested] += by_reading.get(requested, [])
    return found


def terms_readings(conn: sqlite3.Connection, terms: list[str]) -> dict[str, list[str]]:
    """Attested readings per exact headword, best-first (entry ``score`` DESC).

    Companion to :func:`terms_exist` for the merged-compound reading
    attestation pass (``morphology.attest_merged_readings``): "which readings
    does the dictionary attest for this exact headword". Rows with a NULL or
    empty reading are skipped — some JMdict variant-form rows (mazegaki せん越,
    katakana ケガ人) ship no reading and can attest nothing. Readings come back
    as stored (hiragana-folded at import via ``_fold_reading``), deduped,
    score-ordered so index 0 is the dictionary's best entry for the term.
    """
    unique = list(dict.fromkeys(terms))
    requested_by_term: dict[str, list[str]] = {}
    for requested in unique:
        requested_by_term.setdefault(unicodedata.normalize("NFC", requested), []).append(requested)
    canonical_terms = list(requested_by_term)
    found: dict[str, list[str]] = {}
    for start in range(0, len(canonical_terms), _EXIST_CHUNK):
        chunk = canonical_terms[start : start + _EXIST_CHUNK]
        placeholders = ", ".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT term, reading FROM entries WHERE term IN ({placeholders}) "
            "AND reading IS NOT NULL AND reading != '' ORDER BY score DESC",
            chunk,
        ).fetchall()
        for term, reading in rows:
            for requested in requested_by_term.get(term, ()):
                readings = found.setdefault(requested, [])
                if reading not in readings:
                    readings.append(reading)
    return found


def row_reading(conn: sqlite3.Connection, term: str, content: str, *, keys: DictKeyFolding | None = None) -> str:
    """The stored reading of *term*'s row holding *content*, best row first; ``""`` when it has none.

    For a caller holding a row a lookup returned, whose result tuples carry no
    reading. ``keys`` folds the term key; ``None`` is the Japanese pair (see
    :func:`_folders`).
    """
    fold_t, _fold_r = _folders(keys)
    rows = _glossed(
        conn,
        conn.execute(
            "SELECT reading, content FROM entries WHERE term = ? ORDER BY score DESC, sequence, id", (fold_t(term),)
        ).fetchall(),
        1,
    )
    return next((reading for reading, row_content in rows if reading and row_content == content), "")


def exact_term_sequences(
    conn: sqlite3.Connection,
    pairs: list[tuple[str, str | None]],
    *,
    keys: DictKeyFolding | None = None,
) -> dict[tuple[str, str], set[int]]:
    """Return dictionary sequences for exact ``(term, reading)`` pairs.

    Both columns must match after the normal katakana-to-hiragana reading fold.
    Reading-only lookup hits deliberately do not count: this probe identifies
    lexemes, so a query for ``いでる`` must not inherit ``出でる``'s sequence.
    Rows without a sequence cannot provide stable dictionary identity and are
    omitted.

    A redirect row (negative sequence AND the ``⟶`` arrow, see
    ``_is_redirect_row``) is folded to its canonical (positive) sequence: a kana
    redirect that carries a reading (e.g. あかーん) must share identity with the
    entry it points at, or the orthographic-alias dedup would treat ``-seq`` and
    ``+seq`` as two lexemes. A foreign dictionary's own negative-sequence rows
    (no arrow) are real content and pass through untouched, so ``-N`` and ``+N``
    stay distinct identities for those. Both sides of every identity comparison
    flow through this probe, so the fold is consistent.

    ``keys`` folds both key spaces; ``None`` is the Japanese pair (see
    :func:`_folders`).
    """
    fold_t, fold_r = _folders(keys)
    normalized_pairs: list[tuple[str, str]] = []
    for term, reading in pairs:
        if not term or not reading:
            continue
        folded_reading = fold_r(reading)
        if folded_reading:
            normalized_pairs.append((fold_t(term), folded_reading))
    normalized_pairs = list(dict.fromkeys(normalized_pairs))
    requested = set(normalized_pairs)
    terms = list(dict.fromkeys(term for term, _ in normalized_pairs))
    found: dict[tuple[str, str], set[int]] = {}

    for start in range(0, len(terms), _EXIST_CHUNK):
        chunk = terms[start : start + _EXIST_CHUNK]
        placeholders = ", ".join("?" for _ in chunk)
        rows = _glossed(
            conn,
            conn.execute(
                "SELECT DISTINCT term, reading, sequence, content FROM entries "
                f"WHERE term IN ({placeholders}) AND reading IS NOT NULL "
                "AND reading != '' AND sequence IS NOT NULL",
                chunk,
            ).fetchall(),
            3,
        )
        for term, reading, sequence, content in rows:
            folded_reading = fold_r(reading)
            if folded_reading is None:
                continue
            key = (term, folded_reading)
            if key in requested:
                seq = -sequence if _is_redirect_row(content, sequence) else sequence
                found.setdefault(key, set()).add(seq)

    return found


def attest_detail(
    conn: sqlite3.Connection,
    words: list[str],
    include_readings: bool,
    *,
    keys: DictKeyFolding | None = None,
) -> dict[str, list[AttestRow]]:
    """Per-word attesting rows for the commonness/quality probes (U10 infra).

    For each requested word returns the rows that attest it, each carrying its
    ``rules`` and ``tags`` columns:

    * term-exact rows (``entries.term == word``) — ``match_kind='term'``, ALWAYS.
    * kana reading rows (hiragana-folded ``entries.reading == fold(word)``) —
      ``match_kind='reading'``, only when ``include_readings``. Uses the SAME
      katakana→hiragana fold as :func:`lookup_many`'s reading arm (both the query
      word and the stored reading are folded; readings are stored pre-folded).

    A row matching a word by BOTH term and reading is emitted once, classified
    ``'term'`` (term wins, mirroring ``lookup_many``'s per-word collapse). Every
    requested word is present (``[]`` when unattested); duplicate words collapse
    to one key. Row order within a word is unspecified — this is a probe, not a
    render path; the provider unions into order-independent frozensets.

    ``keys`` folds the query words exactly as the import folded the stored
    terms and readings; ``None`` is the Japanese pair (see :func:`_folders`).
    """
    fold_t, fold_r = _folders(keys)
    unique = list(dict.fromkeys(words))
    result: dict[str, list[AttestRow]] = {w: [] for w in unique}
    if not unique:
        return result

    normalized_by_word = {word: fold_t(word) for word in unique}

    # The reading arm batches fewer words per round trip (see _ATTEST_READING_CHUNK):
    # a common kana reading can attest thousands of rows, and every word sharing
    # a chunk adds its own attesting rows to the SAME fetchall().
    chunk_size = _ATTEST_READING_CHUNK if include_readings else _BIND_CHUNK
    for start in range(0, len(unique), chunk_size):
        chunk = unique[start : start + chunk_size]
        normalized_chunk = [normalized_by_word[word] for word in chunk]
        term_reverse: dict[str, list[str]] = {}
        for requested, normalized in zip(chunk, normalized_chunk, strict=True):
            term_reverse.setdefault(normalized, []).append(requested)
        if include_readings:
            # Readings are stored hiragana-folded, so bind the folded query words
            # (touch point b) and map a reading hit back through the folded key —
            # a katakana requested word still attests via a kanji headword's
            # folded reading (mirrors lookup_many's reading_reverse).
            folded_chunk = [fold_r(w) or "" for w in normalized_chunk]
            reading_reverse: dict[str, list[str]] = {}
            for w, wf in zip(chunk, folded_chunk, strict=True):
                reading_reverse.setdefault(wf, []).append(w)
            placeholders = ", ".join("?" for _ in chunk)
            sql = (
                "SELECT term, reading, rules, tags FROM entries "
                f"WHERE term IN ({placeholders}) OR reading IN ({placeholders})"
            )
            rows = conn.execute(sql, (*normalized_chunk, *folded_chunk)).fetchall()
            for term, reading, rules, tags in rows:
                rules_val = rules if rules is not None else ""
                tags_val = tags if tags is not None else ""
                folded_reading = fold_r(reading)
                # Term wins over reading for the same (row, word) pair.
                matched: dict[str, str] = {}
                for w in term_reverse.get(term, ()):
                    matched[w] = "term"
                if folded_reading is not None:
                    for w in reading_reverse.get(folded_reading, ()):
                        matched.setdefault(w, "reading")
                for w, kind in matched.items():
                    result[w].append(AttestRow(kind, rules_val, tags_val))
        else:
            placeholders = ", ".join("?" for _ in chunk)
            sql = f"SELECT term, rules, tags FROM entries WHERE term IN ({placeholders})"
            for term, rules, tags in conn.execute(sql, normalized_chunk).fetchall():
                for requested in term_reverse.get(term, ()):
                    result[requested].append(
                        AttestRow("term", rules if rules is not None else "", tags if tags is not None else "")
                    )
    return result


# Sort key mirroring SQLite "ORDER BY COALESCE(reading = ?, 0) DESC" for the
# reading boost. With no boost bound (folded_boost is None), the SQL predicate is
# NULL for every row, COALESCE makes it 0, so all rows tie — return a constant.
# With a boost: a row whose folded reading equals it ranks first (SQL true 1);
# a differing reading and a NULL one tie next (SQL false 0, NULL coalesced to 0).
def _reading_priority(folded_row_reading: str | None, folded_boost: str | None) -> int:
    if folded_boost is None:
        return 0
    return 0 if folded_row_reading == folded_boost else 1


# Sort key mirroring SQLite "ORDER BY sequence": NULL sorts before any value.
# (is_not_null, value) where NULL -> (0, 0) sorts ahead of any integer.
def _seq_key(sequence: int | None) -> tuple[int, int]:
    if sequence is None:
        return (0, 0)
    return (1, sequence)


# Sort key mirroring SQLite "ORDER BY score DESC": NULL sorts last.
# (is_null, -score) where a present score -> (0, -score) sorts ahead of any
# NULL -> (1, 0); among present scores, -score ascending == score descending.
# Unreachable in practice (the importer coerces score to int and the schema
# defaults it to 0), but keeps lookup_many byte-identical to the SQL lookup.
def _score_key(score: int | None) -> tuple[int, int]:
    if score is None:
        return (1, 0)
    return (0, -score)
