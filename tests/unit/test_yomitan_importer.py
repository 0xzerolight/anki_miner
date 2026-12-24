"""Tests for the Yomitan zip importer."""

import contextlib
import json
import logging
import sqlite3
import zipfile
from pathlib import Path

import pytest

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import SetupError
from anki_miner.services._sqlite_index import read_ownership_marker
from anki_miner.services.definition_service import DefinitionService
from anki_miner.services.dictionary.importers.yomitan_importer import (
    _PROGRESS_SCALE,
    YomitanImportResult,
    derive_dict_id_from_zip,
    import_yomitan_zip,
    read_yomitan_title,
)
from anki_miner.services.dictionary.providers.indexed_provider import IndexedDictProvider
from anki_miner.services.dictionary.storage import SCHEMA_VERSION, open_dictionary, read_meta
from tests.fixtures.dictionary.build_yomitan_fixture import build_yomitan_zip
from tests.fixtures.dictionary.content_rows import content_row, content_rows


class TestImportYomitanZip:
    def test_import_creates_sqlite_with_expected_rows(self, tmp_path: Path):
        zip_path = build_yomitan_zip(tmp_path / "src" / "test.zip")
        dest_root = tmp_path / "dicts"

        result = import_yomitan_zip(zip_path, dest_root)

        assert isinstance(result, YomitanImportResult)
        assert result.dict_id.startswith("test-dict")
        assert result.entry_count == 2

        db_path = dest_root / result.dict_id / "index.sqlite"
        assert db_path.exists()
        assert read_ownership_marker(db_path.parent) == ("dictionary", result.dict_id)

        conn = open_dictionary(db_path)
        try:
            count = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
            assert count == 2
            content = content_row(conn, "SELECT content FROM entries WHERE term = ?", ("食べる",))[0]
            assert "to eat" in content
            # Tag badges moved to provider-side composition (Task 4); content
            # is now glossary-only items. Task 3 will populate DictRow.tags.
            assert '<li class="gloss-item">' in content
        finally:
            conn.close()

        meta = read_meta(db_path)
        assert meta["schema_version"] == str(SCHEMA_VERSION)
        assert meta["format"] == "yomitan"
        assert meta["source_name"] == "Test Dict"
        assert meta["source_revision"] == "v1"
        assert meta["entry_count"] == "2"

    def test_import_survives_lone_surrogate_in_glossary(self, tmp_path: Path):
        """Issue #67: a hand-converted dict with a lone UTF-16 surrogate in a
        glossary must import (scrubbed to U+FFFD) instead of crashing with
        'utf-8 codec can't encode character ... surrogates not allowed'.

        json.dumps writes '\\ud867' as an escape; the importer's json.loads
        reproduces the lone surrogate — the exact production path."""
        term_banks = [[["危険", "きけん", "", "", 0, ["danger\ud867ous"], 1, ""]]]
        zip_path = build_yomitan_zip(tmp_path / "src" / "bad.zip", term_banks=term_banks)
        dest_root = tmp_path / "dicts"

        result = import_yomitan_zip(zip_path, dest_root)
        assert result.entry_count == 1

        db_path = dest_root / result.dict_id / "index.sqlite"
        conn = open_dictionary(db_path)
        try:
            content = content_row(conn, "SELECT content FROM entries WHERE term = ?", ("危険",))[0]
            assert "danger�ous" in content
            assert "\ud867" not in content
        finally:
            conn.close()

    def test_import_skips_type_malformed_entry(self, tmp_path: Path):
        """An arity-valid but type-bad entry (non-numeric score) is counted and
        skipped, not raised — the valid entries in the bank still import."""
        term_banks = [
            [
                ["食べる", "たべる", "", "", 0, ["to eat"], 1, ""],
                # score column (index 4) is a non-numeric string: int() would raise.
                ["飲む", "のむ", "", "", "high", ["to drink"], 2, ""],
                ["犬", "いぬ", "", "", 0, ["dog"], 3, ""],
            ]
        ]
        zip_path = build_yomitan_zip(tmp_path / "src" / "bad_type.zip", term_banks=term_banks)
        dest_root = tmp_path / "dicts"

        result = import_yomitan_zip(zip_path, dest_root)

        assert result.entry_count == 2
        assert result.skipped_malformed == 1
        db_path = dest_root / result.dict_id / "index.sqlite"
        conn = open_dictionary(db_path)
        try:
            terms = {r[0] for r in conn.execute("SELECT term FROM entries").fetchall()}
            assert terms == {"食べる", "犬"}
        finally:
            conn.close()

    @pytest.mark.parametrize(
        "glossary",
        [
            pytest.param([], id="empty-glossary"),
            pytest.param([""], id="empty-string"),
            pytest.param([[]], id="empty-list-member"),
            pytest.param([{"type": "unsupported", "text": "lost"}], id="unsupported-member"),
            pytest.param(
                ["", [], {"type": "unsupported", "text": "lost"}],
                id="all-empty-members",
            ),
        ],
    )
    def test_empty_rendered_entry_is_not_stored_or_allowed_to_mask_fallback(
        self,
        tmp_path: Path,
        glossary: list[object],
    ):
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "empty.zip",
            term_banks=[[["犬", "いぬ", "", "", 0, glossary, 1, ""]]],
            tag_banks=[],
        )
        dest_root = tmp_path / "dicts"

        result = import_yomitan_zip(zip_path, dest_root)

        db_path = dest_root / result.dict_id / "index.sqlite"
        conn = open_dictionary(db_path)
        try:
            stored_count = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        finally:
            conn.close()

        class LowerProvider:
            name = "lower"

            def load(self) -> bool:
                return True

            def is_available(self) -> bool:
                return True

            def lookup(self, word: str) -> str | None:
                return "LOWER" if word == "犬" else None

        top = IndexedDictProvider(result.dict_id, db_path)
        definitions = DefinitionService(AnkiMinerConfig(), [top, LowerProvider()]).get_definitions_batch(
            [("犬", "いぬ")]
        )
        top.close()

        assert result.entry_count == 0
        assert read_meta(db_path)["entry_count"] == "0"
        assert stored_count == 0
        assert definitions == ["LOWER"]

    def test_progress_reaches_total_only_after_commit_and_promotion(self, tmp_path: Path):
        zip_path = build_yomitan_zip(tmp_path / "src" / "test.zip")
        dest_root = tmp_path / "dicts"
        final_db = dest_root / "test-dict-v1" / "index.sqlite"
        events: list[tuple[int, int, str, bool, int | None]] = []

        def record_progress(cur: int, total: int, msg: str) -> None:
            promoted = final_db.exists()
            committed_count: int | None = None
            if promoted:
                conn = open_dictionary(final_db)
                try:
                    committed_count = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
                finally:
                    conn.close()
            events.append((cur, total, msg, promoted, committed_count))

        import_yomitan_zip(
            zip_path,
            dest_root,
            progress=record_progress,
        )

        # "Done" is the entries-based terminal signal; the mid-insert
        # files_done/total_term_files calls also reach cur == total > 0 well
        # before promotion, so filtering on message avoids conflating the two.
        completion_events = [event for event in events if event[2] == "Done"]
        assert [(msg, promoted, count) for _, _, msg, promoted, count in completion_events] == [("Done", True, 2)]

        # "finalizing" holds the full scaled total (the bar stays at 100%
        # while the lookup indexes build) — every earlier stage marker is
        # still indeterminate (0, 0).
        stage_positions: list[int] = []
        for stage in ("validating", "extracting", "inserting", "finalizing"):
            position, event = next(
                (position, event) for position, event in enumerate(events) if stage in event[2].lower()
            )
            if stage == "finalizing":
                assert event[:2] == (_PROGRESS_SCALE, _PROGRESS_SCALE)
            else:
                assert event[:2] == (0, 0)
            stage_positions.append(position)
        assert stage_positions == sorted(stage_positions)

    def test_import_leaves_the_lookup_indexes_built(self, tmp_path: Path):
        import sqlite3

        zip_path = build_yomitan_zip(tmp_path / "src" / "indexed.zip")
        dest_root = tmp_path / "dicts"

        result = import_yomitan_zip(zip_path, dest_root)

        db_path = dest_root / result.dict_id / "index.sqlite"
        with sqlite3.connect(db_path) as conn:
            indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        # Built after the rows land rather than maintained per insert, but the
        # imported database still has to arrive fully indexed.
        assert {"idx_term", "idx_reading"} <= indexes

    def test_insert_progress_reports_files_done_against_bank_total(self, tmp_path: Path):
        """``progress`` calls during entry insertion are determinate against the
        term-bank count scaled by ``_PROGRESS_SCALE``: ``total`` is pinned to
        ``bank_total * _PROGRESS_SCALE``, ``cur`` never exceeds ``total``, and
        the raw sequence is non-decreasing, ending with a terminal ``(total,
        total)`` call once ``bulk_insert`` returns. Stage markers stay
        ``(0, 0, ...)``."""
        bank_size = 2000
        banks = [
            [[f"t{bank}-{i}", "", "", "", 0, [f"d{bank}-{i}"], i, ""] for i in range(bank_size)] for bank in range(3)
        ]
        zip_path = build_yomitan_zip(tmp_path / "src" / "multi-bank.zip", term_banks=banks, tag_banks=[])
        events: list[tuple[int, int, str]] = []

        import_yomitan_zip(
            zip_path,
            tmp_path / "dicts",
            progress=lambda cur, total, msg: events.append((cur, total, msg)),
        )

        total = 3 * _PROGRESS_SCALE
        insert_events = [event for event in events if event[2].startswith("Inserted ")]
        assert len(insert_events) >= 2
        assert all(evt_total == total for _, evt_total, _ in insert_events)
        # bulk_insert's trailing (post-loop) flush fires after files_done has
        # already advanced for the just-finished bank; on_insert_progress
        # clamps its own emission to total, so the RAW sequence stays
        # monotonic and bounded — no consumer-side clamping needed here.
        raw = [cur for cur, _, _ in insert_events]
        assert raw == sorted(raw)
        assert all(cur <= total for cur in raw)
        assert raw[0] < total  # at least one non-terminal reading mid-insert
        assert insert_events[-1][:2] == (total, total)

        indeterminate_stage_events = [
            event for event in events if event[2] in {"Validating archive", "Extracting archive", "Inserting entries"}
        ]
        assert indeterminate_stage_events
        assert all(event[:2] == (0, 0) for event in indeterminate_stage_events)
        finalizing_events = [event for event in events if event[2] == "Finalizing import"]
        assert finalizing_events == [(total, total, "Finalizing import")]

    def test_bank_progress_reports_every_bank_against_a_fixed_total(self, tmp_path: Path):
        banks = [[[f"t{bank}-{i}", "", "", "", 0, [f"d{bank}-{i}"], i, ""] for i in range(3)] for bank in range(4)]
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "banks.zip",
            term_banks=banks,
            tag_banks=[],
        )
        seen: list[tuple[int, int]] = []

        import_yomitan_zip(
            zip_path,
            tmp_path / "dicts",
            bank_progress=lambda done, total: seen.append((done, total)),
        )

        assert seen == [(1, 4), (2, 4), (3, 4), (4, 4)]

    def test_bank_progress_is_optional(self, tmp_path: Path):
        zip_path = build_yomitan_zip(tmp_path / "src" / "no-bank-progress.zip")

        # The desktop caller passes only ``progress``; the import must not
        # require the newer callback.
        result = import_yomitan_zip(zip_path, tmp_path / "dicts")

        assert result.entry_count >= 1

    def test_large_bank_reports_monotonic_progress_between_batches(self, tmp_path: Path):
        term_bank = [[f"term-{i}", f"reading-{i}", "", "", 0, [f"definition-{i}"], i, ""] for i in range(5001)]
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "large.zip",
            term_banks=[term_bank],
            tag_banks=[],
        )
        events: list[tuple[int, int, str]] = []

        import_yomitan_zip(
            zip_path,
            tmp_path / "dicts",
            progress=lambda cur, total, msg: events.append((cur, total, msg)),
        )

        # ``cur``/``total`` now carry a scaled files_done/bank fraction (single
        # bank here, so total == _PROGRESS_SCALE throughout); the real
        # inserted count is only in the message. Recover it from there to
        # keep verifying the underlying bulk_insert batch cadence is
        # monotonic across flushes.
        total = _PROGRESS_SCALE
        insert_events = [event for event in events if event[2].startswith("Inserted ")]
        assert len(insert_events) >= 2
        inserted_counts = [int(msg.split()[1].replace(",", "")) for _, _, msg in insert_events]
        assert inserted_counts == sorted(inserted_counts)
        assert inserted_counts[:2] == [5000, 5001]
        # A single-bank import must not sit at 0% for the whole insert and
        # then jump straight to 100%: the mid-batch flush reads a real
        # fraction below total, and on_insert_progress clamps its own
        # emission so the RAW sequence never exceeds total and stays
        # monotonic (see the multi-bank test above for why the internal
        # arithmetic can otherwise overshoot at a bank's last flush).
        raw = [cur for cur, _, _ in insert_events]
        assert raw == sorted(raw)
        assert all(cur <= total for cur in raw)
        assert 0 < raw[0] < total
        assert all(evt_total == total for _, evt_total, _ in insert_events)
        assert insert_events[-1][:2] == (total, total)

    def test_rejects_old_format_version(self, tmp_path: Path):
        zip_path = build_yomitan_zip(tmp_path / "src" / "old.zip", format_version=2)
        with pytest.raises(SetupError, match="Unsupported Yomitan format"):
            import_yomitan_zip(zip_path, tmp_path / "dicts")

    def test_malformed_index_raises_setup_error(self, tmp_path: Path):
        import zipfile

        zip_path = tmp_path / "bad-index.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("index.json", "[]")
            zf.writestr("term_bank_1.json", "[]")

        with pytest.raises(SetupError, match=r"index\.json.*object"):
            import_yomitan_zip(zip_path, tmp_path / "dicts")

    def test_rejects_missing_index_json(self, tmp_path: Path):
        import zipfile

        zip_path = tmp_path / "bad.zip"
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("term_bank_1.json", "[]")
        with pytest.raises(SetupError, match="missing required index.json"):
            import_yomitan_zip(zip_path, tmp_path / "dicts")

    def test_overwrite_disabled_raises_when_dir_exists(self, tmp_path: Path):
        zip_path = build_yomitan_zip(tmp_path / "src" / "test.zip")
        dest_root = tmp_path / "dicts"

        import_yomitan_zip(zip_path, dest_root)

        with pytest.raises(SetupError, match="already exists"):
            import_yomitan_zip(zip_path, dest_root, overwrite=False)

    def test_overwrite_enabled_replaces_existing(self, tmp_path: Path):
        zip_path = build_yomitan_zip(tmp_path / "src" / "test.zip")
        dest_root = tmp_path / "dicts"
        first = import_yomitan_zip(zip_path, dest_root)
        second = import_yomitan_zip(zip_path, dest_root, overwrite=True)
        assert second.dict_id == first.dict_id
        assert (dest_root / first.dict_id / "index.sqlite").exists()

    def test_overwrite_refuses_foreign_same_name_with_plausible_meta(self, tmp_path: Path):
        zip_path = build_yomitan_zip(tmp_path / "src" / "test.zip")
        dest_root = tmp_path / "dicts"
        foreign = dest_root / "catalog-slot"
        foreign.mkdir(parents=True)
        db_path = foreign / "index.sqlite"
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("CREATE TABLE entries (payload TEXT)")
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.executemany(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                (("schema_version", str(SCHEMA_VERSION)), ("source_name", "Test Dict")),
            )
            conn.commit()
        finally:
            conn.close()
        payload = foreign / "keep.txt"
        payload.write_text("foreign", encoding="utf-8")

        with pytest.raises(SetupError, match="not an Anki Miner-managed dictionary"):
            import_yomitan_zip(zip_path, dest_root, dict_id="catalog-slot", overwrite=True)

        assert payload.read_text(encoding="utf-8") == "foreign"

    def test_import_creates_source_zip(self, tmp_path: Path):
        zip_path = build_yomitan_zip(tmp_path / "src" / "test.zip")
        dest_root = tmp_path / "dicts"

        result = import_yomitan_zip(zip_path, dest_root)

        saved = dest_root / result.dict_id / "source.zip"
        assert saved.exists()
        assert saved.read_bytes() == zip_path.read_bytes()

    def test_reimport_seeds_source_zip_for_legacy_dict(self, tmp_path: Path):
        """Pre-existing dict folder (index.sqlite, no source.zip) gains a
        source.zip after the per-row reimport flow (overwrite=True). This is
        the path users hit when reimporting a dict installed before the
        source-copy feature shipped.
        """
        zip_path = build_yomitan_zip(tmp_path / "src" / "test.zip")
        dest_root = tmp_path / "dicts"

        # First import seeds the dict; remove source.zip to simulate legacy.
        first = import_yomitan_zip(zip_path, dest_root)
        legacy_source = dest_root / first.dict_id / "source.zip"
        legacy_source.unlink()
        assert not legacy_source.exists()

        # Per-row reimport path calls the importer with overwrite=True.
        import_yomitan_zip(zip_path, dest_root, overwrite=True)
        assert legacy_source.exists()
        assert legacy_source.read_bytes() == zip_path.read_bytes()

    def test_reimport_replaces_source_zip(self, tmp_path: Path):
        first_zip = build_yomitan_zip(tmp_path / "src" / "first.zip")
        # Different term_banks ⇒ different bytes, same dict_id (title/revision unchanged)
        second_zip = build_yomitan_zip(
            tmp_path / "src" / "second.zip",
            term_banks=[
                [
                    ["食べる", "たべる", "v1", "v1", 0, ["to eat", "to consume"], 1, ""],
                    ["飲む", "のむ", "v5m", "v5m", 0, ["to drink"], 2, ""],
                    ["走る", "はしる", "v5r", "v5r", 0, ["to run"], 3, ""],
                ]
            ],
        )
        dest_root = tmp_path / "dicts"

        first = import_yomitan_zip(first_zip, dest_root)
        import_yomitan_zip(second_zip, dest_root, overwrite=True)

        saved = dest_root / first.dict_id / "source.zip"
        assert saved.read_bytes() == second_zip.read_bytes()
        # No .bak-* folder remains after successful overwrite
        backups = [p for p in dest_root.iterdir() if p.name.startswith(first.dict_id + ".bak-")]
        assert backups == []

    @pytest.mark.parametrize(
        "evil_name",
        [
            "../../../escape.json",  # POSIX traversal
            "..\\..\\escape.json",  # Windows backslash traversal
            "/absolute/escape.json",  # Absolute path
            "C:\\Windows\\escape.json",  # Windows drive letter
            "subdir/../../escape.json",  # Indirect traversal
        ],
    )
    def test_rejects_zip_with_unsafe_paths(self, tmp_path: Path, evil_name: str):
        import zipfile

        bad = tmp_path / "evil.zip"
        bad.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr(evil_name, "{}")
            zf.writestr("index.json", '{"title": "x", "revision": "v1", "format": 3}')

        with pytest.raises(SetupError, match="unsafe|escaping"):
            import_yomitan_zip(bad, tmp_path / "dicts")

    def test_cancel_check_aborts_import(self, tmp_path: Path):
        """cancel_check returning True must raise SetupError and leave dest_root untouched."""
        zip_path = build_yomitan_zip(tmp_path / "src" / "test.zip")
        dest_root = tmp_path / "dicts"
        calls = [0]

        def cancel_check() -> bool:
            calls[0] += 1
            return calls[0] >= 1  # cancel on the very first check

        with pytest.raises(SetupError, match="cancelled"):
            import_yomitan_zip(zip_path, dest_root, cancel_check=cancel_check)

        # dest_root must not contain a partial dict folder
        assert not any(dest_root.iterdir()) if dest_root.exists() else True

    def test_cancel_between_batches_cleans_staging_without_promotion(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import tempfile

        term_bank = [[f"term-{i}", f"reading-{i}", "", "", 0, [f"definition-{i}"], i, ""] for i in range(5001)]
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "large.zip",
            term_banks=[term_bank],
            tag_banks=[],
        )
        dest_root = tmp_path / "dicts"
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(scratch))
        events: list[tuple[int, int, str]] = []

        # ``cur``/``total`` are files_done/total_term_files now (single bank
        # here); the real inserted count driving the cancel point is only in
        # the message, so key off that instead.
        def cancel_check() -> bool:
            return any(msg == "Inserted 5,000 entries" for _, _, msg in events)

        with pytest.raises(SetupError, match="Import cancelled"):
            import_yomitan_zip(
                zip_path,
                dest_root,
                progress=lambda cur, total, msg: events.append((cur, total, msg)),
                cancel_check=cancel_check,
            )

        assert any(msg == "Inserted 5,000 entries" for _, _, msg in events)
        assert not (dest_root / "test-dict-v1").exists()
        assert list(scratch.iterdir()) == []

    def test_cancel_during_extraction_cleans_partial_temp_dir(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import tempfile
        import zipfile

        zip_path = build_yomitan_zip(
            tmp_path / "src" / "extract.zip",
            media_files={f"filler/{i}.bin": b"x" for i in range(3)},
        )
        dest_root = tmp_path / "dicts"
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(scratch))
        extracted: list[str] = []
        original_extract = zipfile.ZipFile.extract

        def extract_member(
            archive: zipfile.ZipFile,
            member: str | zipfile.ZipInfo,
            path: str | Path | None = None,
            pwd: bytes | None = None,
        ) -> str:
            result = original_extract(archive, member, path, pwd)
            extracted.append(member.filename if isinstance(member, zipfile.ZipInfo) else member)
            return result

        monkeypatch.setattr(zipfile.ZipFile, "extract", extract_member)

        with pytest.raises(SetupError, match="Import cancelled"):
            import_yomitan_zip(
                zip_path,
                dest_root,
                cancel_check=lambda: bool(extracted),
            )

        assert len(extracted) == 1
        assert not (dest_root / "test-dict-v1").exists()
        assert list(scratch.iterdir()) == []

    def test_cancel_during_finalization_stops_before_promotion(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import shutil

        zip_path = build_yomitan_zip(tmp_path / "src" / "test.zip")
        dest_root = tmp_path / "dicts"
        cancel_requested = False
        original_copy2 = shutil.copy2

        def copy2_and_cancel(
            src: str | Path,
            dst: str | Path,
            *,
            follow_symlinks: bool = True,
        ) -> str | Path:
            nonlocal cancel_requested
            copied = original_copy2(src, dst, follow_symlinks=follow_symlinks)
            cancel_requested = True
            return copied

        monkeypatch.setattr(shutil, "copy2", copy2_and_cancel)

        with pytest.raises(SetupError, match="Import cancelled"):
            import_yomitan_zip(
                zip_path,
                dest_root,
                cancel_check=lambda: cancel_requested,
            )

        assert cancel_requested
        assert not (dest_root / "test-dict-v1").exists()

    def test_duplicate_import_fails_before_any_staging_work(self, tmp_path: Path):
        """4.7a: a re-add of an existing dict (overwrite=False) must fail right
        after deriving dict_id — before any per-file rendering/progress."""
        zip_path = build_yomitan_zip(tmp_path / "src" / "test.zip")
        dest_root = tmp_path / "dicts"
        import_yomitan_zip(zip_path, dest_root)

        events: list[tuple[int, int, str]] = []
        with pytest.raises(SetupError, match="already exists"):
            import_yomitan_zip(
                zip_path,
                dest_root,
                progress=lambda c, t, m: events.append((c, t, m)),
            )
        messages = [message.lower() for _, _, message in events]
        assert any("validating" in message for message in messages)
        assert any("extracting" in message for message in messages)
        assert not any("insert" in message or "finaliz" in message or message == "done" for message in messages)

    def test_nested_index_json_raises_rezip_diagnostic(self, tmp_path: Path):
        """4.7b: a zip whose index.json is nested under a redundant directory
        (user zipped the folder, not its contents) gets a guiding error."""
        import zipfile

        zip_path = tmp_path / "nested.zip"
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("MyDict/index.json", '{"title": "x", "revision": "v1", "format": 3}')
            zf.writestr("MyDict/term_bank_1.json", "[]")
        with pytest.raises(SetupError, match="re-zip the folder CONTENTS"):
            import_yomitan_zip(zip_path, tmp_path / "dicts")

    def test_malformed_term_entries_counted_and_surfaced(self, tmp_path: Path):
        """4.8: structurally-bad entries are skipped-with-a-count, not silently
        dropped, so a drastically-reduced import is visible."""
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "m.zip",
            term_banks=[
                [
                    ["食べる", "たべる", "v1", "v1", 0, ["to eat"], 1, ""],  # valid
                    ["飲む", "のむ"],  # arity 2 < 6 → malformed
                    ["", "", "", "", 0, ["x"]],  # blank term → malformed
                    "not-a-list",  # not a list → malformed
                ]
            ],
        )
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)
        assert result.entry_count == 1
        assert result.skipped_malformed == 3

    def test_a_frequency_or_pitch_zip_points_to_the_right_page(self, tmp_path: Path):
        import zipfile

        zip_path = tmp_path / "freq.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("index.json", '{"title": "Freq", "format": 3, "revision": "1"}')
            zf.writestr("term_meta_bank_1.json", '[["猫", "freq", 1]]')
        with pytest.raises(SetupError, match="Add it on the Frequency or Pitch Accent page in Settings"):
            import_yomitan_zip(zip_path, tmp_path / "dicts")

    def test_non_array_term_bank_raises_naming_file(self, tmp_path: Path):
        """4.8: a term bank whose top-level JSON is not an array is wholly
        unreadable and raises, naming the offending file."""
        import zipfile

        zip_path = tmp_path / "bad.zip"
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("index.json", '{"title": "x", "revision": "v1", "format": 3}')
            zf.writestr("term_bank_1.json", '{"oops": "object not array"}')
        with pytest.raises(SetupError, match="term_bank_1.json"):
            import_yomitan_zip(zip_path, tmp_path / "dicts")

    def test_media_unsupported_extension_warned_not_copied(self, tmp_path: Path):
        """4.7c: a referenced asset with a non-image extension is skipped with a
        context-rich warning instead of copied blindly into Anki's media store."""
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "m.zip",
            term_banks=[
                [
                    [
                        "走る",
                        "はしる",
                        "v5r",
                        "",
                        0,
                        [{"type": "structured-content", "content": {"tag": "img", "path": "assets/note.txt"}}],
                        1,
                        "",
                    ]
                ]
            ],
            media_files={"assets/note.txt": b"hello"},
        )
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)

        assert any("note.txt" in w and "unsupported media type" in w for w in result.media_warnings)
        assert not (dest_root / result.dict_id / "media" / "assets_note.txt").exists()

    def test_media_undecodable_image_warned_not_copied(self, tmp_path: Path):
        """4.7c: a referenced .png that is not actually a valid image fails the
        Pillow decode probe and is warned about, not copied."""
        pytest.importorskip("PIL")
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "m.zip",
            term_banks=[
                [
                    [
                        "走る",
                        "はしる",
                        "v5r",
                        "",
                        0,
                        [{"type": "structured-content", "content": {"tag": "img", "path": "img/broken.png"}}],
                        1,
                        "",
                    ]
                ]
            ],
            media_files={"img/broken.png": b"not a real png"},
        )
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)

        assert any("broken.png" in w and "decode" in w for w in result.media_warnings)
        assert not (dest_root / result.dict_id / "media" / "img_broken.png").exists()

    def test_dict_media_extracted_and_referenced_by_namespaced_filename(self, tmp_path: Path):
        """Yomitan zips for monolingual dicts ship SVG/PNG assets referenced
        from structured content. The importer must copy those into the dict's
        media folder and rewrite each `<img src>` to the flat namespaced
        filename that AnkiConnect can later serve.
        """
        svg_bytes = b"<svg xmlns='http://www.w3.org/2000/svg'/>"
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "test.zip",
            term_banks=[
                [
                    [
                        "走る",
                        "はしる",
                        "v5r",
                        "",
                        0,
                        [
                            {
                                "type": "structured-content",
                                "content": {
                                    "tag": "span",
                                    "content": [
                                        "はし",
                                        {"tag": "img", "path": "svg/accent.svg"},
                                        "る",
                                    ],
                                },
                            }
                        ],
                        1,
                        "",
                    ],
                ]
            ],
            media_files={"svg/accent.svg": svg_bytes},
        )

        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)

        # Asset copied flat under the dict folder using the safe-basename form.
        media_dir = dest_root / result.dict_id / "media"
        assert media_dir.is_dir()
        copied = media_dir / "svg_accent.svg"
        assert copied.exists()
        assert copied.read_bytes() == svg_bytes

        # Stored HTML references the namespaced flat filename — not the
        # original zip-relative path.
        db_path = dest_root / result.dict_id / "index.sqlite"
        conn = open_dictionary(db_path)
        try:
            content = content_row(conn, "SELECT content FROM entries WHERE term = ?", ("走る",))[0]
        finally:
            conn.close()

        expected_src = f'src="{result.dict_id}__svg_accent.svg"'
        assert expected_src in content
        # Renderer now emits the envelope; class is space-joined with the
        # `gloss-image` marker but `anki-miner-dict-media` still rides along
        # so AnkiService._DICT_MEDIA_IMG_RE picks it up.
        assert "anki-miner-dict-media" in content
        assert 'class="gloss-image anki-miner-dict-media"' in content
        # The dict-internal path must NOT leak into Anki via src; it does
        # however now appear in the envelope's `data-path` for round-tripping.
        assert 'src="svg/accent.svg"' not in content

    def test_no_media_folder_when_no_assets_referenced(self, tmp_path: Path):
        zip_path = build_yomitan_zip(tmp_path / "src" / "plain.zip")
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)
        media_dir = dest_root / result.dict_id / "media"
        assert not media_dir.exists()

    def test_glossary_rendered_into_content(self, tmp_path: Path):
        """Importer must store the rendered glossary HTML for the term's senses.

        Tag badges are now provider-side composition (Task 4) and no longer
        appear in `content`. `DictRow.tags` (Task 3) carries the merged tag
        list; this test only guards that glossary text survives the new
        renderer.
        """
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "test.zip",
            term_banks=[
                [
                    ["走る", "はしる", "v5r", "v5r", 0, ["to run"], 1, "common"],
                ]
            ],
            tag_banks=[
                [
                    ["v5r", "expression", -3, "Godan verb -ru", 0],
                    ["common", "frequency", 0, "Common word", 0],
                ]
            ],
        )
        result = import_yomitan_zip(zip_path, tmp_path / "dicts")

        db_path = tmp_path / "dicts" / result.dict_id / "index.sqlite"
        conn = open_dictionary(db_path)
        try:
            content = content_row(conn, "SELECT content FROM entries WHERE term = ?", ("走る",))[0]
            assert '<li class="gloss-item">' in content
            assert "to run" in content
            # Renderer no longer emits tag badges or tag-list wrapper.
            assert "tag-list" not in content
            assert 'class="tag ' not in content
        finally:
            conn.close()

    def test_import_preserves_one_outer_item_for_multi_member_row(self, tmp_path: Path):
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "multi.zip",
            term_banks=[[["語", "ご", "", "", 0, ["word", "language"], 1, ""]]],
            tag_banks=[],
        )
        result = import_yomitan_zip(zip_path, tmp_path / "dicts")

        conn = open_dictionary(tmp_path / "dicts" / result.dict_id / "index.sqlite")
        try:
            content = content_row(conn, "SELECT content FROM entries WHERE term = ?", ("語",))[0]
        finally:
            conn.close()

        assert content.count('<li class="gloss-item"') == 1
        assert content.count('<li class="gloss-sc-li">') == 2

    def test_import_marks_only_exact_forms_definition_tag(self, tmp_path: Path):
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "forms.zip",
            term_banks=[
                [
                    ["語", "ご", "forms", "", 0, ["語", "ことば"], 1, ""],
                    ["語", "ご", "forms-extra", "", 0, ["not forms"], 1, ""],
                ]
            ],
            tag_banks=[],
        )
        result = import_yomitan_zip(zip_path, tmp_path / "dicts")

        conn = open_dictionary(tmp_path / "dicts" / result.dict_id / "index.sqlite")
        try:
            rows = content_rows(conn, "SELECT content FROM entries WHERE term = ? ORDER BY id", ("語",))
        finally:
            conn.close()

        exact_forms, longer_tag = (row[0] for row in rows)
        assert exact_forms.startswith('<li class="gloss-item" data-sc-content="forms">')
        assert 'data-sc-content="forms"' not in longer_tag

    def test_import_marks_forms_table_outer_item_and_preserves_table_marker(self, tmp_path: Path):
        forms_table = {
            "type": "structured-content",
            "content": {
                "tag": "table",
                "data": {"content": "formsTable"},
                "content": {
                    "tag": "tbody",
                    "content": {"tag": "tr", "content": {"tag": "td", "content": "呪言"}},
                },
            },
        }
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "forms-table.zip",
            term_banks=[[["呪言", "じゅごん", "forms", "", 0, [forms_table], 1, ""]]],
            tag_banks=[],
        )
        result = import_yomitan_zip(zip_path, tmp_path / "dicts")

        conn = open_dictionary(tmp_path / "dicts" / result.dict_id / "index.sqlite")
        try:
            content = content_row(conn, "SELECT content FROM entries WHERE term = ?", ("呪言",))[0]
        finally:
            conn.close()

        assert content.startswith('<li class="gloss-item" data-sc-content="forms">')
        assert '<table class="gloss-sc-table" data-sc-content="formsTable">' in content

    def test_tags_column_populated_from_definition_and_term_tags(self, tmp_path: Path):
        """`DictRow.tags` is the union of term-bank column 3 (definitionTags)
        and column 8 (termTags), space-joined, preserving order.
        """
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "test.zip",
            term_banks=[
                [
                    # definitionTags="v5r vt", termTags="common P"
                    ["走る", "はしる", "v5r vt", "v5r", 0, ["to run"], 1, "common P"],
                ]
            ],
            tag_banks=[],  # no tag_bank_*.json files at all
        )
        result = import_yomitan_zip(zip_path, tmp_path / "dicts")

        db_path = tmp_path / "dicts" / result.dict_id / "index.sqlite"
        conn = open_dictionary(db_path)
        try:
            tags = conn.execute("SELECT tags FROM entries WHERE term = ?", ("走る",)).fetchone()[0]
        finally:
            conn.close()

        # definitionTags first, then termTags, order preserved within each.
        assert tags == "v5r vt common P"

    def test_tags_column_empty_when_no_tag_columns(self, tmp_path: Path):
        """When both definitionTags and termTags are empty strings, `tags=""`."""
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "test.zip",
            term_banks=[
                [
                    ["走る", "はしる", "", "v5r", 0, ["to run"], 1, ""],
                ]
            ],
            tag_banks=[],
        )
        result = import_yomitan_zip(zip_path, tmp_path / "dicts")

        db_path = tmp_path / "dicts" / result.dict_id / "index.sqlite"
        conn = open_dictionary(db_path)
        try:
            tags = conn.execute("SELECT tags FROM entries WHERE term = ?", ("走る",)).fetchone()[0]
        finally:
            conn.close()

        assert tags == ""

    def test_import_succeeds_without_tag_bank_files(self, tmp_path: Path):
        """A zip with zero `tag_bank_*.json` files must still import cleanly.

        Provider-side composition reads tags directly off `DictRow.tags`, so
        the importer no longer requires the legacy tag-bank descriptor files.
        """
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "test.zip",
            term_banks=[
                [
                    ["食べる", "たべる", "v1", "v1", 0, ["to eat"], 1, ""],
                ]
            ],
            tag_banks=[],  # importer must not require tag_bank_*.json
        )
        # Sanity: the fixture really does omit tag-bank files.
        import zipfile

        with zipfile.ZipFile(zip_path, "r") as zf:
            assert not any(n.startswith("tag_bank_") for n in zf.namelist())

        result = import_yomitan_zip(zip_path, tmp_path / "dicts")
        assert result.entry_count == 1


class TestDeriveDictIdFromZip:
    """The shared `derive_dict_id_from_zip` helper used by the Settings UI."""

    def test_matches_importer_dict_id(self, tmp_path: Path):
        """Helper output must equal the importer's `dict_id` for the same zip."""
        zip_path = build_yomitan_zip(tmp_path / "src" / "test.zip", title="My Dict", revision="2024-01")
        derived = derive_dict_id_from_zip(zip_path)
        imported = import_yomitan_zip(zip_path, tmp_path / "dicts").dict_id
        assert derived == imported

    def test_omits_revision_suffix_when_blank(self, tmp_path: Path):
        zip_path = build_yomitan_zip(tmp_path / "src" / "norev.zip", title="NoRev", revision="")
        assert derive_dict_id_from_zip(zip_path) == "norev"

    def test_raises_when_zip_missing(self, tmp_path: Path):
        with pytest.raises(SetupError, match="not found"):
            derive_dict_id_from_zip(tmp_path / "missing.zip")

    def test_raises_on_missing_index_json(self, tmp_path: Path):
        import zipfile

        bad = tmp_path / "noindex.zip"
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("term_bank_1.json", "[]")
        with pytest.raises(SetupError, match="missing required index.json"):
            derive_dict_id_from_zip(bad)

    def test_raises_rezip_diagnostic_on_nested_index(self, tmp_path: Path):
        """4.7b: derive path must also surface the redundant-directory hint."""
        import zipfile

        nested = tmp_path / "nested.zip"
        with zipfile.ZipFile(nested, "w") as zf:
            zf.writestr("Sub/index.json", '{"title": "x", "revision": "v1", "format": 3}')
        with pytest.raises(SetupError, match="re-zip the folder CONTENTS"):
            derive_dict_id_from_zip(nested)

    def test_raises_on_blank_title(self, tmp_path: Path):
        import json
        import zipfile

        bad = tmp_path / "blank.zip"
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("index.json", json.dumps({"title": "", "revision": "v1", "format": 3}))
        with pytest.raises(SetupError, match="missing required 'title'"):
            derive_dict_id_from_zip(bad)

    @pytest.mark.parametrize("reader", [derive_dict_id_from_zip, read_yomitan_title])
    def test_non_object_index_raises_setup_error(self, tmp_path: Path, reader):
        import zipfile

        bad = tmp_path / "non-object.zip"
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("index.json", "[]")

        with pytest.raises(SetupError, match="JSON object"):
            reader(bad)

    def test_raises_on_corrupt_zip(self, tmp_path: Path):
        bad = tmp_path / "corrupt.zip"
        bad.write_bytes(b"this is not a zip file")
        with pytest.raises(SetupError, match="Corrupt zip"):
            derive_dict_id_from_zip(bad)

    def test_oversized_index_json_rejected_without_full_read(self, tmp_path: Path):
        """T-35: a small zip carrying a huge highly-compressible index.json must
        be rejected on its DECLARED uncompressed size, before the bytes are read
        fully into memory (which would OOM the process when a user picks the zip
        for a reimport slot)."""
        import zipfile
        from unittest.mock import patch

        from anki_miner.services.dictionary.importers import yomitan_importer

        bad = tmp_path / "bomb.zip"
        # Declared uncompressed size just over the cap; compresses to a few KB
        # on disk so the test stays fast and small.
        payload = b" " * (yomitan_importer.MAX_INDEX_JSON_BYTES + 1)
        with zipfile.ZipFile(bad, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("index.json", payload)

        # Fail loudly if the implementation ever does an unbounded read of the
        # entry — proving the declared-size cap (or a bounded read) fires first.
        real_read = zipfile.ZipExtFile.read

        def guard(self, n=-1):  # noqa: ANN001
            if n is None or n < 0:
                raise AssertionError("derive_dict_id_from_zip read index.json without a size cap")
            return real_read(self, n)

        with patch.object(zipfile.ZipExtFile, "read", guard), pytest.raises(SetupError, match="(?i)index.json"):
            derive_dict_id_from_zip(bad)


class TestStylesCssCapture:
    """Issue #87: a dictionary's root styles.css is captured into meta."""

    def test_styles_css_stored_in_meta(self, tmp_path: Path):
        css = 'span[data-sc-class="tag"] { color: red }'
        zip_path = build_yomitan_zip(tmp_path / "src" / "styled.zip", styles_css=css)
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)
        meta = read_meta(dest_root / result.dict_id / "index.sqlite")
        assert meta["styles_css"] == css

    def test_no_styles_css_means_no_meta_key(self, tmp_path: Path):
        zip_path = build_yomitan_zip(tmp_path / "src" / "plain.zip")
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)
        meta = read_meta(dest_root / result.dict_id / "index.sqlite")
        assert "styles_css" not in meta

    def test_oversized_styles_css_skipped(self, tmp_path: Path):
        big = "a{color:red}\n" * 60000  # > 512 KiB
        zip_path = build_yomitan_zip(tmp_path / "src" / "big.zip", styles_css=big)
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)
        meta = read_meta(dest_root / result.dict_id / "index.sqlite")
        assert "styles_css" not in meta


class TestTagBankImport:
    """schema v3: tag_bank_*.json + legacy index.json tagMeta → tags table."""

    def test_tag_bank_written_to_tags_table(self, tmp_path: Path):
        # Mirror valid-dictionary1's 15 tags across three banks.
        tag_banks = [
            [
                ["E1", "default", 0, "example tag 1", 0],
                ["E2", "default", 0, "example tag 2", 0],
                ["P", "popular", 0, "popular term", 0],
                ["n", "partOfSpeech", 0, "noun", 0],
                ["vt", "partOfSpeech", 0, "transitive verb", 0],
                ["abbr", "default", 0, "abbreviation", 0],
            ],
            [
                ["K1", "default", 0, "example kanji tag 1", 0],
                ["K2", "default", 0, "example kanji tag 2", 0],
                ["kstat1", "class", 0, "kanji stat 1", 0],
                ["kstat2", "code", 0, "kanji stat 2", 0],
                ["kstat3", "index", 0, "kanji stat 3", 0],
                ["kstat4", "misc", 0, "kanji stat 4", 0],
                ["kstat5", "misc", 0, "kanji stat 5", 0],
            ],
            [
                ["P1", "default", 0, "example pitch tag 1", 0],
                ["P2", "default", 0, "example pitch tag 2", 0],
            ],
        ]
        zip_path = build_yomitan_zip(tmp_path / "src" / "tags.zip", tag_banks=tag_banks)
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)

        conn = open_dictionary(dest_root / result.dict_id / "index.sqlite")
        try:
            rows = conn.execute("SELECT name, category, ord, notes, score FROM tags").fetchall()
        finally:
            conn.close()
        by_name = {r[0]: r for r in rows}
        assert len(rows) == 15
        assert by_name["n"] == ("n", "partOfSpeech", 0, "noun", 0.0)
        assert by_name["vt"][3] == "transitive verb"

    def test_tag_bank_notes_and_order_preserved(self, tmp_path: Path):
        tag_banks = [[["uk", "usage", -2, "word usually written using kana alone", 5]]]
        zip_path = build_yomitan_zip(tmp_path / "src" / "uk.zip", tag_banks=tag_banks)
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)
        conn = open_dictionary(dest_root / result.dict_id / "index.sqlite")
        try:
            row = conn.execute("SELECT category, ord, notes, score FROM tags WHERE name = ?", ("uk",)).fetchone()
        finally:
            conn.close()
        assert row == ("usage", -2, "word usually written using kana alone", 5.0)

    def test_multiword_nbsp_tag_names_survive_import(self, tmp_path: Path):
        """Multi-word tag NAMES must survive import intact.

        Yomitan encodes a multi-word tag *name* with an internal non-breaking
        space (U+00A0) and separates *distinct* tags with an ASCII space. If the
        importer splits on all whitespace, a name like ``priority\xa0form``
        shatters into ``priority``/``form`` fragments that never match their
        tags-table row. This affects ~31.5% of Jitendex entries.
        """
        nbsp = "\u00a0"  # non-breaking space: nbsp WITHIN a name, ASCII space BETWEEN tags
        priority_form = f"priority{nbsp}form"
        rarely_form = f"rarely{nbsp}used{nbsp}form"
        # defTags (entry[2]) = one multi-word name; termTags (entry[7]) = a
        # single-word tag + another multi-word name, ASCII-space separated.
        term_banks = [[["語", "ご", rarely_form, "", 0, ["a word"], 1, f"P {priority_form}"]]]
        tag_banks = [
            [
                [priority_form, "usage", 0, "high priority spelling or reading", 0],
                [rarely_form, "usage", 0, "rarely-used form", 0],
                ["P", "popular", -10, "popular term", 0],
            ]
        ]
        zip_path = build_yomitan_zip(tmp_path / "src" / "nbsp.zip", term_banks=term_banks, tag_banks=tag_banks)
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)
        db = dest_root / result.dict_id / "index.sqlite"

        # 1. Stored entries.tags preserves the nbsp *within* each name; the
        #    ASCII-space-shattered artifact must be absent.
        conn = open_dictionary(db)
        try:
            tags = conn.execute("SELECT tags FROM entries WHERE term = ?", ("語",)).fetchone()[0]
        finally:
            conn.close()
        assert priority_form in tags
        assert rarely_form in tags
        assert "priority form" not in tags  # ASCII-space variant = shattered
        assert "rarely used form" not in tags

        # 2. End-to-end: no tag reaches the card, whole or shattered.
        provider = IndexedDictProvider(result.dict_id, db, display_name="Test Dict")
        provider.load()
        rendered = provider.lookup("語")
        assert rendered is not None
        assert "a word" in rendered
        assert "priority" not in rendered
        assert "rarely" not in rendered

    def test_legacy_index_tag_meta_converted(self, tmp_path: Path):
        """A dict with no tag_bank files but an inline index.json tagMeta."""
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "legacy.zip",
            tag_banks=[],
            index_extra={
                "tagMeta": {
                    "n": {"category": "partOfSpeech", "order": 1, "notes": "noun", "score": 0},
                    "uk": {"category": "usage", "order": -2, "notes": "usually kana", "score": 0},
                }
            },
        )
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)
        conn = open_dictionary(dest_root / result.dict_id / "index.sqlite")
        try:
            rows = {r[0]: r for r in conn.execute("SELECT name, category, ord, notes FROM tags")}
        finally:
            conn.close()
        assert rows["n"] == ("n", "partOfSpeech", 1, "noun")
        assert rows["uk"] == ("uk", "usage", -2, "usually kana")

    def test_index_tag_meta_overrides_bank_on_name_clash(self, tmp_path: Path):
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "clash.zip",
            tag_banks=[[["n", "bank", 0, "from bank", 0]]],
            index_extra={"tagMeta": {"n": {"category": "index", "order": 9, "notes": "from index", "score": 0}}},
        )
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)
        conn = open_dictionary(dest_root / result.dict_id / "index.sqlite")
        try:
            row = conn.execute("SELECT category, notes FROM tags WHERE name = ?", ("n",)).fetchone()
        finally:
            conn.close()
        assert row == ("index", "from index")

    def test_no_tags_leaves_empty_table(self, tmp_path: Path):
        zip_path = build_yomitan_zip(tmp_path / "src" / "notags.zip", tag_banks=[])
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)
        conn = open_dictionary(dest_root / result.dict_id / "index.sqlite")
        try:
            assert conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0] == 0
        finally:
            conn.close()

    def test_rules_populated_from_entry_column_3(self, tmp_path: Path):
        """entry[3] (ruleIdentifiers) is stored on entries.rules."""
        term_banks = [[["食べる", "たべる", "v1", "v1 vs", 0, ["to eat"], 1, ""]]]
        zip_path = build_yomitan_zip(tmp_path / "src" / "rules.zip", term_banks=term_banks)
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)
        conn = open_dictionary(dest_root / result.dict_id / "index.sqlite")
        try:
            rules = conn.execute("SELECT rules FROM entries WHERE term = ?", ("食べる",)).fetchone()[0]
        finally:
            conn.close()
        assert rules == "v1 vs"

    def test_reading_stored_hiragana_folded(self, tmp_path: Path):
        """A katakana reading is folded to hiragana at import (schema v3)."""
        term_banks = [[["硝子", "ガラス", "n", "", 0, ["glass"], 1, ""]]]
        zip_path = build_yomitan_zip(tmp_path / "src" / "kana.zip", term_banks=term_banks)
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)
        conn = open_dictionary(dest_root / result.dict_id / "index.sqlite")
        try:
            reading = conn.execute("SELECT reading FROM entries WHERE term = ?", ("硝子",)).fetchone()[0]
        finally:
            conn.close()
        assert reading == "がらす"


class TestAttributionMetadata:
    """Attribution metadata read at import (author / attribution / description)."""

    def _import(self, tmp_path: Path, index_extra: dict) -> dict:
        zip_path = build_yomitan_zip(tmp_path / "src" / "u.zip", index_extra=index_extra)
        dest_root = tmp_path / "dicts"
        result = import_yomitan_zip(zip_path, dest_root)
        return read_meta(dest_root / result.dict_id / "index.sqlite")

    def test_attribution_round_trips(self, tmp_path: Path):
        meta = self._import(
            tmp_path,
            {
                "author": "Stephen Kraus",
                "attribution": "CC BY-SA 4.0",
                "description": "A free JMdict-based dictionary.",
            },
        )
        assert meta["author"] == "Stephen Kraus"
        assert meta["attribution"] == "CC BY-SA 4.0"
        assert meta["description"] == "A free JMdict-based dictionary."

    def test_update_fields_are_never_recorded(self, tmp_path: Path):
        # The dictionary update-check feature was removed; isUpdatable/indexUrl/
        # downloadUrl are ignored at import.
        meta = self._import(
            tmp_path,
            {
                "isUpdatable": True,
                "indexUrl": "https://jitendex.org/index.json",
                "downloadUrl": "https://jitendex.org/jitendex.zip",
            },
        )
        for key in ("is_updatable", "index_url", "download_url"):
            assert key not in meta

    def test_absent_fields_leave_meta_clean(self, tmp_path: Path):
        meta = self._import(tmp_path, {})
        for key in ("author", "attribution", "description"):
            assert key not in meta


class TestSequencedFlag:
    """index.json ``sequenced`` says whether term-bank sequence numbers mean anything.

    KRDICT declares ``"sequenced": false`` and still writes sequence 1 on every
    row. Stored as-is, that number grouped every homograph of a word into one
    block under one tag line (못: "Noun, ⭐⭐, Adverb, ⭐⭐⭐" over both "nail" and
    "not"), so a dictionary that does not declare itself sequenced stores none.
    """

    #: Two KRDICT homographs of 못: one row each, both carrying sequence 1.
    HOMOGRAPHS = [
        ["못", "", "Noun ⭐⭐", "", 0, ["nail"], 1, ""],
        ["못", "", "Adverb ⭐⭐⭐", "", 0, ["not; cannot"], 1, ""],
    ]

    def _import(self, tmp_path: Path, index_extra: dict) -> Path:
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "k.zip", term_banks=[self.HOMOGRAPHS], tag_banks=[], index_extra=index_extra
        )
        result = import_yomitan_zip(zip_path, tmp_path / "dicts", language="ko")
        return tmp_path / "dicts" / result.dict_id / "index.sqlite"

    def _sequences(self, db_path: Path) -> list[int | None]:
        with sqlite3.connect(db_path) as conn:
            return [row[0] for row in conn.execute("SELECT sequence FROM entries ORDER BY id")]

    @pytest.mark.parametrize("index_extra", [{"sequenced": False}, {"sequenced": None}])
    def test_an_unsequenced_dictionary_stores_no_sequence(self, tmp_path: Path, index_extra: dict):
        assert self._sequences(self._import(tmp_path, index_extra)) == [None, None]

    def test_a_dictionary_that_omits_the_flag_is_unsequenced(self, tmp_path: Path):
        zip_path = build_yomitan_zip(tmp_path / "src" / "k.zip", term_banks=[self.HOMOGRAPHS], tag_banks=[])
        with zipfile.ZipFile(zip_path) as zf:
            index = json.loads(zf.read("index.json"))
            banks = {name: zf.read(name) for name in zf.namelist() if name != "index.json"}
        del index["sequenced"]
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("index.json", json.dumps(index))
            for name, data in banks.items():
                zf.writestr(name, data)
        result = import_yomitan_zip(zip_path, tmp_path / "dicts", language="ko")
        assert self._sequences(tmp_path / "dicts" / result.dict_id / "index.sqlite") == [None, None]

    def test_a_sequenced_dictionary_keeps_its_sequence(self, tmp_path: Path):
        assert self._sequences(self._import(tmp_path, {"sequenced": True})) == [1, 1]

    def test_each_unsequenced_homograph_renders_as_its_own_sense(self, tmp_path: Path):
        db_path = self._import(tmp_path, {"sequenced": False})
        provider = IndexedDictProvider(db_path.parent.name, db_path, display_name="KRDICT EN")
        provider.load()
        try:
            rendered = provider.lookup("못")
        finally:
            provider.close()
        assert rendered is not None
        assert rendered.count('<li class="gloss-item">') == 2
        assert "<i>" not in rendered


class TestDictIdOverride:
    def test_override_pins_on_disk_slot(self, tmp_path: Path):
        # A title that would derive "jitendex-org-2026-06-06" is pinned to "jitendex".
        zip_path = build_yomitan_zip(tmp_path / "src" / "j.zip", title="Jitendex.org [2026-06-06]", revision="1")
        dest_root = tmp_path / "dicts"

        result = import_yomitan_zip(zip_path, dest_root, dict_id="jitendex")

        assert result.dict_id == "jitendex"
        assert (dest_root / "jitendex" / "index.sqlite").exists()
        # Display name is still the title, not the slug.
        assert result.source_name == "Jitendex.org [2026-06-06]"

    def test_same_override_replaces_in_place_across_dates(self, tmp_path: Path):
        dest_root = tmp_path / "dicts"
        old = build_yomitan_zip(tmp_path / "src" / "old.zip", title="Jitendex.org [2025-11-05]", revision="1")
        new = build_yomitan_zip(tmp_path / "src" / "new.zip", title="Jitendex.org [2026-06-06]", revision="2")

        import_yomitan_zip(old, dest_root, dict_id="jitendex")
        import_yomitan_zip(new, dest_root, dict_id="jitendex", overwrite=True)

        # One directory, latest content (single date-named dir never created).
        assert [p.name for p in dest_root.iterdir()] == ["jitendex"]
        meta = read_meta(dest_root / "jitendex" / "index.sqlite")
        assert meta["source_name"] == "Jitendex.org [2026-06-06]"

    def test_override_clobbers_unrelated_existing_slot(self, tmp_path: Path):
        # Intentional overwrite semantics: importing dict_id="jitendex" over a
        # pre-existing unrelated "jitendex" dir replaces it.
        dest_root = tmp_path / "dicts"
        other = build_yomitan_zip(tmp_path / "src" / "other.zip", title="Something Else", revision="1")
        import_yomitan_zip(other, dest_root, dict_id="jitendex")

        real = build_yomitan_zip(tmp_path / "src" / "real.zip", title="Jitendex.org [2026-06-06]", revision="2")
        import_yomitan_zip(real, dest_root, dict_id="jitendex", overwrite=True)

        meta = read_meta(dest_root / "jitendex" / "index.sqlite")
        assert meta["source_name"] == "Jitendex.org [2026-06-06]"

    def test_no_override_still_derives_title_id(self, tmp_path: Path):
        zip_path = build_yomitan_zip(tmp_path / "src" / "t.zip", title="Test Dict", revision="v1")
        result = import_yomitan_zip(zip_path, tmp_path / "dicts")
        assert result.dict_id == "test-dict-v1"

    def test_override_media_path_uses_pinned_id(self, tmp_path: Path):
        # The media/ dir and the rewritten <img src> must both key off the
        # PINNED slot id, not the title-derived one.
        svg_bytes = b"<svg xmlns='http://www.w3.org/2000/svg'/>"
        term_banks = [
            [
                [
                    "走る",
                    "はしる",
                    "",
                    "",
                    0,
                    [{"type": "structured-content", "content": {"tag": "img", "path": "svg/accent.svg"}}],
                    1,
                    "",
                ]
            ]
        ]
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "m.zip",
            title="Jitendex.org [2026-06-06]",
            revision="1",
            term_banks=term_banks,
            media_files={"svg/accent.svg": svg_bytes},
        )
        dest_root = tmp_path / "dicts"

        import_yomitan_zip(zip_path, dest_root, dict_id="jitendex")

        assert (dest_root / "jitendex" / "media" / "svg_accent.svg").exists()
        conn = open_dictionary(dest_root / "jitendex" / "index.sqlite")
        try:
            content = content_row(conn, "SELECT content FROM entries WHERE term = ?", ("走る",))[0]
        finally:
            conn.close()
        assert 'src="jitendex__svg_accent.svg"' in content


class TestReadYomitanTitle:
    def test_returns_raw_title(self, tmp_path: Path):
        from anki_miner.services.dictionary.importers.yomitan_importer import read_yomitan_title

        zip_path = build_yomitan_zip(tmp_path / "src" / "t.zip", title="Jitendex.org [2026-06-06]")
        assert read_yomitan_title(zip_path) == "Jitendex.org [2026-06-06]"


class TestImportReceipts:
    """T23: one INFO start receipt, one INFO done receipt, one WARNING skip line."""

    LOGGER = "anki_miner.services.dictionary.importers.yomitan_importer"

    def test_start_and_done_receipts_logged(self, tmp_path: Path, caplog):
        zip_path = build_yomitan_zip(tmp_path / "src" / "ok.zip")
        dest_root = tmp_path / "dicts"

        with caplog.at_level(logging.INFO, logger=self.LOGGER):
            result = import_yomitan_zip(zip_path, dest_root)

        messages = [r.message for r in caplog.records if r.name == self.LOGGER]
        starts = [m for m in messages if m.startswith("Yomitan import:")]
        dones = [m for m in messages if m.startswith("Yomitan import done:")]
        assert len(starts) == 1
        assert len(dones) == 1
        assert f"dict_id={result.dict_id}" in starts[0]
        assert str(zip_path) in starts[0]
        assert 'title="Test Dict"' in starts[0]
        for field in ("entries=2", "tags=1", "media_copied=0", "media_rejected=0", "skipped_malformed=0"):
            assert field in dones[0], dones[0]
        assert "elapsed=" in dones[0]

    def test_clean_import_logs_no_skip_warning(self, tmp_path: Path, caplog):
        zip_path = build_yomitan_zip(tmp_path / "src" / "ok.zip")

        with caplog.at_level(logging.INFO, logger=self.LOGGER):
            import_yomitan_zip(zip_path, tmp_path / "dicts")

        assert not [r for r in caplog.records if r.message.startswith("Yomitan import skipped rows:")]

    def test_malformed_rows_counted_once_with_first_members(self, tmp_path: Path, caplog):
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "bad.zip",
            term_banks=[
                [
                    ["食べる", "たべる", "", "", 0, ["to eat"], 1, ""],
                    ["飲む", "のむ"],  # arity < 6
                    "not-a-list",  # not a list
                ]
            ],
        )

        with caplog.at_level(logging.INFO, logger=self.LOGGER):
            result = import_yomitan_zip(zip_path, tmp_path / "dicts")

        assert result.skipped_malformed == 2
        warnings = [
            r for r in caplog.records if r.name == self.LOGGER and r.message.startswith("Yomitan import skipped rows:")
        ]
        assert len(warnings) == 1
        assert warnings[0].levelno == logging.WARNING
        assert "term_bank_arity=2" in warnings[0].message
        assert "first_members=" in warnings[0].message
        assert "term_bank_1.json#1" in warnings[0].message

    def test_non_numeric_score_counted_in_its_own_class(self, tmp_path: Path, caplog):
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "score.zip",
            term_banks=[
                [
                    ["食べる", "たべる", "", "", 0, ["to eat"], 1, ""],
                    ["飲む", "のむ", "", "", "high", ["to drink"], 2, ""],
                ]
            ],
        )

        with caplog.at_level(logging.INFO, logger=self.LOGGER):
            import_yomitan_zip(zip_path, tmp_path / "dicts")

        warnings = [r for r in caplog.records if r.message.startswith("Yomitan import skipped rows:")]
        assert len(warnings) == 1
        assert "term_bank_numeric=1" in warnings[0].message

    def test_rejected_media_counted_in_done_receipt(self, tmp_path: Path, caplog):
        term_banks = [
            [
                [
                    "走る",
                    "はしる",
                    "",
                    "",
                    0,
                    [{"type": "structured-content", "content": {"tag": "img", "path": "assets/note.txt"}}],
                    1,
                    "",
                ]
            ]
        ]
        zip_path = build_yomitan_zip(
            tmp_path / "src" / "media.zip",
            term_banks=term_banks,
            media_files={"assets/note.txt": b"hello"},
        )

        with caplog.at_level(logging.INFO, logger=self.LOGGER):
            import_yomitan_zip(zip_path, tmp_path / "dicts", dict_id="mediadict")

        dones = [r.message for r in caplog.records if r.message.startswith("Yomitan import done:")]
        assert len(dones) == 1
        assert "media_copied=0" in dones[0]
        assert "media_rejected=1" in dones[0]


def test_term_dictionary_declaring_version_instead_of_format_imports(tmp_path: Path):
    """Yomitan's index schema: ``version`` is an alias for ``format``."""
    zip_path = tmp_path / "old.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("index.json", json.dumps({"title": "Old dict", "revision": "v1", "version": 3}))
        zf.writestr("term_bank_1.json", json.dumps([["食べる", "たべる", "v1", "v1", 0, ["to eat"], 1, ""]]))
    import_yomitan_zip(zip_path, tmp_path / "dicts")


def test_read_yomitan_index_returns_the_update_fields(tmp_path):
    from anki_miner.services.dictionary.importers.yomitan_importer import (
        read_yomitan_index,
        read_yomitan_title_revision,
    )

    zip_path = build_yomitan_zip(
        tmp_path / "d.zip",
        title=" T ",
        revision=" 2 ",
        index_extra={"isUpdatable": True, "indexUrl": "https://x/i.json", "downloadUrl": "https://x/d.zip"},
    )
    index = read_yomitan_index(zip_path)
    assert (index["isUpdatable"], index["indexUrl"], index["downloadUrl"]) == (
        True,
        "https://x/i.json",
        "https://x/d.zip",
    )
    assert read_yomitan_title_revision(zip_path) == ("T", "2")


def _reference_has_content(content: str) -> bool:
    """The HTML-parser check the importer used before the regex one: the oracle."""
    from html.parser import HTMLParser

    class Probe(HTMLParser):
        found = False

        def handle_data(self, data: str) -> None:
            if data.strip():
                self.found = True

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag == "img" and any(name == "src" and value and value.strip() for name, value in attrs):
                self.found = True

    probe = Probe()
    probe.feed(content)
    return probe.found


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("", False),
        ('<li class="gloss-item"><div class="gloss-sc-div"></div></li>', False),
        ("<li><br><br></li>", False),
        ("<li>&nbsp; </li>", False),
        ('<li><span class="gloss-sc-span" title="an attribute only"></span></li>', False),
        ('<li><img style="width: 1em"></li>', False),
        ("<li>&lt;</li>", True),
        ("<li> to eat </li>", True),
        (
            '<li><a class="gloss-image-link" data-path="a.svg"><span class="gloss-image-container">'
            '<img class="gloss-image" src="d__a.svg"></span></a></li>',
            True,
        ),
    ],
)
def test_rendered_content_check_matches_an_html_parse(content: str, expected: bool) -> None:
    from anki_miner.services.dictionary.importers.yomitan_importer import _has_rendered_glossary_content

    assert _has_rendered_glossary_content(content) is expected
    assert _reference_has_content(content) is expected


@pytest.mark.parametrize(("cpus", "workers"), [(None, 1), (1, 1), (2, 1), (3, 2), (5, 4), (9, 8), (32, 8)])
def test_desktop_import_workers_keeps_a_core_and_caps_at_eight(
    monkeypatch: pytest.MonkeyPatch, cpus: int | None, workers: int
) -> None:
    import os

    from anki_miner.services.dictionary.importers.yomitan_importer import desktop_import_workers

    monkeypatch.setattr(os, "cpu_count", lambda: cpus)
    assert desktop_import_workers() == workers


@pytest.mark.parametrize("workers", [1, 2, 4])
def test_four_workers_or_fewer_are_kept_without_reading_a_bank_size(tmp_path: Path, workers: int) -> None:
    from anki_miner.services.dictionary.importers.yomitan_importer import _bank_workers

    # Paths that do not exist: a stat would raise, so none is made.
    missing = [tmp_path / "term_bank_1.json", Path("C:\\dict\\term_bank_2.json")]
    assert _bank_workers(workers, missing) == workers


def test_more_workers_are_kept_when_every_bank_is_small(tmp_path: Path) -> None:
    from anki_miner.services.dictionary.importers.yomitan_importer import _SMALL_BANK_BYTES, _bank_workers

    banks = [tmp_path / f"term_bank_{i}.json" for i in (1, 2)]
    banks[0].write_bytes(b"[]")
    banks[1].write_bytes(b" " * _SMALL_BANK_BYTES)  # exactly at the limit is still small
    assert _bank_workers(8, banks) == 8
    assert _bank_workers(5, banks) == 5
    assert _bank_workers(8, []) == 8


def test_one_bank_over_the_limit_caps_the_workers_at_four(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import anki_miner.services.dictionary.importers.yomitan_importer as importer

    monkeypatch.setattr(importer, "_SMALL_BANK_BYTES", 4)
    banks = [tmp_path / f"term_bank_{i}.json" for i in (1, 2, 3)]
    for bank, body in zip(banks, (b"[]", b"[1, 2]", b"[]"), strict=True):
        bank.write_bytes(body)
    assert importer._bank_workers(8, banks) == 4
    assert importer._bank_workers(5, banks) == 4
    assert importer._bank_workers(3, banks) == 3


def _multi_bank_zip(path: Path) -> Path:
    banks: list[list[object]] = []
    for bank in range(4):
        rows: list[object] = [
            [f"語{bank}-{i}", f"ご{bank}-{i}", "n", "", i % 3, [f"sense {bank}-{i}"], bank * 100 + i, "common"]
            for i in range(30)
        ]
        rows.insert(5, ["", "", "", "", 0, ["blank term"]])  # malformed
        rows.insert(9, [f"空{bank}", "から", "", "", 0, [{"type": "structured-content", "content": ""}], 1, ""])
        banks.append(rows)
    return build_yomitan_zip(path, term_banks=banks)


class TestParallelBanks:
    def _dump(self, db_path: Path) -> tuple[list[tuple], list[tuple]]:
        conn = open_dictionary(db_path)
        try:
            entries = conn.execute(
                "SELECT id, term, reading, content, tags, rules, score, sequence FROM entries ORDER BY id"
            ).fetchall()
            tags = conn.execute("SELECT * FROM tags ORDER BY name").fetchall()
        finally:
            conn.close()
        return entries, tags

    def test_a_pool_writes_the_index_the_serial_import_writes(self, tmp_path: Path, caplog) -> None:
        zip_path = _multi_bank_zip(tmp_path / "src" / "multi.zip")
        outcomes = []
        for workers in (1, 2):
            seen: list[tuple[int, int]] = []
            with caplog.at_level(logging.WARNING):
                caplog.clear()
                result = import_yomitan_zip(
                    zip_path,
                    tmp_path / f"dicts-{workers}",
                    workers=workers,
                    bank_progress=lambda done, total, seen=seen: seen.append((done, total)),
                )
            warnings = [r.getMessage() for r in caplog.records if "skipped rows" in r.getMessage()]
            outcomes.append(
                (
                    self._dump(tmp_path / f"dicts-{workers}" / result.dict_id / "index.sqlite"),
                    result.entry_count,
                    result.skipped_malformed,
                    seen,
                    warnings,
                )
            )
        assert outcomes[0][1] == 120 and outcomes[0][2] == 4
        assert outcomes[0] == outcomes[1]

    @pytest.mark.parametrize("workers", [2, 8])
    def test_cancel_while_the_pool_renders_leaves_no_slot_and_no_temp_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: int
    ) -> None:
        import tempfile

        zip_path = _multi_bank_zip(tmp_path / "src" / "multi.zip")
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(scratch))
        banks_seen: list[int] = []

        with pytest.raises(SetupError, match="cancelled"):
            import_yomitan_zip(
                zip_path,
                tmp_path / "dicts",
                workers=workers,
                bank_progress=lambda done, _total: banks_seen.append(done),
                cancel_check=lambda: bool(banks_seen),
            )

        assert banks_seen == [1]
        assert not (tmp_path / "dicts" / "test-dict-v1").exists()
        assert list(scratch.iterdir()) == []

    def test_a_big_bank_runs_the_pool_at_four_and_writes_the_same_index(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import contextlib

        import anki_miner.services.dictionary.importers.yomitan_importer as importer

        zip_path = _multi_bank_zip(tmp_path / "src" / "multi.zip")
        real_pool = importer._bank_pool
        pools: list[int] = []

        @contextlib.contextmanager
        def spy_pool(workers: int, banks: int):
            pools.append(workers)
            with real_pool(workers, banks) as pool:
                yield pool

        monkeypatch.setattr(importer, "_bank_pool", spy_pool)
        dumps = []
        for label, limit in (("small", importer._SMALL_BANK_BYTES), ("big", 1)):
            monkeypatch.setattr(importer, "_SMALL_BANK_BYTES", limit)
            result = import_yomitan_zip(zip_path, tmp_path / f"dicts-{label}", workers=8)
            dumps.append(self._dump(tmp_path / f"dicts-{label}" / result.dict_id / "index.sqlite"))
        assert pools == [8, 4]
        assert dumps[0] == dumps[1]

    @pytest.mark.parametrize("workers", [2, 8])
    def test_a_bad_bank_fails_the_import_from_a_worker(self, tmp_path: Path, workers: int) -> None:
        zip_path = tmp_path / "bad.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("index.json", '{"title": "x", "revision": "v1", "format": 3}')
            zf.writestr("term_bank_1.json", json.dumps([["食べる", "たべる", "", "", 0, ["to eat"], 1, ""]]))
            zf.writestr("term_bank_2.json", '{"oops": "object not array"}')
        with pytest.raises(SetupError, match="term_bank_2.json"):
            import_yomitan_zip(zip_path, tmp_path / "dicts", workers=workers)


@pytest.mark.parametrize(
    ("banks", "picked"),
    [(1, [0]), (2, [0, 1]), (3, [0, 1, 2]), (5, [0, 1, 3, 4]), (219, [0, 73, 145, 218])],
)
def test_the_preset_dictionary_samples_banks_from_first_to_last(banks: int, picked: list[int]) -> None:
    from anki_miner.services.dictionary.importers.yomitan_importer import _sample_files

    files = [Path(f"term_bank_{i + 1}.json") for i in range(banks)]
    assert _sample_files(files) == [files[i] for i in picked]


def test_imported_glossaries_are_stored_deflated(tmp_path: Path) -> None:
    zip_path = _multi_bank_zip(tmp_path / "src" / "multi.zip")
    result = import_yomitan_zip(zip_path, tmp_path / "dicts")
    db = tmp_path / "dicts" / result.dict_id / "index.sqlite"
    raw = sqlite3.connect(db)
    try:
        blobs = [content for (content,) in raw.execute("SELECT content FROM entries")]
        [(content_dict,)] = raw.execute("SELECT data FROM content_dict").fetchall()
    finally:
        raw.close()
    assert all(isinstance(blob, bytes) for blob in blobs) and b"gloss-item" in content_dict
    conn = open_dictionary(db)
    try:
        assert "sense 3-7" in content_row(conn, "SELECT content FROM entries WHERE term = '語3-7'")[0]
    finally:
        conn.close()


def test_a_row_of_only_deinflection_pairs_is_tagged_non_lemma(tmp_path: Path) -> None:
    """KRDICT 2.0.0 ships such rows untagged; the tag is what makes a lookup follow them."""
    rows = [
        ["케찹", "", "", "n", 0, [["케첩", ["이형태"]]], 0, ""],
        ["kabo", "", "non-lemma", "", 0, [["kaba", ["plural"]]], 0, ""],
        ["mixed", "", "n", "", 0, ["a gloss", ["other", ["plural"]]], 1, ""],
    ]
    result = import_yomitan_zip(
        build_yomitan_zip(tmp_path / "pairs.zip", term_banks=[rows]), tmp_path / "dicts", language="ko"
    )
    with contextlib.closing(sqlite3.connect(tmp_path / "dicts" / result.dict_id / "index.sqlite")) as conn:
        tags = dict(conn.execute("SELECT term, tags FROM entries"))
    assert tags == {"케찹": "non-lemma", "kabo": "non-lemma", "mixed": "n"}


def test_a_byte_order_mark_in_the_zip_files_is_skipped(tmp_path: Path):
    """Windows tools save "UTF-8 with BOM"; the mark is no part of the JSON or the first CSS selector."""
    css = ".tag { color: red }"
    plain = build_yomitan_zip(tmp_path / "src" / "plain.zip", styles_css=css)
    marked = tmp_path / "src" / "marked.zip"
    with zipfile.ZipFile(plain) as src, zipfile.ZipFile(marked, "w") as dst:
        for name in src.namelist():
            dst.writestr(name, b"\xef\xbb\xbf" + src.read(name))

    assert read_yomitan_title(marked) == "Test Dict"
    result = import_yomitan_zip(marked, tmp_path / "dicts")

    assert result.entry_count == 2
    db = tmp_path / "dicts" / result.dict_id / "index.sqlite"
    assert read_meta(db)["styles_css"] == css
