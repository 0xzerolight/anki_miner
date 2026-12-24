"""The generated Indonesian tables (plan D6, D7): provenance, shape and the rows the tokenizer and ladder rely on."""

from __future__ import annotations

import inspect

import pytest

from anki_miner.languages.id import colloquial, stopwords
from anki_miner.languages.id.colloquial import ID_COLLOQUIAL, ID_COLLOQUIAL_CORE
from anki_miner.languages.id.stopwords import ID_STOPWORDS


def test_the_stopword_tier_keeps_function_words_and_drops_content_words():
    assert len(ID_STOPWORDS) == 322
    assert all(word == word.casefold() and word.isascii() for word in ID_STOPWORDS)
    # the C.5 function-word core: closed classes, monomorphemic (D6)
    assert {"yang", "dan", "ini", "itu", "pada", "di", "ke", "dari", "saya", "dia", "tidak"} <= ID_STOPWORDS
    assert {"akan", "telah", "sedang", "adalah", "ya", "kan", "sih", "para", "seorang"} <= ID_STOPWORDS
    # stopwords-iso is an information-retrieval list: a word with any noun, verb or adjective
    # sense is content vocabulary and must stay mineable, however common (D6)
    assert not {"waktu", "saat", "membuat", "menjadi", "kembali", "tahu", "baik", "baru"} & ID_STOPWORDS
    assert not {"benar", "dapat", "sampai", "sesuatu", "sekarang", "mungkin", "dalam"} & ID_STOPWORDS
    assert not {"bapak", "bekerja", "masalah", "bisa", "datang", "sudah", "mau"} & ID_STOPWORDS
    # the colloquial function words, the particle and the standalone clitic are added (C.5)
    assert {"gue", "lo", "nggak", "gak", "udah", "aja", "kayak", "sih", "deh", "kan", "ya", "nya"} <= ID_STOPWORDS


def test_a_form_takes_the_tier_status_of_the_lemma_it_reaches():
    """wty lists ``dilakukan`` only as a form of ``melakukan`` and lacks ``mengira``: the reached lemma decides (D6).

    A form of a content lemma is vocabulary; a form of a function word (``inilah``, ``padanya``) stays in the tier.
    """
    derived = {"dilakukan", "dibuat", "dilihat", "diminta", "diberikan", "mengira", "menanyakan", "jelaskan"}
    assert not (derived | {"menyiapkan", "mengingatkan", "ternyata", "waktunya", "melihatnya"}) & ID_STOPWORDS
    assert {"inilah", "padanya", "kepadanya", "sepertinya", "tapi", "akulah", "tersebut", "terhadap"} <= ID_STOPWORDS
    # the pronouns and articles stopwords-iso lacks join the function-word core
    assert {"kau", "engkau", "dikau", "beliau", "si", "sang"} <= ID_STOPWORDS
    # wty lacks these function words and the ladder's hit is another word (mau, sela, mata), not their base
    assert {"maupun", "selaku", "semata-mata"} <= ID_STOPWORDS


def test_only_the_curated_core_carries_the_stopword_read_through():
    """IndoCollex is crowd-derived: its formal side never makes a word a stopword (D6).

    ``morphology.is_stopword`` reads :data:`ID_COLLOQUIAL_CORE` alone; the counts here are what that
    decision costs and saves. The whole table would add 306 words nobody reviewed.
    """
    assert len(ID_COLLOQUIAL_CORE) == 33
    assert ID_COLLOQUIAL_CORE.items() <= ID_COLLOQUIAL.items()
    # kalo joins with kalau (ID-02); tau liat abis reach content words
    assert len([key for key, formal in ID_COLLOQUIAL_CORE.items() if formal in ID_STOPWORDS]) == 24
    unreviewed = [
        key
        for key, formal in ID_COLLOQUIAL.items()
        if formal in ID_STOPWORDS and key not in ID_STOPWORDS and key not in ID_COLLOQUIAL_CORE
    ]
    assert len(unreviewed) == 306


def test_the_colloquial_table_is_indocollex_under_the_curated_core():
    assert len(ID_COLLOQUIAL) == 1921
    core = {
        "lo": "kamu",
        "nggak": "tidak",
        "gak": "tidak",
        "udah": "sudah",
        "aja": "saja",
        "gimana": "bagaimana",
        "yg": "yang",
        "banget": "sangat",
        "bikin": "membuat",
        "kayak": "seperti",
    }
    assert {key: ID_COLLOQUIAL[key] for key in core} == core
    assert (ID_COLLOQUIAL["beliin"], ID_COLLOQUIAL["ngerti"], ID_COLLOQUIAL["gue"]) == (
        "membelikan",
        "mengerti",
        "saya",
    )
    assert ID_COLLOQUIAL["dirumah"] == "di rumah"  # a formal side may be a phrase
    assert all(key == key.casefold() and key.isascii() and " " not in key for key in ID_COLLOQUIAL)
    with pytest.raises(TypeError):
        ID_COLLOQUIAL["x"] = "y"  # type: ignore[index]


def test_an_english_word_is_not_a_colloquial_spelling():
    """IndoCollex translates English (``it`` -> ``itu``): a code-switched ``I love it`` must miss, not card ``itu``.

    Only English function words go; loans (``bro``, ``app``) and chat abbreviations that stopwords-iso lists as
    country codes (``tp`` -> ``tetapi``, ``org`` -> ``orang``) stay.
    """
    assert not {"it", "is", "me", "by", "in", "of", "if", "at", "up", "us", "things", "wanted"} & ID_COLLOQUIAL.keys()
    assert (ID_COLLOQUIAL["bro"], ID_COLLOQUIAL["app"], ID_COLLOQUIAL["tp"], ID_COLLOQUIAL["org"]) == (
        "mas",
        "aplikasi",
        "tetapi",
        "orang",
    )
    assert ID_COLLOQUIAL["bang"] == ID_COLLOQUIAL_CORE["bang"] == "abang"  # never the backslang ngab


def test_a_standard_word_gets_no_wrong_formal_spelling():
    """IndoCollex rows that are plainly wrong: three standard words given another spelling, one wrong province."""
    assert not {"diubah", "keempat", "pileg"} & ID_COLLOQUIAL.keys()
    assert (ID_COLLOQUIAL["sulteng"], ID_COLLOQUIAL["sultra"]) == ("sulawesi tengah", "sulawesi tenggara")


def test_both_tables_record_their_source_and_notice():
    assert "6109494eb4cfebd75c59bd832848374d02f4e907" in inspect.getdoc(stopwords)
    assert "licenses/stopwords-iso/LICENSE" in inspect.getdoc(stopwords)
    assert "df626e812cd5924794fabf40003368a69f4e953c" in inspect.getdoc(colloquial)
    assert "licenses/indocollex/LICENSE" in inspect.getdoc(colloquial)
