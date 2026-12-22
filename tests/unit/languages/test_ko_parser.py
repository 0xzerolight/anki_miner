"""ko tokenizer: duck-token shape, tag normalisation, provider wiring."""

import inspect
import threading

import pytest

from anki_miner.config import AnkiMinerConfig
from anki_miner.languages import tagger_provider
from anki_miner.languages.ko import tokenizer as ko_tokenizer
from anki_miner.languages.registry import get_profile
from anki_miner.languages.switching import switch_language
from anki_miner.languages.token import LanguageToken
from anki_miner.models.reading import ReadingUnit
from anki_miner.services.morphology import iter_token_spans
from anki_miner.services.tagger import LockedTagger


class _FakeKiwiToken:
    def __init__(self, form, tag, lemma="", start=0, end=0):
        self.form = form
        self.tag = tag
        self.lemma = lemma
        self.start = start
        self.end = end


class _FakeKiwi:
    builds: list[int] = []

    def __init__(self):
        _FakeKiwi.builds.append(1)

    def tokenize(self, text, **kwargs):
        assert kwargs["z_coda"] is True
        return [_FakeKiwiToken(text, "NNG", "", 0, len(text))]


def test_base_tag_strips_the_regularity_suffix():
    assert ko_tokenizer.base_tag("VV-I") == "VV"
    assert ko_tokenizer.base_tag("VA-R") == "VA"
    assert ko_tokenizer.base_tag("NNG") == "NNG"


def test_coarse_tag_is_the_two_letter_sejong_class():
    assert ko_tokenizer.coarse_tag("NNG") == "NN"
    assert ko_tokenizer.coarse_tag("NNB") == "NN"
    assert ko_tokenizer.coarse_tag("VV-I") == "VV"
    assert ko_tokenizer.coarse_tag("") == ""


def test_duck_tokens_expose_the_fugashi_attribute_surface():
    text = "학생이 먹었다"
    tokens = ko_tokenizer.to_duck_tokens(
        [
            _FakeKiwiToken("학생", "NNG", "", 0, 2),
            _FakeKiwiToken("먹", "VV-I", "먹다", 4, 5),
        ],
        text,
    )
    noun, verb = tokens
    assert isinstance(noun, LanguageToken)
    assert noun.surface == "학생"
    assert noun.feature.pos1 == "NN"  # coarse class
    assert noun.feature.pos2 == "NNG"  # full base tag, the subtype gate's field
    assert noun.feature.lemma == "학생"  # no kiwi lemma -> the form
    assert noun.feature.kana == ""
    assert verb.feature.pos1 == "VV"  # base tag, not VV-I
    assert verb.feature.pos2 == ""  # full tag equals the coarse class
    assert verb.feature.lemma == "먹다"


def test_z_coda_tokens_never_reach_the_duck_stream():
    text = "먹었어욥"
    tokens = ko_tokenizer.to_duck_tokens(
        [
            _FakeKiwiToken("먹", "VV-I", "먹다", 0, 1),
            _FakeKiwiToken("었", "EP", "", 1, 2),
            _FakeKiwiToken("어요", "EF", "", 2, 4),
            _FakeKiwiToken("ᆸ", "Z_CODA", "", 3, 4),
        ],
        text,
    )
    assert [t.feature.pos1 for t in tokens] == ["VV", "EP", "EF"]


def test_surface_is_the_verbatim_source_slice_so_spans_are_findable():
    text = "걸어 갔다"
    # kiwi restores the irregular stem (걷), which does not occur in the line.
    tokens = ko_tokenizer.to_duck_tokens([_FakeKiwiToken("걷", "VV-I", "걷다", 0, 1)], text)
    assert tokens[0].surface == "걸"
    assert tokens[0].surface in text


def test_build_tagger_wraps_one_kiwi_in_the_shared_parse_lock(monkeypatch):
    _FakeKiwi.builds = []
    monkeypatch.setattr(ko_tokenizer, "_create_kiwi", lambda: (_FakeKiwi(), None))
    tagger = ko_tokenizer.build_tagger()
    assert isinstance(tagger, LockedTagger)
    results: list[list[LanguageToken]] = []
    threads = [threading.Thread(target=lambda: results.append(tagger("학생"))) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(_FakeKiwi.builds) == 1
    assert all(r[0].surface == "학생" for r in results)


def test_tagger_provider_resolves_ko_through_the_generic_module_branch(monkeypatch):
    """2A.4's importlib branch finds ko/tokenizer.py::build_tagger and CACHES it."""
    _FakeKiwi.builds = []
    monkeypatch.setattr(tagger_provider, "_TAGGERS", {})
    monkeypatch.setattr(ko_tokenizer, "_create_kiwi", lambda: (_FakeKiwi(), None))
    first = tagger_provider.get_tagger("ko")
    assert isinstance(first, LockedTagger)
    assert tagger_provider.get_tagger("ko") is first
    assert tagger_provider._TAGGERS["ko"] is first
    assert len(_FakeKiwi.builds) == 1


def test_tagger_provider_carries_no_korean_specific_code():
    assert '"ko"' not in inspect.getsource(tagger_provider)


def test_factory_closes_the_bilingual_line_and_ellipsis_guard_seams(monkeypatch):
    """The two seams the zh factory closes, asserted on the kwargs the service receives."""
    from anki_miner.services import subtitle_parser

    seen: dict[str, object] = {}
    monkeypatch.setattr(subtitle_parser, "SubtitleParserService", lambda config, **kwargs: seen.update(kwargs))
    get_profile("ko").create_parser(switch_language(AnkiMinerConfig(), "ko"))
    assert seen["has_target_script"] == get_profile("ko").script.contains_target_script
    assert seen["ellipsis_fragment_guard"] is False


@pytest.fixture(scope="module")
def ko_parser():
    # Module-scoped: tests/conftest.py clears the tagger cache per test, and one kiwi build is enough.
    pytest.importorskip("kiwipiepy")
    return get_profile("ko").create_parser(switch_language(AnkiMinerConfig(), "ko"))


def test_a_bilingual_cue_keeps_its_english_line_out_of_the_sentence(ko_parser, tmp_path):
    cues = ["어디 가?\nWhere are you going?", "배고파.\nI'm hungry."]
    srt = tmp_path / "bilingual.srt"
    srt.write_text(
        "".join(f"{i}\n00:00:0{i},000 --> 00:00:0{i},900\n{cue}\n\n" for i, cue in enumerate(cues, 1)),
        encoding="utf-8",
    )
    assert {w.sentence for w in ko_parser.parse_subtitle_file(srt)} == {"어디 가?", "배고파."}


@pytest.mark.parametrize(
    ("line", "word"),
    [("눈… 눈이 와…", "오다"), ("물… 물 좀 줘…", "주다"), ("돈…돈이 없어…", "돈")],
)
def test_a_stutter_line_keeps_its_one_syllable_word(ko_parser, line, word):
    """와 = 오다 and 줘 = 주다 are one syllable; the Japanese truncation guard read them as severed fragments."""
    words, _index, _counts = ko_parser.parse_text_units([ReadingUnit(text=line, index=0, location_label="t")], False)
    assert word in {w.mined_form for w in words}


@pytest.fixture(scope="module")
def ko_tagger():
    pytest.importorskip("kiwipiepy")
    return ko_tokenizer.build_tagger()


#: line, the syllable the 0.26 model reads as an interjection (IC), the verb it is.
MISREAD_VERBS = [
    ("눈… 눈이 와…", "와", "오다"),
    ("친구가 와.", "와", "오다"),
    ("나도 와.", "와", "오다"),
    ("너는 자.", "자", "자다"),
    ("지금 자요.", "자", "자다"),
    ("아시겠어요?", "아", "알다"),
    ("이 만화 아세요?", "아", "알다"),
]

#: Lines whose 와 or 자 is the interjection or a particle, never a verb.
NOT_VERBS = [
    "와, 진짜 크다!",
    "와! 눈이다.",
    "자, 시작하자.",
    "자 이제 가자.",
    "오빠는 와, 진짜 대단해.",
    "친구와 밥을 먹었어.",
]


def _verbs(tokens) -> set[str]:
    return {t.feature.lemma for t in tokens if t.feature.pos1 == "VV"}


@pytest.mark.parametrize("prefetched", [False, True])
def test_a_verb_kiwi_reads_as_an_interjection_is_the_verb(ko_tagger, prefetched):
    if prefetched:
        ko_tagger.prefetch([line for line, _surface, _verb in MISREAD_VERBS])
    for line, surface, verb in MISREAD_VERBS:
        token = next(t for t in ko_tagger(line) if t.feature.lemma == verb)
        assert (token.surface[:1], token.feature.pos1, token.feature.pos2) == (surface, "VV", ""), line


@pytest.mark.parametrize("prefetched", [False, True])
def test_a_real_interjection_is_no_verb(ko_tagger, prefetched):
    if prefetched:
        ko_tagger.prefetch(NOT_VERBS)
    for line in NOT_VERBS:
        assert not _verbs(ko_tagger(line)) & {"오다", "자다"}, line


def _interjection_after(tag: str, following: tuple[str, str, str] | None = None):
    tokens = [_FakeKiwiToken("눈", "NNG", "", 0, 1), _FakeKiwiToken("이", tag, "", 1, 2)]
    tokens.append(_FakeKiwiToken("와", "IC", "와", 3, 4))
    if following is not None:
        form, next_tag, lemma = following
        tokens.append(_FakeKiwiToken(form, next_tag, lemma, 5, 5 + len(form)))
    return ko_tokenizer.to_duck_tokens(tokens, "눈이 와 하고 갔다")[2].feature


@pytest.mark.parametrize("tag", ["JKS", "JKC", "JKO", "JKB", "JX"])
def test_an_interjection_after_a_particle_that_needs_a_predicate_is_the_verb(tag):
    feature = _interjection_after(tag)
    assert (feature.pos1, feature.pos2, feature.lemma) == ("VV", "", "오다")


@pytest.mark.parametrize(
    ("tag", "following"),
    [
        ("NNG", None),
        ("JKG", None),  # 의
        ("JKV", None),  # 민수야, 와!
        ("JC", None),
        ("JX", (",", "SP", "")),  # 오빠는 와, 진짜 대단해
        ("JKS", ("하", "VV", "하다")),  # 관중이 와 하고 함성을 질렀다
    ],
)
def test_an_interjection_that_can_stand_there_stays_one(tag, following):
    assert _interjection_after(tag, following).pos1 == "IC"


#: A Korean fansub SAMI file, cp949 like most of them: each cue is cleared by an
#: ``&nbsp;`` SYNC, the time the cue stops showing.
_SMI_HEAD = """<SAMI><HEAD><STYLE TYPE="text/css"><!--
.KRCC { Name:Korean; lang:ko-KR; SAMIType:CC; }
.ENCC { Name:English; lang:en-US; SAMIType:CC; }
--></STYLE></HEAD><BODY>
"""
SMI = _SMI_HEAD + """<SYNC Start=1000><P Class=KRCC>어제 시장에서 사과를 샀어요.
<SYNC Start=3500><P Class=KRCC>&nbsp;
<SYNC Start=4000><P Class=KRCC>날씨가 추워서<br>집에 있었어요.
<SYNC Start=6500><P Class=KRCC>&nbsp;
</BODY></SAMI>"""
#: The bilingual shape: one SYNC per language class at each time.
BILINGUAL_SMI = _SMI_HEAD + """<SYNC Start=1000><P Class=KRCC>어제 시장에서 사과를 샀어.
<SYNC Start=1000><P Class=ENCC>I bought apples at the market yesterday.
<SYNC Start=3000><P Class=KRCC>&nbsp;
<SYNC Start=3000><P Class=ENCC>&nbsp;
<SYNC Start=4000><P Class=KRCC>날씨가 너무 춥다.
<SYNC Start=4000><P Class=ENCC>The weather is so cold.
<SYNC Start=6000><P Class=KRCC>&nbsp;
<SYNC Start=6000><P Class=ENCC>&nbsp;
</BODY></SAMI>"""


def _smi(tmp_path, text: str):
    path = tmp_path / "ep01.smi"
    path.write_bytes(text.encode("cp949"))
    return path


def test_a_smi_cue_lasts_until_the_sync_that_clears_it(ko_parser, tmp_path):
    """pysubs2 guesses a SAMI end from the text length (2.57 s here), which cut the sentence audio short."""
    assert ko_parser.parse_raw_entries(_smi(tmp_path, SMI)) == [
        (1.0, 3.5, "어제 시장에서 사과를 샀어요."),
        (4.0, 6.5, "날씨가 추워서 집에 있었어요."),
    ]


def test_a_bilingual_smi_mines_each_korean_cue_for_its_shown_time(ko_parser, tmp_path):
    """Each class is its own SYNC at one time; per-SYNC events gave the Korean cue zero length."""
    path = _smi(tmp_path, BILINGUAL_SMI)
    assert ko_parser.parse_raw_entries(path) == [
        (1.0, 3.0, "어제 시장에서 사과를 샀어."),
        (4.0, 6.0, "날씨가 너무 춥다."),
    ]
    words = ko_parser.parse_subtitle_file(path)
    assert {w.mined_form for w in words} >= {"시장", "사과", "날씨", "춥다"}
    assert all(w.end_time > w.start_time for w in words)


@pytest.mark.parametrize("line", ["진짜 대박.", "이거 완전 대박인데?", "대박이 났다.", "대박나세요"])
def test_daebak_is_one_word(ko_tagger, line):
    assert "대박" in [token.surface for token in ko_tagger(line)]


@pytest.mark.parametrize(
    ("line", "pos1"),
    [
        ("뻔해.", "XR"),
        ("너무 뻔하잖아.", "XR"),
        ("뻔한 얘기야.", "XR"),
        ("죽을 뻔했어.", "NN"),
        ("큰일 날 뻔했네.", "NN"),
    ],
)
def test_obvious_is_a_root_and_almost_a_bound_noun(ko_tagger, line, pos1):
    """Only a root merges with its 하 into the headword (뻔하다)."""
    assert [token.feature.pos1 for token in ko_tagger(line) if token.surface == "뻔"] == [pos1]


@pytest.mark.parametrize("text", ["학생이 밥을 먹었다."])
def test_real_kiwi_tokenizes_into_duck_tokens(text):
    pytest.importorskip("kiwipiepy")
    tokens = ko_tokenizer.build_tagger()(text)
    assert any(t.feature.pos1 == "NN" for t in tokens)
    assert any(t.feature.pos1 == "VV" for t in tokens)
    assert all(t.surface in text for t in tokens if t.surface.strip())


def test_contracted_ending_sharing_a_span_does_not_steal_a_later_syllable():
    # kiwi on "빨리 가 엄마가 기다려": the contracted 가 is 가/VV 3-4 + 어/EC 3-4.
    text = "빨리 가 엄마가 기다려"
    tokens = ko_tokenizer.to_duck_tokens(
        [
            _FakeKiwiToken("빨리", "MAG", "", 0, 2),
            _FakeKiwiToken("가", "VV", "가다", 3, 4),
            _FakeKiwiToken("어", "EC", "", 3, 4),
            _FakeKiwiToken("엄마", "NNG", "", 5, 7),
            _FakeKiwiToken("가", "JKS", "", 7, 8),
            _FakeKiwiToken("기다리", "VV", "기다리다", 9, 12),
            _FakeKiwiToken("어", "EC", "", 11, 12),
        ],
        text,
    )
    located = [(t.surface, start, end) for t, start, end in iter_token_spans(text, tokens)]
    assert ("엄마", 5, 7) in located
    assert [t.surface for t in tokens] == ["빨리", "가", "엄마", "가", "기다려"]


def test_a_restored_copula_does_not_swallow_the_words_up_to_a_later_one():
    # kiwi on "공짜야 정말 이거": the copula the line leaves out is 이/VCP 2-2.
    text = "공짜야 정말 이거"
    tokens = ko_tokenizer.to_duck_tokens(
        [
            _FakeKiwiToken("공짜", "NNG", "", 0, 2),
            _FakeKiwiToken("이", "VCP", "이다", 2, 2),
            _FakeKiwiToken("야", "EF", "", 2, 3),
            _FakeKiwiToken("정말", "MAG", "", 4, 6),
            _FakeKiwiToken("이거", "NP", "", 7, 9),
        ],
        text,
    )
    located = [t.surface for t, _start, _end in iter_token_spans(text, tokens)]
    assert located == ["공짜", "야", "정말", "이거"]


def test_partly_covered_ending_keeps_only_its_uncovered_tail():
    # kiwi on "반가워요": 반갑/VA-I 0-3, 어요/EF 2-4.
    tokens = ko_tokenizer.to_duck_tokens(
        [_FakeKiwiToken("반갑", "VA-I", "반갑다", 0, 3), _FakeKiwiToken("어요", "EF", "", 2, 4)],
        "반가워요",
    )
    assert [t.surface for t in tokens] == ["반가워", "요"]


def test_real_kiwi_line_mines_the_words_after_a_contraction():
    pytest.importorskip("kiwipiepy")
    parser = get_profile("ko").create_parser(switch_language(AnkiMinerConfig(), "ko"))
    words, _index, _counts = parser.parse_text_units(
        [ReadingUnit(text="사랑해 정말 많이 보고 싶어 해", index=0, location_label="fixture")], False
    )
    forms = [w.mined_form for w in words]
    assert "정말" in forms
    assert "많이" in forms
