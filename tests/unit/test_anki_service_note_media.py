"""Card media inside addNotes (perf audit R3-01): the cards come out byte-identical.

Each payload shape runs twice through ``create_cards_batch`` on the e2e fake
(answered in-process through the ``requests.post`` seam), once on today's
upload path (``store_by_path_only`` patched to confirm nothing) and once on the
note-media path, in both of the fake's AnkiConnect generations: ``current``
(the 2026 rewrite, which escapes refs) and ``legacy`` (24.7.25.0, which does
not, and ignores an entry without ``fields``). The notes' field text, the
stored bytes and the run's receipts must match; a payload the note-media path
cannot reproduce exactly must take today's upload.
"""

from __future__ import annotations

import base64
import dataclasses
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import AnkiConnectionError
from anki_miner.models import CardPayload, MediaData, TokenizedWord
from anki_miner.services import _ankiconnect
from anki_miner.services.anki_media_store import AnkiMediaStore, replay_note_media
from anki_miner.services.anki_service import AnkiService, _add_notes_timeout, _without_media
from tests.e2e.fake_ankiconnect import FakeAnkiConnect

_MODEL = "Lapis"
_FIELDS = ["Expression", "Sentence", "MainDefinition", "Picture", "SentenceAudio", "ExpressionAudio", "Furigana"]


class _Response:
    def __init__(self, body: object) -> None:
        self._body = body
        self.content = json.dumps(body).encode("utf-8")

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self._body


class _Anki:
    """The fake on the ``requests.post`` seam, logging every request."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, media_mode: str) -> None:
        self.fake = FakeAnkiConnect(media_mode=media_mode)
        self.fake.seed_model(_MODEL, _FIELDS)
        self.fake.seed_deck("Mining")
        self.requests: list[dict] = []
        self.refuse_add_notes = False
        monkeypatch.setattr(_ankiconnect.requests, "post", self.post)

    def post(self, url: str, json: dict, timeout: float, **_: object) -> _Response:  # noqa: A002 (requests API)
        self.requests.append({**json, "timeout": timeout})
        if self.refuse_add_notes and json["action"] == "addNotes":
            return _Response({"result": None, "error": "a note was refused"})
        return _Response(self.fake._envelope(json))

    def media_bytes(self) -> dict[str, bytes]:
        return {name: base64.b64decode(data) for name, data in self.fake._media.items()}

    def sent_entries(self) -> list[dict]:
        """The media entries of every note sent with addNotes/addNote."""
        notes = [n for r in self.requests if r["action"] == "addNotes" for n in r["params"]["notes"]]
        notes += [r["params"]["note"] for r in self.requests if r["action"] == "addNote"]
        return [{k: v for k, v in n.items() if k in ("audio", "video", "picture")} for n in notes]


def _config(tmp_path: Path, **fields: str) -> AnkiMinerConfig:
    mapping = {
        "word": "Expression",
        "sentence": "Sentence",
        "definition": "MainDefinition",
        "picture": "Picture",
        "audio": "SentenceAudio",
        "expression_audio": "ExpressionAudio",
        "expression_furigana": "Furigana",
        "sentence_furigana": "",
    }
    return AnkiMinerConfig(
        anki_deck_name="Mining",
        anki_note_type=_MODEL,
        anki_fields={**mapping, **fields},
        media_temp_folder=tmp_path / "media",
        dicts_root=tmp_path / "dicts",
        known_words_db_path=tmp_path / "known_words.db",
        stats_db_path=tmp_path / "stats.db",
    )


def _payload(tmp_path: Path, word: str, *, picture=True, audio=True, expression_audio=False, stem=None) -> CardPayload:
    stem = stem or word
    media = MediaData()
    for wanted, kind, ext, path_attr, name_attr in (
        (picture, "shot", "jpg", "screenshot_path", "screenshot_filename"),
        (audio, "clip", "mp3", "audio_path", "audio_filename"),
        (expression_audio, "word", "mp3", "expression_audio_path", "expression_audio_filename"),
    ):
        if wanted:
            path = tmp_path / "src" / f"{stem}_{kind}.{ext}"
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(f"{kind}-{word}".encode())
            setattr(media, path_attr, path)
            setattr(media, name_attr, path.name)
    token = TokenizedWord(
        surface=word, lemma=word, reading="ゴ", sentence=f"{word}の文。", start_time=0, end_time=1, duration=1.0
    )
    return CardPayload(word=token, media=media, definition=f"<div>{word}</div>")


def _run(monkeypatch, tmp_path, media_mode, config, payloads_of, *, today: bool, refuse_add_notes=False):
    """One mining call; returns the fake's notes and media, the receipts, and the requests."""
    anki = _Anki(monkeypatch, media_mode)
    anki.refuse_add_notes = refuse_add_notes
    run_dir = tmp_path / ("today" if today else "note_media")
    run_dir.mkdir()
    payloads = payloads_of(run_dir)
    service = AnkiService(config)
    if today:
        monkeypatch.setattr(AnkiMediaStore, "store_by_path_only", lambda self, paths: {})
    ids = service.create_cards_batch(payloads)
    monkeypatch.undo()
    names = [(p.media.screenshot_filename, p.media.audio_filename, p.media.expression_audio_filename) for p in payloads]
    return {
        "notes": anki.fake.notes(),
        "media": anki.media_bytes(),
        "created": len(ids),
        "failures": service.last_media_store_failures,
        "names": names,
    }, anki


_SHAPES = {
    "picture only": (lambda d: [_payload(d, "猫", audio=False)], {}, True),
    "audio only": (lambda d: [_payload(d, "猫", picture=False)], {}, True),
    "all three": (lambda d: [_payload(d, "猫", expression_audio=True), _payload(d, "犬")], {}, True),
    "audio keys on one field": (
        lambda d: [_payload(d, "猫", expression_audio=True)],
        {"expression_audio": "SentenceAudio"},
        False,
    ),
    "picture and audio on one field": (lambda d: [_payload(d, "猫")], {"audio": "Picture"}, False),
    "a name with an ampersand": (lambda d: [_payload(d, "猫", stem="A&B")], {}, False),
    "a name with an apostrophe": (lambda d: [_payload(d, "猫", stem="it's")], {}, False),
    # Our [sound:] ref is unescaped like 24.7.25.0's, but the current add-on escapes it.
    "an audio name with an ampersand": (lambda d: [_payload(d, "猫", picture=False, stem="A&B")], {}, False),
    "an audio name with an apostrophe": (lambda d: [_payload(d, "猫", picture=False, stem="it's")], {}, False),
    "an unmapped key": (lambda d: [_payload(d, "猫", expression_audio=True)], {"picture": ""}, True),
}


@pytest.mark.parametrize("media_mode", ["current", "legacy"])
@pytest.mark.parametrize("shape", list(_SHAPES))
def test_each_payload_shape_makes_the_same_cards(monkeypatch, tmp_path, media_mode, shape):
    payloads_of, fields, eligible = _SHAPES[shape]
    config = _config(tmp_path, **fields)

    expected, _ = _run(monkeypatch, tmp_path, media_mode, config, payloads_of, today=True)
    actual, anki = _run(monkeypatch, tmp_path, media_mode, config, payloads_of, today=False)

    assert actual == expected
    assert expected["created"] >= 1
    assert any(anki.sent_entries()) is eligible


@pytest.mark.parametrize("media_mode", ["current", "legacy"])
def test_a_missing_file_counts_as_a_failure_and_leaves_its_field_empty(monkeypatch, tmp_path, media_mode):
    def payloads_of(d: Path) -> list[CardPayload]:
        payloads = [_payload(d, "猫"), _payload(d, "犬")]
        payloads[1].media.audio_path.unlink()
        return payloads

    config = _config(tmp_path)
    expected, _ = _run(monkeypatch, tmp_path, media_mode, config, payloads_of, today=True)
    actual, anki = _run(monkeypatch, tmp_path, media_mode, config, payloads_of, today=False)

    assert actual == expected
    assert actual["failures"] == 1
    assert [n["SentenceAudio"] for n in actual["notes"]][1] == ""
    assert all(anki.sent_entries())


def test_an_anki_that_cannot_read_our_paths_keeps_todays_upload(monkeypatch, tmp_path):
    """Flatpak's /tmp, WSL, a remote Anki: the one-file probe fails, so the whole call uploads as before."""
    config = _config(tmp_path)

    def payloads_of(d: Path) -> list[CardPayload]:
        return [_payload(d, "猫"), _payload(d, "犬")]

    expected, _ = _run(monkeypatch, tmp_path, "current", config, payloads_of, today=True)

    anki = _Anki(monkeypatch, "current")
    original = anki.post

    def no_paths(url, json, timeout, **kw):  # noqa: A002 (requests API)
        actions = json["params"].get("actions", []) if json["action"] == "multi" else []
        if actions and all("path" in a["params"] for a in actions):
            anki.requests.append({**json, "timeout": timeout})
            return _Response({"result": [{"result": None, "error": "No such file"} for _ in actions], "error": None})
        return original(url, json, timeout, **kw)

    monkeypatch.setattr(_ankiconnect.requests, "post", no_paths)
    run_dir = tmp_path / "flatpak"
    run_dir.mkdir()
    service = AnkiService(config)
    service.create_cards_batch(payloads_of(run_dir))

    assert anki.fake.notes() == expected["notes"]
    assert not any(anki.sent_entries())
    probes = [r for r in anki.requests if r["action"] == "multi"]
    assert [len(r["params"]["actions"]) for r in probes] == [1, 4, 4]  # probe, by-path, inline


@pytest.mark.parametrize("readable_cards", [1, 100])
def test_a_folder_anki_cannot_read_is_uploaded_beside_one_it_can(monkeypatch, tmp_path, readable_cards):
    """A deck source's clips sit in Anki's own media folder; a Flatpak Anki reads those but not our pictures.

    The unreadable folder first turns up in the first request, or in the second (100 notes each).
    """
    clips, shots = tmp_path / "collection.media", tmp_path / "tmp"
    clips.mkdir()
    shots.mkdir()
    payloads = [_payload(clips, f"語{i}", picture=False) for i in range(readable_cards)]
    mixed = _payload(clips, "犬", picture=False)
    mixed.media.screenshot_path = shots / "犬.jpg"
    mixed.media.screenshot_path.write_bytes(b"shot")
    mixed.media.screenshot_filename = "犬.jpg"
    payloads.append(mixed)

    anki = _Anki(monkeypatch, "current")
    read = anki.fake._media_data

    def sandboxed(entry: dict) -> str:
        if str(entry.get("path", "")).startswith(str(shots)):
            return read({"path": str(tmp_path / "hidden from Anki")})
        return read(entry)

    monkeypatch.setattr(anki.fake, "_media_data", sandboxed)
    service = AnkiService(_config(tmp_path))
    service.create_cards_batch(payloads)

    note = anki.fake.notes()[-1]
    assert note["Picture"] == f'<img src="{mixed.media.screenshot_filename}">'
    assert note["SentenceAudio"] == f"[sound:{mixed.media.audio_filename}]"
    assert anki.media_bytes()[mixed.media.screenshot_filename] == b"shot"
    assert service.last_media_store_failures == 0
    assert any(anki.sent_entries())  # the readable folder's clips still ride inside addNotes


@pytest.mark.parametrize("media_mode", ["current", "legacy"])
def test_a_refused_batch_adds_each_note_alone_with_its_media(monkeypatch, tmp_path, media_mode):
    config = _config(tmp_path)

    def payloads_of(d: Path) -> list[CardPayload]:
        return [_payload(d, "猫", expression_audio=True), _payload(d, "犬")]

    expected, _ = _run(monkeypatch, tmp_path, media_mode, config, payloads_of, today=True, refuse_add_notes=True)
    actual, anki = _run(monkeypatch, tmp_path, media_mode, config, payloads_of, today=False, refuse_add_notes=True)

    assert actual == expected
    alone = [r for r in anki.requests if r["action"] == "addNote"]
    assert [r["timeout"] for r in alone] == [63, 62]
    assert all("picture" in r["params"]["note"] for r in alone)


def test_the_add_notes_timeout_grows_a_second_per_entry_and_is_capped():
    note = {"fields": {}, "picture": [{}], "audio": [{}, {}]}
    assert _add_notes_timeout([]) == 60
    assert _add_notes_timeout([{"fields": {}}]) == 60
    assert _add_notes_timeout([note, note]) == 66
    assert _add_notes_timeout([note] * 1000) == 600


def test_the_null_slot_probe_sends_no_media(test_config):
    service = AnkiService(test_config)
    note = {"deckName": "d", "modelName": "m", "fields": {"word": "猫"}, "picture": [{"path": "/x", "filename": "x"}]}
    with patch("anki_miner.services.anki_service.post_action", return_value=[]) as post:
        service._explain_null_slots([note])
    (sent,) = post.call_args.kwargs["params"]["notes"]
    assert sent == _without_media(note) == {"deckName": "d", "modelName": "m", "fields": {"word": "猫"}}
    assert service._strip_note_for_probe(note, None) == {"deckName": "d", "modelName": "m", "fields": {"word": "猫"}}


def test_replay_appends_audio_kinds_before_pictures_in_entry_order():
    fields = {"A": "x", "B": ""}
    entries = {
        "picture": [{"filename": "p.jpg", "fields": ["A", "B"]}],
        "audio": [{"filename": "a.mp3", "fields": ["A"]}, {"filename": "b.mp3", "fields": ["A"]}],
    }
    assert replay_note_media(fields, entries) == {
        "A": 'x[sound:a.mp3][sound:b.mp3]<img src="p.jpg">',
        "B": '<img src="p.jpg">',
    }


def test_a_probe_connection_failure_keeps_todays_upload(monkeypatch, tmp_path):
    config = _config(tmp_path)
    store = AnkiMediaStore(config)
    (tmp_path / "a.mp3").write_bytes(b"x")

    def refuse(url, actions, timeout=30):
        raise AnkiConnectionError("Cannot connect")

    monkeypatch.setattr("anki_miner.services.anki_media_store.post_multi", refuse)
    assert store.store_by_path_only({"a.mp3": tmp_path / "a.mp3"}) == {}
    assert store.store_by_path_only({"gone.mp3": tmp_path / "gone.mp3"}) == {}


def test_content_addressed_names_match_the_upload_and_skip_unreadable_files(test_config, tmp_path):
    store = AnkiMediaStore(test_config)
    (tmp_path / "a.mp3").write_bytes(b"x")
    names = store.content_addressed({"a.mp3": tmp_path / "a.mp3", "gone.mp3": tmp_path / "gone.mp3"})
    by_path, orig_by_sent = store._by_path_actions({"a.mp3": tmp_path / "a.mp3"})
    assert names == {"a.mp3": by_path[0][0]} == {orig: sent for sent, orig in orig_by_sent.items()}
    assert dataclasses.is_dataclass(MediaData)
