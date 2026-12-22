"""Batched tagging: ``LockedTagger.prefetch`` for spaCy (Portuguese's tagger included) and Kiwi, and the parser seam.

A prefetched line must tag exactly as a lone call does, every line is tagged
once in the parse's own order, and an engine without a class-level ``prefetch``
(fugashi, any test double) keeps the per-line path.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pysubs2
import pytest

from anki_miner.config import AnkiMinerConfig
from anki_miner.languages._spaced.tokenizer import SpacyTagger
from anki_miner.languages.ko.tokenizer import KiwiTagger
from anki_miner.languages.pt.tokenizer import PortugueseTagger
from anki_miner.languages.registry import get_profile
from anki_miner.languages.switching import switch_language
from anki_miner.languages.token import LanguageToken
from anki_miner.models.reading import ReadingUnit
from anki_miner.services.subtitle_parser import SubtitleParserService
from anki_miner.services.tagger import PREFETCH_BATCH, LockedTagger, PrefetchedResults

DE_CORPUS = Path(__file__).resolve().parents[1] / "fixtures" / "de" / "pos_corpus.jsonl"
PT_ENCLITICS = Path(__file__).resolve().parents[1] / "fixtures" / "pt" / "enclitics.jsonl"
KO_LINES = [
    "학생이 밥을 먹었다.",
    "어디 가?",
    "배고파.",
    "어제 시장에서 사과를 샀어요.",
    "날씨가 추워서 집에 있었어요.",
    "사랑해 정말 많이 보고 싶어 해",
    "빨리 가 엄마가 기다려",
    "반가워요",
    "물… 물 좀 줘…",
    "먹었어욥",
    "내일 학교에 갈 거예요.",
    "이 책은 정말 재미있네요.",
]


def _value_sig(value):
    """A comparable form of a token feature value: a token by its contents, never by identity."""
    if isinstance(value, LanguageToken):
        return ("token", value.surface, _value_sig(vars(value.feature)), str(value.morph))
    if isinstance(value, dict):
        return sorted((key, _value_sig(item)) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return (type(value).__name__, [_value_sig(item) for item in value])
    if dataclasses.is_dataclass(value):
        return (type(value).__name__, _value_sig(dataclasses.asdict(value)))
    return value


def _token_sig(tokens) -> list:
    return [_value_sig(token) for token in tokens]


def _words_sig(words) -> list[str]:
    return [repr(w) for w in words]


def _srt(path: Path, lines: list[str]) -> Path:
    path.write_text(
        "".join(
            f"{i}\n{i // 3600:02d}:{i // 60 % 60:02d}:{i % 60:02d},000 --> "
            f"{i // 3600:02d}:{i // 60 % 60:02d}:{i % 60:02d},900\n{line}\n\n"
            for i, line in enumerate(lines, 1)
        ),
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# PrefetchedResults and the gate
# ---------------------------------------------------------------------------


def test_each_queued_result_is_taken_once_in_order():
    queued = PrefetchedResults()
    first, second, other = object(), object(), object()
    queued.add(["a", "b", "a"], iter([first, other, second]))
    assert queued.take("a") is first
    assert queued.take("a") is second
    assert queued.take("a") is None
    assert queued.take("b") is other
    assert queued.take("missing") is None


def test_clear_drops_every_queued_result():
    queued = PrefetchedResults()
    queued.add(["a"], ["doc"])
    queued.clear()
    assert queued.take("a") is None


def test_add_refuses_a_result_count_that_does_not_match():
    with pytest.raises(ValueError):
        PrefetchedResults().add(["a", "b"], ["only one"])


def test_only_a_class_level_prefetch_makes_a_batching_engine():
    assert LockedTagger(SpacyTagger(SimpleNamespace())).can_prefetch is True
    assert LockedTagger(KiwiTagger(SimpleNamespace())).can_prefetch is True
    assert LockedTagger(PortugueseTagger(SimpleNamespace())).can_prefetch is True
    # A Mock answers every attribute on the instance, never on its class.
    assert LockedTagger(MagicMock()).can_prefetch is False


def test_fugashi_is_no_batching_engine():
    fugashi = pytest.importorskip("fugashi")
    assert LockedTagger(fugashi.Tagger()).can_prefetch is False
    assert SubtitleParserService(AnkiMinerConfig())._batch_tagger() is None


def test_prefetch_and_discard_hold_the_parse_lock():
    seen: list[bool] = []

    class Engine:
        def prefetch(self, texts):
            seen.append(LockedTagger._parse_lock._is_owned())

        def discard_prefetch(self):
            seen.append(LockedTagger._parse_lock._is_owned())

    tagger = LockedTagger(Engine())
    tagger.prefetch(["a"])
    tagger.discard_prefetch()
    assert seen == [True, True]


# ---------------------------------------------------------------------------
# SpacyTagger and KiwiTagger
# ---------------------------------------------------------------------------


class _CountingNlp:
    """A real spaCy pipeline that records which texts it tagged alone and which in a batch."""

    def __init__(self, nlp):
        self.nlp = nlp
        self.alone: list[str] = []
        self.piped: list[tuple[list[str], int | None]] = []

    def __call__(self, text):
        self.alone.append(text)
        return self.nlp(text)

    def pipe(self, texts, batch_size=None):
        texts = list(texts)
        self.piped.append((texts, batch_size))
        return self.nlp.pipe(texts, batch_size=batch_size or 1000)


def test_a_prefetched_spacy_line_tags_as_a_lone_call():
    spacy = pytest.importorskip("spacy")
    counting = _CountingNlp(spacy.blank("de"))
    tagger = SpacyTagger(counting, tag_char_map={"’": "'"})
    lone = SpacyTagger(spacy.blank("de"), tag_char_map={"’": "'"})
    lines = ["Wie geht’s dir?", "Hallo Welt.", "Wie geht’s dir?", ""]

    tagger.prefetch(lines)
    assert counting.piped == [(["Wie geht's dir?", "Hallo Welt.", "Wie geht's dir?", ""], PREFETCH_BATCH)]
    for line in lines:
        assert _token_sig(tagger(line)) == _token_sig(lone(line))
    assert counting.alone == []

    tagger("Hallo Welt.")  # its one prefetched doc is taken: tagged alone again
    assert counting.alone == ["Hallo Welt."]


def test_discarded_spacy_docs_are_tagged_again():
    spacy = pytest.importorskip("spacy")
    counting = _CountingNlp(spacy.blank("de"))
    tagger = SpacyTagger(counting)
    tagger.prefetch(["Hallo Welt."])
    tagger.discard_prefetch()
    tagger("Hallo Welt.")
    assert counting.alone == ["Hallo Welt."]


class _FakeKiwiToken:
    def __init__(self, form, start, end):
        self.form, self.tag, self.lemma, self.start, self.end = form, "NNG", "", start, end


class _ListKiwi:
    """Kiwi's ``tokenize`` shape: one text gives a token list, a list gives an iterator of them."""

    def __init__(self):
        self.calls: list[object] = []

    def tokenize(self, text, **kwargs):
        assert kwargs == {"z_coda": True, "blocklist": None}
        self.calls.append(text)
        if isinstance(text, str):
            return [_FakeKiwiToken(text, 0, len(text))]
        return iter([[_FakeKiwiToken(line, 0, len(line))] for line in text])


def test_a_prefetched_kiwi_line_is_analysed_once_in_the_batch():
    kiwi = _ListKiwi()
    tagger = KiwiTagger(kiwi)
    tagger.prefetch(["학생", "밥", "학생"])
    assert [t.surface for t in tagger("학생")] == ["학생"]
    assert [t.surface for t in tagger("학생")] == ["학생"]
    assert [t.surface for t in tagger("밥")] == ["밥"]
    assert kiwi.calls == [["학생", "밥", "학생"]]
    tagger("학생")
    assert kiwi.calls[-1] == "학생"


def test_discarded_kiwi_results_are_analysed_again():
    kiwi = _ListKiwi()
    tagger = KiwiTagger(kiwi)
    tagger.prefetch(["학생"])
    tagger.discard_prefetch()
    tagger("학생")
    assert kiwi.calls == [["학생"], "학생"]


def _pt_lines() -> list[str]:
    return [json.loads(row)["sentence"] for row in PT_ENCLITICS.read_text(encoding="utf-8").splitlines() if row]


def test_a_prefetched_portuguese_line_tags_as_a_lone_call():
    pytest.importorskip("pt_core_news_sm")
    from anki_miner.languages._spaced.morphology import tagging_copy
    from anki_miner.languages.pt.morphology import PT_POST_PASSES, enclitic_copy
    from anki_miner.languages.pt.tokenizer import build_tagger

    nlp = build_tagger().nlp
    counting = _CountingNlp(nlp)
    tagger = PortugueseTagger(counting, post_passes=PT_POST_PASSES)
    lone = PortugueseTagger(nlp, post_passes=PT_POST_PASSES)
    lines = _pt_lines()
    repeated = lines[0]  # "Dá-me o guarda-chuva, por favor.": an enclitic split
    batch = [*lines, repeated, "", "Sem clítico aqui."]

    tagger.prefetch(batch)
    # The model reads the enclitic copy, the hyphen before the clitic a space.
    [(copies, batch_size)] = counting.piped
    assert batch_size == PREFETCH_BATCH
    assert copies == [enclitic_copy(tagging_copy(line))[0] for line in batch]
    assert copies[0].endswith("á me o guarda-chuva, por favor.")
    assert len(tagger._prefetched._by_text[repeated]) == 2  # one doc per occurrence
    for line in batch:
        assert _token_sig(tagger(line)) == _token_sig(lone(line)), line
    assert counting.alone == []

    tagger(repeated)  # both its docs are taken: tagged alone again
    assert counting.alone == [copies[0]]


def test_discarded_portuguese_docs_are_tagged_again():
    pytest.importorskip("pt_core_news_sm")
    from anki_miner.languages.pt.tokenizer import build_tagger

    counting = _CountingNlp(build_tagger().nlp)
    tagger = PortugueseTagger(counting)
    tagger.prefetch(["Chama-se João."])
    tagger.discard_prefetch()
    tagger("Chama-se João.")
    [([piped], _batch_size)] = counting.piped
    assert counting.alone == [piped]
    assert piped.endswith("hama se João.")


def test_portuguese_parses_the_same_batched_and_line_by_line(tmp_path, monkeypatch):
    pytest.importorskip("pt_core_news_sm")
    parser = get_profile("pt").create_parser(switch_language(AnkiMinerConfig(), "pt"))
    sentences = _pt_lines()
    lines = (sentences * (PREFETCH_BATCH // len(sentences) + 2))[: PREFETCH_BATCH + 40]
    units = [ReadingUnit(text=text, index=i, location_label="t") for i, text in enumerate(lines)]
    path = _srt(tmp_path / "pt.srt", lines)
    assert parser._batch_tagger() is not None

    def run():
        parser._line_cache.clear()
        words = parser.parse_subtitle_file(path)
        reading, index, counts = parser.parse_text_units(units, True)
        return _words_sig(words), _words_sig(reading), [repr(line) for line in index or ()], dict(counts)

    batched = run()
    with monkeypatch.context() as patched:
        patched.setattr(SubtitleParserService, "_batch_tagger", lambda self: None)
        per_line = run()
    assert batched == per_line
    assert batched[0]


# ---------------------------------------------------------------------------
# The parser seam
# ---------------------------------------------------------------------------


class _BatchEngine:
    """A batching engine that records its calls; every line tags to no token."""

    def __init__(self, events: list[tuple], fail_on: str | None = None):
        self.events = events
        self.fail_on = fail_on

    def prefetch(self, texts):
        self.events.append(("prefetch", list(texts)))

    def discard_prefetch(self):
        self.events.append(("discard",))

    def __call__(self, text, **_):
        if text == self.fail_on:
            raise RuntimeError("engine failure")
        self.events.append(("tag", text))
        return []


def _batch_parser(events, **kwargs) -> SubtitleParserService:
    fail_on = kwargs.pop("fail_on", None)
    parser = SubtitleParserService(AnkiMinerConfig(), **kwargs)
    parser.tagger = LockedTagger(_BatchEngine(events, fail_on))
    return parser


def _expected(chunks: list[list[str]]) -> list[tuple]:
    return [event for chunk in chunks for event in (("prefetch", chunk), *(("tag", text) for text in chunk))] + [
        ("discard",)
    ]


def _lines(n: int) -> list[str]:
    return [f"台詞の{'あいうえおかきくけこ'[i % 10]}番目{chr(0x4E00 + i)}" for i in range(n)]


def test_a_file_is_prefetched_a_chunk_ahead_in_the_parse_order(tmp_path):
    events: list[tuple] = []
    parser = _batch_parser(events)
    lines = _lines(2 * PREFETCH_BATCH + 88)
    parser.parse_subtitle_file(_srt(tmp_path / "a.srt", lines))
    texts = [parser._clean_line_text(line) for line in lines]
    assert events == _expected([texts[:256], texts[256:512], texts[512:]])


def test_lines_the_parse_never_tags_are_not_prefetched(tmp_path):
    events: list[tuple] = []
    parser = _batch_parser(events, skip_line=lambda text: text.startswith("♪"))
    parser.parse_subtitle_file(_srt(tmp_path / "a.srt", ["一行目", "♪ 歌です", "", "三行目"]))
    assert events == _expected([["一行目", "三行目"]])


def test_cues_of_an_unmined_style_are_not_prefetched(tmp_path):
    subs = pysubs2.SSAFile()
    subs.styles["Alt"] = pysubs2.SSAStyle()
    for i, (style, text) in enumerate([("Default", "話す言葉"), ("Alt", "看板の文字"), ("Default", "次の言葉")]):
        subs.append(pysubs2.SSAEvent(start=i * 1000, end=i * 1000 + 900, text=text, style=style))
    subs.append(pysubs2.SSAEvent(start=5000, end=5900, text="注釈", style="Default", type="Comment"))
    path = tmp_path / "a.ass"
    subs.save(str(path))
    events: list[tuple] = []
    parser = _batch_parser(events, skip_style_lines=lambda pairs: [style == "Alt" for style, _text in pairs])
    entries = parser.parse_raw_entries(path)
    parser.parse_subtitle_file(path)
    assert [text for *_times, text in entries] == ["話す言葉", "看板の文字", "次の言葉"]
    assert events == _expected([["話す言葉", "次の言葉"]])


def test_an_abandoned_parse_discards_its_prefetch_and_caches_nothing(tmp_path):
    events: list[tuple] = []
    parser = _batch_parser(events)
    path = _srt(tmp_path / "a.srt", _lines(5))
    lines = parser._iter_parsed_lines(path)
    next(lines)
    lines.close()
    assert events[-1] == ("discard",)
    assert [kind for kind, *_ in events].count("tag") == 1
    assert parser._line_cache == {}


def test_a_failing_line_still_discards_the_prefetch(tmp_path):
    events: list[tuple] = []
    parser = _batch_parser(events, fail_on="二行目")
    with pytest.raises(RuntimeError):
        parser.parse_subtitle_file(_srt(tmp_path / "a.srt", ["一行目", "二行目", "三行目"]))
    assert events == [("prefetch", ["一行目", "二行目", "三行目"]), ("tag", "一行目"), ("discard",)]


def test_a_cached_file_is_not_tagged_again(tmp_path):
    events: list[tuple] = []
    parser = _batch_parser(events)
    path = _srt(tmp_path / "a.srt", ["一行目", "二行目"])
    parser.parse_subtitle_file(path)
    events.clear()
    parser.parse_subtitle_file(path)
    assert events == []


def test_reading_units_are_prefetched_a_chunk_ahead(tmp_path):
    events: list[tuple] = []
    parser = _batch_parser(events, skip_line=lambda text: text.startswith("♪"))
    texts = _lines(PREFETCH_BATCH + 3)
    units = [ReadingUnit(text=text, index=i, location_label="t") for i, text in enumerate(texts)]
    units[1:1] = [
        ReadingUnit(text="", index=900, location_label="t"),
        ReadingUnit(text="♪ 歌", index=901, location_label="t"),
    ]
    parser.parse_text_units(units, True)
    sentences = [parser.reading_sentence(text) for text in texts]
    assert events == _expected([sentences[:256], sentences[256:]])


def test_a_failing_reading_unit_still_discards_the_prefetch():
    events: list[tuple] = []
    parser = _batch_parser(events, fail_on="二行目")
    units = [ReadingUnit(text=text, index=i, location_label="t") for i, text in enumerate(["一行目", "二行目"])]
    with pytest.raises(RuntimeError):
        parser.parse_text_units(units, False)
    assert events[-1] == ("discard",)


def test_no_units_build_no_prefetch():
    events: list[tuple] = []
    _batch_parser(events).parse_text_units([], False)
    assert events == []


def test_a_bare_mock_tagger_is_never_asked_to_prefetch(tmp_path):
    parser = SubtitleParserService(AnkiMinerConfig())
    parser.tagger = MagicMock(return_value=[])
    parser.parse_subtitle_file(_srt(tmp_path / "a.srt", ["一行目", "二行目"]))
    parser.parse_text_units([ReadingUnit(text="三行目", index=0, location_label="t")], False)
    assert not parser.tagger.prefetch.called


def test_a_per_line_engine_keeps_the_lazy_interleaving(tmp_path):
    """An order-sensitive engine sees each line tagged only after the consumer finished the one before."""
    order: list[str] = []
    inner = MagicMock(side_effect=lambda text, **_: order.append(text) or [])
    parser = SubtitleParserService(AnkiMinerConfig())
    parser.tagger = LockedTagger(inner)
    for _line_state in parser._iter_parsed_lines(_srt(tmp_path / "a.srt", ["一行目", "二行目", "三行目"])):
        parser._tagger()("consumer")
    assert order == ["一行目", "consumer", "二行目", "consumer", "三行目", "consumer"]
    assert not inner.prefetch.called


# ---------------------------------------------------------------------------
# Real engines: a batched parse equals a per-line one
# ---------------------------------------------------------------------------


def _parse_both(monkeypatch, parser, path: Path, units: list[ReadingUnit]):
    def run():
        parser._line_cache.clear()
        words = parser.parse_subtitle_file(path)
        reading, index, counts = parser.parse_text_units(units, True)
        return _words_sig(words), _words_sig(reading), [repr(line) for line in index or ()], dict(counts)

    batched = run()
    with monkeypatch.context() as patched:
        patched.setattr(LockedTagger, "can_prefetch", property(lambda self: False))
        per_line = run()
    return batched, per_line


def test_german_parses_the_same_batched_and_line_by_line(tmp_path, monkeypatch):
    pytest.importorskip("de_core_news_sm")
    parser = get_profile("de").create_parser(switch_language(AnkiMinerConfig(), "de"))
    sentences = [json.loads(row)["sentence"] for row in DE_CORPUS.read_text(encoding="utf-8").splitlines()]
    lines = (sentences * (PREFETCH_BATCH // len(sentences) + 2))[: PREFETCH_BATCH + 40]
    units = [ReadingUnit(text=text, index=i, location_label="t") for i, text in enumerate(lines)]
    tagger = parser._tagger()
    assert tagger.can_prefetch
    for line in sentences:
        lone = _token_sig(tagger(line))
        tagger.prefetch([line])
        assert _token_sig(tagger(line)) == lone
    batched, per_line = _parse_both(monkeypatch, parser, _srt(tmp_path / "de.srt", lines), units)
    assert batched == per_line
    assert batched[0]


def test_korean_parses_the_same_batched_and_line_by_line(tmp_path, monkeypatch):
    pytest.importorskip("kiwipiepy")
    parser = get_profile("ko").create_parser(switch_language(AnkiMinerConfig(), "ko"))
    lines = (KO_LINES * (PREFETCH_BATCH // len(KO_LINES) + 2))[: PREFETCH_BATCH + 20]
    units = [ReadingUnit(text=text, index=i, location_label="t") for i, text in enumerate(lines)]
    tagger = parser._tagger()
    assert tagger.can_prefetch
    for line in KO_LINES:
        lone = _token_sig(tagger(line))
        tagger.prefetch([line])
        assert _token_sig(tagger(line)) == lone
    batched, per_line = _parse_both(monkeypatch, parser, _srt(tmp_path / "ko.srt", lines), units)
    assert batched == per_line
    assert batched[0]
