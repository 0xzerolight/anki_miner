"""Tests for dictionary SQLite storage layer."""

import itertools
import json
import sqlite3
import unicodedata
from pathlib import Path
from unittest.mock import patch

import pytest

from anki_miner.exceptions import SetupError
from anki_miner.languages.registry import get_profile
from anki_miner.services.dictionary.storage import (
    _ATTEST_READING_CHUNK,
    _BIND_CHUNK,
    _LOOKUP_LIMIT,
    _LOOKUP_MANY_CHUNK,
    COMMON_TAG_CATEGORIES,
    SCHEMA_VERSION,
    AttestRow,
    DictRow,
    TagMeta,
    attest_detail,
    bulk_insert,
    create_index,
    create_lookup_indexes,
    exact_term_sequences,
    lookup,
    lookup_many,
    lookup_with_rules,
    open_dictionary,
    read_meta,
    read_meta_cached,
    read_tags,
    row_is_common,
    term_rows,
    terms_exist,
    terms_readings,
    write_meta,
    write_tags,
)
from anki_miner.services.dictionary.yomitan_renderer import render_glossary_entry
from tests.fixtures.dictionary.content_rows import content_row, content_rows


class _ExecSpy:
    """Wrap a real sqlite3 connection to count ``execute`` round-trips.

    lookup_many only calls ``conn.execute``; duck-typed so it can stand in for a
    connection in the structural per-word-round-trip perf guard (plan item 5.1)."""

    def __init__(self, conn):
        self._conn = conn
        self.codec = conn.codec
        self.calls = 0

    def execute(self, *args, **kwargs):
        self.calls += 1
        return self._conn.execute(*args, **kwargs)


class TestCreateIndex:
    def test_creates_tables_and_indexes(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)

        with sqlite3.connect(db_path) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert {"entries", "meta"} <= tables

            indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            assert "idx_term" in indexes
            assert "idx_reading" in indexes

    def test_deferring_lookup_indexes_creates_tables_only(self, tmp_path: Path):
        db_path = tmp_path / "deferred.sqlite"
        create_index(db_path, with_lookup_indexes=False)

        with sqlite3.connect(db_path) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert {"entries", "tags", "meta"} <= tables
            indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            assert "idx_term" not in indexes
            assert "idx_reading" not in indexes

    def test_create_lookup_indexes_completes_a_deferred_schema(self, tmp_path: Path):
        deferred = tmp_path / "deferred.sqlite"
        eager = tmp_path / "eager.sqlite"
        create_index(deferred, with_lookup_indexes=False)
        create_lookup_indexes(deferred)
        create_index(eager)

        def schema(path: Path) -> set[tuple[str, str]]:
            with sqlite3.connect(path) as conn:
                return {
                    (row[0], row[1])
                    for row in conn.execute("SELECT name, type FROM sqlite_master WHERE sql IS NOT NULL")
                }

        # Deferring the index build must land the same schema, not a subset.
        assert schema(deferred) == schema(eager)

    def test_create_lookup_indexes_is_idempotent(self, tmp_path: Path):
        db_path = tmp_path / "twice.sqlite"
        create_index(db_path, with_lookup_indexes=False)
        create_lookup_indexes(db_path)
        create_lookup_indexes(db_path)

        with sqlite3.connect(db_path) as conn:
            indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert {"idx_term", "idx_reading"} <= indexes

    def test_rows_inserted_before_the_indexes_are_still_found(self, tmp_path: Path):
        db_path = tmp_path / "ordered.sqlite"
        create_index(db_path, with_lookup_indexes=False)
        bulk_insert(
            db_path,
            [
                DictRow(term="猫", reading="ねこ", content="cat"),
                DictRow(term="犬", reading="いぬ", content="dog"),
            ],
        )
        create_lookup_indexes(db_path)

        conn = open_dictionary(db_path)
        try:
            assert lookup(conn, "猫")[0][0] == "cat"
            # Reading lookups go through idx_reading, built after the rows.
            assert lookup(conn, "いぬ")[0][0] == "dog"
        finally:
            conn.close()

    def test_schema_version_is_7(self):
        assert SCHEMA_VERSION == 7

    def test_entries_table_has_tags_column(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)

        with sqlite3.connect(db_path) as conn:
            cols = {row[1]: row for row in conn.execute("PRAGMA table_info(entries)")}
            assert "tags" in cols
            # PRAGMA table_info row: (cid, name, type, notnull, dflt_value, pk)
            tags_col = cols["tags"]
            assert tags_col[2] == "TEXT"
            assert tags_col[3] == 1  # NOT NULL
            assert tags_col[4] == "''"  # default empty string

    def test_entries_table_has_rules_column(self, tmp_path: Path):
        """schema v3 adds ``entries.rules TEXT NOT NULL DEFAULT ''``."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)

        with sqlite3.connect(db_path) as conn:
            cols = {row[1]: row for row in conn.execute("PRAGMA table_info(entries)")}
            assert "rules" in cols
            rules_col = cols["rules"]
            assert rules_col[2] == "TEXT"
            assert rules_col[3] == 1  # NOT NULL
            assert rules_col[4] == "''"  # default empty string

    def test_tags_table_created(self, tmp_path: Path):
        """schema v3 adds a ``tags`` metadata table keyed by name."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)

        with sqlite3.connect(db_path) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert "tags" in tables
            cols = {row[1] for row in conn.execute("PRAGMA table_info(tags)")}
            assert cols == {"name", "category", "ord", "notes", "score"}


class TestRulesColumn:
    def test_rules_round_trip(self, tmp_path: Path):
        """DictRow.rules is written to the entries table (no reader in 4.6)."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [DictRow(term="走る", reading="はしる", content="<div>run</div>", rules="v5r vi", sequence=1)],
        )
        conn = open_dictionary(db_path)
        try:
            got = conn.execute("SELECT rules FROM entries WHERE term = ?", ("走る",)).fetchone()[0]
            assert got == "v5r vi"
        finally:
            conn.close()

    def test_rules_defaults_empty(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        bulk_insert(db_path, [DictRow(term="空", reading="そら", content="<div>sky</div>", sequence=1)])
        conn = open_dictionary(db_path)
        try:
            assert conn.execute("SELECT rules FROM entries WHERE term = ?", ("空",)).fetchone()[0] == ""
        finally:
            conn.close()


class TestTags:
    def test_write_then_read_tags(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        write_tags(
            db_path,
            [
                TagMeta(name="uk", category="usage", ord=-2, notes="usually kana", score=0.0),
                TagMeta(name="n", category="partOfSpeech", ord=0, notes="noun", score=1.0),
            ],
        )
        conn = open_dictionary(db_path)
        try:
            tags = read_tags(conn)
        finally:
            conn.close()
        assert set(tags) == {"uk", "n"}
        assert tags["uk"] == TagMeta(name="uk", category="usage", ord=-2, notes="usually kana", score=0.0)
        assert tags["n"].notes == "noun"

    def test_write_tags_last_wins_on_duplicate_name(self, tmp_path: Path):
        """A tag name appearing twice collapses to the last definition."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        write_tags(db_path, [TagMeta("x", "a", 0, "first", 0.0)])
        write_tags(db_path, [TagMeta("x", "b", 1, "second", 2.0)])
        conn = open_dictionary(db_path)
        try:
            tags = read_tags(conn)
        finally:
            conn.close()
        assert tags["x"] == TagMeta("x", "b", 1, "second", 2.0)

    def test_read_tags_empty_when_none_written(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        conn = open_dictionary(db_path)
        try:
            assert read_tags(conn) == {}
        finally:
            conn.close()


class TestReadingNormalization:
    """Readings are stored hiragana-folded; lookup folds the query so a
    katakana word still matches a kanji headword's reading (schema v3)."""

    def test_stored_reading_is_hiragana_folded(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        # Kanji headword with a katakana reading (硝子 / ガラス, "glass").
        bulk_insert(db_path, [DictRow(term="硝子", reading="ガラス", content="<div>glass</div>", sequence=1)])
        conn = open_dictionary(db_path)
        try:
            stored = conn.execute("SELECT reading FROM entries WHERE term = ?", ("硝子",)).fetchone()[0]
            assert stored == "がらす"  # folded at write
        finally:
            conn.close()

    def test_nfd_keys_are_stored_and_looked_up_as_nfc(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        decomposed = "か\u3099く"
        composed = unicodedata.normalize("NFC", decomposed)
        bulk_insert(
            db_path,
            [DictRow(term=decomposed, reading=decomposed, content="<div>learning</div>", sequence=1)],
        )
        conn = open_dictionary(db_path)
        try:
            assert conn.execute("SELECT term, reading FROM entries").fetchone() == (composed, composed)
            assert lookup(conn, composed) == [("<div>learning</div>", "", 1)]
            assert lookup(conn, decomposed) == [("<div>learning</div>", "", 1)]
            assert lookup_with_rules(conn, decomposed) == [("<div>learning</div>", "", 1, "")]
            assert lookup_many(conn, [(decomposed, decomposed)])[decomposed] == [("<div>learning</div>", "", 1)]
            assert terms_exist(conn, [decomposed]) == {decomposed}
            assert terms_readings(conn, [decomposed]) == {decomposed: [composed]}
            assert exact_term_sequences(conn, [(decomposed, decomposed)]) == {(composed, composed): {1}}
            assert attest_detail(conn, [decomposed], include_readings=True)[decomposed]
        finally:
            conn.close()

    def test_katakana_query_matches_folded_reading(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        bulk_insert(db_path, [DictRow(term="硝子", reading="ガラス", content="<div>glass</div>", sequence=1)])
        conn = open_dictionary(db_path)
        try:
            # Query with katakana AND hiragana — both fold to がらす and hit.
            assert lookup(conn, "ガラス") == [("<div>glass</div>", "", 1)]
            assert lookup(conn, "がらす") == [("<div>glass</div>", "", 1)]
        finally:
            conn.close()

    def test_lookup_many_equals_lookup_for_katakana_reading(self, tmp_path: Path):
        """The bucket reverse-map fold: a reading-only katakana hit must be
        assigned back in lookup_many exactly as single lookup returns it.

        This is the guard the brief pins — without the hiragana-keyed reverse
        map the katakana requested word is silently dropped by lookup_many
        while single lookup still returns it. Re-run against the pair signature
        with a wildcard (None) reading (plan item 5.1)."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="硝子", reading="ガラス", content="<div>glass</div>", sequence=1),
                DictRow(term="林檎", reading="リンゴ", content="<div>apple</div>", sequence=2),
            ],
        )
        words = ["ガラス", "がらす", "リンゴ", "りんご", "硝子", "missing"]
        conn = open_dictionary(db_path)
        try:
            batch = lookup_many(conn, [(w, None) for w in words])
            for w in words:
                assert batch[w] == lookup(conn, w), f"mismatch for {w!r}"
            # The katakana reading-only hit is present, not dropped.
            assert batch["ガラス"] == [("<div>glass</div>", "", 1)]
        finally:
            conn.close()


class TestBulkInsertAndLookup:
    def test_bulk_insert_reports_progress_after_each_batch(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        progress: list[int] = []
        rows = (DictRow(term=f"term-{i}", reading=None, content=f"<div>{i}</div>", sequence=i) for i in range(5001))

        count = bulk_insert(db_path, rows, progress=progress.append)

        assert count == 5001
        assert progress == [5000, 5001]

    def test_bulk_insert_cancels_before_next_batch_and_rolls_back(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        progress: list[int] = []
        rows = (DictRow(term=f"term-{i}", reading=None, content=f"<div>{i}</div>", sequence=i) for i in range(5001))

        def cancel_check() -> bool:
            return bool(progress)

        with pytest.raises(SetupError, match="Import cancelled"):
            bulk_insert(
                db_path,
                rows,
                progress=progress.append,
                cancel_check=cancel_check,
            )

        assert progress == [5000]
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0] == 0

    def test_insert_and_lookup_by_term(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="食べる", reading="たべる", content="<div>to eat</div>", sequence=1),
                DictRow(term="飲む", reading="のむ", content="<div>to drink</div>", sequence=2),
            ],
        )

        conn = open_dictionary(db_path)
        try:
            results = lookup(conn, "食べる")
            assert results == [("<div>to eat</div>", "", 1)]
        finally:
            conn.close()

    def test_lookup_by_reading_fallback(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [DictRow(term="食べる", reading="たべる", content="<div>to eat</div>", sequence=1)],
        )

        conn = open_dictionary(db_path)
        try:
            results = lookup(conn, "たべる")
            assert results == [("<div>to eat</div>", "", 1)]
        finally:
            conn.close()

    def test_lookup_multi_row_homograph(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="橋", reading="はし", content="<div>bridge</div>", sequence=1),
                DictRow(term="箸", reading="はし", content="<div>chopsticks</div>", sequence=2),
            ],
        )

        conn = open_dictionary(db_path)
        try:
            results = lookup(conn, "はし")
            contents = [content for content, _tags, _seq in results]
            assert "<div>bridge</div>" in contents
            assert "<div>chopsticks</div>" in contents
        finally:
            conn.close()

    def test_lookup_term_priority_over_reading(self, tmp_path: Path):
        """Exact term match should sort before reading-only match."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="A", reading="はし", content="<div>reading-match</div>", sequence=1),
                DictRow(term="はし", reading=None, content="<div>term-match</div>", sequence=2),
            ],
        )

        conn = open_dictionary(db_path)
        try:
            results = lookup(conn, "はし")
            assert results[0] == ("<div>term-match</div>", "", 2)
        finally:
            conn.close()

    def test_lookup_miss_returns_empty(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)

        conn = open_dictionary(db_path)
        try:
            assert lookup(conn, "ない言葉") == []
        finally:
            conn.close()

    def test_lookup_returns_list_of_tuples(self, tmp_path: Path):
        """lookup return type is list[tuple[str, str]] — shape, length, types."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="水", reading="みず", content="<div>water</div>", tags="n", sequence=1),
            ],
        )

        conn = open_dictionary(db_path)
        try:
            results = lookup(conn, "水")
            assert isinstance(results, list)
            assert len(results) == 1
            row = results[0]
            assert isinstance(row, tuple)
            assert len(row) == 3
            content, tags, sequence = row
            assert isinstance(content, str)
            assert isinstance(tags, str)
            assert content == "<div>water</div>"
            assert tags == "n"
            assert sequence == 1
        finally:
            conn.close()

    def test_bulk_insert_round_trips_tags(self, tmp_path: Path):
        """tags written via bulk_insert come back through lookup unchanged."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(
                    term="走る",
                    reading="はしる",
                    content="<div>to run</div>",
                    tags="v5r vi",
                    sequence=1,
                ),
            ],
        )

        conn = open_dictionary(db_path)
        try:
            results = lookup(conn, "走る")
            assert results == [("<div>to run</div>", "v5r vi", 1)]
        finally:
            conn.close()

    def test_default_empty_tags(self, tmp_path: Path):
        """DictRow without tags defaults to '' and round-trips as '' in the tuple tail."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="空", reading="そら", content="<div>sky</div>", sequence=1),
            ],
        )

        conn = open_dictionary(db_path)
        try:
            results = lookup(conn, "空")
            assert len(results) == 1
            assert results[0][1] == ""
        finally:
            conn.close()


class TestOpenReadonly:
    """open_dictionary must build the sqlite ``file:`` URI safely (T-42)."""

    def test_opens_dict_under_path_with_hash(self, tmp_path: Path):
        """A dicts_root path containing ``#`` (URI fragment delimiter) must still
        open read-only. A raw f-string ``file:{path}?mode=ro`` truncates at the
        ``#`` and points sqlite at the wrong file."""
        weird_dir = tmp_path / "dicts#frag"
        weird_dir.mkdir()
        db_path = weird_dir / "index.sqlite"
        create_index(db_path)
        bulk_insert(db_path, [DictRow(term="犬", reading="いぬ", content="<div>dog</div>", sequence=1)])

        conn = open_dictionary(db_path)
        try:
            assert lookup(conn, "犬") == [("<div>dog</div>", "", 1)]
        finally:
            conn.close()

    def test_opens_dict_under_path_with_uri_metachars(self, tmp_path: Path):
        """``?`` and ``%`` are also URI-significant; a path carrying them must
        open the intended database rather than misparse the query string."""
        weird_dir = tmp_path / "d?q%2e"
        weird_dir.mkdir()
        db_path = weird_dir / "index.sqlite"
        create_index(db_path)
        bulk_insert(db_path, [DictRow(term="猫", reading="ねこ", content="<div>cat</div>", sequence=1)])

        conn = open_dictionary(db_path)
        try:
            assert lookup(conn, "猫") == [("<div>cat</div>", "", 1)]
        finally:
            conn.close()

    def test_connection_is_read_only(self, tmp_path: Path):
        """The fix must preserve read-only mode: writes must be rejected even
        for a path with no special characters."""
        db_path = tmp_path / "ro.sqlite"
        create_index(db_path)

        conn = open_dictionary(db_path)
        try:
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("INSERT INTO entries (term, content) VALUES ('x', 'y')")
        finally:
            conn.close()


class TestLookupMany:
    """lookup_many must reproduce lookup() per word, row-for-row."""

    def _seed(self, db_path: Path) -> None:
        create_index(db_path)
        rows = [
            DictRow(term="食べる", reading="たべる", content="<div>to eat</div>", tags="v1", sequence=1),
            DictRow(term="飲む", reading="のむ", content="<div>to drink</div>", tags="v5m", sequence=2),
            # homograph reading は し
            DictRow(term="橋", reading="はし", content="<div>bridge</div>", sequence=3),
            DictRow(term="箸", reading="はし", content="<div>chopsticks</div>", sequence=4),
            # term-vs-reading priority
            DictRow(term="A", reading="ほし", content="<div>reading-match</div>", sequence=5),
            DictRow(term="ほし", reading=None, content="<div>term-match</div>", sequence=6),
        ]
        # word with 8 matches (< pool bound) to exercise ordering
        for i in range(8):
            rows.append(DictRow(term="多", reading="おおい", content=f"<div>many-{i}</div>", sequence=100 + i))
        bulk_insert(db_path, rows)

    def test_matches_lookup_per_word(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        self._seed(db_path)
        words = ["食べる", "たべる", "飲む", "はし", "ほし", "多", "missing"]

        conn = open_dictionary(db_path)
        try:
            batch = lookup_many(conn, [(w, None) for w in words])
            for w in words:
                assert batch[w] == lookup(conn, w), f"mismatch for {w!r}"
        finally:
            conn.close()

    def test_pool_bounded_by_lookup_limit(self, tmp_path: Path):
        """Storage returns at most _LOOKUP_LIMIT rows per word (the candidate
        pool); the display cap is applied later by the provider's _render."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        # 30 same-term rows: pool must clamp to _LOOKUP_LIMIT (20), not all 30.
        bulk_insert(
            db_path,
            [DictRow(term="多", reading="おおい", content=f"<div>m{i}</div>", sequence=i) for i in range(30)],
        )
        conn = open_dictionary(db_path)
        try:
            assert len(lookup(conn, "多")) == _LOOKUP_LIMIT
            assert len(lookup_many(conn, [("多", None)])["多"]) == _LOOKUP_LIMIT
        finally:
            conn.close()

    def test_term_priority_over_reading(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        self._seed(db_path)
        conn = open_dictionary(db_path)
        try:
            assert lookup_many(conn, [("ほし", None)])["ほし"][0] == ("<div>term-match</div>", "", 6)
        finally:
            conn.close()

    def test_every_requested_word_present(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        self._seed(db_path)
        conn = open_dictionary(db_path)
        try:
            res = lookup_many(conn, [("食べる", None), ("missing", None), ("飲む", None)])
            assert set(res.keys()) == {"食べる", "missing", "飲む"}
            assert res["missing"] == []
        finally:
            conn.close()

    def test_empty_word_list(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        self._seed(db_path)
        conn = open_dictionary(db_path)
        try:
            assert lookup_many(conn, []) == {}
        finally:
            conn.close()

    def test_chunking_over_999_bind_cap(self, tmp_path: Path):
        """A word list large enough to force >1 chunk still matches per-word lookup."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        rows = [DictRow(term=f"w{i}", reading=None, content=f"<div>{i}</div>", sequence=i) for i in range(600)]
        bulk_insert(db_path, rows)
        words = [f"w{i}" for i in range(600)] + ["nope"]

        conn = open_dictionary(db_path)
        try:
            batch = lookup_many(conn, [(w, None) for w in words])
            for w in words:
                assert batch[w] == lookup(conn, w)
        finally:
            conn.close()

    def test_duplicate_words_in_request(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        self._seed(db_path)
        conn = open_dictionary(db_path)
        try:
            res = lookup_many(conn, [("飲む", None), ("飲む", None)])
            assert res["飲む"] == lookup(conn, "飲む")
        finally:
            conn.close()

    def test_dual_match_row_counted_once(self, tmp_path: Path):
        """A row whose term and reading both equal the word appears ONCE,
        matching _LOOKUP_SQL's ``term=? OR reading=?``."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        bulk_insert(db_path, [DictRow(term="はし", reading="はし", content="<div>x</div>", sequence=1)])
        conn = open_dictionary(db_path)
        try:
            assert lookup_many(conn, [("はし", None)])["はし"] == lookup(conn, "はし")
            assert len(lookup_many(conn, [("はし", None)])["はし"]) == 1
        finally:
            conn.close()

    def test_fuzz_matches_lookup(self, tmp_path: Path):
        """Randomized stress: NULL sequences, duplicate sequences, term/reading
        collisions, dual-match rows, AND a per-word reading boost. lookup_many
        must equal lookup(word, reading) per word for every trial (locks the
        rowid tiebreak + reading-boost ordering + pool bound)."""
        import random

        terms = ["はし", "橋", "箸", "端", "ほし", "星"]
        boost_choices = ["はし", "ほし", "おおい", None]
        for trial in range(40):
            random.seed(trial)
            db_path = tmp_path / f"fuzz_{trial}.sqlite"
            create_index(db_path)
            rows = []
            for i in range(random.randint(0, 50)):
                seq = random.choice([None, 1, 1, 2, 2, 3])
                term = random.choice(terms)
                reading = random.choice([term, "はし", "ほし", None])
                rows.append(
                    DictRow(
                        term=term,
                        reading=reading,
                        content=f"C{trial}_{i}",
                        tags=random.choice(["t", "", "a b"]),
                        score=random.choice([0, 0, 1, 5]),
                        sequence=seq,
                    )
                )
            random.shuffle(rows)
            bulk_insert(db_path, rows)
            conn = open_dictionary(db_path)
            try:
                # Unique words so each carries one boost reading (lookup_many
                # dedups words, first reading wins — a duplicate word with a
                # different reading is not a supported divergence).
                unique_words = list(dict.fromkeys(terms + ["はし", "ほし", "nope"]))
                pairs = [(w, random.choice(boost_choices)) for w in unique_words]
                batch = lookup_many(conn, pairs)
                for w, r in pairs:
                    assert batch[w] == lookup(conn, w, r), f"trial {trial} word {w!r} reading {r!r}"
            finally:
                conn.close()


# ---------------------------------------------------------------------------
# OVH-027: score-based ranking in storage layer
# ---------------------------------------------------------------------------


class TestScoreOrdering:
    """score DESC must be the leading non-term/non-reading tiebreak in _LOOKUP_SQL
    and mirrored in lookup_many's Python sort. The display cap moved to the
    provider (dedup-before-cap), so storage keeps the whole pool in score order."""

    def test_higher_score_leads_within_pool(self, tmp_path: Path):
        """6 rows sharing the same term: all survive the pool, ordered score DESC."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        rows = [
            DictRow(term="テスト", reading="てすと", content=f"<div>s{s}</div>", score=s, sequence=s)
            for s in range(1, 7)
        ]
        bulk_insert(db_path, rows)

        conn = open_dictionary(db_path)
        try:
            results = lookup(conn, "テスト")
            contents = [c for c, _, _ in results]
        finally:
            conn.close()

        # No storage-side drop anymore: all 6 present, highest score first.
        assert contents == [f"<div>s{s}</div>" for s in range(6, 0, -1)]

    def test_top_scores_survive_pool_limit(self, tmp_path: Path):
        """>pool rows sharing a term: the top _LOOKUP_LIMIT by score DESC survive."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        rows = [
            DictRow(term="テスト", reading="てすと", content=f"<div>s{s}</div>", score=s, sequence=s)
            for s in range(1, 31)
        ]
        bulk_insert(db_path, rows)

        conn = open_dictionary(db_path)
        try:
            results = lookup(conn, "テスト")
            contents = [c for c, _, _ in results]
        finally:
            conn.close()

        assert len(results) == _LOOKUP_LIMIT
        assert "<div>s30</div>" in contents  # highest score survives the pool
        assert "<div>s1</div>" not in contents  # lowest is beyond the pool bound

    def test_lookup_many_mirrors_lookup_score_order(self, tmp_path: Path):
        """lookup_many must reproduce the same score-ordered results as lookup."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        rows = [
            DictRow(term="テスト", reading="てすと", content=f"<div>s{s}</div>", score=s, sequence=s)
            for s in range(1, 7)
        ]
        bulk_insert(db_path, rows)

        conn = open_dictionary(db_path)
        try:
            single = lookup(conn, "テスト")
            batch = lookup_many(conn, [("テスト", None)])["テスト"]
        finally:
            conn.close()

        assert batch == single

    def test_score_zero_preserves_sequence_order(self, tmp_path: Path):
        """All score=0 rows (JMdict): existing sequence-based ordering still governs."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        rows = [
            DictRow(term="水", reading="みず", content=f"<div>w{i}</div>", score=0, sequence=i) for i in range(1, 7)
        ]
        bulk_insert(db_path, rows)

        conn = open_dictionary(db_path)
        try:
            results = lookup(conn, "水")
            contents = [c for c, _, _ in results]
        finally:
            conn.close()

        # All 6 kept (under the pool bound), in ascending sequence order.
        assert contents == [f"<div>w{i}</div>" for i in range(1, 7)]


# ---------------------------------------------------------------------------
# 5.1: reading boost (matchPrimaryReading) — a sort boost, never a filter
# ---------------------------------------------------------------------------


class TestReadingBoost:
    """The token's contextual reading boosts matching-reading rows to the front
    of the ranking WITHOUT dropping the other homograph's senses (Yomitan
    matchPrimaryReading is the leading sort key, not a row filter)."""

    def _seed_utsu(self, db_path: Path) -> None:
        """打つ with うつ/ぶつ readings × score-varied shared-sequence rows,
        modeled on Yomitan valid-dictionary1/term_bank_1.json."""
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="打つ", reading="うつ", content="<div>utsu-1</div>", score=10, sequence=3),
                DictRow(term="打つ", reading="うつ", content="<div>utsu-2</div>", score=1, sequence=3),
                DictRow(term="打つ", reading="ぶつ", content="<div>butsu-1</div>", score=10, sequence=3),
                DictRow(term="打つ", reading="ぶつ", content="<div>butsu-2</div>", score=1, sequence=3),
            ],
        )

    def test_matching_reading_leads_others_survive(self, tmp_path: Path):
        db_path = tmp_path / "t.sqlite"
        self._seed_utsu(db_path)
        conn = open_dictionary(db_path)
        try:
            results = lookup(conn, "打つ", "うつ")
            contents = [c for c, _, _ in results]
        finally:
            conn.close()
        # Both うつ senses lead — even the low-score one (utsu-2, score 1) sorts
        # ahead of the high-score ぶつ sense (butsu-1, score 10): the boost, not
        # score, governs the leading partition.
        assert contents[:2] == ["<div>utsu-1</div>", "<div>utsu-2</div>"]
        # Boost-not-filter canary: the other reading's senses still survive below.
        assert "<div>butsu-1</div>" in contents
        assert "<div>butsu-2</div>" in contents

    def test_opposite_boost_flips_lead(self, tmp_path: Path):
        db_path = tmp_path / "t.sqlite"
        self._seed_utsu(db_path)
        conn = open_dictionary(db_path)
        try:
            contents = [c for c, _, _ in lookup(conn, "打つ", "ぶつ")]
        finally:
            conn.close()
        assert contents[:2] == ["<div>butsu-1</div>", "<div>butsu-2</div>"]
        assert "<div>utsu-1</div>" in contents

    def test_wildcard_reading_preserves_score_order(self, tmp_path: Path):
        """reading=None ⇒ no boost ⇒ pre-5.1 (score DESC, sequence, id) order."""
        db_path = tmp_path / "t.sqlite"
        self._seed_utsu(db_path)
        conn = open_dictionary(db_path)
        try:
            contents = [c for c, _, _ in lookup(conn, "打つ", None)]
        finally:
            conn.close()
        # score DESC (10s first), ties by id: utsu-1, butsu-1, utsu-2, butsu-2.
        assert contents == [
            "<div>utsu-1</div>",
            "<div>butsu-1</div>",
            "<div>utsu-2</div>",
            "<div>butsu-2</div>",
        ]

    def test_homograph_kanji_boost_canary(self, tmp_path: Path):
        """辛い(からい/つらい): the sentence's reading leads, the other survives."""
        db_path = tmp_path / "t.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="辛い", reading="からい", content="<div>spicy</div>", score=5, sequence=1),
                DictRow(term="辛い", reading="つらい", content="<div>painful</div>", score=5, sequence=2),
            ],
        )
        conn = open_dictionary(db_path)
        try:
            contents = [c for c, _, _ in lookup(conn, "辛い", "からい")]
        finally:
            conn.close()
        assert contents[0] == "<div>spicy</div>"  # からい (sentence reading) leads
        assert "<div>painful</div>" in contents  # つらい survives below

    def test_boost_on_reading_less_dictionary_still_hits(self, tmp_path: Path):
        """A dictionary storing rows with NULL reading still resolves when a boost
        reading is supplied — the boost is inert, the term match stands."""
        db_path = tmp_path / "t.sqlite"
        create_index(db_path)
        bulk_insert(db_path, [DictRow(term="猫", reading=None, content="<div>cat</div>", sequence=1)])
        conn = open_dictionary(db_path)
        try:
            assert lookup(conn, "猫", "ねこ") == [("<div>cat</div>", "", 1)]
        finally:
            conn.close()

    def test_lookup_many_mirrors_reading_boost(self, tmp_path: Path):
        """lookup_many reproduces lookup(word, reading) with the boost applied."""
        db_path = tmp_path / "t.sqlite"
        self._seed_utsu(db_path)
        conn = open_dictionary(db_path)
        try:
            batch = lookup_many(conn, [("打つ", "うつ")])
            assert batch["打つ"] == lookup(conn, "打つ", "うつ")
        finally:
            conn.close()

    def _seed_mai(self, db_path: Path) -> None:
        """wty-ro-en's shape: most rows carry no reading, one does.

        There the row with the reading is a form-of row, which the render path
        now drops beside a lemma row (TestFormOfRows); the ordering under test
        is the boost's, so the row with the reading here is a lemma row.
        """
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="mai", reading=None, content="<div>more</div>", tags="adv"),
                DictRow(term="mai", reading="mâi", content="<div>form of mâna</div>", tags="v"),
                DictRow(term="mai", reading=None, content="<div>May</div>", tags="n"),
            ],
        )

    def test_a_row_without_a_reading_is_a_plain_non_match(self, tmp_path: Path):
        """A boost no row matches leaves the index order alone: a NULL reading
        ranks like a differing one, not after it."""
        db_path = tmp_path / "t.sqlite"
        self._seed_mai(db_path)
        conn = open_dictionary(db_path)
        try:
            boosted = [c for c, _, _ in lookup(conn, "mai", "mai")]
            wildcard = [c for c, _, _ in lookup(conn, "mai", None)]
            batch = lookup_many(conn, [("mai", "mai")])["mai"]
            assert batch == lookup(conn, "mai", "mai")
        finally:
            conn.close()
        assert boosted == ["<div>more</div>", "<div>form of mâna</div>", "<div>May</div>"]
        assert boosted == wildcard

    def test_a_matching_reading_still_outranks_a_missing_one(self, tmp_path: Path):
        db_path = tmp_path / "t.sqlite"
        self._seed_mai(db_path)
        conn = open_dictionary(db_path)
        try:
            contents = [c for c, _, _ in lookup(conn, "mai", "mâi")]
            assert lookup_many(conn, [("mai", "mâi")])["mai"] == lookup(conn, "mai", "mâi")
        finally:
            conn.close()
        assert contents == ["<div>form of mâna</div>", "<div>more</div>", "<div>May</div>"]


# ---------------------------------------------------------------------------
# 5.1: structural perf guards (no wall-time assertions — see brief)
# ---------------------------------------------------------------------------


class TestPerfGuards:
    """Structural guards for the hottest per-word path: one SQL round-trip per
    chunk (no per-word regression) and a bounded candidate pool per word."""

    def test_lookup_many_one_roundtrip_per_chunk(self, tmp_path: Path):
        db_path = tmp_path / "t.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [DictRow(term=f"w{i}", reading=None, content=f"<div>{i}</div>", sequence=i) for i in range(5)],
        )
        conn = open_dictionary(db_path)
        try:
            spy = _ExecSpy(conn)
            lookup_many(spy, [(f"w{i}", None) for i in range(5)])
            # A single chunk of words issues exactly ONE query, not one per word.
            assert spy.calls == 1
        finally:
            conn.close()

    def test_lookup_many_one_roundtrip_per_chunk_when_spanning_chunks(self, tmp_path: Path):
        db_path = tmp_path / "t.sqlite"
        create_index(db_path)
        n = _LOOKUP_MANY_CHUNK + 10  # forces exactly 2 bind chunks
        bulk_insert(
            db_path,
            [DictRow(term=f"w{i}", reading=None, content=f"<div>{i}</div>", sequence=i) for i in range(n)],
        )
        conn = open_dictionary(db_path)
        try:
            spy = _ExecSpy(conn)
            lookup_many(spy, [(f"w{i}", None) for i in range(n)])
            # ceil(n / _LOOKUP_MANY_CHUNK) == 2 queries: one round-trip per chunk.
            assert spy.calls == 2
        finally:
            conn.close()

    def test_candidate_pool_bounded_per_word(self, tmp_path: Path):
        """Even a term with far more than the pool bound of rows fetches at most
        _LOOKUP_LIMIT per word (single and batch)."""
        db_path = tmp_path / "t.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [DictRow(term="同", reading="どう", content=f"<div>{i}</div>", sequence=i) for i in range(100)],
        )
        conn = open_dictionary(db_path)
        try:
            assert len(lookup(conn, "同")) <= _LOOKUP_LIMIT
            assert len(lookup_many(conn, [("同", None)])["同"]) <= _LOOKUP_LIMIT
        finally:
            conn.close()

    def test_common_reading_batch_matches_single_lookup(self, tmp_path: Path):
        """A kana reading shared by a thousand rows still resolves identically
        through ``lookup_many`` and ``lookup``.

        A SQL row cap on the batched fetch would truncate BEFORE homograph
        scoping and could hide a survivor ranked past it, so there is none —
        the whole candidate pool is fetched, in one round trip, and the pool
        cap is applied in Python afterwards.
        """
        db_path = tmp_path / "t.sqlite"
        create_index(db_path)
        n = 1000
        rows = [DictRow(term=f"漢字{i}", reading="する", content=f"<div>c{i}</div>", sequence=i) for i in range(n)]
        rows.append(DictRow(term="食べる", reading="たべる", content="<div>eat</div>", sequence=n))
        bulk_insert(db_path, rows)
        conn = open_dictionary(db_path)
        try:
            spy = _ExecSpy(conn)
            result = lookup_many(spy, [("する", None), ("食べる", None)])

            assert spy.calls == 1  # one round trip for the whole chunk
            assert result["する"] == lookup(conn, "する")
            assert result["食べる"] == lookup(conn, "食べる")
            assert len(result["する"]) == _LOOKUP_LIMIT
            assert len(result["食べる"]) == 1
        finally:
            conn.close()


class TestMeta:
    def test_write_then_read(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        write_meta(
            db_path,
            {
                "schema_version": str(SCHEMA_VERSION),
                "source_name": "Test Dict",
                "format": "yomitan",
            },
        )

        meta = read_meta(db_path)
        assert meta["schema_version"] == str(SCHEMA_VERSION)
        assert meta["source_name"] == "Test Dict"
        assert meta["format"] == "yomitan"

    def test_read_missing_file(self, tmp_path: Path):
        assert read_meta(tmp_path / "nonexistent.sqlite") == {}


class TestReadMetaCached:
    """Sidecar cache for ``meta.json`` — skips SQLite open when fresh."""

    def _setup_dict(self, tmp_path: Path) -> Path:
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        write_meta(
            db_path,
            {
                "schema_version": str(SCHEMA_VERSION),
                "source_name": "Test Dict",
                "format": "yomitan",
                "entry_count": "42",
            },
        )
        return db_path

    def test_write_meta_creates_sidecar(self, tmp_path: Path):
        db_path = self._setup_dict(tmp_path)
        sidecar = db_path.parent / "meta.json"
        assert sidecar.is_file()
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        assert data["source_name"] == "Test Dict"
        assert data["entry_count"] == "42"

    def test_cached_read_skips_sqlite_when_sidecar_fresh(self, tmp_path: Path):
        """The hot startup path must not open SQLite when the sidecar is up to date."""
        db_path = self._setup_dict(tmp_path)
        with patch(
            "anki_miner.services.dictionary.storage.read_meta",
            wraps=read_meta,
        ) as wrapped:
            meta = read_meta_cached(db_path)
        assert wrapped.call_count == 0
        assert meta["source_name"] == "Test Dict"

    def test_cached_read_falls_back_when_sidecar_missing(self, tmp_path: Path):
        db_path = self._setup_dict(tmp_path)
        sidecar = db_path.parent / "meta.json"
        sidecar.unlink()
        meta = read_meta_cached(db_path)
        assert meta["source_name"] == "Test Dict"
        assert not sidecar.exists()

    def test_cached_read_falls_back_when_sqlite_newer(self, tmp_path: Path):
        db_path = self._setup_dict(tmp_path)
        sidecar = db_path.parent / "meta.json"
        # Backdate the sidecar so the SQLite file is "newer".
        import os

        old = sidecar.stat().st_mtime - 100
        os.utime(sidecar, (old, old))
        stale_mtime_ns = sidecar.stat().st_mtime_ns
        with patch(
            "anki_miner.services.dictionary.storage.read_meta",
            wraps=read_meta,
        ) as wrapped:
            read_meta_cached(db_path)
        assert wrapped.call_count == 1
        assert sidecar.stat().st_mtime_ns == stale_mtime_ns

    def test_cached_read_handles_corrupt_sidecar(self, tmp_path: Path):
        db_path = self._setup_dict(tmp_path)
        sidecar = db_path.parent / "meta.json"
        sidecar.write_text("{not valid json", encoding="utf-8")
        meta = read_meta_cached(db_path)
        assert meta["source_name"] == "Test Dict"
        assert sidecar.read_text(encoding="utf-8") == "{not valid json"

    def test_bad_sidecar_falls_back_to_sqlite_miss(self, tmp_path: Path):
        db_path = self._setup_dict(tmp_path)
        sidecar = db_path.parent / "meta.json"

        sidecar.write_bytes(b"\xff")
        assert read_meta_cached(db_path)["entry_count"] == "42"
        assert sidecar.read_bytes() == b"\xff"

        sidecar.write_text(json.dumps({"entry_count": None}), encoding="utf-8")
        assert read_meta_cached(db_path)["entry_count"] == "42"
        assert json.loads(sidecar.read_text(encoding="utf-8")) == {"entry_count": None}

    def test_cached_read_missing_db(self, tmp_path: Path):
        assert read_meta_cached(tmp_path / "nonexistent.sqlite") == {}


class TestSurrogateScrubbing:
    """Lone UTF-16 surrogates have no UTF-8 encoding and crash sqlite3 on insert
    (Issue #67). bulk_insert / write_meta scrub them to U+FFFD before binding."""

    # Lone high surrogate from the bug report ('\ud867'); a real above-BMP char
    # (𩨽 = U+29A3D) must survive untouched to prove we only hit lone surrogates.
    LONE = "to e\ud867at"
    VALID_EXT_B = "\U00029a3d"  # 𩨽

    def test_bulk_insert_scrubs_surrogate_in_content(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        count = bulk_insert(
            db_path,
            [DictRow(term="食べる", reading="たべる", content=f"<div>{self.LONE}</div>", sequence=1)],
        )
        assert count == 1

        conn = open_dictionary(db_path)
        try:
            results = lookup(conn, "食べる")
            assert results == [("<div>to e�at</div>", "", 1)]
            assert "\ud867" not in results[0][0]
        finally:
            conn.close()

    def test_bulk_insert_scrubs_surrogate_in_term(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        count = bulk_insert(
            db_path,
            [DictRow(term="a\ud867b", reading=None, content="<div>x</div>", sequence=1)],
        )
        assert count == 1

        conn = open_dictionary(db_path)
        try:
            results = lookup(conn, "a�b")
            assert results == [("<div>x</div>", "", 1)]
        finally:
            conn.close()

    def test_bulk_insert_preserves_valid_above_bmp_char(self, tmp_path: Path):
        """A legitimate CJK Extension B code point must pass through unchanged."""
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [DictRow(term=self.VALID_EXT_B, reading=None, content=f"<div>{self.VALID_EXT_B}</div>", sequence=1)],
        )

        conn = open_dictionary(db_path)
        try:
            results = lookup(conn, self.VALID_EXT_B)
            assert results == [(f"<div>{self.VALID_EXT_B}</div>", "", 1)]
        finally:
            conn.close()

    def test_write_meta_scrubs_surrogate_in_value(self, tmp_path: Path):
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        write_meta(db_path, {"source_name": "Dict\ud867Name", "format": "yomitan"})

        meta = read_meta(db_path)
        assert meta["source_name"] == "Dict�Name"
        assert meta["format"] == "yomitan"


class TestTermsExist:
    def _seed(self, tmp_path: Path) -> Path:
        db_path = tmp_path / "test.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="走り出す", reading="はしりだす", content="<div>a</div>", sequence=1),
                DictRow(term="応急処置", reading="おうきゅうしょち", content="<div>b</div>", sequence=2),
                DictRow(term="気がする", reading="きがする", content="<div>c</div>", sequence=3),
            ],
        )
        return db_path

    def test_exact_term_matches_only(self, tmp_path: Path):
        conn = open_dictionary(self._seed(tmp_path))
        try:
            found = terms_exist(conn, ["走り出す", "気がする", "存在しない語"])
            assert found == {"走り出す", "気がする"}
        finally:
            conn.close()

    def test_reading_only_match_does_not_count(self, tmp_path: Path):
        conn = open_dictionary(self._seed(tmp_path))
        try:
            # はしりだす is a reading, not a headword — must NOT be attested.
            assert terms_exist(conn, ["はしりだす"]) == set()
        finally:
            conn.close()

    def test_empty_and_duplicate_input(self, tmp_path: Path):
        conn = open_dictionary(self._seed(tmp_path))
        try:
            assert terms_exist(conn, []) == set()
            assert terms_exist(conn, ["応急処置", "応急処置", "応急処置"]) == {"応急処置"}
        finally:
            conn.close()

    def test_chunking_over_900_terms(self, tmp_path: Path):
        db_path = tmp_path / "big.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [DictRow(term=f"語{i}", reading=None, content="<div>x</div>", sequence=i) for i in range(1000)],
        )
        conn = open_dictionary(db_path)
        try:
            queries = [f"語{i}" for i in range(1500)]  # 1000 hits + 500 misses, spans 2 chunks
            found = terms_exist(conn, queries)
            assert found == {f"語{i}" for i in range(1000)}
        finally:
            conn.close()


class TestExactTermSequences:
    def test_matches_exact_term_and_normalized_reading_only(self, tmp_path: Path):
        db_path = tmp_path / "identities.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="よそ見", reading="よそみ", content="<div>a</div>", sequence=1544190),
                DictRow(term="余所見", reading="よそみ", content="<div>b</div>", sequence=1544190),
                DictRow(term="橋", reading="はし", content="<div>bridge</div>", sequence=1258040),
                DictRow(term="箸", reading="はし", content="<div>chopsticks</div>", sequence=1496060),
                DictRow(term="出でる", reading="いでる", content="<div>leave</div>", sequence=2534980),
                DictRow(term="名無し", reading="ななし", content="<div>nameless</div>", sequence=None),
            ],
        )
        conn = open_dictionary(db_path)
        try:
            found = exact_term_sequences(
                conn,
                [
                    ("よそ見", "ヨソミ"),
                    ("余所見", "よそみ"),
                    ("橋", "はし"),
                    ("箸", "ハシ"),
                    ("いでる", "いでる"),
                    ("名無し", "ななし"),
                ],
            )

            assert found == {
                ("よそ見", "よそみ"): {1544190},
                ("余所見", "よそみ"): {1544190},
                ("橋", "はし"): {1258040},
                ("箸", "はし"): {1496060},
            }
        finally:
            conn.close()


class TestLookupWithRules:
    """``lookup_with_rules`` — rows plus the rules column for the 5.2 fallback."""

    def test_returns_rules_column(self, tmp_path: Path):
        from anki_miner.services.dictionary.storage import lookup_with_rules

        db_path = tmp_path / "d.sqlite"
        create_index(db_path)
        bulk_insert(db_path, [DictRow(term="食べる", reading="たべる", content="<li>eat</li>", rules="v1", sequence=1)])
        conn = open_dictionary(db_path)
        try:
            rows = lookup_with_rules(conn, "食べる")
            assert rows == [("<li>eat</li>", "", 1, "v1")]
        finally:
            conn.close()

    def test_absent_rules_is_empty_string(self, tmp_path: Path):
        from anki_miner.services.dictionary.storage import lookup_with_rules

        db_path = tmp_path / "d.sqlite"
        create_index(db_path)
        # A row inserted without rules gets the schema DEFAULT '' (older-import shape).
        bulk_insert(db_path, [DictRow(term="犬", reading="いぬ", content="<li>dog</li>", sequence=1)])
        conn = open_dictionary(db_path)
        try:
            rows = lookup_with_rules(conn, "犬")
            assert rows == [("<li>dog</li>", "", 1, "")]
        finally:
            conn.close()

    def test_katakana_query_matches_folded_reading(self, tmp_path: Path):
        from anki_miner.services.dictionary.storage import lookup_with_rules

        db_path = tmp_path / "d.sqlite"
        create_index(db_path)
        bulk_insert(db_path, [DictRow(term="猫", reading="ネコ", content="<li>cat</li>", rules="", sequence=1)])
        conn = open_dictionary(db_path)
        try:
            # Reading stored folded to ねこ; a katakana query folds too and matches.
            rows = lookup_with_rules(conn, "ネコ")
            assert rows == [("<li>cat</li>", "", 1, "")]
        finally:
            conn.close()


class TestTermsReadings:
    def _seed(self, tmp_path: Path) -> Path:
        db_path = tmp_path / "readings.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="バカ力", reading="ばかぢから", content="<div>a</div>", sequence=1),
                DictRow(term="兄ちゃん", reading="にいちゃん", content="<div>b</div>", score=200, sequence=2),
                DictRow(term="兄ちゃん", reading="あんちゃん", content="<div>c</div>", score=99, sequence=3),
                DictRow(term="兄ちゃん", reading="にいちゃん", content="<div>d</div>", score=150, sequence=4),
                DictRow(term="せん越", reading=None, content="<div>e</div>", sequence=5),
                DictRow(term="ケガ人", reading="", content="<div>f</div>", sequence=6),
            ],
        )
        return db_path

    def test_readings_best_first_and_deduped(self, tmp_path: Path):
        conn = open_dictionary(self._seed(tmp_path))
        try:
            found = terms_readings(conn, ["バカ力", "兄ちゃん", "存在しない語"])
            assert found["バカ力"] == ["ばかぢから"]
            # score DESC: にいちゃん(200) first, あんちゃん(99) after; the
            # duplicate にいちゃん(150) row deduped.
            assert found["兄ちゃん"] == ["にいちゃん", "あんちゃん"]
            assert "存在しない語" not in found
        finally:
            conn.close()

    def test_null_and_empty_readings_attest_nothing(self, tmp_path: Path):
        # JMdict variant-form rows (mazegaki せん越, katakana ケガ人) ship no
        # reading — the term must be absent from the result, not mapped to [].
        conn = open_dictionary(self._seed(tmp_path))
        try:
            found = terms_readings(conn, ["せん越", "ケガ人"])
            assert found == {}
        finally:
            conn.close()

    def test_empty_input(self, tmp_path: Path):
        conn = open_dictionary(self._seed(tmp_path))
        try:
            assert terms_readings(conn, []) == {}
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# U2: render-path homograph scoping (Rule A / Rule B)
# ---------------------------------------------------------------------------


class TestHomographScoping:
    """Render-path Rule A/B filters strip wrong-homograph reading matches.

    Rule A: a term-exact row exists ⇒ drop rows that surfaced only via the folded
    reading (レイド keeps its own senses, drops 零度). Rule B: kana-only query with
    NO term-exact row ⇒ keep only reading matches whose term carries kanji
    (しゃべる keeps 喋る, drops シャベル). ``lookup`` is always scoped;
    ``lookup_many`` scopes only when ``scope_homographs=True`` (the default) so the
    existence/attestation probes can opt out with ``scope_homographs=False``.

    Note: JPDB kana-usage ㋕ markers are a FREQUENCY-side concern (freqs/ chain,
    IndexedFreqProvider) and are untouched by this dictionary-side scoping.
    """

    def _seed_raid(self, db_path: Path) -> None:
        # レイド (raid, 2 senses) shares the folded reading れいど with 零度.
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="レイド", reading="れいど", content="<div>raid A</div>", sequence=1),
                DictRow(term="レイド", reading="れいど", content="<div>raid B</div>", sequence=2),
                DictRow(term="零度", reading="れいど", content="<div>zero degrees</div>", sequence=3),
            ],
        )

    def test_rule_a_drops_reading_only_homograph(self, tmp_path: Path):
        db_path = tmp_path / "raid.sqlite"
        self._seed_raid(db_path)
        conn = open_dictionary(db_path)
        try:
            scoped = lookup(conn, "レイド")
            assert scoped == [
                ("<div>raid A</div>", "", 1),
                ("<div>raid B</div>", "", 2),
            ]
            # 零度 (reading-only) is gone from the scoped render path.
            assert "<div>zero degrees</div>" not in [c for c, _, _ in scoped]
        finally:
            conn.close()

    def test_rule_a_unscoped_keeps_all_rows(self, tmp_path: Path):
        """scope_homographs=False is byte-identical to pre-U2 behavior (all rows,
        term-match first)."""
        db_path = tmp_path / "raid.sqlite"
        self._seed_raid(db_path)
        conn = open_dictionary(db_path)
        try:
            unscoped = lookup_many(conn, [("レイド", None)], scope_homographs=False)["レイド"]
            assert unscoped == [
                ("<div>raid A</div>", "", 1),
                ("<div>raid B</div>", "", 2),
                ("<div>zero degrees</div>", "", 3),
            ]
        finally:
            conn.close()

    def test_rule_b_kana_query_keeps_only_kanji_terms(self, tmp_path: Path):
        db_path = tmp_path / "shaberu.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="喋る", reading="しゃべる", content="<div>to chat</div>", sequence=1),
                DictRow(term="シャベル", reading="しゃべる", content="<div>shovel</div>", sequence=2),
            ],
        )
        conn = open_dictionary(db_path)
        try:
            # No term=="しゃべる" row; kana query keeps only the kanji-term row.
            assert lookup(conn, "しゃべる") == [("<div>to chat</div>", "", 1)]
        finally:
            conn.close()

    def test_rule_b_kirei_keeps_kanji_term(self, tmp_path: Path):
        db_path = tmp_path / "kirei.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="綺麗", reading="きれい", content="<div>pretty</div>", sequence=1),
                DictRow(term="キレイ", reading="きれい", content="<div>kana pretty</div>", sequence=2),
            ],
        )
        conn = open_dictionary(db_path)
        try:
            assert lookup(conn, "きれい") == [("<div>pretty</div>", "", 1)]
        finally:
            conn.close()

    def test_rule_a_kana_term_row_wins_over_reading_only(self, tmp_path: Path):
        """Yomitan-style kana headword (term=ケガ) is term-exact, so Rule A keeps it
        and drops the 怪我 reading-only row — the surviving gloss is the ケガ row's."""
        db_path = tmp_path / "kega.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="ケガ", reading="けが", content="<div>injury kana</div>", sequence=1),
                DictRow(term="怪我", reading="けが", content="<div>injury kanji</div>", sequence=2),
            ],
        )
        conn = open_dictionary(db_path)
        try:
            scoped = lookup(conn, "ケガ")
            assert scoped == [("<div>injury kana</div>", "", 1)]
        finally:
            conn.close()

    def test_scoped_lookup_matches_lookup_many(self, tmp_path: Path):
        """lookup↔lookup_many parity holds WITHIN the scoped mode for every
        homograph shape (Rule A term-exact, Rule A kana-term, Rule B kana query)."""
        db_path = tmp_path / "parity.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="レイド", reading="れいど", content="<div>raid A</div>", sequence=1),
                DictRow(term="レイド", reading="れいど", content="<div>raid B</div>", sequence=2),
                DictRow(term="零度", reading="れいど", content="<div>zero degrees</div>", sequence=3),
                DictRow(term="喋る", reading="しゃべる", content="<div>to chat</div>", sequence=4),
                DictRow(term="シャベル", reading="しゃべる", content="<div>shovel</div>", sequence=5),
                DictRow(term="ケガ", reading="けが", content="<div>injury kana</div>", sequence=6),
                DictRow(term="怪我", reading="けが", content="<div>injury kanji</div>", sequence=7),
            ],
        )
        conn = open_dictionary(db_path)
        try:
            for word in ("レイド", "零度", "しゃべる", "ケガ", "怪我"):
                assert lookup_many(conn, [(word, None)])[word] == lookup(conn, word), word
        finally:
            conn.close()

    def test_boost_orders_survivors_after_scoping(self, tmp_path: Path):
        """The contextual reading boost still orders the rows that survive Rule A."""
        db_path = tmp_path / "boost.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="打つ", reading="うつ", content="<div>hit</div>", sequence=1),
                DictRow(term="打つ", reading="ぶつ", content="<div>bump</div>", sequence=2),
            ],
        )
        conn = open_dictionary(db_path)
        try:
            # Both rows are term-exact (kept). Boost うつ leads its reading first.
            boosted = lookup(conn, "打つ", "うつ")
            assert boosted == [("<div>hit</div>", "", 1), ("<div>bump</div>", "", 2)]
            assert lookup_many(conn, [("打つ", "うつ")])["打つ"] == boosted
            # No boost: sequence order governs (still both survive).
            assert lookup(conn, "打つ") == [("<div>hit</div>", "", 1), ("<div>bump</div>", "", 2)]
        finally:
            conn.close()

    def test_rule_a_keeps_same_content_double_keyed_row(self, tmp_path: Path):
        """Rule A's content carve-out: a dictionary that double-keys ONE entry
        under a kanji term (日本語/にほんご) AND the bare kana term (にほんご) keeps
        BOTH rows on a kana query — the reading-only 日本語 row is the SAME gloss,
        so it survives to union its tags (OVH-026 dedup-before-cap), unlike a true
        wrong-homograph (零度) whose distinct gloss is dropped."""
        db_path = tmp_path / "double.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="日本語", reading="にほんご", content="<div>Japanese</div>", tags="n lang", sequence=1),
                DictRow(term="にほんご", reading=None, content="<div>Japanese</div>", tags="common", sequence=2),
                DictRow(term="二本後", reading="にほんご", content="<div>after two sticks</div>", sequence=3),
            ],
        )
        conn = open_dictionary(db_path)
        try:
            scoped = lookup(conn, "にほんご")
            contents = [c for c, _, _ in scoped]
            # Both same-content copies survive (tags union downstream in _render);
            # the distinct-gloss homograph 二本後 is dropped as reading-only noise.
            assert contents.count("<div>Japanese</div>") == 2
            assert "<div>after two sticks</div>" not in contents
            # Parity holds for the content carve-out too.
            assert lookup_many(conn, [("にほんご", None)])["にほんご"] == scoped
        finally:
            conn.close()

    def test_rule_b_empties_pure_kana_junk(self, tmp_path: Path):
        """Rule B may legitimately empty the set for a kana front with no kanji
        headword (accepted); the UNSCOPED probe path still finds the kana row."""
        db_path = tmp_path / "junk.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [DictRow(term="シャベル", reading="しゃべる", content="<div>shovel</div>", sequence=1)],
        )
        conn = open_dictionary(db_path)
        try:
            # Scoped render path drops the kana-only match (Rule B, no kanji term).
            assert lookup(conn, "しゃべる") == []
            assert lookup_many(conn, [("しゃべる", None)])["しゃべる"] == []
            # Unscoped (existence/attestation probe) keeps it — the word is still
            # attested via the kana-term reading row.
            assert lookup_many(conn, [("しゃべる", None)], scope_homographs=False)["しゃべる"] == [
                ("<div>shovel</div>", "", 1)
            ]
        finally:
            conn.close()

    @pytest.mark.parametrize("term", ["ＯＵＴ", "OUT"])
    def test_rule_b_katakana_query_keeps_a_latin_headword(self, tmp_path: Path, term: str):
        """JMdict lists アウト only under ＯＵＴ (and ワイシャツ under Ｙシャツ): a
        spelling of the word itself, not a kana homograph."""
        db_path = tmp_path / "out.sqlite"
        create_index(db_path)
        bulk_insert(db_path, [DictRow(term=term, reading="あうと", content="<div>out</div>", sequence=1)])
        conn = open_dictionary(db_path)
        try:
            expected = [("<div>out</div>", "", 1)]
            assert lookup(conn, "アウト", "アウト", lemma="アウト") == expected
            assert lookup_many(conn, [("アウト", "アウト")], lemmas={"アウト": "アウト"})["アウト"] == expected
        finally:
            conn.close()

    def _seed_on(self, db_path: Path) -> None:
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="恩", reading="おん", content="<div>favour</div>", score=1999800, sequence=1),
                DictRow(term="ＯＮ", reading="おん", content="<div>switched on</div>", score=-200, sequence=2),
                DictRow(term="おん", reading="おん", content="<div>grunt</div>", score=-200, sequence=3),
            ],
        )

    def test_rule_b_a_loanword_takes_its_latin_headword_over_kanji_homographs(self, tmp_path: Path):
        """オン the tagger reads as the loanword (lemma オン) is ＯＮ, not 恩.

        Mining passes no lemma for it: one equal to the front is left out."""
        db_path = tmp_path / "on.sqlite"
        self._seed_on(db_path)
        conn = open_dictionary(db_path)
        try:
            scoped = lookup(conn, "オン", "オン", lemma="オン")
            assert scoped == [("<div>switched on</div>", "", 2)]
            assert lookup_many(conn, [("オン", "オン")], lemmas={"オン": "オン"})["オン"] == scoped
            assert lookup(conn, "オン", "オン") == scoped
            assert lookup_many(conn, [("オン", "オン")])["オン"] == scoped
        finally:
            conn.close()

    def test_rule_b_a_native_lemma_keeps_kanji_and_latin_headwords(self, tmp_path: Path):
        db_path = tmp_path / "on.sqlite"
        self._seed_on(db_path)
        conn = open_dictionary(db_path)
        try:
            assert lookup(conn, "オン", lemma="音") == [
                ("<div>favour</div>", "", 1),
                ("<div>switched on</div>", "", 2),
            ]
            assert lookup(conn, "オン", lemma="恩") == [("<div>favour</div>", "", 1)]
        finally:
            conn.close()


class TestLemmaScoping:
    """Rule A': lemma-exact scoping for kana fronts.

    A kana-spelled token (mined_form ゆう, lemma 言う) resolves purely through the
    folded-reading scan, where every ゆう-reading homograph qualifies and score
    ranking buries the right lexeme (有 1999800 > 夕 > 結う > 言う 989800 in the
    real JMdict build). When the caller supplies the token's lemma and at least
    one fetched row's term equals it, the scope keeps only those rows (plus
    same-content duplicates — the Rule A carve-out). On a hiragana front the
    lemma outranks a same-spelled headword; on a katakana front the headword
    (Rule A) still wins. No lemma row ⇒ fall through to Rule A or B unchanged.
    """

    def _seed_yuu(self, db_path: Path) -> None:
        # Mirrors the real JMdict ゆう constellation: four lexemes share the
        # reading ゆう; 言う ranks LAST by score.
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="有", reading="ゆう", content="<div>existence</div>", score=1999800, sequence=1),
                DictRow(term="夕", reading="ゆう", content="<div>evening</div>", score=1999800, sequence=2),
                DictRow(term="結う", reading="ゆう", content="<div>to do up hair</div>", score=999800, sequence=3),
                DictRow(term="言う", reading="ゆう", content="<div>to say</div>", score=989800, sequence=4),
            ],
        )

    def test_lemma_scopes_kana_query_to_lemma_rows(self, tmp_path: Path):
        db_path = tmp_path / "yuu.sqlite"
        self._seed_yuu(db_path)
        conn = open_dictionary(db_path)
        try:
            scoped = lookup(conn, "ゆう", "ゆう", lemma="言う")
            assert scoped == [("<div>to say</div>", "", 4)]
            assert lookup_many(conn, [("ゆう", "ゆう")], lemmas={"ゆう": "言う"})["ゆう"] == scoped
        finally:
            conn.close()

    def test_no_lemma_keeps_current_ranking(self, tmp_path: Path):
        """Without a lemma the pre-A' behavior is pinned: Rule B keeps every
        kanji-term homograph and score ranking leads with 有."""
        db_path = tmp_path / "yuu.sqlite"
        self._seed_yuu(db_path)
        conn = open_dictionary(db_path)
        try:
            unscoped = lookup(conn, "ゆう", "ゆう")
            assert [c for c, _, _ in unscoped] == [
                "<div>existence</div>",
                "<div>evening</div>",
                "<div>to do up hair</div>",
                "<div>to say</div>",
            ]
            assert lookup_many(conn, [("ゆう", "ゆう")])["ゆう"] == unscoped
        finally:
            conn.close()

    def test_hiragana_front_follows_lemma_over_unrelated_kana_headword(self, tmp_path: Path):
        """かつ the conjunction (lemma 且つ) is not カツ the cutlet, though the
        cutlet entry also lists the spelling かつ and so matches term-exact."""
        db_path = tmp_path / "katsu.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="かつ", reading="かつ", content="<div>cutlet</div>", sequence=1),
                DictRow(term="カツ", reading="かつ", content="<div>cutlet</div>", score=999800, sequence=1),
                DictRow(term="且つ", reading="かつ", content="<div>and; moreover</div>", score=999800, sequence=2),
                DictRow(term="勝つ", reading="かつ", content="<div>to win</div>", score=1999800, sequence=3),
            ],
        )
        conn = open_dictionary(db_path)
        try:
            scoped = lookup(conn, "かつ", "かつ", lemma="且つ")
            assert scoped == [("<div>and; moreover</div>", "", 2)]
            assert lookup_many(conn, [("かつ", "かつ")], lemmas={"かつ": "且つ"})["かつ"] == scoped
            # No lemma in hand: the spelling is all there is to go on.
            assert [c for c, _, _ in lookup(conn, "かつ", "かつ")] == ["<div>cutlet</div>", "<div>cutlet</div>"]
        finally:
            conn.close()

    def test_hiragana_front_keeps_the_lemma_entrys_own_kana_headword(self, tmp_path: Path):
        """こう (lemma 斯う): the entry's kana headword row carries the lemma
        row's content and stays, ahead of it; the stork spelled こう goes."""
        db_path = tmp_path / "kou.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="こう", reading="こう", content="<div>in this way</div>", tags="common", sequence=1),
                DictRow(term="斯う", reading="こう", content="<div>in this way</div>", tags="rare", sequence=1),
                DictRow(term="こう", reading="こう", content="<div>stork</div>", sequence=2),
            ],
        )
        conn = open_dictionary(db_path)
        try:
            scoped = lookup(conn, "こう", "こう", lemma="斯う")
            assert scoped == [("<div>in this way</div>", "common", 1), ("<div>in this way</div>", "rare", 1)]
            assert lookup_many(conn, [("こう", "こう")], lemmas={"こう": "斯う"})["こう"] == scoped
        finally:
            conn.close()

    def test_katakana_front_keeps_term_exact_over_lemma(self, tmp_path: Path):
        """サイコ "psycho" is tagged with the native lemma 柴胡: on a katakana
        front the spelling wins and the lemma plays no part."""
        db_path = tmp_path / "saiko.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="サイコ", reading="さいこ", content="<div>psycho</div>", sequence=1),
                DictRow(term="柴胡", reading="さいこ", content="<div>Bupleurum root</div>", sequence=2),
            ],
        )
        conn = open_dictionary(db_path)
        try:
            scoped = lookup(conn, "サイコ", "さいこ", lemma="柴胡")
            assert scoped == [("<div>psycho</div>", "", 1)]
            assert lookup_many(conn, [("サイコ", "さいこ")], lemmas={"サイコ": "柴胡"})["サイコ"] == scoped
        finally:
            conn.close()

    def test_lemma_content_carveout_keeps_same_gloss_duplicate(self, tmp_path: Path):
        """A rescript variant row (云う) sharing the lemma row's exact content
        survives to union its tags, like Rule A's carve-out; the distinct-gloss
        homograph (夕) is still dropped."""
        db_path = tmp_path / "carveout.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="言う", reading="ゆう", content="<div>to say</div>", tags="common", sequence=1),
                DictRow(term="云う", reading="ゆう", content="<div>to say</div>", tags="rare", sequence=2),
                DictRow(term="夕", reading="ゆう", content="<div>evening</div>", sequence=3),
            ],
        )
        conn = open_dictionary(db_path)
        try:
            scoped = lookup(conn, "ゆう", "ゆう", lemma="言う")
            contents = [c for c, _, _ in scoped]
            assert contents.count("<div>to say</div>") == 2
            assert "<div>evening</div>" not in contents
            assert lookup_many(conn, [("ゆう", "ゆう")], lemmas={"ゆう": "言う"})["ゆう"] == scoped
        finally:
            conn.close()

    def test_lemma_without_matching_rows_falls_through_to_rule_b(self, tmp_path: Path):
        """Lemma given but no row carries it (いえる: lemma 言う, rows only 癒える)
        ⇒ identical to the no-lemma result (Rule B keeps kanji terms)."""
        db_path = tmp_path / "ieru.sqlite"
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(term="癒える", reading="いえる", content="<div>to heal</div>", sequence=1),
                DictRow(term="イエル", reading="いえる", content="<div>kana noise</div>", sequence=2),
            ],
        )
        conn = open_dictionary(db_path)
        try:
            with_lemma = lookup(conn, "いえる", "いえる", lemma="言う")
            assert with_lemma == lookup(conn, "いえる", "いえる")
            assert with_lemma == [("<div>to heal</div>", "", 1)]
            assert lookup_many(conn, [("いえる", "いえる")], lemmas={"いえる": "言う"})["いえる"] == with_lemma
        finally:
            conn.close()

    def test_unscoped_probe_ignores_lemma(self, tmp_path: Path):
        """scope_homographs=False (existence/attestation probes) stays byte-
        identical to pre-A' behavior even when a lemma is supplied."""
        db_path = tmp_path / "probe.sqlite"
        self._seed_yuu(db_path)
        conn = open_dictionary(db_path)
        try:
            unscoped = lookup_many(conn, [("ゆう", "ゆう")], scope_homographs=False, lemmas={"ゆう": "言う"})["ゆう"]
            assert len(unscoped) == 4
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# U10: commonness/quality attestation infra (foundation, zero behavior change)
# ---------------------------------------------------------------------------


class TestRowIsCommon:
    """``row_is_common`` splits on ASCII space and matches COMMON_TAG_CATEGORIES."""

    def _meta(self):
        return {
            "frequent": TagMeta(name="frequent", category="frequent", ord=0, notes="", score=0.0),
            "popular": TagMeta(name="popular", category="popular", ord=0, notes="", score=0.0),
            "n": TagMeta(name="n", category="partOfSpeech", ord=0, notes="", score=0.0),
            # A multi-word Yomitan tag NAME with an internal NBSP.
            "priority form": TagMeta(name="priority form", category="popular", ord=0, notes="", score=0.0),
        }

    def test_common_category_marks_common(self):
        assert row_is_common("frequent", self._meta()) is True
        assert row_is_common("popular", self._meta()) is True

    def test_non_common_category_not_common(self):
        assert row_is_common("n", self._meta()) is False

    def test_empty_tags_not_common(self):
        assert row_is_common("", self._meta()) is False

    def test_unknown_tag_not_common(self):
        assert row_is_common("nonexistent", self._meta()) is False

    def test_mixed_tags_any_common_wins(self):
        assert row_is_common("n popular", self._meta()) is True

    def test_nbsp_tag_name_kept_whole(self):
        """A tag name with an internal NBSP is looked up whole (ASCII-space split
        only), so 'priority\\u00a0form' matches its popular-category row."""
        meta = self._meta()
        assert row_is_common("priority form", meta) is True
        # Splitting on NBSP would shatter it into two unknown tokens → miss.
        assert "priority" not in meta and "form" not in meta

    def test_categories_constant(self):
        assert "frequent" in COMMON_TAG_CATEGORIES
        assert "popular" in COMMON_TAG_CATEGORIES
        assert len(COMMON_TAG_CATEGORIES) == 2


class TestAttestDetail:
    """``attest_detail`` — term-exact always, kana reading arm gated on flag."""

    def _seed(self, db_path: Path) -> None:
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                # verb: term-exact with v5 rules + a common tag
                DictRow(term="有る", reading="ある", content="<div>be</div>", tags="popular", rules="v5", sequence=1),
                # kanji headword reachable by its reading あく (kana query)
                DictRow(term="開く", reading="あく", content="<div>open</div>", tags="", rules="v5", sequence=2),
                # noun: term-exact, EMPTY rules, common
                DictRow(
                    term="日本", reading="にほん", content="<div>Japan</div>", tags="frequent", rules="", sequence=3
                ),
            ],
        )

    def test_term_exact_only_when_readings_off(self, tmp_path: Path):
        db = tmp_path / "t.sqlite"
        self._seed(db)
        conn = open_dictionary(db)
        try:
            # あく is only a READING here (term is 開く); readings off → no attest.
            res = attest_detail(conn, ["有る", "あく"], include_readings=False)
        finally:
            conn.close()
        assert res["有る"] == [AttestRow("term", "v5", "popular")]
        assert res["あく"] == []

    def test_reading_arm_attests_kana_query(self, tmp_path: Path):
        db = tmp_path / "t.sqlite"
        self._seed(db)
        conn = open_dictionary(db)
        try:
            res = attest_detail(conn, ["あく"], include_readings=True)
        finally:
            conn.close()
        assert res["あく"] == [AttestRow("reading", "v5", "")]

    def test_reading_arm_folds_katakana_query(self, tmp_path: Path):
        """A katakana query folds to the stored (hiragana) reading — same fold as
        lookup_many's reading arm."""
        db = tmp_path / "t.sqlite"
        self._seed(db)
        conn = open_dictionary(db)
        try:
            res = attest_detail(conn, ["アク"], include_readings=True)
        finally:
            conn.close()
        assert res["アク"] == [AttestRow("reading", "v5", "")]

    def test_term_wins_over_reading_for_same_row(self, tmp_path: Path):
        """A kana headword double-keyed (term == reading) is classified 'term'
        once, not both term and reading."""
        db = tmp_path / "t.sqlite"
        create_index(db)
        bulk_insert(
            db,
            [DictRow(term="にほん", reading="にほん", content="<div>x</div>", tags="", rules="", sequence=1)],
        )
        conn = open_dictionary(db)
        try:
            res = attest_detail(conn, ["にほん"], include_readings=True)
        finally:
            conn.close()
        assert res["にほん"] == [AttestRow("term", "", "")]

    def test_empty_rules_and_tags_preserved(self, tmp_path: Path):
        db = tmp_path / "t.sqlite"
        self._seed(db)
        conn = open_dictionary(db)
        try:
            res = attest_detail(conn, ["日本"], include_readings=False)
        finally:
            conn.close()
        # Noun: term-exact with EMPTY rules but a common tag — rules carried as "".
        assert res["日本"] == [AttestRow("term", "", "frequent")]

    def test_every_word_present_and_deduped(self, tmp_path: Path):
        db = tmp_path / "t.sqlite"
        self._seed(db)
        conn = open_dictionary(db)
        try:
            res = attest_detail(conn, ["有る", "無い語", "有る"], include_readings=False)
        finally:
            conn.close()
        assert set(res.keys()) == {"有る", "無い語"}
        assert res["無い語"] == []

    def test_empty_word_list(self, tmp_path: Path):
        db = tmp_path / "t.sqlite"
        self._seed(db)
        conn = open_dictionary(db)
        try:
            assert attest_detail(conn, [], include_readings=True) == {}
        finally:
            conn.close()

    def test_chunking_over_bind_cap(self, tmp_path: Path):
        """A word list larger than _BIND_CHUNK still attests every term row."""
        db = tmp_path / "t.sqlite"
        create_index(db)
        n = _BIND_CHUNK * 2 + 5
        bulk_insert(
            db,
            [
                DictRow(term=f"w{i}", reading=None, content=f"<div>{i}</div>", tags="", rules="", sequence=i)
                for i in range(n)
            ],
        )
        conn = open_dictionary(db)
        try:
            words = [f"w{i}" for i in range(n)]
            res = attest_detail(conn, words, include_readings=True)
        finally:
            conn.close()
        assert all(res[f"w{i}"] == [AttestRow("term", "", "")] for i in range(n))

    def test_reading_arm_uses_a_smaller_chunk(self, tmp_path: Path):
        """A common kana reading can attest thousands of rows; the reading arm
        batches fewer words per round trip than the term-only arm so those
        rows can't compound across many words in one fetchall()."""
        db = tmp_path / "t.sqlite"
        create_index(db)
        n = _ATTEST_READING_CHUNK + 10  # forces exactly 2 reading-arm chunks
        bulk_insert(
            db,
            [
                DictRow(term=f"w{i}", reading=f"r{i}", content=f"<div>{i}</div>", tags="", rules="", sequence=i)
                for i in range(n)
            ],
        )
        conn = open_dictionary(db)
        try:
            spy = _ExecSpy(conn)
            words = [f"w{i}" for i in range(n)]
            attest_detail(spy, words, include_readings=True)
            assert spy.calls == 2
        finally:
            conn.close()


class TestRedirectRows:
    """Redirect ("pointer") rows from the yomidevs/Jitendex JMdict exports.

    Convention (verified on both catalog dicts): a search-only spelling's row
    carries the U+27F6 arrow in its content and the NEGATION of the canonical
    entry's sequence. The read paths splice the canonical rows in at the
    redirect's rank instead of returning the arrow as a definition.
    """

    ARROW_CONTENT = '<li class="gloss-item">⟶お互い様</li>'

    def _seed(self, db_path: Path):
        create_index(db_path)
        bulk_insert(
            db_path,
            [
                DictRow(
                    term="お互い様",
                    reading="おたがいさま",
                    content="<li>mutual</li>",
                    tags="n",
                    rules="",
                    score=0,
                    sequence=1270320,
                ),
                DictRow(
                    term="お互いさま",
                    reading=None,
                    content=self.ARROW_CONTENT,
                    score=-101,
                    sequence=-1270320,
                ),
            ],
        )

    def test_lookup_resolves_redirect_to_canonical_rows(self, tmp_path: Path):
        db = tmp_path / "d.sqlite"
        self._seed(db)
        conn = open_dictionary(db)
        try:
            assert lookup(conn, "お互いさま") == [("<li>mutual</li>", "n", 1270320)]
        finally:
            conn.close()

    def test_lookup_many_matches_lookup(self, tmp_path: Path):
        db = tmp_path / "d.sqlite"
        self._seed(db)
        conn = open_dictionary(db)
        try:
            single = lookup(conn, "お互いさま")
            batch = lookup_many(conn, [("お互いさま", None), ("お互い様", "おたがいさま")])
            assert batch["お互いさま"] == single
            assert batch["お互い様"] == [("<li>mutual</li>", "n", 1270320)]
        finally:
            conn.close()

    def test_mixed_result_splices_at_the_redirect_rank(self, tmp_path: Path):
        """A term-exact redirect resolves in place, ahead of reading-only rows."""
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(
            db,
            [
                DictRow(term="借り", reading="かり", content="<li>debt</li>", sequence=5),
                DictRow(term="狩り", reading="かり", content="<li>hunting</li>", sequence=6),
                DictRow(
                    term="かり", reading=None, content='<li class="gloss-item">⟶借り</li>', score=-101, sequence=-5
                ),
            ],
        )
        conn = open_dictionary(db)
        try:
            results = lookup(conn, "かり")
            assert results[0] == ("<li>debt</li>", "", 5)
            assert "⟶" not in "".join(content for content, _t, _s in results)
        finally:
            conn.close()

    def test_arrowless_negative_sequence_passes_through(self, tmp_path: Path):
        """A foreign dict using negative sequences for real content is untouched."""
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(db, [DictRow(term="変", reading="へん", content="<li>strange</li>", sequence=-42)])
        conn = open_dictionary(db)
        try:
            assert lookup(conn, "変") == [("<li>strange</li>", "", -42)]
        finally:
            conn.close()

    def test_unresolvable_redirect_is_a_miss(self, tmp_path: Path):
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(
            db,
            [DictRow(term="孤児", reading=None, content='<li class="gloss-item">⟶親</li>', score=-101, sequence=-999)],
        )
        conn = open_dictionary(db)
        try:
            assert lookup(conn, "孤児") == []
            assert lookup_many(conn, [("孤児", None)])["孤児"] == []
        finally:
            conn.close()

    def test_duplicate_redirects_splice_target_once(self, tmp_path: Path):
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(
            db,
            [
                DictRow(term="的", reading="まと", content="<li>target</li>", sequence=7),
                DictRow(
                    term="まとい", reading=None, content='<li class="gloss-item">⟶的</li>', score=-101, sequence=-7
                ),
                DictRow(
                    term="まとい", reading=None, content='<li class="gloss-item">⟶的 b</li>', score=-102, sequence=-7
                ),
            ],
        )
        conn = open_dictionary(db)
        try:
            assert lookup(conn, "まとい") == [("<li>target</li>", "", 7)]
        finally:
            conn.close()

    def test_lookup_with_rules_resolves_and_carries_canonical_rules(self, tmp_path: Path):
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(
            db,
            [
                DictRow(term="頷く", reading="うなずく", content="<li>nod</li>", rules="v5", sequence=8),
                DictRow(
                    term="うなづく", reading=None, content='<li class="gloss-item">⟶頷く</li>', score=-101, sequence=-8
                ),
            ],
        )
        conn = open_dictionary(db)
        try:
            assert lookup_with_rules(conn, "うなづく") == [("<li>nod</li>", "", 8, "v5")]
        finally:
            conn.close()

    def test_redirect_free_batch_pays_no_extra_query(self, tmp_path: Path):
        """Hot path: one execute per lookup_many chunk when nothing redirects."""
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(db, [DictRow(term="猫", reading="ねこ", content="<li>cat</li>", sequence=1)])
        conn = open_dictionary(db)
        try:
            spy = _ExecSpy(conn)
            lookup_many(spy, [("猫", None), ("犬", None)])
            assert spy.calls == 1
        finally:
            conn.close()

    def test_exact_term_sequences_folds_to_abs(self, tmp_path: Path):
        """A kana redirect with a reading shares lexeme identity with its target."""
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(
            db,
            [
                DictRow(term="あかん", reading="あかん", content="<li>no good</li>", sequence=1000230),
                DictRow(
                    term="あかーん",
                    reading="あかーん",
                    content='<li class="gloss-item">⟶あかん</li>',
                    score=-103,
                    sequence=-1000230,
                ),
            ],
        )
        conn = open_dictionary(db)
        try:
            found = exact_term_sequences(conn, [("あかーん", "あかーん"), ("あかん", "あかん")])
            assert found == {
                ("あかーん", "あかーん"): {1000230},
                ("あかん", "あかん"): {1000230},
            }
        finally:
            conn.close()

    def test_redirect_skips_target_already_in_rows(self, tmp_path: Path):
        """Result set holding both a redirect row and its target's own row must
        not emit the canonical content twice (pool-slot burn)."""
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(
            db,
            [
                DictRow(term="遣る", reading="やる", content='["do (canonical)"]', sequence=100),
                DictRow(term="遣る", reading="やる", content='["⟶ 遣る"]', score=-101, sequence=-100),
            ],
        )
        conn = open_dictionary(db)
        try:
            rows = lookup(conn, "遣る")
            contents = [content for content, _tags, _seq in rows]
            assert contents.count('["do (canonical)"]') == 1
        finally:
            conn.close()

    def test_exact_term_sequences_keeps_foreign_negative_sequences(self, tmp_path: Path):
        """A dict using negative sequences for real content (no arrow) must keep
        -N and +N as distinct identities."""
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(
            db,
            [
                DictRow(term="語", reading="ご", content='["sense A"]', sequence=7),
                DictRow(term="語", reading="ご", content='["sense B (foreign negative)"]', sequence=-7),
            ],
        )
        conn = open_dictionary(db)
        try:
            found = exact_term_sequences(conn, [("語", "ご")])
            assert found[("語", "ご")] == {7, -7}
        finally:
            conn.close()


class _PlainKeys:
    """A folding pair with no row-demotion rank — the 31 profiles that have none.

    NFC on both halves, every row kept, so the only thing separating it from
    ``_RankingKeys`` is the optional method.
    """

    def fold_term(self, s: str) -> str:
        return unicodedata.normalize("NFC", s)

    def fold_reading(self, s: str | None) -> str | None:
        return unicodedata.normalize("NFC", s) if s is not None else None

    def homograph_keep_mask(self, word, rows, lemma=None):
        return [True] * len(rows)


class _RankingKeys(_PlainKeys):
    """The same pair, carrying the optional row-demotion rank.

    The storage seam is what is under test here, not any language's own pattern
    list: a row whose content says ``pointer`` states no sense of its own.
    """

    def sense_rank(self, content: str, tags: str, pos: str | None) -> int:
        return 1 if "pointer" in content else 0


class _TagPosKeys(_PlainKeys):
    """A rank reading only what the seam adds: the row's tags and the token's POS.

    A row tagged with the token's POS leads; a ``name`` row trails. Every call
    is recorded so a test can see exactly what storage handed over.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None]] = []

    def sense_rank(self, content: str, tags: str, pos: str | None) -> int:
        self.calls.append((content, tags, pos))
        if tags == "name":
            return 2
        return 0 if pos is not None and tags == pos else 1


_SENSE = DictRow(term="干", reading="gān", content="<div>dry</div>", sequence=4429)
_SURNAME = DictRow(term="干", reading="gān", content="<div>pointer: surname</div>", sequence=4428)
_VARIANT = DictRow(term="干", reading="gān", content="<div>pointer: variant</div>", sequence=4425)

_JA_ARCHAIC = DictRow(
    term="辛い",
    reading="からい",
    content='<li class="gloss-sc-li">(archaic) harsh; severe</li>',
    sequence=1595570,
)
_JA_SENSE = DictRow(
    term="辛い",
    reading="からい",
    content='<li class="gloss-sc-li">spicy; hot</li>',
    sequence=1595571,
)
_JA_OTHER_READING = DictRow(
    term="辛い",
    reading="つらい",
    content='<li class="gloss-sc-li">painful; heart-breaking</li>',
    sequence=2827864,
)


class TestSenseRankDemotion:
    """A profile-supplied row rank reorders rows INSIDE one reading-priority group.

    Nothing is dropped and no other tiebreak moves: the index's own sequence
    order still decides among the rows that state a sense and among the rows
    that only point elsewhere.
    """

    @pytest.mark.parametrize("order", list(itertools.permutations([_SENSE, _SURNAME, _VARIANT])))
    def test_a_pointer_row_never_leads_whatever_the_index_order(self, tmp_path: Path, order):
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(db, list(order))
        conn = open_dictionary(db)
        try:
            contents = [c for c, _tags, _seq in lookup(conn, "干", "gān", keys=_RankingKeys())]
        finally:
            conn.close()
        assert contents == [_SENSE.content, _VARIANT.content, _SURNAME.content]

    def test_without_the_rank_the_index_order_stands(self, tmp_path: Path):
        """A folding pair with no rank orders exactly as before."""
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(db, [_SENSE, _SURNAME, _VARIANT])
        conn = open_dictionary(db)
        try:
            plain = [c for c, _tags, _seq in lookup(conn, "干", "gān")]
            no_rank = [c for c, _tags, _seq in lookup(conn, "干", "gān", keys=_PlainKeys())]
        finally:
            conn.close()
        assert plain == [_VARIANT.content, _SURNAME.content, _SENSE.content]
        assert no_rank == plain

    def test_the_japanese_pair_keeps_the_index_order(self, tmp_path: Path):
        """ja invariance on the real profile pair and a real multi-row lookup.

        辛い is three JMdict rows; the archaic one the zh rule would demote is
        the one the index puts first, and the katakana boost only reaches the
        からい rows through ja's own reading folding.
        """
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(db, [_JA_ARCHAIC, _JA_SENSE, _JA_OTHER_READING])
        conn = open_dictionary(db)
        try:
            ja = [c for c, _tags, _seq in lookup(conn, "辛い", "カライ", keys=get_profile("ja").dict_keys)]
            unfolded = [c for c, _tags, _seq in lookup(conn, "辛い", "からい")]
        finally:
            conn.close()
        assert ja == [_JA_ARCHAIC.content, _JA_SENSE.content, _JA_OTHER_READING.content]
        assert ja == unfolded

    def test_nothing_is_dropped_and_each_side_keeps_its_own_order(self, tmp_path: Path):
        db = tmp_path / "d.sqlite"
        create_index(db)
        rows = [
            DictRow(term="干", reading="gān", content="<div>pointer: a</div>", sequence=1),
            DictRow(term="干", reading="gān", content="<div>sense: a</div>", sequence=2),
            DictRow(term="干", reading="gān", content="<div>pointer: b</div>", sequence=3),
            DictRow(term="干", reading="gān", content="<div>sense: b</div>", sequence=4),
        ]
        bulk_insert(db, rows)
        conn = open_dictionary(db)
        try:
            contents = [c for c, _tags, _seq in lookup(conn, "干", "gān", keys=_RankingKeys())]
        finally:
            conn.close()
        assert sorted(contents) == sorted(row.content for row in rows)
        assert contents == [
            "<div>sense: a</div>",
            "<div>sense: b</div>",
            "<div>pointer: a</div>",
            "<div>pointer: b</div>",
        ]

    def test_the_reading_boost_still_outranks_the_demotion(self, tmp_path: Path):
        """Demotion is a tiebreak, not a new leading key: a matching-reading
        pointer still beats a sense the reader's reading does not select."""
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(
            db,
            [
                DictRow(term="干", reading="gàn", content="<div>to do</div>", sequence=37998),
                DictRow(term="干", reading="gān", content="<div>pointer: surname</div>", sequence=4428),
            ],
        )
        conn = open_dictionary(db)
        try:
            contents = [c for c, _tags, _seq in lookup(conn, "干", "gān", keys=_RankingKeys())]
        finally:
            conn.close()
        assert contents == ["<div>pointer: surname</div>", "<div>to do</div>"]

    def test_lookup_many_matches_lookup_row_for_row(self, tmp_path: Path):
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(db, [_SURNAME, _SENSE, _VARIANT])
        conn = open_dictionary(db)
        try:
            keys = _RankingKeys()
            batch = lookup_many(conn, [("干", "gān"), ("干", None)], keys=keys)
            assert batch["干"] == lookup(conn, "干", "gān", keys=keys)
        finally:
            conn.close()

    def test_the_variant_fallback_demotes_too(self, tmp_path: Path):
        """``lookup_with_rules`` renders a card through the same path, so a
        traditional front reaching its entry by spelling variant gets the same
        lead as the direct hit."""
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(db, [_SURNAME, _SENSE, _VARIANT])
        conn = open_dictionary(db)
        try:
            contents = [c for c, _tags, _seq, _rules in lookup_with_rules(conn, "干", keys=_RankingKeys())]
        finally:
            conn.close()
        assert contents[0] == _SENSE.content


_PICK_NAME = DictRow(term="pick", reading=None, content="<div>A surname.</div>", tags="name")
_PICK_NOUN = DictRow(term="pick", reading=None, content="<div>A pickaxe.</div>", tags="n")
_PICK_VERB = DictRow(term="pick", reading=None, content="<div>To choose.</div>", tags="v")


class TestSenseRankSeesTagsAndPos:
    """The rank is handed each row's tags and the token's part of speech.

    wty rows all carry score 0 and sequence 0, so without these the import id
    alone orders a word's parts of speech and its proper-name rows.
    """

    @pytest.fixture
    def conn(self, tmp_path: Path):
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(db, [_PICK_NAME, _PICK_NOUN, _PICK_VERB])
        conn = open_dictionary(db)
        yield conn
        conn.close()

    def test_the_token_pos_row_leads_and_the_name_row_trails(self, conn):
        contents = [c for c, _tags, _seq in lookup(conn, "pick", None, pos="v", keys=_TagPosKeys())]
        assert contents == [_PICK_VERB.content, _PICK_NOUN.content, _PICK_NAME.content]

    def test_storage_hands_over_the_row_tags_and_the_token_pos(self, conn):
        keys = _TagPosKeys()
        lookup(conn, "pick", None, pos="v", keys=keys)
        assert sorted(keys.calls) == sorted(
            (row.content, row.tags, "v") for row in (_PICK_NAME, _PICK_NOUN, _PICK_VERB)
        )

    def test_no_pos_leaves_only_the_tag_rank(self, conn):
        contents = [c for c, _tags, _seq in lookup(conn, "pick", None, keys=_TagPosKeys())]
        assert contents == [_PICK_NOUN.content, _PICK_VERB.content, _PICK_NAME.content]

    def test_lookup_many_matches_lookup_row_for_row(self, conn):
        keys = _TagPosKeys()
        batch = lookup_many(conn, [("pick", None), ("other", None)], pos={"pick": "v"}, keys=keys)
        assert batch["pick"] == lookup(conn, "pick", None, pos="v", keys=keys)
        assert batch["other"] == []

    def test_each_word_ranks_by_its_own_pos(self, tmp_path: Path):
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(
            db,
            [
                _PICK_NOUN,
                _PICK_VERB,
                DictRow(term="watch", reading=None, content="<div>A timepiece.</div>", tags="n"),
                DictRow(term="watch", reading=None, content="<div>To look at.</div>", tags="v"),
            ],
        )
        conn = open_dictionary(db)
        try:
            keys = _TagPosKeys()
            batch = lookup_many(conn, [("pick", None), ("watch", None)], pos={"watch": "v"}, keys=keys)
        finally:
            conn.close()
        assert [c for c, _t, _s in batch["pick"]] == [_PICK_NOUN.content, _PICK_VERB.content]
        assert [c for c, _t, _s in batch["watch"]] == ["<div>To look at.</div>", "<div>A timepiece.</div>"]

    def test_the_variant_fallback_hands_over_the_row_tags(self, conn):
        contents = [c for c, _tags, _seq, _rules in lookup_with_rules(conn, "pick", keys=_TagPosKeys())]
        assert contents == [_PICK_NOUN.content, _PICK_VERB.content, _PICK_NAME.content]

    def test_the_japanese_pair_ignores_the_pos(self, tmp_path: Path):
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(db, [_JA_ARCHAIC, _JA_SENSE, _JA_OTHER_READING])
        conn = open_dictionary(db)
        try:
            keys = get_profile("ja").dict_keys
            with_pos = lookup(conn, "辛い", "からい", pos="形容詞", keys=keys)
            batch = lookup_many(conn, [("辛い", "からい")], pos={"辛い": "形容詞"}, keys=keys)["辛い"]
            without = lookup(conn, "辛い", "からい", keys=keys)
        finally:
            conn.close()
        assert with_pos == without == batch


def _form_of(term: str, *targets: str, reading: str | None = None) -> DictRow:
    """A wty ``non-lemma`` row as the importer stores it: one deinflection pair per named target."""
    return DictRow(
        term=term,
        reading=reading,
        content=render_glossary_entry([[target, ["form-of"]] for target in targets]),
        tags="non-lemma",
    )


def _lemma(term: str, gloss: str, tags: str, rules: str = "") -> DictRow:
    return DictRow(term=term, reading=None, content=f"<div>{gloss}</div>", tags=tags, rules=rules)


class _PromotingKeys(_PlainKeys):
    """A rank that puts a form row naming ``tahu`` ahead of every other row (a profile's own choice)."""

    def sense_rank(self, content: str, tags: str, pos: str | None) -> int:
        return 0 if tags == "non-lemma" and "tahu" in content else 1


class _ClassSpliceKeys(_PlainKeys):
    """Keys whose splice reads only the target rows tagged with the token's own class (wty-sl-en's shape)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def splice_row_fits(self, tags: str, pos: str) -> bool:
        self.calls.append((tags, pos))
        return tags.split(" ")[0] == {"NOUN": "n", "VERB": "v"}.get(pos)


class TestFormOfRows:
    """wty ``non-lemma`` rows on the render read paths.

    A form row beside a lemma row is dropped; a form row left alone is replaced
    by the lemma rows of the terms it names, one hop; targets the dictionary
    does not file as headwords add nothing, so an all-pointer hit can be a miss.
    """

    @staticmethod
    def _open(tmp_path: Path, rows: list[DictRow], keys=None) -> sqlite3.Connection:
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(db, rows, keys=keys)
        return open_dictionary(db)

    @staticmethod
    def _contents(rows) -> list[str]:
        return [row[0] for row in rows]

    def test_a_lemma_row_drops_the_form_rows_beside_it(self, tmp_path: Path):
        """uk зараз: the form row naming зараза carries the reading S24 boosts, and still goes."""
        keys = get_profile("uk").dict_keys
        conn = self._open(
            tmp_path,
            [
                _lemma("зараз", "now", "adv"),
                _form_of("зараз", "зараза", reading="зара́з"),
                _form_of("зараз", "зара́за"),
                _lemma("зараза", "infection", "n"),
            ],
            keys,
        )
        try:
            for pos in (None, "ADV", "NOUN"):
                assert self._contents(lookup(conn, "зараз", "зара́з", keys=keys, pos=pos)) == ["<div>now</div>"]
            assert lookup_many(conn, [("зараз", "зара́з")], keys=keys)["зараз"] == [("<div>now</div>", "adv", None)]
        finally:
            conn.close()

    def test_a_pointer_only_hit_reads_its_targets_lemma_rows_one_hop(self, tmp_path: Path):
        """vi cảm ơn names cám ơn, whose own reverse pointer back to cảm ơn is never followed."""
        keys = get_profile("vi").dict_keys
        conn = self._open(
            tmp_path,
            [_form_of("cảm ơn", "cám ơn"), _lemma("cám ơn", "thank you", "v"), _form_of("cám ơn", "cảm ơn", "cảm ơn")],
            keys,
        )
        try:
            assert lookup(conn, "cảm ơn", keys=keys) == [("<div>thank you</div>", "v", None)]
            assert lookup(conn, "cám ơn", keys=keys) == [("<div>thank you</div>", "v", None)]
        finally:
            conn.close()

    def test_a_pointer_whose_target_has_no_lemma_row_is_a_miss(self, tmp_path: Path):
        """công ty names công ti, which this dictionary lacks; mailem names mail, itself only a form row."""
        conn = self._open(
            tmp_path,
            [
                _form_of("công ty", "công ti"),
                _form_of("mailem", "mail"),
                _form_of("mail", "maila"),
                _lemma("maila", "x", "n"),
            ],
        )
        try:
            for word in ("công ty", "mailem"):
                assert lookup(conn, word) == []
                assert lookup_many(conn, [(word, None)])[word] == []
                assert lookup_with_rules(conn, word) == []
        finally:
            conn.close()

    def test_each_target_is_read_once_and_absent_ones_add_nothing(self, tmp_path: Path):
        """fi kahvi: repeated members and repeated rows naming kaffi splice its rows once."""
        keys = get_profile("fi").dict_keys
        conn = self._open(
            tmp_path,
            [
                _form_of("kahvi", "kaffi", "kaffi", "kaffi"),
                _form_of("kahvi", "kahwi"),
                _form_of("kahvi", "kaffi"),
                _lemma("kaffi", "coffee", "n"),
                _lemma("kaffi", "café", "n"),
            ],
            keys,
        )
        try:
            assert self._contents(lookup(conn, "kahvi", keys=keys)) == ["<div>coffee</div>", "<div>café</div>"]
        finally:
            conn.close()

    def test_the_targets_rows_rank_as_a_lookup_of_the_target_would(self, tmp_path: Path):
        keys = _TagPosKeys()
        conn = self._open(tmp_path, [_form_of("picked", "pick"), _PICK_NAME, _PICK_NOUN, _PICK_VERB])
        try:
            spliced = lookup(conn, "picked", pos="v", keys=keys)
            direct = lookup(conn, "pick", pos="v", keys=keys)
        finally:
            conn.close()
        assert spliced == direct and self._contents(spliced)[0] == _PICK_VERB.content

    def test_the_targets_of_a_run_of_form_rows_rank_together(self, tmp_path: Path):
        """uk мене names Мен before я: the place name still sorts after the pronoun."""
        keys = get_profile("uk").dict_keys
        conn = self._open(
            tmp_path,
            [
                _form_of("мене", "Мен"),
                _form_of("мене", "я"),
                _lemma("Мен", "Maine", "name"),
                _lemma("я", "I", "pron"),
            ],
            keys,
        )
        try:
            single = self._contents(lookup(conn, "мене", keys=keys, pos="PRON"))
            batch = self._contents(lookup_many(conn, [("мене", None)], keys=keys, pos={"мене": "PRON"})["мене"])
        finally:
            conn.close()
        assert single == batch == ["<div>I</div>", "<div>Maine</div>"]

    def test_lookup_many_matches_lookup_with_one_shared_target_read(self, tmp_path: Path):
        keys = get_profile("fi").dict_keys
        rows = [
            _form_of("haluatko", "haluta"),
            _lemma("haluta", "to want", "v"),
            _form_of("söit", "syödä"),
            _lemma("syödä", "to eat", "v"),
            _lemma("eilen", "yesterday", "adv"),
            _form_of("eilen", "eilenä", "eilenä"),
        ]
        conn = self._open(tmp_path, rows, keys)
        try:
            words = ["haluatko", "söit", "eilen", "kahvi"]
            spy = _ExecSpy(conn)
            batch = lookup_many(spy, [(w, None) for w in words], keys=keys)
            assert spy.calls == 2
            for word in words:
                assert batch[word] == lookup(conn, word, keys=keys)
            assert self._contents(batch["haluatko"]) == ["<div>to want</div>"]
            assert self._contents(batch["eilen"]) == ["<div>yesterday</div>"]
        finally:
            conn.close()

    def test_the_variant_fallback_splices_and_carries_the_targets_rules(self, tmp_path: Path):
        keys = get_profile("vi").dict_keys
        conn = self._open(
            tmp_path, [_form_of("kỹ thuật", "kĩ thuật"), _lemma("kĩ thuật", "technology", "n", "n")], keys
        )
        try:
            assert lookup_with_rules(conn, "kỹ thuật", keys=keys) == [("<div>technology</div>", "n", None, "n")]
        finally:
            conn.close()

    def test_a_form_row_the_profile_ranks_first_survives_and_reads_its_target(self, tmp_path: Path):
        """The rank decides: id tau's pointer to tahu, promoted by the profile, leads with tahu's meaning."""
        rows = [
            _lemma("tau", "the Greek letter tau", "n"),
            _form_of("tau", "tahu"),
            _form_of("tau", "tahu"),
            _lemma("tahu", "to know", "v"),
        ]
        conn = self._open(tmp_path, rows)
        try:
            promoted = self._contents(lookup(conn, "tau", keys=_PromotingKeys()))
            batch = lookup_many(conn, [("tau", None)], keys=_PromotingKeys())["tau"]
            plain = self._contents(lookup(conn, "tau", keys=_PlainKeys()))
        finally:
            conn.close()
        assert promoted == ["<div>to know</div>", "<div>the Greek letter tau</div>"]
        assert self._contents(batch) == promoted
        assert plain == ["<div>the Greek letter tau</div>"]

    def test_a_wty_profile_ranks_a_form_row_over_name_only_lemma_rows(self, tmp_path: Path):
        """uk августа: for a common noun the genitive of август beats the given name; for a name it does not."""
        keys = get_profile("uk").dict_keys
        conn = self._open(
            tmp_path,
            [_lemma("августа", "Augusta", "name"), _form_of("августа", "август"), _lemma("август", "August", "n")],
            keys,
        )
        try:
            noun = self._contents(lookup(conn, "августа", keys=keys, pos="NOUN"))
            name = self._contents(lookup(conn, "августа", keys=keys, pos="PROPN"))
        finally:
            conn.close()
        assert noun == ["<div>August</div>", "<div>Augusta</div>"]
        assert name == ["<div>Augusta</div>"]

    def test_declared_keys_splice_only_the_target_rows_of_the_tokens_class(self, tmp_path: Path):
        """sl mama names the verb imeti, picks the noun and verb pick: a token reads its own class's rows."""
        rows = [_form_of("mama", "imeti"), _lemma("imeti", "to have", "v impf pf"), _form_of("picks", "pick")]
        conn = self._open(tmp_path, [*rows, _PICK_NAME, _PICK_NOUN, _PICK_VERB])
        keys = _ClassSpliceKeys()
        try:
            for lookup_pos, word, expected in (
                ("NOUN", "mama", []),
                ("VERB", "mama", ["<div>to have</div>"]),
                ("NOUN", "picks", [_PICK_NOUN.content]),
                ("VERB", "picks", [_PICK_VERB.content]),
            ):
                single = self._contents(lookup(conn, word, keys=keys, pos=lookup_pos))
                batch = self._contents(lookup_many(conn, [(word, None)], keys=keys, pos={word: lookup_pos})[word])
                # The variant ladder's read, handed the class of the token the candidate came from.
                ladder = self._contents(lookup_with_rules(conn, word, keys=keys, pos=lookup_pos))
                assert single == batch == ladder == expected, (word, lookup_pos)
            assert ("v impf pf", "NOUN") in keys.calls
            # No token class in hand, or keys without the test: every target row, as before.
            keys.calls.clear()
            assert self._contents(lookup(conn, "mama", keys=keys)) == ["<div>to have</div>"]
            assert self._contents(lookup_with_rules(conn, "mama", keys=keys)) == ["<div>to have</div>"]
            assert keys.calls == []
            assert self._contents(lookup(conn, "mama", keys=_PlainKeys(), pos="NOUN")) == ["<div>to have</div>"]
        finally:
            conn.close()

    def test_a_dictionary_without_form_rows_is_untouched(self, tmp_path: Path):
        """JMdict/CC-CEDICT shapes: no ``non-lemma`` tag, so no extra query and the same rows."""
        conn = self._open(tmp_path, [_JA_ARCHAIC, _JA_SENSE, _JA_OTHER_READING, _SENSE, _SURNAME])
        try:
            spy = _ExecSpy(conn)
            lookup_many(spy, [("辛い", "からい"), ("干", "gān")], keys=get_profile("ja").dict_keys)
            assert spy.calls == 1
            assert self._contents(lookup(conn, "辛い", "からい")) == [
                _JA_ARCHAIC.content,
                _JA_SENSE.content,
                _JA_OTHER_READING.content,
            ]
        finally:
            conn.close()


class _ReadingFormKeys(_PlainKeys):
    """A profile whose form lookup also matches the reading column (wty-ro-en's shape)."""

    term_rows_match_reading = True


class _CasefoldReadingFormKeys(_ReadingFormKeys):
    """The same, with a casefolding term key (the Latin profiles' fold)."""

    def fold_term(self, s: str) -> str:
        return unicodedata.normalize("NFC", s).casefold()


class TestTermRowsReadingMatch:
    """``term_rows`` is exact-term by default; a profile's keys may declare the reading column too.

    wty-ro-en keys a form row without diacritics and stores the real spelling as its reading
    (``lasa`` / ``lasă`` -> ``lăsa``), so the exact-term read of ``lasă`` finds nothing.
    """

    _LASA = _form_of("lasa", "lăsa", reading="lasă")
    _LASHA = _form_of("lasa", "laș", reading="lașă")
    _LASA_LEMMA = _lemma("lăsa", "to leave", "v")

    @staticmethod
    def _open(tmp_path: Path, rows: list[DictRow], keys) -> sqlite3.Connection:
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(db, rows, keys=keys)
        return open_dictionary(db)

    def test_the_default_read_ignores_the_reading_column(self, tmp_path: Path):
        conn = self._open(tmp_path, [self._LASA, self._LASA_LEMMA], _PlainKeys())
        try:
            for keys in (None, _PlainKeys()):
                assert term_rows(conn, ["lasă"], keys=keys) == {}
        finally:
            conn.close()

    def test_declared_keys_reach_a_form_row_through_its_reading(self, tmp_path: Path):
        keys = _ReadingFormKeys()
        conn = self._open(tmp_path, [self._LASA, self._LASHA, self._LASA_LEMMA], keys)
        try:
            found = term_rows(conn, ["lasă", "lăsa", "absent"], keys=keys)
        finally:
            conn.close()
        assert found == {
            "lasă": [(self._LASA.content, "non-lemma")],
            "lăsa": [(self._LASA_LEMMA.content, "v")],
        }

    def test_term_matches_lead_and_a_row_matching_both_ways_comes_once(self, tmp_path: Path):
        """``căuta``: its own lemma row by term, the ``cauta`` form row spelt ``căuta`` by reading."""
        keys = _ReadingFormKeys()
        spelt = _form_of("cauta", "căta", reading="căuta")
        both = _form_of("căuta", "căuta", reading="căuta")
        conn = self._open(tmp_path, [spelt, _lemma("căuta", "to look for", "v"), both], keys)
        try:
            found = term_rows(conn, ["căuta"], keys=keys)
        finally:
            conn.close()
        assert found == {
            "căuta": [("<div>to look for</div>", "v"), (both.content, "non-lemma"), (spelt.content, "non-lemma")]
        }

    def test_the_terms_are_folded_before_both_matches(self, tmp_path: Path):
        keys = _CasefoldReadingFormKeys()
        conn = self._open(tmp_path, [self._LASA, self._LASA_LEMMA], keys)
        try:
            found = term_rows(conn, ["Lasă", "LĂSA"], keys=keys)
        finally:
            conn.close()
        assert found == {"Lasă": [(self._LASA.content, "non-lemma")], "LĂSA": [(self._LASA_LEMMA.content, "v")]}

    def test_a_request_spanning_several_chunks_is_answered_whole(self, tmp_path: Path):
        keys = _ReadingFormKeys()
        rows = [_form_of(f"f{i}", f"l{i}", reading=f"r{i}") for i in range(2 * _BIND_CHUNK)]
        conn = self._open(tmp_path, rows, keys)
        try:
            found = term_rows(conn, [f"r{i}" for i in range(2 * _BIND_CHUNK + 50)], keys=keys)
        finally:
            conn.close()
        assert set(found) == {f"r{i}" for i in range(2 * _BIND_CHUNK)}
        assert found["r0"] == [(rows[0].content, "non-lemma")]


class TestCompressedContent:
    def test_codec_round_trips_and_scrubs_lone_surrogates(self):
        from anki_miner.services.dictionary.storage import ContentCodec, build_content_dict

        codec = ContentCodec(build_content_dict(['<li class="gloss-item">to eat</li>'] * 50))
        for text in ("", "<li>食べる</li>", "a\nb", "x" * 100_000):
            assert codec.decode(codec.encode(text)) == text
        assert codec.decode(codec.encode("danger\ud867ous")) == "danger�ous"

    def test_the_preset_dictionary_spans_the_samples_within_the_window(self):
        from anki_miner.services.dictionary.storage import build_content_dict

        samples = [f"<li>{i:05d}{'x' * 1000}</li>" for i in range(2000)]
        content_dict = build_content_dict(samples)
        assert 30_000 < len(content_dict) <= 32 * 1024
        assert b"<li>00000" not in content_dict and b"<li>01" in content_dict
        assert build_content_dict([]) == b"" and build_content_dict(["", ""]) == b""

    def test_rows_are_stored_deflated_against_the_index_preset_dictionary(self, tmp_path: Path):
        db = tmp_path / "d.sqlite"
        create_index(db)
        rows = [
            DictRow(term=f"t{i}", reading=None, content=f'<li class="gloss-item">sense {i}</li>') for i in range(50)
        ]
        bulk_insert(db, rows)

        raw = sqlite3.connect(db)
        try:
            [(stored,)] = raw.execute("SELECT content FROM entries WHERE term = 't7'").fetchall()
            [(content_dict,)] = raw.execute("SELECT data FROM content_dict").fetchall()
        finally:
            raw.close()
        assert isinstance(stored, bytes) and len(stored) < len(rows[7].content)
        assert b"gloss-item" in content_dict

        conn = open_dictionary(db)
        try:
            assert content_row(conn, "SELECT content FROM entries WHERE term = 't7'")[0] == rows[7].content
        finally:
            conn.close()

    def test_a_second_insert_reuses_the_preset_dictionary(self, tmp_path: Path):
        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(db, [DictRow(term="a", reading=None, content="<li>first</li>")])
        bulk_insert(db, [DictRow(term="b", reading=None, content="<li>second</li>")])
        with pytest.raises(ValueError, match="another preset dictionary"):
            bulk_insert(db, [DictRow(term="c", reading=None, content=b"\x00")], content_dict=b"other")

        conn = open_dictionary(db)
        try:
            assert conn.execute("SELECT COUNT(*) FROM content_dict").fetchone()[0] == 1
            assert [c for (c,) in content_rows(conn, "SELECT content FROM entries ORDER BY id")] == [
                "<li>first</li>",
                "<li>second</li>",
            ]
        finally:
            conn.close()

    def test_a_plain_read_only_connection_cannot_read_content(self, tmp_path: Path):
        from anki_miner.services.dictionary.storage import open_readonly

        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(db, [DictRow(term="a", reading=None, content="<li>x</li>")])
        conn = open_readonly(db)
        try:
            with pytest.raises(AttributeError, match="codec"):
                lookup(conn, "a")
        finally:
            conn.close()

    def test_threads_sharing_one_connection_keep_making_progress(self, tmp_path: Path):
        """Providers share one connection across worker threads. A Python
        function called from inside SQLite deadlocked two of them; decoding
        after the fetch cannot."""
        import threading
        import time

        db = tmp_path / "d.sqlite"
        create_index(db)
        bulk_insert(db, [DictRow(term=f"t{i}", reading=f"r{i}", content=f"<li>sense {i}</li>") for i in range(200)])
        conn = open_dictionary(db)
        stop = time.monotonic() + 1.0
        counts = [0, 0]

        def looks_up() -> None:
            while time.monotonic() < stop:
                lookup(conn, "t7")
                counts[0] += 1

        def probes() -> None:
            while time.monotonic() < stop:
                terms_exist(conn, ["t1", "t2", "t3"])
                counts[1] += 1

        threads = [threading.Thread(target=looks_up, daemon=True), threading.Thread(target=probes, daemon=True)]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
            assert not any(thread.is_alive() for thread in threads)
            assert min(counts) > 0
        finally:
            conn.close()

    def test_a_v6_index_is_refused_until_reimported(self, tmp_path: Path):
        from anki_miner.services.dictionary.providers.indexed_provider import IndexedDictProvider

        db = tmp_path / "old" / "index.sqlite"
        create_index(db)
        bulk_insert(db, [DictRow(term="a", reading=None, content="<li>x</li>")])
        write_meta(db, {"schema_version": "6", "source_name": "Old", "format": "yomitan", "entry_count": "1"})

        assert IndexedDictProvider("old", db, display_name="Old").load() is False
