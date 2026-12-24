"""Lane NAMES (K1121): the per-file name pass. A name the file itself vouches for is one token, not its pieces."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest

from anki_miner.config.config import AnkiMinerConfig
from anki_miner.models.reading import ReadingUnit
from anki_miner.services.subtitle_parser import SubtitleParserService


def _fugashi_available() -> bool:
    try:
        import fugashi  # noqa: F401
        import unidic_lite  # noqa: F401

        return True
    except ImportError:
        return False


pytestmark = pytest.mark.skipif(not _fugashi_available(), reason="fugashi/unidic-lite not installed")

# What the dictionary lists. 凛堂 is no headword, its pieces are.
_HEADWORDS = (
    "森",
    "瞳",
    "凛",
    "堂",
    "奥",
    "姿",
    "店員",
    "客",
    "黒騎士",
    "馬",
    "行く",
    "閉じる",
    "待つ",
    "見る",
    "会う",
    "帰る",
    "話す",
    "来る",
    "急ぐ",
    "乗る",
    "黒い",
    "王",
    "姉上",
    "新店",
)

_LABELLED = [
    "（凛堂）森へ行こう",
    "（凛堂）瞳を閉じてくれ",
    "（森）凛堂も待ってくれ",
    "（瞳）凛堂さんは森の奥にいる",
    "森で凛とした堂々たる姿を見た",
    "凛堂は森で瞳に会った",
]
_UNLABELLED = [re.sub(r"^（[^）]*）", "", line) for line in _LABELLED]
_PIECES = ("凛", "堂")
# Proper nouns allowed, as the measuring settings have them.
_NAMES_MINED = dataclasses.replace(AnkiMinerConfig(), excluded_subtypes=("非自立", "接尾", "助動詞", "接頭"))


def _service(config: AnkiMinerConfig | None = None, *, name_piece_rejects: bool = True) -> SubtitleParserService:
    spelled = set(_HEADWORDS)
    return SubtitleParserService(
        config or AnkiMinerConfig(),
        term_lookup=lambda terms: spelled.intersection(terms),
        kana_attest_lookup=lambda forms: {form: form in spelled for form in forms},
        name_piece_rejects=name_piece_rejects,
    )


def _srt(path: Path, lines: list[str]) -> Path:
    path.write_text(
        "".join(
            f"{index + 1}\n00:00:{2 * index:02d},000 --> 00:00:{2 * index + 1:02d},000\n{line}\n\n"
            for index, line in enumerate(lines)
        ),
        encoding="utf-8",
    )
    return path


def _line_cards(service: SubtitleParserService, path: Path) -> list[tuple[str, list[str]]]:
    """Each cue's text and the card fronts mined in it, with nothing dropped as a repeat."""
    cards = []
    for state in service._iter_parsed_lines(path):
        words, _index = service._emit_line_words_and_index(state, None, collect_index=False, rejects={})
        cards.append((state[0], [word.mined_form for word in words]))
    return cards


def _mined(service: SubtitleParserService, path: Path) -> list[tuple[str, str, str]]:
    return [(word.sentence, word.mined_form, word.sentence_furigana) for word in service.parse_subtitle_file(path)]


def _without_pieces(cards: list[tuple[str, list[str]]]) -> list[tuple[str, list[str]]]:
    return [(text, [front for front in fronts if front not in _PIECES]) for text, fronts in cards]


def _switched_off(service: SubtitleParserService) -> SubtitleParserService:
    service._file_name_list = False
    return service


@pytest.fixture
def labelled(tmp_path: Path) -> Path:
    return _srt(tmp_path / "labelled.srt", _LABELLED)


@pytest.fixture
def unlabelled(tmp_path: Path) -> Path:
    return _srt(tmp_path / "unlabelled.srt", _UNLABELLED)


class TestSpeakerLabelNames:
    def test_the_pieces_of_a_labelled_name_are_no_cards(self, labelled: Path, unlabelled: Path) -> None:
        # Without its labels the file still writes the name three times, which is evidence of its own.
        plain = _line_cards(_switched_off(_service()), unlabelled)
        assert "凛" in [front for _text, fronts in plain for front in fronts]
        assert _line_cards(_service(), labelled) == _without_pieces(plain)

    def test_a_word_that_is_also_a_name_keeps_its_card(self, labelled: Path) -> None:
        cards = dict(_line_cards(_service(), labelled))
        assert "森" in cards["森へ行こう"]
        assert "瞳" in cards["瞳を閉じてくれ"]
        assert {"森", "奥"} <= set(cards["凛堂さんは森の奥にいる"])
        assert {"森", "瞳"} <= set(cards["凛堂は森で瞳に会った"])

    def test_a_line_where_the_name_does_not_stand_is_unchanged(self, labelled: Path, unlabelled: Path) -> None:
        line = "森で凛とした堂々たる姿を見た"
        assert dict(_line_cards(_service(), labelled))[line] == dict(_line_cards(_service(), unlabelled))[line]

    def test_the_whole_name_is_no_card_where_proper_nouns_are_mined(self, labelled: Path) -> None:
        # The joined token has no dictionary entry and its reading is the pieces' (凛堂 as りんどう is a guess).
        cards = dict(_line_cards(_service(_NAMES_MINED), labelled))
        assert cards["凛堂も待ってくれ"] == ["待つ"]
        assert cards == dict(_line_cards(_service(), labelled))
        assert not {"凛堂", *_PIECES} & {front for fronts in cards.values() for front in fronts}

    def test_the_whole_name_is_one_proper_noun_token(self, labelled: Path) -> None:
        state = next(
            state for state in _service(_NAMES_MINED)._iter_parsed_lines(labelled) if state[0] == "凛堂も待ってくれ"
        )
        name = state[2][0]
        assert (name.surface, name.feature.pos1, name.feature.pos2) == ("凛堂", "名詞", "固有名詞")

    def test_labels_before_a_colon_and_shared_labels_count(self, tmp_path: Path) -> None:
        path = _srt(tmp_path / "colon.srt", ["凛堂：森へ行こう", "凛堂・瞳：瞳を閉じてくれ", "凛堂が森に来た"])
        assert dict(_line_cards(_service(), path))["凛堂が森に来た"] == ["森", "来る"]

    def test_one_label_is_no_evidence(self, tmp_path: Path) -> None:
        path = _srt(tmp_path / "once.srt", ["（凛堂）森へ行こう", "凛堂が森に来た"])
        assert "凛" in dict(_line_cards(_service(), path))["凛堂が森に来た"]

    def test_a_role_label_of_two_words_keeps_both_words(self, tmp_path: Path) -> None:
        lines = ["（店員客）森へ行こう", "（店員客）店員と客が話している", "店員客は帰った"]
        cards = dict(_line_cards(_service(), _srt(tmp_path / "roles.srt", lines)))
        assert cards["店員客は帰った"] == ["店員", "客", "帰る"]

    def test_a_label_the_dictionary_lists_changes_nothing(self, tmp_path: Path) -> None:
        lines = ["（黒騎士）森へ行こう", "（黒騎士）瞳を閉じてくれ", "黒騎士が黒い馬に乗った"]
        body = [re.sub(r"^（[^）]*）", "", line) for line in lines]
        with_labels = _line_cards(_service(_NAMES_MINED), _srt(tmp_path / "knight.srt", lines))
        assert with_labels == _line_cards(_service(_NAMES_MINED), _srt(tmp_path / "knight-body.srt", body))

    def test_a_label_for_several_people_is_no_evidence(self, tmp_path: Path) -> None:
        lines = ["（凛堂たち）森へ行こう", "（凛堂たち）瞳を閉じてくれ", "凛堂が森に来た"]
        assert "凛" in dict(_line_cards(_service(), _srt(tmp_path / "group.srt", lines)))["凛堂が森に来た"]

    def test_a_title_after_a_known_name_stays_a_word(self, tmp_path: Path) -> None:
        lines = ["（葛城王）森へ行こう", "（葛城王）瞳を閉じてくれ", "葛城王は森へ行く"]
        path = _srt(tmp_path / "title.srt", lines)
        assert _line_cards(_service(_NAMES_MINED), path) == _line_cards(_switched_off(_service(_NAMES_MINED)), path)
        assert "王" in dict(_line_cards(_service(), path))["葛城王は森へ行く"]


class TestFileState:
    """One parser serves a batch of files: a file's names never reach another file."""

    def test_names_do_not_leak_into_the_next_file(self, labelled: Path, tmp_path: Path) -> None:
        # The next file writes the name once: no label, and too few times to be a name by repetition.
        unlabelled = _srt(tmp_path / "once.srt", _UNLABELLED[:3])
        alone = _mined(_service(), unlabelled)
        service = _service()
        _mined(service, labelled)
        assert _mined(service, unlabelled) == alone
        assert "凛" in [front for _sentence, front, _furigana in alone]

    def test_a_file_parsed_after_another_still_merges(self, labelled: Path, unlabelled: Path) -> None:
        alone = _mined(_service(), labelled)
        service = _service()
        _mined(service, unlabelled)
        assert _mined(service, labelled) == alone
        assert "凛" not in [front for _sentence, front, _furigana in alone]

    def test_the_line_cards_are_the_same_in_both_orders(self, labelled: Path, unlabelled: Path) -> None:
        alone = (_line_cards(_service(), labelled), _line_cards(_service(), unlabelled))
        first, second = _service(), _service()
        assert (_line_cards(first, labelled), _line_cards(first, unlabelled)) == alone
        assert (_line_cards(second, unlabelled), _line_cards(second, labelled))[::-1] == alone

    def test_a_second_pass_is_a_cache_hit_and_equal(self, labelled: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        service = _service()
        first = _mined(service, labelled)
        monkeypatch.setattr(service, "_build_line_state", lambda *_: pytest.fail("the cached file was parsed again"))
        assert _mined(service, labelled) == first

    def test_the_count_path_and_the_mining_path_agree(self, labelled: Path) -> None:
        service = _service()
        counted = service.count_fronts(labelled)
        assert set(counted) == {front for _sentence, front, _furigana in _mined(service, labelled)}
        assert "凛" not in counted and counted["森"] == 4

    def test_the_sentence_furigana_of_a_merged_line_is_unchanged(self, labelled: Path, unlabelled: Path) -> None:
        merged = {sentence: furigana for sentence, _front, furigana in _mined(_service(), labelled)}
        plain = {sentence: furigana for sentence, _front, furigana in _mined(_service(), unlabelled)}
        assert merged["凛堂も待ってくれ"] == plain["凛堂も待ってくれ"]
        assert "凛" in merged["凛堂も待ってくれ"]
        assert all(plain[sentence] == furigana for sentence, furigana in merged.items())

    @pytest.mark.parametrize("switch", ["factory", "attribute"])
    def test_switched_off_the_file_parses_line_by_line_as_before(
        self, switch: str, labelled: Path, unlabelled: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = _service(name_piece_rejects=switch != "factory")
        if switch == "attribute":
            service._file_name_list = False
        # The line's own rule (a one-kanji noun before a tagged name, 凛|堂) still drops a piece.
        assert _without_pieces(_line_cards(service, labelled)) == _without_pieces(
            _line_cards(_service(name_piece_rejects=False), unlabelled)
        )
        tagger, tokenized = service._tagger(), []
        monkeypatch.setattr(service, "_tagger", lambda: lambda text: tokenized.append(text) or tagger(text))
        service._line_cache.clear()
        next(service._iter_parsed_lines(labelled))
        assert tokenized == ["森へ行こう"]


class TestHonorificNames:
    _LINES = [
        "瑠偉斗先生は森さんと話した",
        "瑠偉斗先生、瞳さんが呼んでいます",
        "瑠偉斗が火と丸を描いた",
        "水竜さん、こっちです",
        "水竜さんは水を飲んだ",
        "水竜が竜の巣に帰った",
    ]

    def test_a_name_twice_before_an_honorific_is_one_token(self, tmp_path: Path) -> None:
        cards = dict(_line_cards(_service(), _srt(tmp_path / "honorific.srt", self._LINES)))
        assert cards["瑠偉斗が火と丸を描いた"] == ["火", "丸", "描く"]
        assert "水" not in cards["水竜さん、こっちです"]
        assert cards["水竜さんは水を飲んだ"] == ["水", "飲む"]
        assert cards["水竜が竜の巣に帰った"] == ["竜", "巣", "帰る"]

    def test_the_whole_name_is_no_card_where_proper_nouns_are_mined(self, tmp_path: Path) -> None:
        cards = dict(_line_cards(_service(_NAMES_MINED), _srt(tmp_path / "honorific.srt", self._LINES)))
        assert cards["瑠偉斗が火と丸を描いた"] == ["火", "丸", "描く"]
        assert cards["水竜が竜の巣に帰った"] == ["竜", "巣", "帰る"]

    def test_once_before_an_honorific_is_no_evidence(self, tmp_path: Path) -> None:
        path = _srt(tmp_path / "once.srt", ["水竜さんは水を飲んだ", "水竜が竜の巣に帰った"])
        assert "水" in dict(_line_cards(_service(), path))["水竜が竜の巣に帰った"]

    def test_one_label_and_two_honorifics_make_a_labelled_name(self, tmp_path: Path) -> None:
        # 冥|殿 ends in a rank word: a name where a label gives it, a word where only an honorific does.
        lines = ["（冥殿）森へ行こう", "冥殿さん、待って", "冥殿さんが来た", "冥殿は森で待つ"]
        cards = dict(_line_cards(_service(_NAMES_MINED), _srt(tmp_path / "label.srt", lines)))
        assert cards["冥殿は森で待つ"] == ["森", "待つ"]
        body = _srt(tmp_path / "body.srt", lines[1:])
        assert _line_cards(_service(_NAMES_MINED), body) == _line_cards(_switched_off(_service(_NAMES_MINED)), body)

    @pytest.mark.parametrize(
        "lines",
        [
            ["お客様がお待ちです", "お客様は森にいる", "客が来た"],
            ["社長さんが来た", "社長さんに会った", "社長は森にいる"],
            ["姉上様がいらした", "姉上様に伝えて"],
            # A shop word no dictionary lists: 鯖 keeps its card.
            ["鯖屋さん、こんにちは", "鯖屋さんは優しい人だ", "鯖屋で鯖を買った"],
            # A known name and a title: 王 keeps its card.
            ["葛城王様が来た", "葛城王様に会った", "葛城王は森へ行く"],
        ],
    )
    def test_a_word_before_an_honorific_is_no_name(self, lines: list[str], tmp_path: Path) -> None:
        path = _srt(tmp_path / "words.srt", lines)
        for config in (None, _NAMES_MINED):
            assert _line_cards(_service(config), path) == _line_cards(_switched_off(_service(config)), path)


class TestCalledNames:
    _LINES = ["雷凰！", "雷凰さん！ 逃げるな", "雷凰の剣は雷のように速い", "鋼刃さん、こっちだ", "鋼刃が来た"]

    def test_a_name_called_with_an_honorific_is_one_token(self, tmp_path: Path) -> None:
        path = _srt(tmp_path / "called.srt", self._LINES)
        cards = dict(_line_cards(_service(), path))
        plain = dict(_line_cards(_switched_off(_service()), path))
        assert plain["雷凰！"] == ["雷"] and cards["雷凰！"] == []
        assert cards["雷凰さん！ 逃げるな"] == ["逃げる"]
        # The word 雷 keeps its card; the piece of the name has none.
        assert plain["雷凰の剣は雷のように速い"].count("雷") == 2
        assert cards["雷凰の剣は雷のように速い"] == plain["雷凰の剣は雷のように速い"][1:]
        assert cards["鋼刃が来た"] == ["来る"]

    def test_the_whole_name_is_no_card_where_proper_nouns_are_mined(self, tmp_path: Path) -> None:
        cards = dict(_line_cards(_service(_NAMES_MINED), _srt(tmp_path / "called.srt", self._LINES)))
        assert cards["雷凰！"] == []
        assert cards["鋼刃が来た"] == ["来る"]

    def test_called_once_and_once_with_an_honorific_is_enough(self, tmp_path: Path) -> None:
        lines = ["炎舞！", "炎舞さんが来た", "炎舞の威力は炎より強い"]
        cards = dict(_line_cards(_service(), _srt(tmp_path / "both.srt", lines)))
        assert cards["炎舞の威力は炎より強い"].count("炎") == 1
        assert "舞" not in cards["炎舞の威力は炎より強い"]

    def test_called_once_with_an_honorific_is_enough(self, tmp_path: Path) -> None:
        path = _srt(tmp_path / "address.srt", ["水竜さん！", "水竜が竜の巣に帰った"])
        assert dict(_line_cards(_service(), path))["水竜が竜の巣に帰った"] == ["竜", "巣", "帰る"]

    def test_a_shout_without_an_honorific_is_no_evidence(self, tmp_path: Path) -> None:
        # A move's name is shouted like a person's, and its pieces are words. (Written three times it is a
        # name by repetition, whoever shouts it.)
        path = _srt(tmp_path / "shout.srt", ["雷凰！", "雷凰！ 逃げるな", "森の剣は速い"])
        assert _line_cards(_service(), path) == _line_cards(_switched_off(_service()), path)
        assert "雷" in dict(_line_cards(_service(), path))["雷凰！ 逃げるな"]

    @pytest.mark.parametrize(
        "lines",
        [
            # A title after a name.
            ["柚葉姫！", "柚葉姫！ 待って", "姫は柚葉姫と呼ばれている"],
            # A headword.
            ["新店！", "新店！ 今日から営業だ", "駅前の新店に行った"],
            # A prefix and a word.
            ["元父！", "元父！ 待って", "元父が来た"],
            # A group word.
            ["桜組！", "桜組！ 集合だ", "桜組の先生は桜が好きだ"],
            # Two words shouted together.
            ["火炎剣！", "火炎剣！ くらえ", "火炎剣の炎は熱い"],
        ],
    )
    def test_a_shouted_word_is_no_name(self, lines: list[str], tmp_path: Path) -> None:
        path = _srt(tmp_path / "words.srt", lines)
        for config in (None, _NAMES_MINED):
            assert _line_cards(_service(config), path) == _line_cards(_switched_off(_service(config)), path)


# Katakana words the dictionary lists; the last two are listed but not common.
_KATAKANA_COMMON = (
    "サード",
    "インパクト",
    "サービス",
    "ドリンク",
    "インターナショナル",
    "コミュニケーション",
    "ゲーム",
    "やる",
    "アイス",
    "ベア",
    "ペット",
    "ボトル",
    "ペットボトル",
    "ベリー",
    "スカイ",
    "ハート",
    "ミクロ",
    "リサーチ",
    "キャプテン",
    "フック",
)
_KATAKANA_RARE = ("ライド", "ウォッチ")


def _katakana_service() -> SubtitleParserService:
    spelled = {
        *_HEADWORDS,
        *_KATAKANA_COMMON,
        *_KATAKANA_RARE,
        "剣",
        "速い",
        "船",
        "話",
        "社",
        "勤める",
        "起きる",
        "頼む",
    }
    return SubtitleParserService(
        AnkiMinerConfig(),
        term_lookup=lambda terms: spelled.intersection(terms),
        kana_attest_lookup=lambda forms: {form: form in spelled for form in forms},
        term_common_lookup=lambda terms: {term: term in _KATAKANA_COMMON for term in terms},
        name_piece_rejects=True,
    )


def _fronts(service: SubtitleParserService, text: str) -> list[str]:
    words, _index, _counts = service.parse_text_units(
        [ReadingUnit(text=text, index=0, location_label="t")], want_line_index=False
    )
    return [word.mined_form for word in words]


class TestKatakanaRunsOfWords:
    @pytest.mark.parametrize(
        ("text", "words"),
        [
            ("サードインパクトが起きる", {"サード", "インパクト"}),
            ("サービスドリンクを頼んだ", {"サービス", "ドリンク"}),
            ("インターナショナルコミュニケーションを学ぶ", {"インターナショナル", "コミュニケーション"}),
            ("ゲームヤラれた", {"ゲーム", "やる"}),
        ],
    )
    def test_a_run_of_common_words_is_mined_as_its_words(self, text: str, words: set[str]) -> None:
        assert words <= set(_fronts(_katakana_service(), text))

    @pytest.mark.parametrize(
        ("text", "pieces"),
        [
            ("アイスベアが好きだ", {"アイス", "ベア"}),  # a piece of two kana
            ("ライドウォッチを使え", {"ライド", "ウォッチ"}),  # listed, not common
            ("ペットボトルを捨てる", {"ペット", "ボトル"}),  # the whole is a headword
            ("ベリーベリーうれしい", {"ベリー"}),  # one word said over
            ("スカイハートさんが来た", {"スカイ", "ハート"}),  # an honorific follows
            ("ミクロリサーチ社に勤める", {"ミクロ", "リサーチ"}),  # a one-kanji word follows
            ("ミクロ・リサーチスカイの話", {"リサーチ", "スカイ"}),  # a ・ beside the run
            ("キャプテンフックの船だ", {"キャプテン", "フック"}),  # a title before a name
        ],
    )
    def test_a_run_that_may_be_a_name_stays_unmined(self, text: str, pieces: set[str]) -> None:
        assert not pieces & set(_fronts(_katakana_service(), text))

    def test_without_a_commonness_probe_nothing_changes(self) -> None:
        assert not {"サード", "インパクト"} & set(_fronts(_service(), "サードインパクトが起きる"))

    def test_a_run_the_file_uses_as_a_name_stays_unmined(self, tmp_path: Path) -> None:
        body = ["スカイハートの剣は速い", "サービスドリンクを頼んだ"]
        named = _srt(tmp_path / "named.srt", ["スカイハート！", "スカイハート！ 待って", *body])
        plain = _srt(tmp_path / "plain.srt", body)
        service = _katakana_service()
        # One parser, both files, the named one first: its name does not reach the next file.
        assert dict(_line_cards(service, named))["スカイハートの剣は速い"] == ["剣", "速い"]
        assert dict(_line_cards(service, named))["サービスドリンクを頼んだ"][:2] == ["サービス", "ドリンク"]
        assert dict(_line_cards(service, plain))["スカイハートの剣は速い"] == ["スカイ", "ハート", "剣", "速い"]
        assert dict(_line_cards(service, named))["スカイハートの剣は速い"] == ["剣", "速い"]

    def test_a_katakana_label_makes_a_name_run(self, tmp_path: Path) -> None:
        path = _srt(tmp_path / "label.srt", ["（スカイハート）森へ行こう", "スカイハートの剣は速い"])
        assert dict(_line_cards(_katakana_service(), path))["スカイハートの剣は速い"] == ["剣", "速い"]

    def test_the_count_path_and_the_mining_path_agree(self, tmp_path: Path) -> None:
        path = _srt(tmp_path / "count.srt", ["サードインパクトが起きる", "スカイハートさんが来た"])
        service = _katakana_service()
        counted = service.count_fronts(path)
        assert set(counted) == {word.mined_form for word in service.parse_subtitle_file(path)}
        assert counted["サード"] == 1 and "スカイ" not in counted


def _adjective_service(
    config: AnkiMinerConfig | None = None, *, name_piece_rejects: bool = True
) -> SubtitleParserService:
    """``_service`` with a kana adjective listed, so its stem is recovered as a word."""
    spelled = {*_HEADWORDS, "きよい"}
    return SubtitleParserService(
        config or AnkiMinerConfig(),
        term_lookup=lambda terms: spelled.intersection(terms),
        kana_attest_lookup=lambda forms: {form: form in spelled for form in forms},
        name_piece_rejects=name_piece_rejects,
    )


class TestNamesReadAsAdjectives:
    """UniDic reads some names as an adjective's bare stem (ハク as ハクい): the stem is the name, no card."""

    @pytest.mark.parametrize(
        ("text", "adjective"),
        [
            ("ハク様は川の向こうにいる", "ハクい"),
            ("ハクくん、手を貸して", "ハクい"),
            ("きよさんが笑った", "きよい"),
            ("広ちゃんと海へ行く", "広い"),
        ],
    )
    def test_a_stem_before_a_name_suffix_is_no_card(self, text: str, adjective: str) -> None:
        assert adjective in _fronts(_adjective_service(name_piece_rejects=False), text)
        assert adjective not in _fronts(_adjective_service(), text)
        assert adjective not in _fronts(_adjective_service(_NAMES_MINED), text)

    @pytest.mark.parametrize(
        ("text", "adjective"),
        [
            ("優しい先生に会った", "優しい"),  # an adjective before a noun
            ("白い花がきれいだ", "白い"),
            ("若すぎる人だ", "若い"),  # the stem before another ending
            ("ヤバ、遅刻だ", "ヤバい"),  # the slang stem, alone
        ],
    )
    def test_an_adjective_stays_a_card(self, text: str, adjective: str) -> None:
        assert adjective in _fronts(_adjective_service(), text)

    _CALLED = ["ハク様は川の向こうにいる", "ハク！", "やっぱりハクだ", "ハクね、ありがとう"]

    def test_a_katakana_stem_the_file_calls_by_name_is_no_card_anywhere(self, tmp_path: Path) -> None:
        cards = dict(_line_cards(_adjective_service(), _srt(tmp_path / "called.srt", self._CALLED)))
        assert cards["やっぱりハクだ"] == []
        assert "ハクい" not in cards["ハクね、ありがとう"]
        # The line alone is no evidence.
        assert "ハクい" in _fronts(_adjective_service(), "やっぱりハクだ")

    def test_a_katakana_label_is_evidence_too(self, tmp_path: Path) -> None:
        path = _srt(tmp_path / "label.srt", ["（ハク）森へ行こう", "やっぱりハクだ"])
        assert dict(_line_cards(_adjective_service(), path))["やっぱりハクだ"] == []

    @pytest.mark.parametrize(
        "lines",
        [
            # Called alone twice and never with an honorific: the slang word.
            ["ヤバ！", "ヤバ、遅刻だ"],
            ["ハク！", "ハク！ 待って", "やっぱりハクだ"],
        ],
    )
    def test_a_run_the_file_never_calls_with_an_honorific_keeps_its_card(
        self, lines: list[str], tmp_path: Path
    ) -> None:
        path = _srt(tmp_path / "plain.srt", lines)
        assert _line_cards(_adjective_service(), path) == _line_cards(_switched_off(_adjective_service()), path)

    def test_the_count_path_and_the_mining_path_agree(self, tmp_path: Path) -> None:
        path = _srt(tmp_path / "count.srt", [*self._CALLED, "広ちゃんの家は広い"])
        service = _adjective_service()
        counted = service.count_fronts(path)
        assert set(counted) == {word.mined_form for word in service.parse_subtitle_file(path)}
        assert "ハクい" not in counted and counted["広い"] == 1


def _verb_service(config: AnkiMinerConfig | None = None, *, name_piece_rejects: bool = True) -> SubtitleParserService:
    """``_service`` with the verbs the tagger reads names as listed, so a kana verb is recovered as a word."""
    spelled = {
        *_HEADWORDS,
        *("あく", "のびる", "めぐる", "ゆめみる", "つれる", "のぼる", "すむ", "うかぶ", "連れる", "頑張り屋"),
    }
    return SubtitleParserService(
        config or AnkiMinerConfig(),
        term_lookup=lambda terms: spelled.intersection(terms),
        kana_attest_lookup=lambda forms: {form: form in spelled for form in forms},
        name_piece_rejects=name_piece_rejects,
    )


class TestNamesReadAsVerbs:
    """UniDic reads some names before a name suffix as a verb form (あき as あく): the verb is no card."""

    @pytest.mark.parametrize(
        ("text", "verb"),
        [
            ("今日あきちゃんに会った", "あく"),
            ("ゆめみちゃん、おはよう", "ゆめみる"),
            ("のびちゃん、待って", "のびる"),
            ("めぐるさんに会った", "めぐる"),
            ("ナリさんに会った", "ナル"),
        ],
    )
    def test_a_verb_before_a_name_suffix_is_no_card(self, text: str, verb: str) -> None:
        assert verb in _fronts(_verb_service(name_piece_rejects=False), text)
        assert verb not in _fronts(_verb_service(), text)
        assert verb not in _fronts(_verb_service(_NAMES_MINED), text)

    @pytest.mark.parametrize(
        ("text", "word"),
        [
            ("お連れ様がお待ちです", "連れる"),  # a stem written with okurigana
            ("おつれ様がお待ちです", "つれる"),  # a stem after the polite prefix
            ("おのぼりさんみたいだ", "のぼる"),
            ("頑張り屋さんですね", "頑張り屋"),
            ("裏切りくんが来た", "裏切る"),
            ("ほら、見ちゃんない", "見る"),  # a contracted て form
            ("ただでは済まさん", "済む"),  # the dialect negative, cut 済ま|さん
            ("海にうかぶ君を見た", "うかぶ"),  # the pronoun after a relative clause
            ("あの人がすむ家だ", "すむ"),
        ],
    )
    def test_a_verb_of_the_line_stays_a_card(self, text: str, word: str) -> None:
        before = _fronts(_verb_service(name_piece_rejects=False), text)
        assert word in before
        assert _fronts(_verb_service(), text) == before


class TestKanjiBeforeAName:
    """A one-kanji noun glued before a person's name in kanji is the name's first piece (桶|次郎), no card."""

    @pytest.mark.parametrize(
        ("text", "piece"),
        [("桶次郎が笑う", "桶"), ("樽次郎が来た", "樽"), ("柱治郎が笑う", "柱")],
    )
    def test_the_piece_is_no_card(self, text: str, piece: str) -> None:
        assert piece in _fronts(_service(name_piece_rejects=False), text)
        assert piece not in _fronts(_service(), text)
        assert piece not in _fronts(_service(_NAMES_MINED), text)

    @pytest.mark.parametrize(
        ("text", "word"),
        [
            # Before a name in katakana the noun is a title or a kin word.
            ("我らの王ルドルフだ", "王"),
            ("娘マリアが歌う", "娘"),
            # A prefix word before a family name.
            ("元村井家の者だ", "元"),
            ("前村井社長が来た", "前"),
        ],
    )
    def test_a_title_or_a_prefix_keeps_its_card(self, text: str, word: str) -> None:
        assert word in _fronts(_service(), text)

    def test_the_count_path_and_the_mining_path_agree(self, tmp_path: Path) -> None:
        path = _srt(tmp_path / "count.srt", ["桶次郎が笑う", "桶に水を入れた"])
        service = _service()
        counted = service.count_fronts(path)
        assert set(counted) == {word.mined_form for word in service.parse_subtitle_file(path)}
        assert counted["桶"] == 1


# Hiragana words the dictionary lists, and katakana spellings it lists as they are.
_NATIVE_WORDS = ("あんた", "あなた", "ざっくり", "これ", "それ", "その", "ゆき", "あり", "サイコ", "アリ", "コーヒー")


def _native_service() -> SubtitleParserService:
    spelled = {*_HEADWORDS, *_NATIVE_WORDS}
    return SubtitleParserService(
        AnkiMinerConfig(),
        term_lookup=lambda terms: spelled.intersection(terms),
        kana_attest_lookup=lambda forms: {form: form in spelled for form in forms},
        name_piece_rejects=True,
    )


class TestKatakanaNativeWords:
    @pytest.mark.parametrize(
        ("text", "katakana", "front"),
        [
            ("アンタの番だ", "アンタ", "あんた"),
            ("アナタは優しい", "アナタ", "あなた"),
            ("ザックリ言うと", "ザックリ", "ざっくり"),
            ("コレはアレだ", "コレ", "これ"),
            ("ソレは違う", "ソレ", "それ"),
        ],
    )
    def test_a_closed_class_word_in_katakana_is_the_hiragana_word(self, text: str, katakana: str, front: str) -> None:
        fronts = _fronts(_native_service(), text)
        assert front in fronts and katakana not in fronts

    def test_the_card_carries_the_hiragana_front_and_reading(self) -> None:
        words, _index, _counts = _native_service().parse_text_units(
            [ReadingUnit(text="アンタの番だ", index=0, location_label="t")], want_line_index=False
        )
        word = next(word for word in words if word.surface == "アンタ")
        assert (word.mined_form, word.expression_reading, word.expression_furigana) == ("あんた", "あんた", "あんた")

    @pytest.mark.parametrize(
        ("text", "fold"),
        [
            ("ソノが来た", "その"),  # two kana: as often a name
            ("ユキさんが来た", "ゆき"),  # a name
            ("アリが歩く", "あり"),  # a noun, and a listed katakana spelling
            ("サイコな男だ", "さいこ"),  # a listed katakana spelling
            ("コーヒーを飲む", "こーひー"),  # a loanword
            ("アナタ様の番だ", "あなた"),  # an honorific follows
            ("アンタ・ガタの話", "あんた"),  # a ・ beside it
        ],
    )
    def test_a_name_or_a_loanword_keeps_its_katakana(self, text: str, fold: str) -> None:
        assert fold not in _fronts(_native_service(), text)

    def test_the_count_path_and_the_mining_path_agree(self, tmp_path: Path) -> None:
        path = _srt(tmp_path / "native.srt", ["アンタの番だ", "コレはアレだ"])
        service = _native_service()
        counted = service.count_fronts(path)
        assert set(counted) == {word.mined_form for word in service.parse_subtitle_file(path)}
        assert counted["あんた"] == 1 and counted["これ"] == 1
