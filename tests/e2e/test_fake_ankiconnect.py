"""Round-trip tests for the FakeAnkiConnect server.

Exercises the fake through the real client helper (``post_action``) so the
envelope contract — ``{"result": ..., "error": ...}``, error propagation as
``AnkiConnectionError`` — is verified end to end, not just the dispatch table.

All tests are ``network``-marked: the fake is a real loopback HTTP server and
the suite's socket tripwire blocks unmarked TCP connects (loopback included).
"""

import pytest

from anki_miner.exceptions import AnkiConnectionError
from anki_miner.services._ankiconnect import post_action, post_multi
from anki_miner.services.anki_service import _DUPLICATE_ERROR_SUBSTRING

pytestmark = pytest.mark.network


def _note(model: str, front: str, deck: str = "TestDeck", **options) -> dict:
    note = {
        "deckName": deck,
        "modelName": model,
        "fields": {"Front": front, "Back": "back"},
        "tags": ["e2e"],
    }
    if options:
        note["options"] = options
    return note


class TestLifecycleAndBasics:
    def test_version_round_trip(self, fake_anki):
        assert post_action(fake_anki.url, "version") == 6

    def test_unsupported_action_raises_via_post_action(self, fake_anki):
        with pytest.raises(AnkiConnectionError, match="unsupported action"):
            post_action(fake_anki.url, "guiBrowse")

    def test_create_deck_and_deck_names(self, fake_anki):
        post_action(fake_anki.url, "createDeck", {"deck": "TestDeck"})
        assert "TestDeck" in post_action(fake_anki.url, "deckNames")

    def test_fixture_preseeds_e2e_model(self, fake_anki):
        from tests.e2e.config import E2EConfig

        note_type = E2EConfig().note_type
        assert note_type in post_action(fake_anki.url, "modelNames")
        assert post_action(fake_anki.url, "modelFieldNames", {"modelName": note_type}) == ["Front", "Back"]

    def test_model_field_names_unknown_model_errors(self, fake_anki):
        with pytest.raises(AnkiConnectionError, match="model was not found"):
            post_action(fake_anki.url, "modelFieldNames", {"modelName": "NoSuchModel"})

    def test_create_model_registers_fields(self, fake_anki):
        post_action(
            fake_anki.url,
            "createModel",
            {"modelName": "Custom", "inOrderFields": ["A", "B", "C"]},
        )
        assert post_action(fake_anki.url, "modelFieldNames", {"modelName": "Custom"}) == ["A", "B", "C"]


class TestNotes:
    def test_add_find_info_round_trip(self, fake_anki):
        post_action(fake_anki.url, "createDeck", {"deck": "TestDeck"})
        post_action(fake_anki.url, "createModel", {"modelName": "M", "inOrderFields": ["Front", "Back"]})
        ids = post_action(fake_anki.url, "addNotes", {"notes": [_note("M", "犬"), _note("M", "猫")]})
        assert len(ids) == 2 and all(isinstance(i, int) for i in ids)

        found = post_action(fake_anki.url, "findNotes", {"query": 'deck:"TestDeck"'})
        assert sorted(found) == sorted(ids)

        infos = post_action(fake_anki.url, "notesInfo", {"notes": ids})
        assert {i["fields"]["Front"]["value"] for i in infos} == {"犬", "猫"}
        assert all(i["modelName"] == "M" for i in infos)

    def test_find_notes_whole_collection_vocab_query(self, fake_anki):
        """The ``deck:*`` query from AnkiService._build_vocab_query sees everything."""
        post_action(fake_anki.url, "createModel", {"modelName": "M", "inOrderFields": ["Front"]})
        ids = post_action(
            fake_anki.url,
            "addNotes",
            {"notes": [_note("M", "犬", deck="A"), _note("M", "猫", deck="B")]},
        )
        found = post_action(fake_anki.url, "findNotes", {"query": 'deck:* -deck:"Excluded"'})
        assert sorted(found) == sorted(ids)

    def test_notes_info_deleted_note_is_empty_dict(self, fake_anki):
        assert post_action(fake_anki.url, "notesInfo", {"notes": [999999]}) == [{}]

    def test_delete_notes(self, fake_anki):
        post_action(fake_anki.url, "createModel", {"modelName": "M", "inOrderFields": ["Front"]})
        ids = post_action(fake_anki.url, "addNotes", {"notes": [_note("M", "犬")]})
        post_action(fake_anki.url, "deleteNotes", {"notes": ids})
        assert post_action(fake_anki.url, "findNotes", {"query": 'deck:"TestDeck"'}) == []

    def test_delete_decks_cards_too(self, fake_anki):
        post_action(fake_anki.url, "createDeck", {"deck": "TestDeck"})
        post_action(fake_anki.url, "createModel", {"modelName": "M", "inOrderFields": ["Front"]})
        post_action(fake_anki.url, "addNotes", {"notes": [_note("M", "犬")]})
        post_action(fake_anki.url, "deleteDecks", {"decks": ["TestDeck"], "cardsToo": True})
        assert "TestDeck" not in post_action(fake_anki.url, "deckNames")
        assert post_action(fake_anki.url, "findNotes", {"query": "deck:*"}) == []


class TestDuplicates:
    def test_duplicate_detected_with_exact_error_literal(self, fake_anki):
        post_action(fake_anki.url, "createModel", {"modelName": "M", "inOrderFields": ["Front", "Back"]})
        post_action(fake_anki.url, "addNotes", {"notes": [_note("M", "犬")]})

        detail = post_action(
            fake_anki.url,
            "canAddNotesWithErrorDetail",
            {"notes": [_note("M", "犬", allowDuplicate=False), _note("M", "猫", allowDuplicate=False)]},
        )
        assert detail[0]["canAdd"] is False
        assert _DUPLICATE_ERROR_SUBSTRING in detail[0]["error"]
        assert detail[1] == {"canAdd": True, "error": None}

    def test_can_add_notes_honors_allow_duplicate(self, fake_anki):
        post_action(fake_anki.url, "createModel", {"modelName": "M", "inOrderFields": ["Front"]})
        post_action(fake_anki.url, "addNotes", {"notes": [_note("M", "犬")]})
        assert post_action(fake_anki.url, "canAddNotes", {"notes": [_note("M", "犬", allowDuplicate=True)]}) == [True]
        assert post_action(fake_anki.url, "canAddNotes", {"notes": [_note("M", "犬")]}) == [False]

    def test_add_notes_null_slot_for_duplicate(self, fake_anki):
        post_action(fake_anki.url, "createModel", {"modelName": "M", "inOrderFields": ["Front"]})
        post_action(fake_anki.url, "addNotes", {"notes": [_note("M", "犬")]})
        ids = post_action(fake_anki.url, "addNotes", {"notes": [_note("M", "犬"), _note("M", "猫")]})
        assert ids[0] is None
        assert isinstance(ids[1], int)

    def test_duplicate_keys_on_the_models_first_field(self, fake_anki):
        """Anki keys duplicates on the model's first field, whatever order the payload lists."""
        post_action(fake_anki.url, "createModel", {"modelName": "M", "inOrderFields": ["Back", "Front"]})
        post_action(fake_anki.url, "addNotes", {"notes": [_note("M", "犬")]})
        # Back is the first field, and both notes hold "back" there.
        assert post_action(fake_anki.url, "canAddNotes", {"notes": [_note("M", "猫")]}) == [False]

    def test_empty_first_field_refused_even_with_duplicates_allowed(self, fake_anki):
        post_action(fake_anki.url, "createModel", {"modelName": "M", "inOrderFields": ["Sentence", "Front"]})
        detail = post_action(
            fake_anki.url, "canAddNotesWithErrorDetail", {"notes": [_note("M", "犬", allowDuplicate=True)]}
        )
        assert detail == [{"canAdd": False, "error": "cannot create note because it is empty"}]

    def test_notes_info_lists_every_model_field_in_model_order(self, fake_anki):
        post_action(fake_anki.url, "createModel", {"modelName": "M", "inOrderFields": ["Back", "Extra", "Front"]})
        ids = post_action(fake_anki.url, "addNotes", {"notes": [_note("M", "犬")]})
        (info,) = post_action(fake_anki.url, "notesInfo", {"notes": ids})
        assert list(info["fields"]) == ["Back", "Extra", "Front"]
        assert info["fields"]["Extra"] == {"value": "", "order": 1}

    def test_find_notes_by_note_type_and_deck(self, fake_anki):
        post_action(fake_anki.url, "createModel", {"modelName": "M1", "inOrderFields": ["Front"]})
        post_action(fake_anki.url, "createModel", {"modelName": "M2", "inOrderFields": ["Front"]})
        ids = post_action(
            fake_anki.url,
            "addNotes",
            {"notes": [_note("M1", "犬", deck="A"), _note("M1", "猫", deck="B"), _note("M2", "鳥", deck="A")]},
        )
        assert post_action(fake_anki.url, "findNotes", {"query": 'note:"M1"'}) == ids[:2]
        assert post_action(fake_anki.url, "findNotes", {"query": 'note:"M1" deck:"A" -deck:"A::*"'}) == ids[:1]

    def test_duplicate_is_per_model(self, fake_anki):
        post_action(fake_anki.url, "createModel", {"modelName": "M1", "inOrderFields": ["Front"]})
        post_action(fake_anki.url, "createModel", {"modelName": "M2", "inOrderFields": ["Front"]})
        post_action(fake_anki.url, "addNotes", {"notes": [_note("M1", "犬")]})
        ids = post_action(fake_anki.url, "addNotes", {"notes": [_note("M2", "犬")]})
        assert isinstance(ids[0], int)


class TestMediaAndMulti:
    def test_store_media_file_returns_filename(self, fake_anki):
        assert post_action(fake_anki.url, "storeMediaFile", {"filename": "a.jpg", "data": "aGk="}) == "a.jpg"

    def test_multi_wraps_per_action_results(self, fake_anki):
        results = post_multi(
            fake_anki.url,
            [
                {"action": "storeMediaFile", "version": 6, "params": {"filename": "b.mp3", "data": "aGk="}},
                {"action": "guiBrowse", "version": 6, "params": {}},
            ],
        )
        assert results[0] == {"result": "b.mp3", "error": None}
        assert results[1]["result"] is None
        assert "unsupported action" in results[1]["error"]

    def test_store_media_file_by_path_reads_the_file_or_fails_that_action(self, fake_anki, tmp_path):
        src = tmp_path / "c.jpg"
        src.write_bytes(b"hi")
        results = post_multi(
            fake_anki.url,
            [
                {"action": "storeMediaFile", "version": 6, "params": {"filename": "c.jpg", "path": str(src)}},
                {
                    "action": "storeMediaFile",
                    "version": 6,
                    "params": {"filename": "d.jpg", "path": str(tmp_path / "d")},
                },
            ],
        )
        assert results[0] == {"result": "c.jpg", "error": None}
        assert fake_anki._media["c.jpg"] == "aGk="
        assert results[1]["result"] is None
        assert results[1]["error"]

    def test_retrieve_media_file_answers_the_stored_bytes_or_false(self, fake_anki):
        post_action(fake_anki.url, "storeMediaFile", {"filename": "a.mp3", "data": "aGk="})
        post_action(fake_anki.url, "storeMediaFile", {"filename": "a.mp3", "data": "bmV3"})

        assert post_action(fake_anki.url, "retrieveMediaFile", {"filename": "a.mp3"}) == "bmV3"
        assert post_action(fake_anki.url, "retrieveMediaFile", {"filename": "gone.mp3"}) is False
        assert fake_anki.media() == {"a.mp3": b"new"}


class TestGatewayCompatibility:
    def test_real_gateway_full_cycle_against_fake(self, fake_anki, tmp_path):
        """AnkiGateway (the real harness gateway) runs its whole lifecycle."""
        from tests.e2e.anki_gateway import AnkiGateway
        from tests.e2e.config import E2EConfig

        e2e = E2EConfig(test_home=tmp_path, ankiconnect_url=fake_anki.url)
        gateway = AnkiGateway(e2e)
        assert gateway.ping() == "6"
        gateway.ensure_test_deck()
        gateway.ensure_test_model()
        assert gateway.deck_card_count() == 0

        ids = post_action(
            fake_anki.url,
            "addNotes",
            {"notes": [_note(e2e.note_type, "犬", deck=e2e.deck_name)]},
        )
        assert gateway.deck_card_count() == 1
        assert gateway.notes_info(ids)[0]["fields"]["Front"]["value"] == "犬"

        assert gateway.delete_test_deck_notes() == 1
        gateway.delete_test_deck()
        assert e2e.deck_name not in post_action(fake_anki.url, "deckNames")


class _Clock:
    """A settable clock for the fake's note ``mod``."""

    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clocked():
    """A started fake on a settable clock, with model M (Front, Back) and deck TestDeck."""
    from tests.e2e.fake_ankiconnect import FakeAnkiConnect

    clock = _Clock()
    with FakeAnkiConnect(clock=clock) as fake:
        post_action(fake.url, "createDeck", {"deck": "TestDeck"})
        post_action(fake.url, "createModel", {"modelName": "M", "inOrderFields": ["Front", "Back"]})
        yield fake, clock


def _mods(fake, ids) -> list:
    return [row.get("mod") for row in post_action(fake.url, "notesModTime", {"notes": ids})]


class TestModTimes:
    def test_mod_is_the_add_time_and_a_missing_note_is_empty(self, clocked):
        fake, clock = clocked
        (nid,) = post_action(fake.url, "addNotes", {"notes": [_note("M", "犬")]})
        clock.now += 50.7
        assert post_action(fake.url, "notesModTime", {"notes": [nid, 999999]}) == [
            {"noteId": nid, "mod": 1_700_000_000},
            {},
        ]

    def test_a_note_seeded_without_mod_reports_the_clock_at_call_time(self, clocked):
        fake, clock = clocked
        fake._notes[5] = {"deckName": "TestDeck", "modelName": "M", "fields": {"Front": "犬"}, "tags": []}
        clock.now += 9
        assert _mods(fake, [5]) == [1_700_000_009]

    def test_field_edits_note_type_changes_and_repositions_bump_mod(self, clocked):
        fake, clock = clocked
        post_action(fake.url, "createModel", {"modelName": "N", "inOrderFields": ["Word", "Meaning"]})
        a, b = post_action(fake.url, "addNotes", {"notes": [_note("M", "犬"), _note("M", "猫")]})

        clock.now += 10
        post_action(fake.url, "updateNoteFields", {"note": {"id": a, "fields": {"Front": "狗"}}})
        assert _mods(fake, [a, b]) == [1_700_000_010, 1_700_000_000]
        assert fake.notes()[0] == {"Front": "狗", "Back": "back"}

        clock.now += 10
        post_action(fake.url, "updateNoteModel", {"note": {"id": b, "modelName": "N", "fields": {"Word": "猫"}}})
        assert _mods(fake, [b]) == [1_700_000_020]
        assert post_action(fake.url, "notesInfo", {"notes": [b]})[0]["modelName"] == "N"

        clock.now += 10
        post_action(fake.url, "modelFieldReposition", {"modelName": "M", "fieldName": "Back", "index": 0})
        assert post_action(fake.url, "modelFieldNames", {"modelName": "M"}) == ["Back", "Front"]
        assert _mods(fake, [a, b]) == [1_700_000_030, 1_700_000_020]

    def test_field_and_note_type_renames_keep_mod_and_the_id(self, clocked):
        fake, clock = clocked
        (nid,) = post_action(fake.url, "addNotes", {"notes": [_note("M", "犬")]})
        ids_before = post_action(fake.url, "modelNamesAndIds")
        clock.now += 30

        post_action(fake.url, "modelFieldRename", {"modelName": "M", "oldFieldName": "Front", "newFieldName": "Word"})
        fake.rename_model("M", "M2")

        assert _mods(fake, [nid]) == [1_700_000_000]
        (info,) = post_action(fake.url, "notesInfo", {"notes": [nid]})
        assert info["modelName"] == "M2"
        assert info["fields"]["Word"]["value"] == "犬"
        assert post_action(fake.url, "modelNamesAndIds") == {"M2": ids_before["M"]}

    def test_active_profile(self, clocked):
        fake, _clock = clocked
        assert post_action(fake.url, "getActiveProfile") == "User 1"


def _media_note(tmp_path, **media) -> dict:
    note = {"deckName": "TestDeck", "modelName": "C", "fields": {"Word": "犬", "Picture": "", "Audio": ""}}
    for kind, entries in media.items():
        note[kind] = entries
    return note


@pytest.fixture(params=["current", "legacy"])
def media_fake(request):
    from tests.e2e.fake_ankiconnect import FakeAnkiConnect

    with FakeAnkiConnect(media_mode=request.param) as fake:
        post_action(fake.url, "createDeck", {"deck": "TestDeck"})
        post_action(fake.url, "createModel", {"modelName": "C", "inOrderFields": ["Word", "Picture", "Audio"]})
        yield fake


class TestNoteMedia:
    def test_entries_store_the_file_and_append_refs_audio_first(self, media_fake, tmp_path):
        (tmp_path / "p.jpg").write_bytes(b"pic")
        (tmp_path / "a.mp3").write_bytes(b"snd")
        note = _media_note(
            tmp_path,
            picture=[{"path": str(tmp_path / "p.jpg"), "filename": "p.jpg", "fields": ["Picture", "Audio"]}],
            audio=[{"path": str(tmp_path / "a.mp3"), "filename": "a.mp3", "fields": ["Audio"]}],
        )
        (nid,) = post_action(media_fake.url, "addNotes", {"notes": [note]})

        fields = media_fake.notes()[0]
        assert fields["Picture"] == '<img src="p.jpg">'
        assert fields["Audio"] == '[sound:a.mp3]<img src="p.jpg">'
        assert media_fake._media == {"a.mp3": "c25k", "p.jpg": "cGlj"}
        assert isinstance(nid, int)

    def test_names_are_escaped_only_by_the_current_add_on(self, media_fake, tmp_path):
        (tmp_path / "a&b.mp3").write_bytes(b"snd")
        note = _media_note(
            tmp_path, audio={"path": str(tmp_path / "a&b.mp3"), "filename": "a&b.mp3", "fields": ["Audio"]}
        )
        post_action(media_fake.url, "addNote", {"note": note})
        expected = "[sound:a&amp;b.mp3]" if media_fake.media_mode == "current" else "[sound:a&b.mp3]"
        assert media_fake.notes()[0]["Audio"] == expected

    def test_an_entry_without_fields_is_stored_only_by_the_current_add_on(self, media_fake, tmp_path):
        (tmp_path / "p.jpg").write_bytes(b"pic")
        note = _media_note(tmp_path, picture=[{"path": str(tmp_path / "p.jpg"), "filename": "p.jpg", "fields": []}])
        post_action(media_fake.url, "addNotes", {"notes": [note]})
        assert media_fake.notes()[0]["Picture"] == ""
        assert ("p.jpg" in media_fake._media) is (media_fake.media_mode == "current")

    def test_an_unreadable_path_puts_the_error_into_the_field(self, media_fake, tmp_path):
        missing = tmp_path / "gone.jpg"
        note = _media_note(tmp_path, picture=[{"path": str(missing), "filename": "gone.jpg", "fields": ["Picture"]}])
        post_action(media_fake.url, "addNotes", {"notes": [note]})
        assert "gone.jpg" in media_fake.notes()[0]["Picture"]
        assert "gone.jpg" not in media_fake._media

    def test_add_note_refuses_a_duplicate_with_ankis_message(self, media_fake, tmp_path):
        post_action(media_fake.url, "addNote", {"note": _media_note(tmp_path)})
        with pytest.raises(AnkiConnectionError, match=_DUPLICATE_ERROR_SUBSTRING):
            post_action(media_fake.url, "addNote", {"note": _media_note(tmp_path)})
