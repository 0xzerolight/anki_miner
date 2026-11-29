"""Persisted per-note cache for the known-words scan (``anki_note_cache.sqlite``).

The scan (``AnkiService._notes_fields``) used to read every note's fields with
``notesInfo`` on every run: ~33 s on a 27k-note collection, paid again by each
CLI call and each queue item, because a new run must see notes edited or
deleted in Anki since the last one. This file keeps, per AnkiConnect URL and
Anki profile (the *scope*), the fields of each note the scan can read
(``expression_field.scan_field_names``) with what proves them current:

- ``mod``: the note's modification second, as ``notesModTime`` reported it
  just before its fields were read; a different ``mod`` now means an edit.
- ``fetched_at``: our clock just before that ``notesModTime``. An edit in the
  same second as the read keeps the note's ``mod``, so a row whose ``mod`` is
  within 120 s of its own ``fetched_at`` is never trusted (the 120 s also
  covers an Anki clock up to two minutes behind ours).
- ``model`` and ``model_id``: a note-type rename changes no note's ``mod``
  but changes the name↔id pair.
- ``fields_digest``: the note type's ordered field names at read time; a field
  rename changes no ``mod`` either.

Deleting the file costs one full scan. Each call opens its own connection
(5 s busy timeout) and closes it before returning: no connection is shared
across threads, no transaction outlives the call, and no Python function runs
inside SQLite (the ``3b1ea0bab`` deadlock shape). Rows are facts about the
collection, so two processes refreshing at once (the GUI and a CLI run) just
overwrite each other's rows.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

#: The cache file's name under ``ANKI_MINER_HOME``.
NOTE_CACHE_FILENAME = "anki_note_cache.sqlite"
#: How long a call waits for another process's transaction before giving up
#: (``sqlite3.OperationalError``, so that scan reads every note instead).
_BUSY_TIMEOUT_S = 5.0

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS notes ("
    " scope TEXT NOT NULL,"
    " note_id INTEGER NOT NULL,"
    " mod INTEGER NOT NULL,"
    " fetched_at REAL NOT NULL,"
    " model TEXT NOT NULL,"
    " model_id INTEGER NOT NULL,"
    " fields_digest TEXT NOT NULL,"
    " fields_json TEXT NOT NULL,"
    " PRIMARY KEY (scope, note_id)"
    ") WITHOUT ROWID"
)


def fields_digest(field_names: Sequence[str]) -> str:
    """A short fingerprint of a note type's ordered field names."""
    encoded = json.dumps(list(field_names), ensure_ascii=False).encode("utf-8")
    return hashlib.sha1(encoded).hexdigest()[:16]  # noqa: S324 - a fingerprint, not security


@dataclass(frozen=True, slots=True)
class CachedNote:
    """One cached note: the proof it is current, and its scan fields still encoded."""

    mod: int
    fetched_at: float
    model: str
    model_id: int
    fields_digest: str
    fields_json: str

    def fields(self) -> dict[str, object]:
        """The stored ``{name: {"value", "order"}}`` entries; ``ValueError`` if they do not decode."""
        fields = json.loads(self.fields_json)
        if not isinstance(fields, dict) or not fields:
            raise ValueError(f"cached note fields are not an object: {self.fields_json[:80]!r}")
        return fields

    @classmethod
    def of(
        cls, *, mod: int, fetched_at: float, model: str, model_id: int, field_names: Sequence[str], fields: Mapping
    ) -> CachedNote:
        """A row for ``fields`` (already narrowed to what the scan reads) of a note type with ``field_names``."""
        return cls(
            mod=mod,
            fetched_at=fetched_at,
            model=model,
            model_id=model_id,
            fields_digest=fields_digest(field_names),
            fields_json=json.dumps(fields, ensure_ascii=False, separators=(",", ":")),
        )


class AnkiNoteCache:
    """The ``notes`` table of one cache file; every method opens and closes its own connection."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self._clock = clock

    def now(self) -> float:
        """The clock a refresh stamps its rows with (seconds since the epoch)."""
        return self._clock()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=_BUSY_TIMEOUT_S)
        try:
            conn.execute(_SCHEMA)
        except BaseException:
            conn.close()
            raise
        return conn

    def load(self, scope: str) -> dict[int, CachedNote]:
        """Every cached row of ``scope`` by note id (fields left encoded until read)."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT note_id, mod, fetched_at, model, model_id, fields_digest, fields_json"
                " FROM notes WHERE scope = ?",
                (scope,),
            ).fetchall()
        cached: dict[int, CachedNote] = {}
        for note_id, mod, fetched_at, model, model_id, digest, fields_json in rows:
            if not (
                isinstance(note_id, int)
                and isinstance(mod, int)
                and isinstance(fetched_at, (int, float))
                and isinstance(model, str)
                and isinstance(model_id, int)
                and isinstance(digest, str)
                and isinstance(fields_json, str)
            ):
                raise ValueError(f"cached note row has the wrong shape: note_id={note_id!r}")
            cached[note_id] = CachedNote(mod, float(fetched_at), model, model_id, digest, fields_json)
        return cached

    def store(self, scope: str, rows: Iterable[tuple[int, CachedNote]]) -> None:
        """Write (insert or replace) ``rows`` of ``scope`` in one transaction."""
        params = [
            (scope, note_id, row.mod, row.fetched_at, row.model, row.model_id, row.fields_digest, row.fields_json)
            for note_id, row in rows
        ]
        if not params:
            return
        with closing(self._connect()) as conn, conn:
            conn.executemany(
                "INSERT OR REPLACE INTO notes"
                " (scope, note_id, mod, fetched_at, model, model_id, fields_digest, fields_json)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                params,
            )
