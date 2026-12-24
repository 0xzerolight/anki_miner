"""Tests for number + counter cards (Settings → Word Filters → Mine numbers with counters)."""

from dataclasses import replace

import pytest

from anki_miner.models.reading import ReadingUnit
from anki_miner.services.definition_service import DefinitionService
from anki_miner.services.number_counters import counter_of, counter_reading, parse_number
from anki_miner.services.subtitle_parser import PARSE_RELEVANT_CONFIG_FIELDS, SubtitleParserService


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("3", 3),
        ("１０", 10),
        ("二十", 20),
        ("三百五十", 350),
        ("一万二千", 12000),
        ("二〇二四", 2024),
        ("10万", 100_000),
    ],
)
def test_parses_digit_kanji_and_mixed_numerals(text, value):
    assert parse_number(text) == value


@pytest.mark.parametrize("text", ["", "三日月", "1.5", "百a"])
def test_rejects_what_is_not_a_numeral(text):
    assert parse_number(text) is None


@pytest.mark.parametrize(
    ("number", "counter", "reading"),
    [
        # Gemination and the h-row's p/b (本, 分, 匹, 杯).
        (1, "本", "いっぽん"),
        (3, "本", "さんぼん"),
        (4, "本", "よんほん"),
        (6, "本", "ろっぽん"),
        (20, "本", "にじゅっぽん"),
        (300, "本", "さんびゃっぽん"),
        (1000, "本", "せんぼん"),
        (3, "分", "さんぷん"),
        (4, "分", "よんぷん"),
        (5, "分", "ごふん"),
        (3, "匹", "さんびき"),
        (3, "杯", "さんばい"),
        # k-row: gemination, and 階's voiced さんがい.
        (1, "個", "いっこ"),
        (8, "個", "はっこ"),
        (6, "回", "ろっかい"),
        (3, "階", "さんがい"),
        (1, "か月", "いっかげつ"),
        # s-row and the whole-number readings.
        (1, "歳", "いっさい"),
        (20, "歳", "はたち"),
        (100, "歳", "ひゃくさい"),
        (1, "人", "ひとり"),
        (2, "人", "ふたり"),
        (4, "人", "よにん"),
        (14, "人", "じゅうよにん"),
        (4, "時", "よじ"),
        (7, "時", "しちじ"),
        (9, "時", "くじ"),
        (4, "月", "しがつ"),
        (3, "日", "みっか"),
        (20, "日", "はつか"),
        (17, "日", "じゅうしちにち"),
        (4, "年", "よねん"),
        (4, "円", "よえん"),
        (10_000, "円", "いちまんえん"),
        (3, "つ", "みっつ"),
        (4, "名", "よんめい"),
    ],
)
def test_reads_the_counter_with_its_sound_changes(number, counter, reading):
    assert counter_reading(number, counter) == reading


@pytest.mark.parametrize(("number", "counter"), [(13, "月"), (11, "つ"), (0, "人"), (3, "枚目"), (3, "足")])
def test_no_reading_outside_the_table(number, counter):
    assert counter_reading(number, counter) is None


def test_names_the_counter_of_a_front_for_its_definition():
    assert counter_of("4人") == "人"
    assert counter_of("３ヶ月") == "ヶ月"
    assert counter_of("人") is None
    assert counter_of("先日") is None


def test_the_lookup_ladder_tries_the_counter_first():
    assert DefinitionService._fallback_candidates("4人", "", None)[0] == ("人", 0)


def test_the_setting_is_parse_relevant():
    # It changes the cached line state, so a reused parser must match it.
    assert "mine_number_counters" in PARSE_RELEVANT_CONFIG_FIELDS


def _words(test_config, on, *lines):
    config = replace(test_config, mine_number_counters=on)
    service = SubtitleParserService(config, kana_attest_lookup=lambda forms: dict.fromkeys(forms, True))
    units = [ReadingUnit(text=line, index=i, location_label="t") for i, line in enumerate(lines)]
    words, _index, _counts = service.parse_text_units(units, want_line_index=False)
    return words


def _mine(test_config, on, *lines):
    return {word.mined_form: word.expression_reading for word in _words(test_config, on, *lines)}


class TestMining:
    def test_mines_a_number_and_its_counter_with_the_setting_on(self, test_config):
        fronts = _mine(test_config, True, "4人来た", "３本ある", "１つずつ")
        assert fronts["4人"] == "よにん"
        assert fronts["３本"] == "さんぼん"
        assert fronts["１つ"] == "ひとつ"

    def test_leaves_numbers_alone_with_the_setting_off(self, test_config):
        fronts = _mine(test_config, False, "4人来た", "3年経った")
        assert "4人" not in fronts and "3年" not in fronts
        assert "年" in fronts  # today's behaviour: the counter alone

    def test_joins_a_numeral_split_over_tokens(self, test_config):
        assert _mine(test_config, True, "三百五十円")["三百五十円"] == "さんびゃくごじゅうえん"

    def test_leaves_a_fraction(self, test_config):
        assert not any(front.startswith("3分") for front in _mine(test_config, True, "3分の1"))

    @pytest.mark.parametrize(("line", "front"), [("5分間の休憩", "5分"), ("10分間の猶予", "10分")])
    def test_minutes_before_kan_no_are_no_fraction(self, test_config, line, front):
        fronts = _mine(test_config, True, line)
        assert fronts[front] == {"5分": "ごふん", "10分": "じゅっぷん"}[front]
        assert "分間" not in fronts

    @pytest.mark.parametrize("line", ["2,3日で戻る", "５，６人いた", "1,8秒間だけ", "二，三日で戻る", "12,34人"])
    def test_a_comma_that_groups_no_thousands_joins_nothing(self, test_config, line):
        # 2,3日 is 'two or three days', not 23.
        assert not any(w.surface[0] in "125５二" for w in _words(test_config, True, line))

    @pytest.mark.parametrize(
        ("line", "reading"),
        [
            ("1,200円", "せんにひゃくえん"),
            ("１，２００円", "せんにひゃくえん"),
            ("一，二〇〇円", "せんにひゃくえん"),
            ("1,234,567円", "ひゃくにじゅうさんまんよんせんごひゃくろくじゅうななえん"),
        ],
    )
    def test_a_comma_between_thousands_stays_in_the_number(self, test_config, line, reading):
        assert _mine(test_config, True, line)[line] == reading

    def test_never_merges_across_a_space(self, test_config):
        assert "一人" not in _mine(test_config, True, "一 人")

    @pytest.mark.parametrize(("line", "wrong"), [("1,500円です", "500円"), ("1.5時間", "5時間"), ("第3回", "3回")])
    def test_never_merges_the_tail_of_a_longer_number(self, test_config, line, wrong):
        # unidic splits 1,500 and 1.5 at the separator and 第3回 after 第.
        assert wrong not in _mine(test_config, True, line)

    def test_a_merged_quantity_ends_its_number(self, test_config):
        # R4b-002: the suffix pass's 一つ/二つ keeps the numeral tag; the next
        # numeral starts its own quantity instead of extending 一つ into 一つ百.
        fronts = _mine(test_config, True, "一つ百円です", "二つ三つ持ってきて")
        assert fronts["一つ"] == "ひとつ"
        assert fronts["百円"] == "ひゃくえん"
        assert fronts["二つ"] == "ふたつ"
        assert fronts["三つ"] == "みっつ"

    def test_the_sentence_reads_the_counter_as_the_card_does(self, test_config):
        word = next(w for w in _words(test_config, True, "ペンが三本ある") if w.mined_form == "三本")
        assert word.expression_reading == "さんぼん"
        assert "三本[さんぼん]" in word.sentence_furigana
        assert "さんぼん" in word.sentence_reading

    @pytest.mark.parametrize(("line", "front"), [("5分で着く。", "5分"), ("10分で終わる。", "10分")])
    def test_reads_minutes_before_de(self, test_config, line, front):
        # unidic tags 分 before で 副詞可能 read ブン ('part'), not the counter.
        word = next(w for w in _words(test_config, True, line) if w.mined_form == front)
        assert word.expression_reading == {"5分": "ごふん", "10分": "じゅっぷん"}[front]
        assert f"{front}[{word.expression_reading}]" in word.sentence_furigana
        assert "分" not in _mine(test_config, True, line)

    @pytest.mark.parametrize(
        ("line", "month", "day"), [("4月1日に会おう。", "4月", "1日"), ("12月1日が誕生日。", "12月", "1日")]
    )
    def test_reads_the_first_of_a_month_as_the_date(self, test_config, line, month, day):
        words = {w.mined_form: w for w in _words(test_config, True, line)}
        assert words[month].expression_reading == {"4月": "しがつ", "12月": "じゅうにがつ"}[month]
        assert words[day].expression_reading == "ついたち"
        assert f"{day}[ついたち]" in words[day].sentence_furigana

    @pytest.mark.parametrize("line", ["1日で終わる。", "3か月1日かかった。"])
    def test_one_day_not_after_a_month_stays_ichinichi(self, test_config, line):
        assert _mine(test_config, True, line)["1日"] == "いちにち"
