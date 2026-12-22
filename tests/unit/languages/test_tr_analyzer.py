"""zeyrek 1.1.0 behind the analyzer (Stage F spike; plan decisions 1-2), through the real engine."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from anki_miner.languages.tr.morphology import TrAnalysis

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def analyzer():
    # Imported here, not at the top: CI's test-asr job collects this file without the tr extra.
    from anki_miner.languages.tr.analyzer import TurkishAnalyzer

    return TurkishAnalyzer()


def test_a_word_parses_the_same_every_time(analyzer):
    """zeyrek 0.1.3: one analysis for gecikecek, then none - advance() mutated the stem's attribute set."""
    first = analyzer.analyse("gecikecek")
    assert first == [TrAnalysis("gecikmek", "VERB")]
    assert analyzer.analyse("gecikecek") == first == analyzer.analyse("gecikecek")


def test_parsing_logs_and_prints_nothing(analyzer, caplog, capfd):
    """zeyrek logs every search path at DEBUG, below the app's root level (WARNING; the ``--api`` child, INFO)."""
    caplog.set_level(logging.INFO)
    analyzer.analyse("kitapları")
    assert not [record for record in caplog.records if record.name.startswith("zeyrek")]
    out, err = capfd.readouterr()
    assert "APPENDING RESULT" not in out + err


@pytest.mark.parametrize(
    ("word", "first"),
    [
        ("kitapları", TrAnalysis("kitap", "NOUN")),
        ("okudu", TrAnalysis("okumak", "VERB")),
        ("bana", TrAnalysis("ben", "PRON", "Pers")),
        ("Sana", TrAnalysis("sen", "PRON", "Pers")),
        ("Kitabın", TrAnalysis("kitap", "NOUN")),
        ("ilacını", TrAnalysis("ilaç", "NOUN")),
        ("kâğıdı", TrAnalysis("kâğıt", "NOUN")),
        ("yıka", TrAnalysis("yıkamak", "VERB", imperative=True)),
        ("biliyorum", TrAnalysis("bilmek", "VERB")),
        ("ederim", TrAnalysis("etmek", "VERB", aorist=True)),
        ("kız", TrAnalysis("kız", "NOUN")),
        ("aman", TrAnalysis("aman", "INTJ")),
        ("mi", TrAnalysis("mi", "PART")),
        ("müdür", TrAnalysis("müdür", "NOUN")),
        ("Ahmet", TrAnalysis("Ahmet", "PROPN", "Prop")),
        ("vb", TrAnalysis("vb", "X", "Abbrv")),
        ("bıçakla", TrAnalysis("bıçak", "NOUN")),
        ("milletvekilleri", TrAnalysis("milletvekili", "NOUN")),
        ("içeri", TrAnalysis("içeri", "ADJ")),  # not the postposition of kapıdan içeri
        ("dışarı", TrAnalysis("dışarı", "ADV")),
        ("lan", TrAnalysis("lan", "INTJ")),  # not la "the note" + possessive: only LAN the abbreviation shares it
        ("uğruna", TrAnalysis("uğur", "NOUN")),  # not uğru "thief"
        ("karşılaştık", TrAnalysis("karşılaşmak", "VERB")),
    ],
)
def test_the_card_front_reading_comes_first(analyzer, word, first):
    assert analyzer.analyse(word)[0] == first


@pytest.mark.parametrize(
    ("word", "lemma"),
    [
        ("konuşmalıyız", "konuşmak"),
        ("olmalısın", "olmak"),
        ("bulmalıyız", "bulmak"),
        ("görmeliyim", "görmek"),
        ("dönmeliyim", "dönmek"),
        ("okumalısın", "okumak"),
        ("olmaksızın", "olmak"),
        ("gitmeliyiz", "gitmek"),
    ],
)
def test_a_suffix_vowel_harmonises_with_the_vowel_before_it_in_the_suffix(analyzer, word, lemma):
    """zeyrek 0.1.3 harmonised the ``I`` of ``mAlI`` with the root, so ``konuş`` + ``mAlI`` gave ``malu``.

    Every rounded-vowel necessitative was unanalysed (``X``, never mined) or a noun (``dönmeliyim`` → ``dönme``).
    """
    assert analyzer.analyse(word)[0] == TrAnalysis(lemma, "VERB")


def test_every_reading_is_listed_once(analyzer):
    assert analyzer.analyse("bana") == [
        TrAnalysis("ben", "PRON", "Pers"),
        TrAnalysis("ban", "NOUN"),
        TrAnalysis("banmak", "VERB"),
        TrAnalysis("Ba", "PROPN", "Prop"),
    ]


def test_a_verb_says_whether_a_reading_is_its_imperative_or_its_aorist(analyzer):
    """The tagger's clause evidence: an aorist participle (``AorPart``) or an optative is neither."""
    assert analyzer.analyse("at") == [
        TrAnalysis("at", "NOUN"),
        TrAnalysis("atmak", "VERB", imperative=True),
        TrAnalysis("At", "PROPN", "Prop"),
    ]
    assert TrAnalysis("beklemek", "VERB", aorist=True) in analyzer.analyse("bekler")
    assert TrAnalysis("kazmak", "VERB") in analyzer.analyse("kaza")


def test_unanalysable_words_come_back_empty_and_fast(analyzer):
    start = time.perf_counter()
    assert analyzer.analyse("evlerimizdekilerinkilerdenmişsinizcesine") == []
    assert analyzer.analyse("lalalalalalalalalalalalala") == []
    assert time.perf_counter() - start < 1.0


_SEED_PROBE = (
    "import hashlib, json, sys\n"
    "from pathlib import Path\n"
    "import zeyrek\n"
    "from anki_miner.languages.tr.analyzer import TurkishAnalyzer\n"
    "analyzer = TurkishAnalyzer()\n"
    "words = Path(zeyrek.__file__).parent.joinpath('resources', 'tr', 'first-10K').read_text('utf-8').split()\n"
    "digest = hashlib.sha256()\n"
    "for word in words:\n"
    "    readings = [[r.lemma, r.pos1, r.pos2] for r in analyzer.analyse(word)]\n"
    "    digest.update((word + json.dumps(readings, ensure_ascii=False)).encode())\n"
    "probes = {w: [[r.lemma, r.pos1, r.pos2] for r in analyzer.analyse(w)] for w in sys.argv[1:]}\n"
    "print(json.dumps({'digest': digest.hexdigest(), 'probes': probes}, ensure_ascii=False, sort_keys=True))\n"
)


def _under_seed(seed: str, words: list[str]) -> dict:
    run = subprocess.run(
        [sys.executable, "-c", _SEED_PROBE, *words],
        env={**os.environ, "PYTHONHASHSEED": seed},
        capture_output=True,
        text=True,
        check=True,
        cwd=ROOT,
    )
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_the_lexicon_does_not_depend_on_the_hash_seed():
    """Three seed dependences, fixed upstream since zeyrek 0.2.0 (plan decision 1).

    zeyrek 0.1.3 under ``PYTHONHASHSEED=2`` loses every ``ad`` reading of adı/adım (the lru_cache'd set), and
    applies a root's ``RootAttribute``s in set-iteration order, so ``reddi`` kept both roots under seed 0 but
    only ``redd`` under seed 2, while ``tıbbı`` and ``zıddı`` lost every reading. The digest covers zeyrek's own
    9,984-word ``first-10K`` list, so the check is the whole lexicon, not the probe words.
    """
    words = ["adı", "adım", "gözlerin", "reddi", "tıbbı", "zıddı"]
    runs = [_under_seed(seed, words) for seed in ("0", "2")]
    assert runs[0]["digest"] == runs[1]["digest"]
    probes = runs[0]["probes"]
    assert ["ad", "NOUN", ""] in probes["adı"]
    assert probes["reddi"][0] == ["ret", "NOUN", ""]
    assert probes["tıbbı"][0] == ["tıp", "NOUN", ""]
    assert probes["zıddı"][0] == ["zıt", "NOUN", ""]


@pytest.mark.parametrize(
    ("word", "first"),
    [
        ("olmadığını", TrAnalysis("olmak", "VERB")),
        ("Bilindiği", TrAnalysis("bilmek", "VERB")),
        ("beklenmedik", TrAnalysis("beklenmedik", "ADJ")),
    ],
)
def test_a_verb_outranks_its_own_inflected_participle_adjective(analyzer, word, first):
    """zeyrek voices adjectives, so ``olmadığını`` also reads as ``olmadık`` + ``ını``, in fewer morphemes."""
    assert analyzer.analyse(word)[0] == first


@pytest.mark.parametrize(
    ("word", "first"),
    [("Mahkemesi'nde", TrAnalysis("mahkeme", "NOUN")), ("Ekim’de", TrAnalysis("ekim", "NOUN"))],
)
def test_an_apostrophe_word_keeps_its_dictionary_readings(analyzer, word, first):
    """zeyrek's search reads no apostrophe, so the word is searched without it."""
    assert analyzer.analyse(word)[0] == first


@pytest.mark.parametrize(
    ("word", "first"),
    [
        ("hâlâ", TrAnalysis("hâlâ", "ADV")),
        ("kârı", TrAnalysis("kâr", "NOUN")),  # not karı "wife"
        ("lâzım", TrAnalysis("lazım", "ADJ")),  # the dictionary's only circumflex Lâzım is a name
    ],
)
def test_a_circumflex_picks_its_own_word_but_never_only_a_name(analyzer, word, first):
    assert analyzer.analyse(word)[0] == first
