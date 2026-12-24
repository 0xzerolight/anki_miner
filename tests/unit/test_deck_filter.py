"""Tests for the deck filter service (scan/apply, GUI-free)."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from anki_miner.languages.registry import get_profile
from anki_miner.services import deck_filter
from anki_miner.services.deck_filter import (
    DECKFILTER_TAG,
    DeckFilterOptions,
    apply_deck_filter,
    inspect_deck,
    scan_deck_filter,
)
from anki_miner.services.word_filter import WordFilterService
from tests.unit.languages.stub_registry import register_stub_profile

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def _note(note_id, model, fields, tags=()):
    """Build a notesInfo-shaped note dict from {name: value}."""
    return {
        "noteId": note_id,
        "modelName": model,
        "tags": list(tags),
        "fields": {name: {"value": value, "order": i} for i, (name, value) in enumerate(fields.items())},
    }


class FakeAnkiService:
    """Serves canned notes; records queries, deck creation, and raw adds."""

    def __init__(self, notes=None, vocab=None, add_results=None):
        self.notes = notes or {}
        self.vocab = vocab if vocab is not None else set()
        self.queries = []
        self.vocab_queries = []
        self.ensured_decks = []
        self.added_notes = []
        self.invalidated = 0
        self._add_results = add_results

    def find_notes(self, query):
        self.queries.append(query)
        return sorted(self.notes)

    def notes_info(self, note_ids):
        return [self.notes.get(nid, {}) for nid in note_ids]

    def get_vocabulary_excluding_deck(self, deck):
        self.vocab_queries.append(deck)
        return set(self.vocab)

    def ensure_deck(self, deck_name):
        self.ensured_decks.append(deck_name)

    def add_notes_raw(self, notes):
        self.added_notes.append(list(notes))
        return self._add_results.pop(0) if self._add_results is not None else list(range(1000, 1000 + len(notes)))

    def invalidate_existing_vocabulary_cache(self):
        self.invalidated += 1


class FakeKnownWordDB:
    def __init__(self, user=None, known=None, available=True):
        self.user = user or set()
        self.known = known or set()
        self.available = available
        self.sync_calls = 0

    def is_available(self):
        return self.available

    def get_words_by_source(self, source):
        assert source == "user"
        return set(self.user)

    def get_known_words(self):
        return set(self.known)

    def sync_with_anki(self, *args, **kwargs):  # pragma: no cover - must not run
        self.sync_calls += 1
        raise AssertionError("scan must never sync_with_anki")


class FakeFrequencyService:
    """Numeric frequency table keyed on (term, reading-or-None)."""

    def __init__(self, table=None, available=True, numeric=True):
        self.table = table or {}
        self.available = available
        self.numeric = numeric

    def is_available(self):
        return self.available

    def has_numeric_source(self):
        return self.numeric

    def lookup_all_many(self, pairs):
        return [list(self.table.get(pair, [])) for pair in pairs]


class FakeWordListService:
    def __init__(self, blacklist=None, whitelist=None, available=True):
        self.blacklist = blacklist or set()
        self.whitelist = whitelist or set()
        self.available = available

    def is_available(self):
        return self.available

    def is_blacklisted(self, form):
        return form in self.blacklist

    def is_whitelisted(self, form):
        return form in self.whitelist


class FakeWordsetService:
    def __init__(self, excluded=None, available=True):
        self.excluded = excluded or set()
        self.available = available

    def is_available(self):
        return self.available

    def is_excluded(self, form):
        return form in self.excluded


def _services(config, **overrides):
    bundle = SimpleNamespace(
        word_filter=WordFilterService(config),
        frequency_service=None,
        word_list_service=None,
        wordset_service=None,
        known_word_db=None,
        tagger=None,
    )
    for name, value in overrides.items():
        setattr(bundle, name, value)
    return bundle


def _options(**overrides):
    defaults = {"source_deck": "Premade", "target_deck": "Premade (Filtered)"}
    defaults.update(overrides)
    return DeckFilterOptions(**defaults)


def _drops(plan):
    return dict(plan.drops)


# ---------------------------------------------------------------------------
# inspect_deck
# ---------------------------------------------------------------------------


class TestInspectDeck:
    def test_models_ordered_by_note_count_fields_unioned(self, test_config):
        anki = FakeAnkiService(
            notes={
                1: _note(1, "Core", {"Expression": "一", "Meaning": "one"}),
                2: _note(2, "Core", {"Expression": "二", "Meaning": "two"}),
                3: _note(3, "Extra", {"Front": "三", "Back": "three"}),
            }
        )
        inspection = inspect_deck(anki, "Premade")

        assert inspection.note_count == 3
        assert inspection.models == ("Core", "Extra")
        assert inspection.field_names == ("Expression", "Meaning", "Front", "Back")
        assert inspection.first_field_by_model == {"Core": "Expression", "Extra": "Front"}
        assert anki.queries == ['deck:"Premade"']

    def test_deck_name_escaped_in_query(self, test_config):
        anki = FakeAnkiService()
        inspect_deck(anki, 'Core_2k "v3"')
        assert anki.queries == ['deck:"Core\\_2k \\"v3\\""']

    def test_empty_deck(self, test_config):
        inspection = inspect_deck(FakeAnkiService(), "Premade")
        assert inspection.note_count == 0
        assert inspection.models == ()
        assert inspection.field_names == ()
        assert inspection.samples == ()

    def test_inspect_keeps_plain_field_samples_in_deck_order(self, test_config):
        anki = FakeAnkiService(
            notes={
                1: _note(1, "subs2srs", {"Expression": "猫だ", "Audio": "[sound:a.mp3]"}),
                2: _note(2, "subs2srs", {"Expression": "犬だ", "Audio": ""}),
                3: _note(3, "subs2srs", {"Expression": "鳥だ", "Audio": "[sound:c.mp3]"}),
            }
        )
        inspection = inspect_deck(anki, "Premade")
        assert inspection.samples[0] == {"Expression": "猫だ", "Audio": "[sound:a.mp3]"}
        assert [s["Expression"] for s in inspection.samples] == ["猫だ", "犬だ", "鳥だ"]

    def test_a_large_deck_reads_a_sample_and_still_counts_every_model(self, test_config, monkeypatch):
        """Same answer as reading every note, from a few notes and one search per model."""
        monkeypatch.setattr(deck_filter, "_NOTES_CHUNK", 4)
        # Core leads the deck, Late outnumbers it, Tie appears after Core with as many notes.
        order = ["Core"] * 5 + ["Late"] * 9 + ["Tie_1"] * 5 + ["Rare"]
        notes = {i: _note(i, model, {f"{model} front": str(i), "Back": "x"}) for i, model in enumerate(order, start=1)}

        class SearchingAnki(FakeAnkiService):
            read: list[int] = []

            def find_notes(self, query):
                found = super().find_notes(query)
                if " note:" in query:
                    name = query.split(' note:"')[1][:-1].replace("\\_", "_")
                    found = [nid for nid in found if self.notes[nid]["modelName"] == name]
                return found

            def notes_info(self, note_ids):
                self.read += note_ids
                return super().notes_info(note_ids)

        anki = SearchingAnki(notes=notes)
        inspection = inspect_deck(anki, "Premade")

        assert inspection.note_count == 20
        assert inspection.models == ("Late", "Core", "Tie_1", "Rare")
        assert inspection.field_names == ("Late front", "Back", "Core front", "Tie_1 front", "Rare front")
        assert inspection.first_field_by_model["Tie_1"] == "Tie_1 front"
        assert [s.get("Core front") for s in inspection.samples[:4]] == ["1", "2", "3", "4"]
        assert anki.read == [1, 2, 3, 4, 6, 7, 8, 9, 15, 16, 17, 18, 20]
        assert anki.queries == [
            'deck:"Premade"',
            'deck:"Premade" note:"Core"',
            'deck:"Premade" note:"Late"',
            'deck:"Premade" note:"Tie\\_1"',
        ]


# ---------------------------------------------------------------------------
# scan_deck_filter
# ---------------------------------------------------------------------------


class TestScanBasics:
    def test_keeps_unknown_japanese_notes(self, test_config):
        anki = FakeAnkiService(
            notes={
                1: _note(1, "Core", {"Expression": "頷く", "Meaning": "nod"}, tags=("core",)),
                2: _note(2, "Core", {"Expression": "食べる", "Meaning": "eat"}),
            }
        )
        plan = scan_deck_filter(anki, test_config, _services(test_config), _options())

        assert plan.scanned == 2
        assert [kept.expression for kept in plan.kept] == ["頷く", "食べる"]
        assert plan.kept[0].note_id == 1
        assert plan.kept[0].model_name == "Core"
        assert plan.kept[0].tags == ("core",)
        assert plan.kept[0].fields == {"Expression": "頷く", "Meaning": "nod"}
        assert plan.drops == ()
        assert plan.config_version == test_config.config_version

    def test_first_field_is_default_expression(self, test_config):
        anki = FakeAnkiService(notes={1: _note(1, "Core", {"Front": "走る", "Back": "run"})})
        plan = scan_deck_filter(anki, test_config, _services(test_config), _options())
        assert [kept.expression for kept in plan.kept] == ["走る"]

    def test_picked_field_missing_falls_back_to_first_field(self, test_config):
        anki = FakeAnkiService(
            notes={
                1: _note(1, "Core", {"Expression": "走る", "Meaning": "run"}),
                2: _note(2, "Extra", {"Front": "歩く", "Back": "walk"}),
            }
        )
        plan = scan_deck_filter(anki, test_config, _services(test_config), _options(expression_field="Expression"))
        assert sorted(kept.expression for kept in plan.kept) == ["歩く", "走る"]

    def test_html_wrapped_expression_normalized(self, test_config):
        anki = FakeAnkiService(notes={1: _note(1, "Core", {"Expression": "<b>頷く</b>", "Meaning": ""})})
        plan = scan_deck_filter(anki, test_config, _services(test_config), _options())
        assert [kept.expression for kept in plan.kept] == ["頷く"]

    def test_reading_field_used_when_picked(self, test_config):
        anki = FakeAnkiService(notes={1: _note(1, "Core", {"Expression": "頷く", "Reading": "ウナズク"})})
        plan = scan_deck_filter(anki, test_config, _services(test_config), _options(reading_field="Reading"))
        assert plan.kept[0].reading == "うなずく"


class TestScanDrops:
    def test_empty_and_non_japanese_and_duplicates(self, test_config):
        anki = FakeAnkiService(
            notes={
                1: _note(1, "Core", {"Expression": "", "Meaning": "x"}),
                2: _note(2, "Core", {"Expression": "hello", "Meaning": "x"}),
                3: _note(3, "Core", {"Expression": "頷く", "Meaning": "x"}),
                4: _note(4, "Core", {"Expression": "頷く", "Meaning": "dup"}),
            }
        )
        plan = scan_deck_filter(anki, test_config, _services(test_config), _options())

        assert [kept.expression for kept in plan.kept] == ["頷く"]
        assert _drops(plan) == {"no_expression": 1, "not_japanese": 1, "duplicate_in_source": 1}
        assert plan.kept[0].note_id == 3  # first occurrence wins

    def test_known_words_dropped_via_deck_excluding_vocab(self, test_config):
        anki = FakeAnkiService(
            notes={
                1: _note(1, "Core", {"Expression": "頷く"}),
                2: _note(2, "Core", {"Expression": "食べる"}),
            },
            vocab={"食べる"},
        )
        plan = scan_deck_filter(anki, test_config, _services(test_config), _options())

        assert [kept.expression for kept in plan.kept] == ["頷く"]
        assert _drops(plan) == {"known": 1}
        assert anki.vocab_queries == ["Premade"]

    def test_user_ignore_list_always_applied(self, test_config):
        db = FakeKnownWordDB(user={"頷く"})
        anki = FakeAnkiService(notes={1: _note(1, "Core", {"Expression": "頷く"})})
        config = replace(test_config, use_known_words_db=False)
        plan = scan_deck_filter(anki, config, _services(config, known_word_db=db), _options())

        assert plan.kept == ()
        assert _drops(plan) == {"known": 1}
        assert db.sync_calls == 0

    def test_db_cache_applied_only_when_enabled(self, test_config):
        db = FakeKnownWordDB(known={"頷く"})
        anki = FakeAnkiService(notes={1: _note(1, "Core", {"Expression": "頷く"})})

        config_off = replace(test_config, use_known_words_db=False)
        plan_off = scan_deck_filter(anki, config_off, _services(config_off, known_word_db=db), _options())
        assert [kept.expression for kept in plan_off.kept] == ["頷く"]

        config_on = replace(test_config, use_known_words_db=True)
        plan_on = scan_deck_filter(anki, config_on, _services(config_on, known_word_db=db), _options())
        assert plan_on.kept == ()
        assert db.sync_calls == 0

    def test_blacklist_and_wordset_and_script(self, test_config):
        anki = FakeAnkiService(
            notes={
                1: _note(1, "Core", {"Expression": "頷く"}),
                2: _note(2, "Core", {"Expression": "田中"}),
                3: _note(3, "Core", {"Expression": "コーヒー"}),
                4: _note(4, "Core", {"Expression": "食べる"}),
            }
        )
        config = replace(test_config, exclude_katakana_only_words=True)
        services = _services(
            config,
            word_list_service=FakeWordListService(blacklist={"食べる"}),
            wordset_service=FakeWordsetService(excluded={"田中"}),
        )
        plan = scan_deck_filter(anki, config, services, _options())

        assert [kept.expression for kept in plan.kept] == ["頷く"]
        assert _drops(plan) == {"blacklist": 1, "script_type": 1, "name_wordset": 1}


class TestScanFoldAndNormalize:
    """The scan keys each note the way the mining path keys a parsed card front."""

    def test_in_source_duplicate_uses_known_fold(self, test_config):
        """L3-006: the in-source duplicate gate judges identity on the known gate's fold."""
        config = replace(test_config, language="de")
        profile = get_profile("de")
        word_filter = WordFilterService(
            config, mined_form=profile.mined_form, script=profile.script, dedup_fold=profile.dedup_fold
        )
        notes = {
            1: _note(1, "Basic", {"Expression": "essen"}),
            2: _note(2, "Basic", {"Expression": "das Essen"}),
        }
        # Control: the known gate treats the pair as one word.
        known_twin = scan_deck_filter(
            FakeAnkiService(notes={2: notes[2]}, vocab={profile.dedup_fold("essen")}),
            config,
            _services(config, word_filter=word_filter),
            _options(),
        )
        assert _drops(known_twin) == {"known": 1}

        plan = scan_deck_filter(
            FakeAnkiService(notes=notes), config, _services(config, word_filter=word_filter), _options()
        )

        assert [kept.expression for kept in plan.kept] == ["essen"]
        assert _drops(plan) == {"duplicate_in_source": 1}

    def test_list_probe_is_normalized_like_the_list_entries(self, test_config, tmp_path):
        """G1: entries are normalized at load (F3), so the deck's own spelling must be too."""
        from anki_miner.services.word_list_service import WordListService

        profile = get_profile("ja")
        blacklist = tmp_path / "blacklist.txt"
        blacklist.write_text("叱る\n", encoding="utf-8")
        lists = WordListService(blacklist_path=blacklist, dedup_fold=profile.dedup_fold, normalize=profile.normalize)
        lists.load()
        anki = FakeAnkiService(
            notes={1: _note(1, "Core", {"Expression": "𠮟る"}), 2: _note(2, "Core", {"Expression": "頷く"})}
        )

        plan = scan_deck_filter(anki, test_config, _services(test_config, word_list_service=lists), _options())

        assert [kept.expression for kept in plan.kept] == ["頷く"]
        assert _drops(plan) == {"blacklist": 1}


class TestScanFrequency:
    def test_band_drops_and_unranked_counted_separately(self, test_config):
        anki = FakeAnkiService(
            notes={
                1: _note(1, "Core", {"Expression": "頷く", "Reading": "うなずく"}),
                2: _note(2, "Core", {"Expression": "食べる", "Reading": "たべる"}),
                3: _note(3, "Core", {"Expression": "彷徨う", "Reading": "さまよう"}),
            }
        )
        config = replace(test_config, max_frequency_rank=5000, frequency_keep_unranked=False)
        freq = FakeFrequencyService(
            table={
                ("頷く", "うなずく"): [("jpdb", 3000, None)],
                ("食べる", "たべる"): [("jpdb", 90000, None)],
            }
        )
        plan = scan_deck_filter(
            anki,
            config,
            _services(config, frequency_service=freq),
            _options(reading_field="Reading"),
        )

        assert [kept.expression for kept in plan.kept] == ["頷く"]
        assert plan.kept[0].frequency_rank == 3000
        assert _drops(plan) == {"frequency_band": 1, "unranked": 1}

    def test_band_inert_without_numeric_source(self, test_config):
        anki = FakeAnkiService(notes={1: _note(1, "Core", {"Expression": "彷徨う"})})
        config = replace(test_config, max_frequency_rank=5000, frequency_keep_unranked=False)
        freq = FakeFrequencyService(numeric=False)
        plan = scan_deck_filter(anki, config, _services(config, frequency_service=freq), _options())

        assert [kept.expression for kept in plan.kept] == ["彷徨う"]
        assert plan.drops == ()

    def test_whitelist_bypasses_band_and_marks_forced(self, test_config):
        anki = FakeAnkiService(
            notes={
                1: _note(1, "Core", {"Expression": "彷徨う"}),
                2: _note(2, "Core", {"Expression": "頷く"}),
            }
        )
        config = replace(
            test_config,
            use_whitelist=True,
            max_frequency_rank=5000,
            frequency_keep_unranked=False,
        )
        services = _services(
            config,
            word_list_service=FakeWordListService(whitelist={"彷徨う"}),
            frequency_service=FakeFrequencyService(),
        )
        plan = scan_deck_filter(anki, config, services, _options())

        assert [(kept.expression, kept.forced) for kept in plan.kept] == [("彷徨う", True)]
        assert plan.forced_count == 1
        assert _drops(plan) == {"unranked": 1}

    def test_kana_spelling_of_a_listed_kanji_word_is_still_kana_filtered(self, test_config):
        """丁度 on the list matches ちょうど only through the lemma, so the
        script filter still drops it, as on the mining path."""
        anki = FakeAnkiService(notes={1: _note(1, "Core", {"Expression": "ちょうど"})})
        config = replace(test_config, use_whitelist=True, exclude_hiragana_only_words=True)

        def tagger(text):
            return [SimpleNamespace(surface=text, feature=SimpleNamespace(kana="チョウド", lemma="丁度"))]

        services = _services(config, word_list_service=FakeWordListService(whitelist={"丁度"}), tagger=tagger)
        plan = scan_deck_filter(anki, config, services, _options())

        assert plan.kept == ()
        assert _drops(plan) == {"script_type": 1}


class _Tok:
    """A LanguageToken-shaped duck: no kana, lemma = surface."""

    def __init__(self, surface, kana=""):
        self.surface = surface
        self.feature = SimpleNamespace(kana=kana, lemma=surface)


class _Pinyin:
    """A zh-shaped ReadingSupport with no ``reconcile`` and no pypinyin."""

    def word_reading(self, token):
        return {"银行": "yín háng", "行": "xíng"}[token.surface]


def _one_token_tagger(text):
    return [_Tok(text)]


class TestScanReadingSupport:
    """The front's reading comes from the mining language's ReadingSupport, as mining reads it."""

    def test_a_profile_reading_support_reads_the_front_like_mining(self, test_config, monkeypatch):
        register_stub_profile(monkeypatch, "zh", reading=_Pinyin())
        config = replace(test_config, language="zh")
        anki = FakeAnkiService(notes={1: _note(1, "Core", {"Expression": "银行"})})
        plan = scan_deck_filter(anki, config, _services(config, tagger=_one_token_tagger), _options())
        assert plan.kept[0].reading == "yín háng"

    def test_the_frequency_rank_is_keyed_on_the_profile_reading(self, test_config, monkeypatch):
        register_stub_profile(monkeypatch, "zh", reading=_Pinyin())
        config = replace(test_config, language="zh")
        anki = FakeAnkiService(notes={1: _note(1, "Core", {"Expression": "行"})})
        freq = FakeFrequencyService(table={("行", "xíng"): [("SUBTLEX", 120, None)]})
        services = _services(config, tagger=_one_token_tagger, frequency_service=freq)
        plan = scan_deck_filter(anki, config, services, _options())
        assert plan.kept[0].frequency_rank == 120

    def test_a_language_without_reading_support_writes_no_reading(self, test_config):
        config = replace(test_config, language="es")
        assert get_profile("es").reading is None
        anki = FakeAnkiService(notes={1: _note(1, "Core", {"Expression": "casa"})})
        plan = scan_deck_filter(anki, config, _services(config, tagger=_one_token_tagger), _options())
        assert [kept.expression for kept in plan.kept] == ["casa"]
        assert plan.kept[0].reading == ""


class TestScanCancel:
    def test_cancel_before_first_chunk_examines_nothing(self, test_config):
        anki = FakeAnkiService(notes={1: _note(1, "Core", {"Expression": "頷く"})})
        plan = scan_deck_filter(anki, test_config, _services(test_config), _options(), is_cancelled=lambda: True)
        assert plan.scanned == 0
        assert plan.kept == ()


# ---------------------------------------------------------------------------
# apply_deck_filter
# ---------------------------------------------------------------------------


def _plan_with(anki, config, notes):
    return scan_deck_filter(anki, config, _services(config), _options())


class TestApply:
    def test_copies_kept_notes_with_tag_and_options(self, test_config):
        anki = FakeAnkiService(notes={1: _note(1, "Core", {"Expression": "頷く", "Meaning": "nod"}, tags=("core",))})
        plan = _plan_with(anki, test_config, anki.notes)
        result = apply_deck_filter(anki, plan)

        assert anki.ensured_decks == ["Premade (Filtered)"]
        assert result.created == 1
        assert result.not_created == 0
        (batch,) = anki.added_notes
        (note,) = batch
        assert note == {
            "deckName": "Premade (Filtered)",
            "modelName": "Core",
            "fields": {"Expression": "頷く", "Meaning": "nod"},
            "tags": ["core", DECKFILTER_TAG],
            "options": {"allowDuplicate": True, "duplicateScope": "deck"},
        }
        assert anki.invalidated == 1

    def test_null_slots_counted_not_created(self, test_config):
        anki = FakeAnkiService(
            notes={
                1: _note(1, "Core", {"Expression": "頷く"}),
                2: _note(2, "Core", {"Expression": "食べる"}),
            },
            add_results=[[101, None]],
        )
        plan = _plan_with(anki, test_config, anki.notes)
        result = apply_deck_filter(anki, plan)

        assert result.created == 1
        assert result.not_created == 1

    def test_cancel_before_first_chunk_copies_nothing(self, test_config):
        anki = FakeAnkiService(notes={1: _note(1, "Core", {"Expression": "頷く"})})
        plan = _plan_with(anki, test_config, anki.notes)
        result = apply_deck_filter(anki, plan, is_cancelled=lambda: True)

        assert result.created == 0
        assert anki.added_notes == []
        assert anki.ensured_decks == ["Premade (Filtered)"]
        assert anki.invalidated == 1

    def test_invalidates_cache_even_when_add_raises(self, test_config):
        anki = FakeAnkiService(notes={1: _note(1, "Core", {"Expression": "頷く"})})
        plan = _plan_with(anki, test_config, anki.notes)
        anki.add_notes_raw = lambda notes: (_ for _ in ()).throw(RuntimeError("boom"))

        with pytest.raises(RuntimeError):
            apply_deck_filter(anki, plan)

        assert anki.invalidated == 1

    def test_a_failed_chunk_leaves_the_caller_the_copied_count(self, test_config, monkeypatch):
        monkeypatch.setattr(deck_filter, "_ADD_CHUNK", 1)
        anki = FakeAnkiService(
            notes={
                1: _note(1, "Core", {"Expression": "頷く"}),
                2: _note(2, "Core", {"Expression": "走る"}),
            }
        )
        plan = _plan_with(anki, test_config, anki.notes)
        answers = iter([[101]])
        anki.add_notes_raw = lambda notes: next(answers)
        copied: list[int] = []

        with pytest.raises(StopIteration):
            apply_deck_filter(anki, plan, on_copied=copied.append)

        assert copied == [1]

    def test_empty_plan_creates_deck_only(self, test_config):
        anki = FakeAnkiService()
        plan = _plan_with(anki, test_config, {})
        result = apply_deck_filter(anki, plan)

        assert result.created == 0
        assert anki.added_notes == []
        assert anki.ensured_decks == ["Premade (Filtered)"]
