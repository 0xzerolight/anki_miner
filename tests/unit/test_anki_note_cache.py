"""The known-words scan's note cache (perf audit R2-01).

The cached scan must equal the full read after every change Anki can make to a
collection: each test runs the same scans through a service that reads through
the cache and one that always reads every note (``_cached_notes_fields``
patched to ``None``), on the e2e fake answered in-process through the
``requests.post`` seam, with the fake's note ``mod`` and the cache's fetch
stamp on one settable clock. Then: every way the cache file or AnkiConnect can
fail falls back to the full read, and no scan leaves the file locked.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import random
import sqlite3
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
import requests

from anki_miner.config import AnkiMinerConfig, paths
from anki_miner.services import _ankiconnect, anki_note_cache
from anki_miner.services.anki_note_cache import NOTE_CACHE_FILENAME, AnkiNoteCache, CachedNote, fields_digest
from anki_miner.services.anki_service import AnkiService
from anki_miner.services.expression_field import ExpressionFieldResolver
from tests.e2e.fake_ankiconnect import FakeAnkiConnect

_START = 1_700_000_000.0
_MINE = "Mine"
#: model -> field names. Mine is the note type cards go into (word: Expression);
#: Migaku opens with the sentence, so its later "Target Word" is read; Twin1 and
#: Twin2 share one field list and differ only in which field holds words.
_MODELS = {
    _MINE: ["Expression", "Sentence", "Key", "Picture"],
    "Basic": ["Front", "Back"],
    "Migaku": ["Sentence", "Target Word", "Notes"],
    "Twin1": ["Sentence", "Word"],
    "Twin2": ["Sentence", "Word"],
}
_QUERIES = ("deck:*", 'deck:"A"', 'deck:"B"')


class _Clock:
    def __init__(self) -> None:
        self.now = _START

    def __call__(self) -> float:
        return self.now


class _Response:
    """The slice of ``requests.Response`` that ``post_action``/``post_multi`` read."""

    def __init__(self, body: object) -> None:
        self._body = body
        self.content = json.dumps(body).encode("utf-8")

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self._body


class _World:
    """The fake collection, its clock, and every request the scans sent."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: AnkiMinerConfig) -> None:
        self.clock = _Clock()
        self.fake = FakeAnkiConnect(clock=self.clock)
        self.cache_path = tmp_path / NOTE_CACHE_FILENAME
        self.config = config
        self.requests: list[dict] = []
        #: Answers a request in place of the fake when it returns a body (fault injection).
        self.intercept: Callable[[dict], object] | None = None
        self._serial = 0
        for model, fields in _MODELS.items():
            self.fake.seed_model(model, fields)
        monkeypatch.setattr(_ankiconnect.requests, "post", self._post)

    def _post(self, url: str, json: dict, timeout: float, **_: object) -> _Response:  # noqa: A002 (requests API)
        self.requests.append(json)
        if self.intercept is not None:
            body = self.intercept(json)
            if body is not None:
                return _Response(body)
        return _Response(self.fake._envelope(json))

    def call(self, action: str, **params: object) -> object:
        body = self.fake._envelope({"action": action, "params": params})
        assert body["error"] is None, body
        return body["result"]

    def add(self, model: str, deck: str, **fields: str) -> int:
        (nid,) = self.call("addNotes", notes=[{"deckName": deck, "modelName": model, "fields": fields}])
        assert isinstance(nid, int)
        return nid

    def word(self, prefix: str) -> str:
        self._serial += 1
        return f"{prefix}{self._serial}"

    def seed(self) -> None:
        """A few notes of every note type, in decks A, B and Mining."""
        for _ in range(3):
            self.add("Basic", "A", Front=self.word("単"), Back="back")
            self.add("Migaku", "B", Sentence=self.word("文") + "です。", **{"Target Word": self.word("語")})
            self.add(_MINE, "Mining", Expression=self.word("猫"), Sentence="猫がいる。", Key=self.word("鍵"))
            self.add("Twin1", "A", Sentence=self.word("双") + "です。", Word=self.word("対"))
            self.add("Twin2", "B", Sentence=self.word("短"), Word="x")

    def cached_service(self, config: AnkiMinerConfig | None = None) -> AnkiService:
        service = AnkiService(config or self.config, note_cache_path=self.cache_path)
        service._note_cache_clock = self.clock
        return service

    def actions(self) -> list[str]:
        return [r["action"] for r in self.requests]


def _full_service(config: AnkiMinerConfig) -> AnkiService:
    service = AnkiService(config)
    service._cached_notes_fields = lambda note_ids: None  # type: ignore[method-assign]
    return service


def _scan(service: AnkiService, query: str) -> tuple[set[str], dict[str, str] | None]:
    """The scan's forms and its receipt (``ExpressionFieldResolver.overrides``)."""
    receipts: list[dict[str, str]] = []
    original = ExpressionFieldResolver.overrides

    def recording(resolver: ExpressionFieldResolver) -> dict[str, str]:
        receipts.append(original(resolver))
        return receipts[-1]

    with patch.object(ExpressionFieldResolver, "overrides", recording):
        forms = service._collect_first_field_forms(query, warn_empty=False)
    return forms, receipts[-1] if receipts else None


def _assert_exact(world: _World, config: AnkiMinerConfig | None = None, queries: tuple[str, ...] = _QUERIES) -> None:
    config = config or world.config
    cached, full = world.cached_service(config), _full_service(config)
    for query in queries:
        assert _scan(cached, query) == _scan(full, query), query
    assert cached._word_field_forms() == full._word_field_forms()


def _notes_read(world: _World) -> int:
    """How many notes notesInfo was asked for since the last call."""
    count = sum(len(r["params"]["notes"]) for r in world.requests if r["action"] == "notesInfo")
    world.requests.clear()
    return count


@pytest.fixture
def config(test_config: AnkiMinerConfig) -> AnkiMinerConfig:
    return dataclasses.replace(
        test_config, anki_note_type=_MINE, anki_fields={**test_config.anki_fields, "word": "Expression"}
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config: AnkiMinerConfig) -> _World:
    world = _World(monkeypatch, tmp_path, config)
    world.seed()
    return world


# --- the cache is used ---------------------------------------------------------


def test_a_warm_scan_reads_only_the_notes_changed_since(world):
    world.clock.now += 300
    _assert_exact(world)
    world.requests.clear()
    world.clock.now += 300

    assert _scan(world.cached_service(), "deck:*") == _scan(_full_service(world.config), "deck:*")
    world.requests.clear()
    _scan(world.cached_service(), "deck:*")
    assert _notes_read(world) == 0

    first, *_rest = world.call("findNotes", query='note:"Basic"')
    world.call("updateNoteFields", note={"id": first, "fields": {"Front": "新しい"}})
    world.clock.now += 300
    _scan(world.cached_service(), "deck:*")
    assert _notes_read(world) == 1
    assert world.actions() == []


def test_the_scan_asks_for_profile_note_types_and_mod_times(world):
    world.clock.now += 300
    _scan(world.cached_service(), "deck:*")
    world.requests.clear()
    world.clock.now += 300
    _scan(world.cached_service(), "deck:*")
    assert world.actions() == ["findNotes", "getActiveProfile", "modelNamesAndIds", "notesModTime", "multi"]
    multi = world.requests[-1]["params"]["actions"]
    assert sorted(a["params"]["modelName"] for a in multi) == sorted(_MODELS)


def test_the_cache_keeps_only_the_fields_a_scan_can_read(world):
    world.clock.now += 300
    _scan(world.cached_service(), "deck:*")
    with sqlite3.connect(world.cache_path) as conn:
        stored = {model: json.loads(fields) for model, fields in conn.execute("SELECT model, fields_json FROM notes")}
    assert list(stored[_MINE]) == ["Expression"]
    assert list(stored["Basic"]) == ["Front"]
    assert list(stored["Migaku"]) == ["Sentence", "Target Word"]
    assert list(stored["Twin1"]) == ["Sentence", "Word"]


# --- every change Anki can make, scripted ----------------------------------------


def test_scripted_changes_keep_the_cached_scan_exact(world, config):
    clock = world.clock
    _assert_exact(world)  # first scan, cold

    clock.now += 1
    world.add("Basic", "A", Front=world.word("新"), Back="b")  # add notes
    world.add("Migaku", "B", Sentence="ここです。", **{"Target Word": world.word("追")})
    _assert_exact(world)

    clock.now += 500
    basic, *_rest = world.call("findNotes", query='note:"Basic"')
    world.call("updateNoteFields", note={"id": basic, "fields": {"Front": "編集"}})  # edit a first field
    _assert_exact(world)

    world.call("updateNoteFields", note={"id": basic, "fields": {"Front": "同秒"}})  # same second as the read
    _assert_exact(world)

    clock.now += 500
    migaku, *_rest = world.call("findNotes", query='note:"Migaku"')
    world.call("deleteNotes", notes=[migaku])  # delete notes
    _assert_exact(world)

    clock.now += 500
    world.call("modelFieldRename", modelName="Migaku", oldFieldName="Target Word", newFieldName="Vocab Word")
    _assert_exact(world)  # rename a field (no mod change)

    clock.now += 500
    world.call("modelFieldReposition", modelName="Basic", fieldName="Back", index=0)  # reorder fields
    _assert_exact(world)

    # Two word-named fields swap names: same names stored, values moved, no mod change.
    world.call("createModel", modelName="Pair", inOrderFields=["Sentence", "Word", "Vocab"])
    for _ in range(3):
        world.add(
            "Pair", "A", Sentence=world.word("句") + "です。", Word=world.word("文") + "です。", Vocab=world.word("彙")
        )
    clock.now += 500
    _assert_exact(world)
    assert _scan(world.cached_service(), "deck:*")[1]["Pair"] == "Vocab"
    clock.now += 500
    for old, new in (("Word", "Tmp"), ("Vocab", "Word"), ("Tmp", "Vocab")):
        world.call("modelFieldRename", modelName="Pair", oldFieldName=old, newFieldName=new)
    assert _scan(world.cached_service(), "deck:*")[1]["Pair"] == "Word"
    _assert_exact(world)

    clock.now += 500
    twin, *_rest = world.call("findNotes", query='note:"Twin2"')
    world.call(
        "updateNoteModel", note={"id": twin, "modelName": "Basic", "fields": {"Front": "移動", "Back": "b"}}
    )  # change a note's note type
    _assert_exact(world)

    clock.now += 500
    _assert_exact(world, dataclasses.replace(config, excluded_decks=("B",)))  # change excluded_decks
    _assert_exact(world, dataclasses.replace(config, anki_fields={**config.anki_fields, "word": "Key"}))
    _assert_exact(world)  # and the word-field mapping back


def test_an_edit_in_the_same_second_as_the_read_survives_other_queries(world):
    """Read at T, edit at T (mod unchanged), other queries for > 120 s, then the original query."""
    world.clock.now += 300
    basic, *_rest = world.call("findNotes", query='note:"Basic"')
    _assert_exact(world, queries=("deck:*",))

    world.call("updateNoteFields", note={"id": basic, "fields": {"Front": "同秒"}})
    for _ in range(3):
        world.clock.now += 100
        _assert_exact(world, queries=('deck:"B"',))  # Basic's notes are all in deck A
    world.clock.now += 100

    assert "同秒" in _scan(world.cached_service(), "deck:*")[0]
    _assert_exact(world, queries=("deck:*",))


@pytest.mark.parametrize("model", ["Migaku", _MINE])
def test_a_note_type_rename_is_seen(world, model):
    """(i) Migaku is read from a later field, so the receipt names it; (ii) Mine is the
    configured note type, whose mapping and word-field scan key on its name."""
    world.clock.now += 300
    _assert_exact(world)
    receipt_before = _scan(world.cached_service(), "deck:*")[1]
    world.clock.now += 300

    world.fake.rename_model(model, f"{model}-r")
    _assert_exact(world)
    receipt = _scan(world.cached_service(), "deck:*")[1]
    if model == "Migaku":
        assert receipt_before == {"Migaku": "Target Word", "Twin1": "Word"}
        assert receipt == {"Migaku-r": "Target Word", "Twin1": "Word"}

    world.clock.now += 300
    world.fake.rename_model(f"{model}-r", model)
    _assert_exact(world)


def test_two_note_types_swapping_names_are_seen(world):
    """Same field lists, so only the name↔id check tells the swapped types apart."""
    world.clock.now += 300
    assert _scan(world.cached_service(), "deck:*")[1] == {"Migaku": "Target Word", "Twin1": "Word"}
    world.clock.now += 300

    world.fake.rename_model("Twin1", "TwinX")
    world.fake.rename_model("Twin2", "Twin1")
    world.fake.rename_model("TwinX", "Twin2")

    assert _scan(world.cached_service(), "deck:*")[1] == {"Migaku": "Target Word", "Twin2": "Word"}
    _assert_exact(world)


def test_an_add_on_without_mod_times_reads_every_note(world):
    world.clock.now += 300
    _scan(world.cached_service(), "deck:*")
    world.intercept = lambda body: (
        {"result": None, "error": "unsupported action"} if body["action"] == "notesModTime" else None
    )
    world.requests.clear()

    _assert_exact(world)
    assert "notesInfo" in world.actions()


def _mutate(world: _World, rng: random.Random, config: AnkiMinerConfig) -> AnkiMinerConfig:
    """One random change to the collection, the clock or the configuration."""
    fake, step = world.fake, rng.randrange(11)
    ids = sorted(fake._notes)
    if step == 0:
        model = rng.choice(sorted(fake._models))
        fields = fake._models[model]
        values = {name: rng.choice([world.word("語"), world.word("文") + "です。", ""]) for name in fields}
        values[fields[0]] = values[fields[0]] or world.word("頭")
        world.add(model, rng.choice(["A", "B", "Mining"]), **values)
    elif step == 1 and ids:
        nid = rng.choice(ids)
        name = rng.choice(fake._models[fake._notes[nid]["modelName"]])
        value = rng.choice([world.word("改"), world.word("文") + "。", ""])
        world.call("updateNoteFields", note={"id": nid, "fields": {name: value}})
    elif step == 2 and ids:
        world.call("deleteNotes", notes=[rng.choice(ids)])
    elif step == 3:
        model = rng.choice(sorted(fake._models))
        old = rng.choice(fake._models[model])
        new = rng.choice(["Word", "Expression", "Notes", "Target Word", "Key", "Meaning"])
        if new not in fake._models[model]:
            world.call("modelFieldRename", modelName=model, oldFieldName=old, newFieldName=new)
    elif step == 4:
        model = rng.choice(sorted(fake._models))
        name = rng.choice(fake._models[model])
        world.call(
            "modelFieldReposition", modelName=model, fieldName=name, index=rng.randrange(len(fake._models[model]))
        )
    elif step == 5:
        a, b = rng.sample(sorted(fake._models), 2)
        fake.rename_model(a, "Swap-tmp")
        fake.rename_model(b, a)
        fake.rename_model("Swap-tmp", b)
    elif step == 6 and ids:
        nid = rng.choice(ids)
        model = rng.choice(sorted(fake._models))
        fields = {name: world.word("変") for name in fake._models[model]}
        world.call("updateNoteModel", note={"id": nid, "modelName": model, "fields": fields})
    elif step == 7:
        word = rng.choice(["Expression", "Key", "Sentence", "Word"])
        config = dataclasses.replace(config, anki_fields={**config.anki_fields, "word": word})
    elif step == 8:
        config = dataclasses.replace(config, anki_note_type=rng.choice(sorted(fake._models)))
    else:
        world.clock.now += rng.choice([0, 0.4, 1, 60, 121, 400])
    return config


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_a_random_walk_keeps_the_cached_scan_exact(world, config, seed):
    rng = random.Random(seed)
    for _ in range(200):
        config = _mutate(world, rng, config)
        query = rng.choice(("deck:*", 'deck:"A"', 'deck:"B"', "word field"))
        cached, full = world.cached_service(config), _full_service(config)
        if query == "word field":
            assert cached._word_field_forms() == full._word_field_forms()
        else:
            assert _scan(cached, query) == _scan(full, query)


# --- the cache file failing --------------------------------------------------------


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING and r.name == "anki_miner.services.anki_service"
    ]


def _assert_falls_back(world: _World, caplog: pytest.LogCaptureFixture, *, warned: bool) -> None:
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="anki_miner.services.anki_service"):
        result = _scan(world.cached_service(), "deck:*")
    assert result == _scan(_full_service(world.config), "deck:*")
    warnings = _warnings(caplog)
    if warned:
        assert len(warnings) == 1 and warnings[0].startswith("Anki note cache unusable"), warnings
    else:
        assert warnings == []


def test_a_locked_cache_falls_back_with_one_warning(world, caplog, monkeypatch):
    world.clock.now += 300
    _scan(world.cached_service(), "deck:*")
    monkeypatch.setattr(anki_note_cache, "_BUSY_TIMEOUT_S", 0.05)
    holder = sqlite3.connect(world.cache_path, isolation_level=None)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        _assert_falls_back(world, caplog, warned=True)
    finally:
        holder.close()


def test_a_cache_file_of_garbage_falls_back_with_one_warning(world, caplog):
    world.cache_path.write_bytes(b"not a database " * 100)
    _assert_falls_back(world, caplog, warned=True)


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="POSIX permissions")
def test_a_read_only_home_falls_back_with_one_warning(world, caplog, tmp_path):
    home = tmp_path / "ro"
    home.mkdir()
    world.cache_path = home / NOTE_CACHE_FILENAME
    home.chmod(0o500)
    try:
        _assert_falls_back(world, caplog, warned=True)
    finally:
        home.chmod(0o700)


def test_a_row_that_does_not_decode_falls_back_with_one_warning(world, caplog):
    world.clock.now += 300
    _scan(world.cached_service(), "deck:*")
    with sqlite3.connect(world.cache_path) as conn:
        conn.execute("UPDATE notes SET fields_json = '{'")
    world.clock.now += 300
    _assert_falls_back(world, caplog, warned=True)


def test_the_default_path_follows_the_app_home(world, monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(paths, "ANKI_MINER_HOME", home)
    service = AnkiService(world.config)
    service._note_cache_clock = world.clock

    _scan(service, "deck:*")

    assert (home / NOTE_CACHE_FILENAME).is_file()


# --- AnkiConnect lacking an action, or answering in the wrong shape -----------------


def _refuse(action: str) -> Callable[[dict], object]:
    """An add-on that drops the connection on *action* (in a ``multi``, on any sub-action named so)."""

    def intercept(body: dict) -> object:
        names = [a["action"] for a in body["params"].get("actions", [])] if body["action"] == "multi" else []
        if body["action"] == action or action in names:
            raise requests.exceptions.ConnectionError("refused")
        return None

    return intercept


def _answer(action: str, result: object) -> Callable[[dict], object]:
    def intercept(body: dict) -> object:
        if body["action"] == action:
            return {"result": result, "error": None}
        if body["action"] == "multi" and action in [a["action"] for a in body["params"]["actions"]]:
            return {"result": result, "error": None}
        return None

    return intercept


def _short_mod_times(body: dict) -> object:
    if body["action"] == "notesModTime":
        return {"result": [{"noteId": nid, "mod": 1} for nid in body["params"]["notes"][1:]], "error": None}
    return None


@pytest.mark.parametrize(
    "intercept",
    [
        _refuse("getActiveProfile"),
        _refuse("modelNamesAndIds"),
        _refuse("notesModTime"),
        _refuse("modelFieldNames"),
        _answer("getActiveProfile", ["User 1"]),
        _answer("modelNamesAndIds", ["Basic"]),
        _answer("modelNamesAndIds", {"Basic": "1"}),
        _short_mod_times,
        _answer("notesModTime", "x"),
        _answer("modelFieldNames", [{"result": "Front", "error": None}] * len(_MODELS)),
        _answer("modelFieldNames", [{"result": None, "error": "model was not found"}] * len(_MODELS)),
        _answer("modelFieldNames", "Front"),
    ],
    ids=[
        "no-profile",
        "no-model-ids",
        "no-mod-times",
        "no-field-names",
        "profile-list",
        "model-map-list",
        "model-id-str",
        "mod-times-short",
        "mod-times-str",
        "field-names-str",
        "field-names-error",
        "multi-str",
    ],
)
def test_an_add_on_that_cannot_answer_falls_back_quietly(world, caplog, intercept):
    world.clock.now += 300
    _scan(world.cached_service(), "deck:*")  # warm, so the field-name check runs
    world.clock.now += 300
    world.intercept = intercept
    _assert_falls_back(world, caplog, warned=False)


@pytest.mark.parametrize("row", [{"noteId": "1", "mod": 1}, {"noteId": 1, "mod": True}, {"mod": 1}, [1]])
def test_a_malformed_mod_time_row_falls_back_quietly(world, caplog, row):
    def intercept(body: dict) -> object:
        if body["action"] == "notesModTime":
            return {"result": [row] * len(body["params"]["notes"]), "error": None}
        return None

    world.intercept = intercept
    _assert_falls_back(world, caplog, warned=False)


# --- no lock outlives a scan ---------------------------------------------------------


def _assert_unlocked(path: Path) -> None:
    other = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        other.execute("BEGIN EXCLUSIVE")
        other.execute("ROLLBACK")
    finally:
        other.close()


def test_no_transaction_outlives_a_scan_or_an_abandoned_one(world):
    world.clock.now += 300
    _scan(world.cached_service(), "deck:*")
    _assert_unlocked(world.cache_path)

    world.clock.now += 300
    service = world.cached_service()
    rows = service._notes_fields(world.call("findNotes", query="deck:*"))
    next(rows)
    _assert_unlocked(world.cache_path)
    rows.close()


# --- the file itself --------------------------------------------------------------------


def test_rows_round_trip_per_scope(tmp_path):
    cache = AnkiNoteCache(tmp_path / "c.sqlite", clock=lambda: 12.5)
    row = CachedNote.of(
        mod=7,
        fetched_at=cache.now(),
        model="M",
        model_id=3,
        digest=fields_digest(["Front", "Back"]),
        fields={"Front": {"value": "犬", "order": 0}},
    )
    cache.store("u|p", [(1, row)])
    cache.store("u|q", [(1, dataclasses.replace(row, mod=8))])

    assert cache.load("u|p") == {1: row}
    assert cache.load("u|p")[1].fields() == {"Front": {"value": "犬", "order": 0}}
    assert cache.load("u|q")[1].mod == 8
    assert cache.load("u|r") == {}
    assert row.fields_digest == fields_digest(["Front", "Back"]) != fields_digest(["Back", "Front"])


@pytest.mark.parametrize("stored", ["[]", "{}", '"x"', "{"])
def test_fields_that_are_not_an_object_raise_value_error(stored):
    row = CachedNote(mod=1, fetched_at=1.0, model="M", model_id=1, fields_digest="d", fields_json=stored)
    with pytest.raises(ValueError):
        row.fields()
