"""Persian verb tables over the REAL hazm pack: what subtitle Persian actually writes.

The fixture tests (``test_fa_conjugation.py``, ``test_fa_tokenizer.py``) prove the
tables are built right; only the full ``words.dat`` can prove the new tiers do
not steal a noun, because tier 1 (a tagged row) and the colloquial word map are
what stand between a noun and the verb tables. Every surface below is from the
top of fa_50k (hermitdave/FrequencyWords, OpenSubtitles 2018), spelled as the
list spells it (Arabic yeh and all), so ``fa_normalize`` runs first as it does
in a real parse.

The pack is hard-required (``tests/_pack_seeds.py``); the lexicon is
module-scoped because building it costs ~4 s and ``tests/conftest.py`` clears
the tagger cache per test.
"""

from __future__ import annotations

import pytest

from anki_miner.languages import tagger_provider
from anki_miner.languages.fa import script as fa_script
from anki_miner.languages.fa import tokenizer as fa_tokenizer
from anki_miner.languages.fa._hazm import data, lexicon
from anki_miner.languages.fa.availability import FA_DATA_COMPONENT
from anki_miner.languages.fa.script import ZWNJ
from anki_miner.services.frequency.lemmatize import build_frequency_lemmatizer
from anki_miner.services.tagger import LockedTagger
from tests._pack_seeds import seeded_component

#: (surface as fa_50k spells it, infinitive): colloquial -e/-an/-in presents
#: that came back "unknown" (or as a noun, via the stemmer) before, and the
#: colloquial.tsv words whose formal spelling only the verb table knows.
COLLOQUIAL_PRESENTS = (
    ("باشه", "بودن"),
    ("داره", "داشتن"),
    ("ميشه", "شدن"),
    ("بده", "دادن"),
    ("بشه", "شدن"),
    ("نداره", "داشتن"),
    ("ميکنه", "کردن"),
    ("دارن", "داشتن"),
    ("کنن", "کردن"),
    ("ميده", "دادن"),
    ("ميتونه", "توانستن"),
    ("ميگه", "گفتن"),
    ("ميره", "رفتن"),
    ("بمونه", "ماندن"),
    ("مياد", "آمدن"),
    ("دارين", "داشتن"),
    ("کنين", "کردن"),
)

#: (surface, the word it must stay): colloquial nouns the -e/-an/-in forms of
#: xundan, neshandan, javidan, danestan and dadan would otherwise swallow.
COLLOQUIAL_NOUNS = (
    ("خونه", "خانه"),
    ("نشون", "نشان"),
    ("جون", "جان"),
    ("دونه", "دانه"),
    ("نشونه", "نشانه"),
    ("دهن", "دهان"),
)


@pytest.fixture(scope="module")
def real_lexicon():
    pack_root = seeded_component("fa", FA_DATA_COMPONENT, "words.dat").parent
    return lexicon.build(data.load(pack_root))


@pytest.fixture
def armed(real_lexicon, monkeypatch):
    # FA_SEPARATE_MI_HOOK is module-level mutable state: set it explicitly so a
    # lexicon another test file built cannot make these pass for the wrong reason.
    monkeypatch.setattr(fa_script, "FA_SEPARATE_MI_HOOK", real_lexicon.is_known_verb_form)
    return real_lexicon


def _one(surface: str, lexicon_: lexicon.PersianLexicon):
    tokens = [
        token
        for token in fa_tokenizer.to_duck_tokens(fa_script.fa_normalize(surface), lexicon_)
        if token.feature.pos1 != "PUNCT"
    ]
    assert len(tokens) == 1, [token.surface for token in tokens]
    return tokens[0]


@pytest.mark.parametrize(("surface", "infinitive"), COLLOQUIAL_PRESENTS)
def test_a_colloquial_present_resolves_to_its_infinitive(surface, infinitive, armed):
    token = _one(surface, armed)
    assert token.feature.pos1 == "V"
    assert token.feature.lemma == infinitive
    assert token.feature.surface_formal


@pytest.mark.parametrize(("surface", "word"), COLLOQUIAL_NOUNS)
def test_a_colloquial_noun_stays_a_noun(surface, word, armed):
    token = _one(surface, armed)
    assert token.feature.pos1 != "V"
    assert token.feature.lemma == word


@pytest.mark.parametrize(("surface", "verb"), [("شون", "شدن"), ("بشين", "شدن"), ("خره", "خریدن")])
def test_a_word_another_reading_owns_is_not_the_verb(surface, verb, armed):
    # shun is "their"; beshin is "sit!" far more often than "that you become";
    # xare is "the donkey".
    assert _one(surface, armed).feature.lemma != verb


@pytest.mark.parametrize(
    "surface",
    ["برميگردم", "برميگرديم", "برمیگردی", f"برمی{ZWNJ}گردم", f"برنمی{ZWNJ}گردم", f"برمی{ZWNJ}گشتم"],
)
def test_a_preverb_present_or_past_progressive_is_bargashtan(surface, armed):
    token = _one(surface, armed)
    assert token.feature.pos1 == "V"
    assert token.feature.lemma == "برگشتن"


@pytest.mark.parametrize(
    ("surface", "infinitive"),
    [(f"می{ZWNJ}خرم", "خریدن"), (f"می{ZWNJ}پرسد", "پرسیدن"), (f"می{ZWNJ}کشند", "کشیدن"), ("باشیم", "بودن")],
)
def test_a_formal_present_is_standard_persian_not_colloquial(surface, infinitive, armed):
    token = _one(surface, armed)
    assert token.feature.lemma == infinitive
    assert token.feature.pos2 != "informal"
    assert "Register=Informal" not in token.morph


@pytest.mark.parametrize(
    ("infinitive", "stem"),
    [("نوشتن", "نویس"), ("فروختن", "فروش"), ("بودن", "باش"), ("کشتن", "کش"), ("رفتن", "رو")],
)
def test_the_present_stem_field_shows_the_live_stem(infinitive, stem, real_lexicon):
    assert real_lexicon.present_stem(infinitive) == stem


#: A formal form that is spelt like another verb's informal stem plus -ad, -id or
#: -and, an ending speech replaces (mi-xan, not mi-xand, for "they want").
FORMAL_OVER_INFORMAL = (
    ("خواند", "خواندن"),
    ("نخواند", "خواندن"),
    ("بخواند", "خواندن"),
    (f"می{ZWNJ}خواند", "خواندن"),
    ("ميخواند", "خواندن"),
    (f"نمی{ZWNJ}خواند", "خواندن"),
    ("نديد", "دیدن"),
    ("بروند", "رفتن"),
    ("نشوند", "شدن"),
    (f"می{ZWNJ}دوند", "دویدن"),
    ("بارد", "باریدن"),
    ("ميرد", "مردن"),
)


@pytest.mark.parametrize(("surface", "infinitive"), FORMAL_OVER_INFORMAL)
def test_a_formal_form_is_not_another_verbs_informal_present(surface, infinitive, armed):
    token = _one(surface, armed)
    assert token.feature.pos1 == "V"
    assert token.feature.lemma == infinitive
    assert token.feature.surface_formal == ""


@pytest.mark.parametrize("noun", ["درس", "آواز"])
def test_a_reading_compound_merges_over_mikhanad(noun, armed):
    line = f"{noun} می{ZWNJ}خواند"
    (token,) = fa_tokenizer.to_duck_tokens(line, armed)
    assert token.surface == line
    assert token.feature.lemma == f"{noun} خواندن"


@pytest.mark.parametrize(
    ("surface", "infinitive"),
    # The -id presents people do write: "you go", "you give", "put it", and "they go".
    [("ميريد", "رفتن"), ("ميديد", "دادن"), ("بزاريد", "گزاردن"), ("ميرند", "رفتن"), ("ميرم", "رفتن")],
)
def test_a_live_colloquial_present_keeps_its_verb(surface, infinitive, armed):
    assert _one(surface, armed).feature.lemma == infinitive


def test_a_frequency_list_files_a_mi_form_under_its_infinitive(armed, monkeypatch):
    """fa_50k writes no ZWNJ and mostly the Arabic yeh; the parser normalises both before it tags."""
    monkeypatch.setitem(tagger_provider._TAGGERS, "fa", LockedTagger(fa_tokenizer.PersianTagger(armed)))

    lemmatize = build_frequency_lemmatizer("fa")

    words = ["ميشناسم", "ميشناسي", "میکنم", "نميفهمم", "ميترسم", "شناختم"]
    assert lemmatize(words) == ["شناختن", "شناختن", "کردن", "فهمیدن", "ترسیدن", "شناختن"]
