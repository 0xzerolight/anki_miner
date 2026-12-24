"""In-memory fake AnkiConnect server for the E2E harness.

Replaces the old preview-mode "no-Anki path": a real loopback HTTP server that
speaks enough of the AnkiConnect v6 protocol for the full mining pipeline
(preflight, known-words query, duplicate probe, media upload, note creation)
and the harness gateway (deck ensure/read-back/cleanup) to run without a live
Anki. Injected via ``E2EConfig.ankiconnect_url`` — it binds loopback, so
``AnkiGateway.verify_safe`` accepts it, and it works cross-process (the soak
children reach it over TCP like any other AnkiConnect endpoint).

Deliberately minimal semantics, matched to what the app actually issues:

- ``findNotes`` understands the query terms the codebase produces: the
  gateway's ``deck:"Name"``, ``AnkiService._build_vocab_query``'s ``deck:*``
  whole-collection form, and ``note:"Type"``. Negations (``-deck:"..."``) and
  ``is:`` terms are tolerated and ignored — the harness never excludes decks.
- Duplicate detection mirrors Anki's: same model + same value in the MODEL's
  first field (its ``inOrderFields`` order, not the payload's key order),
  overridable per note via ``options.allowDuplicate``. The rejection string
  contains AnkiConnect's exact duplicate literal so
  ``AnkiService._probe_duplicates`` classifies it correctly. An empty first
  field is refused even with duplicates allowed, as AnkiConnect does.
- ``ThreadingHTTPServer``: the cross-process soak has children mining while
  the parent snapshots deck counts, so requests must not serialize on one
  socket.
- Notes carry a modification time (``mod``, whole seconds from an injectable
  clock) with the real add-on's rules, for the incremental known-words scan:
  set on add, bumped by ``updateNoteFields``, ``updateNoteModel`` and
  ``modelFieldReposition``, kept by ``modelFieldRename`` and a note-type rename
  (:meth:`FakeAnkiConnect.rename_model`), which also keeps the note type's id.
- ``addNotes``/``addNote`` attach note-level ``audio``/``video``/``picture``
  entries the way one of two AnkiConnect generations does (``media_mode``):
  ``"current"`` is the 2026 rewrite (``legacy.py`` ``stage_media`` /
  ``apply_media``), ``"legacy"`` is 24.7.25.0 (``addMediaFromNote`` /
  ``addMedia``).
"""

from __future__ import annotations

import base64
import html
import json
import re
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

__all__ = ["FakeAnkiConnect"]

#: The exact literal AnkiConnect embeds in a duplicate rejection; must match
#: ``anki_service._DUPLICATE_ERROR_SUBSTRING`` for the probe to classify it.
_DUPLICATE_ERROR = "cannot create note because it is a duplicate"
#: AnkiConnect's refusal for a note whose first field is empty.
_EMPTY_ERROR = "cannot create note because it is empty"
#: One ``findNotes`` term: optional ``-``, a key, then a quoted or bare value.
_QUERY_TERM = re.compile(r'(-?)(\w+):(?:"([^"]*)"|(\S+))')
#: Note-level media kinds, in the order both AnkiConnect generations apply them.
_MEDIA_KINDS = ("audio", "video", "picture")
_MEDIA_MODES = ("current", "legacy")


class FakeAnkiConnect:
    """A loopback AnkiConnect v6 fake with an in-memory collection.

    Args:
        clock: Seconds since the epoch; a note's ``mod`` is its whole part.
        media_mode: How ``addNotes``/``addNote`` attach note-level media
            (module docstring): ``"current"`` or ``"legacy"``.
    """

    def __init__(self, *, clock: Callable[[], float] = time.time, media_mode: str = "current") -> None:
        if media_mode not in _MEDIA_MODES:
            raise ValueError(f"media_mode must be one of {_MEDIA_MODES}, not {media_mode!r}")
        self._lock = threading.Lock()
        self._clock = clock
        self.media_mode = media_mode
        #: What ``getActiveProfile`` answers.
        self.profile = "User 1"
        self._decks: set[str] = {"Default"}
        #: model name -> ordered field names
        self._models: dict[str, list[str]] = {}
        #: model name -> id; a rename keeps the id (:meth:`rename_model`)
        self._model_ids: dict[str, int] = {}
        self._next_model_id = 1_700_000_000_000
        #: note id -> {"deckName", "modelName", "fields": {name: value}, "tags", "mod"}.
        #: A note inserted here without "mod" reports the clock at call time.
        self._notes: dict[int, dict[str, Any]] = {}
        self._media: dict[str, str] = {}
        self._next_note_id = 1000
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ----- lifecycle ------------------------------------------------------

    @property
    def url(self) -> str:
        """Endpoint URL; only valid after :meth:`start`."""
        assert self._server is not None, "FakeAnkiConnect not started"
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> FakeAnkiConnect:
        """Bind an ephemeral loopback port and serve on a daemon thread."""
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 (http.server API)
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    payload = {}
                body = fake._envelope(payload)
                data = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 (http.server API name)
                pass  # keep pytest output clean

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="fake-ankiconnect", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        """Shut the server down and join its thread."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def __enter__(self) -> FakeAnkiConnect:
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # ----- test seams -----------------------------------------------------

    def seed_model(self, name: str, fields: list[str]) -> None:
        """Register a note type without going through ``createModel``.

        Gateway-less driver tests hit the app's preflight (``modelNames`` +
        ``modelFieldNames``) with no one having created the harness model; the
        ``fake_anki`` fixture seeds it here.
        """
        with self._lock:
            self._register_model(name, fields)

    def rename_model(self, old: str, new: str) -> None:
        """Rename a note type the way Anki does: same id, no note's ``mod`` changes.

        AnkiConnect has no action for it (only ``modelFieldRename``), so tests
        reach it here.
        """
        with self._lock:
            self._models[new] = self._models.pop(old)
            self._model_ids[new] = self._model_ids.pop(old)
            for note in self._notes.values():
                if note["modelName"] == old:
                    note["modelName"] = new

    def seed_deck(self, name: str) -> None:
        """Register a deck without going through ``createDeck``.

        Gateway-less driver tests hit the app's preflight, which now VERIFIES
        the deck exists (it no longer creates it); the ``fake_anki`` fixture
        seeds it here. ``_decks`` otherwise holds only "Default".
        """
        with self._lock:
            self._decks.add(name)

    def note_count(self, deck: str | None = None) -> int:
        """Notes in ``deck`` (or the whole collection) — a test-side read-back."""
        with self._lock:
            if deck is None:
                return len(self._notes)
            return sum(1 for n in self._notes.values() if n["deckName"] == deck)

    def notes(self, deck: str | None = None) -> list[dict[str, str]]:
        """Field values of the notes in ``deck`` (or all), by field name — a test-side read-back."""
        with self._lock:
            return [dict(n["fields"]) for n in self._notes.values() if deck is None or n["deckName"] == deck]

    def media(self) -> dict[str, bytes]:
        """The stored media files by name — a test-side read-back."""
        with self._lock:
            return {name: base64.b64decode(data) for name, data in self._media.items()}

    # ----- protocol -------------------------------------------------------

    def _envelope(self, payload: dict) -> dict:
        action = payload.get("action")
        params = payload.get("params") or {}
        try:
            with self._lock:
                result = self._dispatch(action, params)
        except _FakeError as e:
            return {"result": None, "error": str(e)}
        return {"result": result, "error": None}

    def _dispatch(self, action: Any, params: dict) -> Any:  # noqa: C901 (flat protocol switch)
        if action == "version":
            return 6
        if action == "deckNames":
            return sorted(self._decks)
        if action == "createDeck":
            self._decks.add(params["deck"])
            return 1
        if action == "deleteDecks":
            for deck in params.get("decks") or []:
                self._decks.discard(deck)
                if params.get("cardsToo"):
                    self._notes = {nid: n for nid, n in self._notes.items() if n["deckName"] != deck}
            return None
        if action == "deleteNotes":
            for nid in params.get("notes") or []:
                self._notes.pop(nid, None)
            return None
        if action == "modelNames":
            return sorted(self._models)
        if action == "modelNamesAndIds":
            return {name: self._model_ids[name] for name in sorted(self._models)}
        if action == "modelFieldNames":
            return list(self._model_fields(params.get("modelName")))
        if action == "modelFieldRename":
            # Anki renames the field in every note of the type and keeps their mod.
            fields = self._model_fields(params.get("modelName"))
            old, new = params.get("oldFieldName"), str(params.get("newFieldName"))
            if old not in fields:
                raise _FakeError(f"field was not found: {old}")
            fields[fields.index(old)] = new
            for note in self._notes_of(params["modelName"]):
                note["fields"] = {(new if k == old else k): v for k, v in note["fields"].items()}
            return None
        if action == "modelFieldReposition":
            # Anki rewrites every note of the type, so each one's mod moves.
            fields = self._model_fields(params.get("modelName"))
            name = params.get("fieldName")
            if name not in fields:
                raise _FakeError(f"field was not found: {name}")
            fields.remove(name)
            fields.insert(int(params.get("index") or 0), name)
            for note in self._notes_of(params["modelName"]):
                note["mod"] = self._now()
            return None
        if action == "createModel":
            model_id = self._register_model(params["modelName"], params.get("inOrderFields") or [])
            return {"id": model_id}
        if action == "getActiveProfile":
            return self.profile
        if action == "findNotes":
            return self._find_notes(params.get("query") or "")
        if action == "notesInfo":
            return [self._note_info(nid) for nid in params.get("notes") or []]
        if action == "notesModTime":
            return [self._note_mod_time(nid) for nid in params.get("notes") or []]
        if action == "updateNoteFields":
            note_params = params.get("note") or {}
            note = self._existing_note(note_params.get("id"))
            note["fields"].update({str(k): str(v) for k, v in (note_params.get("fields") or {}).items()})
            note["mod"] = self._now()
            return None
        if action == "updateNoteModel":
            note_params = params.get("note") or {}
            note = self._existing_note(note_params.get("id"))
            model = note_params.get("modelName")
            self._model_fields(model)
            note["modelName"] = model
            note["fields"] = {str(k): str(v) for k, v in (note_params.get("fields") or {}).items()}
            if "tags" in note_params:
                note["tags"] = list(note_params.get("tags") or [])
            note["mod"] = self._now()
            return None
        if action == "canAddNotesWithErrorDetail":
            return [
                {"canAdd": err is None, "error": err}
                for err in (self._addability_error(n) for n in params.get("notes") or [])
            ]
        if action == "canAddNotes":
            return [self._addability_error(n) is None for n in params.get("notes") or []]
        if action == "addNotes":
            return [self._add_note(n) for n in params.get("notes") or []]
        if action == "addNote":
            note = params.get("note") or {}
            error = self._addability_error(note)
            if error is not None:
                raise _FakeError(error)
            return self._add_note(note)
        if action == "storeMediaFile":
            filename = params.get("filename") or ""
            # AnkiConnect opens a path itself; an unreadable one fails this
            # action only, and the app uploads the file inline.
            self._media[filename] = self._media_data(params)
            return filename
        if action == "retrieveMediaFile":
            # AnkiConnect answers false for a file the collection does not have.
            return self._media.get(params.get("filename") or "", False)
        if action == "multi":
            results: list[dict] = []
            for sub in params.get("actions") or []:
                try:
                    results.append(
                        {"result": self._dispatch(sub.get("action"), sub.get("params") or {}), "error": None}
                    )
                except _FakeError as e:
                    results.append({"result": None, "error": str(e)})
            return results
        raise _FakeError(f"unsupported action: {action}")

    # ----- semantics ------------------------------------------------------

    def _find_notes(self, query: str) -> list[int]:
        """Answer the query terms the app issues (see module docstring)."""
        deck: str | None = None
        model: str | None = None
        for negated, key, quoted, bare in _QUERY_TERM.findall(query):
            value = quoted or bare
            if negated:
                continue
            if key == "deck" and value != "*":
                deck = value
            elif key == "note":
                model = value
        return sorted(
            nid
            for nid, n in self._notes.items()
            if (deck is None or n["deckName"] == deck) and (model is None or n["modelName"] == model)
        )

    def _now(self) -> int:
        return int(self._clock())

    def _register_model(self, name: str, fields: list[str]) -> int:
        self._models[name] = list(fields)
        if name not in self._model_ids:
            self._model_ids[name] = self._next_model_id
            self._next_model_id += 1
        return self._model_ids[name]

    def _model_fields(self, name: Any) -> list[str]:
        if name not in self._models:
            raise _FakeError(f"model was not found: {name}")
        return self._models[name]

    def _notes_of(self, model: str) -> list[dict[str, Any]]:
        return [note for note in self._notes.values() if note["modelName"] == model]

    def _existing_note(self, nid: Any) -> dict[str, Any]:
        note = self._notes.get(nid)
        if note is None:
            raise _FakeError(f"note was not found: {nid}")
        return note

    def _note_mod_time(self, nid: int) -> dict:
        note = self._notes.get(nid)
        if note is None:
            return {}  # AnkiConnect's missing-note shape, as notesInfo
        # A note seeded straight into _notes has no mod: report "now", so every
        # scan refetches it instead of trusting a stale cached copy.
        return {"noteId": nid, "mod": note.get("mod", self._now())}

    def _note_info(self, nid: int) -> dict:
        note = self._notes.get(nid)
        if note is None:
            return {}  # AnkiConnect's deleted-note shape
        # Anki lists every field of the model, in the model's order; a model
        # never seeded or created keeps the payload's order.
        names = self._models.get(note["modelName"]) or list(note["fields"])
        return {
            "noteId": nid,
            "modelName": note["modelName"],
            "tags": list(note.get("tags") or []),
            "fields": {name: {"value": note["fields"].get(name, ""), "order": i} for i, name in enumerate(names)},
        }

    def _first_field_value(self, note: dict) -> str:
        """The value of the note's MODEL's first field, as Anki keys duplicates on it.

        A model never seeded or created falls back to the payload's first key.
        """
        fields = note.get("fields") or {}
        order = self._models.get(note.get("modelName") or "")
        if order:
            return str(fields.get(order[0], ""))
        if not fields:
            return ""
        return str(fields[next(iter(fields))])

    def _addability_error(self, note: dict) -> str | None:
        """None if addable; the empty or duplicate error string if it would be rejected."""
        first = self._first_field_value(note)
        if not first.strip():
            return _EMPTY_ERROR
        if note.get("options", {}).get("allowDuplicate"):
            return None
        model = note.get("modelName")
        for existing in self._notes.values():
            if existing["modelName"] == model and self._first_field_value(existing) == first:
                return _DUPLICATE_ERROR
        return None

    def _add_note(self, note: dict) -> int | None:
        if self._addability_error(note) is not None:
            return None  # AnkiConnect's null slot for a rejected duplicate
        fields = {str(k): str(v) for k, v in (note.get("fields") or {}).items()}
        if self.media_mode == "current":
            self._attach_media_current(note, fields)
        else:
            self._attach_media_legacy(note, fields)
        nid = self._next_note_id
        self._next_note_id += 1
        self._notes[nid] = {
            "deckName": note.get("deckName") or "Default",
            "modelName": note.get("modelName") or "",
            "fields": fields,
            "tags": list(note.get("tags") or []),
            "mod": self._now(),
        }
        return nid

    def _media_data(self, entry: dict) -> str:
        """An entry's bytes as base64: its ``data``, or the file at its ``path``."""
        if entry.get("data"):
            return str(entry["data"])
        if entry.get("path"):
            try:
                with open(entry["path"], "rb") as f:
                    return base64.b64encode(f.read()).decode("ascii")
            except OSError as e:
                raise _FakeError(str(e)) from e
        raise _FakeError('You must provide a "data", "path", or "url" field.')

    def _media_entries(self, note: dict) -> list[tuple[str, dict]]:
        """``(kind, entry)`` in application order: audio, video, picture; entry order within a kind."""
        entries: list[tuple[str, dict]] = []
        for kind in _MEDIA_KINDS:
            value = note.get(kind)
            for entry in value if isinstance(value, list) else [] if value is None else [value]:
                entries.append((kind, entry))
        return entries

    def _target_fields(self, note: dict, entry: dict, fields: dict[str, str], *, once: bool) -> list[str]:
        """The entry's target fields that exist on the note; a model field not sent starts empty.

        ``once``: the current add-on appends to a field named twice once
        (``media_targets``); 24.7.25.0 appends once per mention.
        """
        model_fields = self._models.get(note.get("modelName") or "") or list(fields)
        targets: list[str] = []
        for name in entry.get("fields") or []:
            if name in model_fields and not (once and name in targets):
                fields.setdefault(name, "")
                targets.append(name)
        return targets

    def _attach_media_current(self, note: dict, fields: dict[str, str]) -> None:
        """The 2026 AnkiConnect: read every entry first, then store and append escaped refs.

        An entry whose file cannot be read puts the escaped error text into its
        fields (``legacy.py`` ``stage_media``/``apply_media``).
        """
        staged: list[tuple[str, dict, str | None, str | None]] = []
        for kind, entry in self._media_entries(note):
            if not entry:
                continue
            try:
                staged.append((kind, entry, self._media_data(entry), None))
            except _FakeError as e:
                staged.append((kind, entry, None, str(e)))
        for kind, entry, data, error in staged:
            if error is None:
                name = str(entry.get("filename") or "")
                self._media[name] = data or ""
                escaped = html.escape(name, quote=True)
                content = f'<img src="{escaped}">' if kind == "picture" else f"[sound:{escaped}]"
            else:
                content = html.escape(error, quote=False)
            for field in self._target_fields(note, entry, fields, once=True):
                fields[field] += content

    def _attach_media_legacy(self, note: dict, fields: dict[str, str]) -> None:
        """AnkiConnect 24.7.25.0: an entry without ``fields`` is ignored; refs go in unescaped.

        Each entry is stored as it comes (``addMedia``); a store error puts the
        error text, escaped, into its fields.
        """
        for kind, entry in self._media_entries(note):
            if entry is None or not entry.get("fields"):
                continue
            try:
                data = self._media_data(entry)
            except _FakeError as e:
                content = str(e).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            else:
                name = str(entry.get("filename") or "")
                self._media[name] = data
                content = f'<img src="{name}">' if kind == "picture" else f"[sound:{name}]"
            for field in self._target_fields(note, entry, fields, once=False):
                fields[field] += content


class _FakeError(Exception):
    """Internal: becomes the ``error`` field of the response envelope."""
