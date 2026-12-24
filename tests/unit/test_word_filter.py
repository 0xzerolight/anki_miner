"""Tests for word_filter service."""

import dataclasses
import re
import unicodedata

import pytest

from anki_miner.languages.registry import get_profile
from anki_miner.languages.switching import switch_language
from anki_miner.models import LineLemmas
from anki_miner.models.reading import ReadingUnit
from anki_miner.models.word import TokenizedWord
from anki_miner.services.word_filter import (
    CUE_JOINER,
    WordFilterService,
    find_cue_index,
    lemma_names_front,
    merge_cue_window,
    whitelist_hits,
    whitelisted_keys,
)
from anki_miner.services.word_list_service import WordListService
from anki_miner.utils import wrap_target_plain


def create_word(
    lemma: str,
    surface: str = None,
    sentence: str = "Test sentence",
    pos: str | None = None,
    orth_base: str = "",
) -> TokenizedWord:
    """Helper to create a TokenizedWord for testing."""
    return TokenizedWord(
        surface=surface or lemma,
        lemma=lemma,
        reading="",
        sentence=sentence,
        start_time=0.0,
        end_time=1.0,
        duration=1.0,
        pos=pos,
        orth_base=orth_base,
    )


class TestWordFilterService:
    """Tests for WordFilterService."""

    @pytest.fixture
    def service(self, test_config):
        """Create a WordFilterService instance."""
        return WordFilterService(test_config)

    class TestFilterUnknown:
        """Tests for filter_unknown method."""

        def test_known_forms_probes_with_the_same_fold_as_filter_unknown(self, test_config):
            """The not-mined report asks which bare card fronts are known."""
            service = WordFilterService(test_config, dedup_fold=str.casefold)
            assert service.known_forms(["Essen", "laufen", "ちょっと"], {"essen", "ちょっと"}) == {"Essen", "ちょっと"}

        def test_filters_known_lemmas(self, test_config):
            """Should filter out words with known lemmas."""
            service = WordFilterService(test_config)
            words = [
                create_word("知る"),
                create_word("食べる"),
                create_word("新しい"),
            ]
            existing = {"知る", "食べる"}

            result = service.filter_unknown(words, existing)

            assert len(result) == 1
            assert result[0].lemma == "新しい"

        def test_does_not_filter_by_surface_form(self, test_config):
            """Legacy verb surface-form cards do not block re-mining as lemma.

            ``filter_unknown`` compares by ``mined_form`` (lemma for verbs).
            A legacy Anki card with Expression == 知った matches the surface
            string 知った, not the verb's lemma 知る; mining the verb under
            its dictionary form is allowed until that lemma itself enters
            the collection.
            """
            service = WordFilterService(test_config)
            words = [
                create_word("知る", "知った", pos="動詞"),
                create_word("食べる", "食べた", pos="動詞"),
            ]
            existing = {"知った"}  # legacy surface-form card

            result = service.filter_unknown(words, existing)

            # Both pass: mined_form for verbs == lemma, neither in `existing`.
            assert len(result) == 2
            assert {w.lemma for w in result} == {"知る", "食べる"}

        def test_filters_noun_when_lemma_differs_from_surface(self, test_config):
            """Regression: noun whose unidic lemma differs from its surface must
            be blocked when its mined_form (the surface) already exists in Anki.

            unidic-lite maps the noun surface 豪腕 to lemma 剛腕 (homograph
            quirk; Issue #5). The card's Expression field is mined_form
            (surface for nouns), so existing_vocabulary contains 豪腕, and
            filtering on lemma alone would let a duplicate through and
            trigger an AnkiConnect duplicate error at addNotes time.
            """
            service = WordFilterService(test_config)
            words = [create_word(lemma="剛腕", surface="豪腕", pos="名詞")]
            existing = {"豪腕"}

            result = service.filter_unknown(words, existing)

            assert result == []

        def test_empty_existing_vocabulary(self, test_config):
            """Should return all words when existing vocabulary is empty."""
            service = WordFilterService(test_config)
            words = [
                create_word("知る"),
                create_word("食べる"),
            ]

            result = service.filter_unknown(words, set())

            assert len(result) == 2

        def test_empty_words_list(self, test_config):
            """Should return empty list when no words provided."""
            service = WordFilterService(test_config)

            result = service.filter_unknown([], {"知る"})

            assert result == []

        def test_kana_spelling_of_known_kanji_lemma_is_known(self, test_config):
            """Kana-spelled verb folds to its kanji lemma when that card exists.

            Subtitle spells the verb in kana (うなずく), so ``mined_form`` is the
            kana orthBase; the existing Anki card front is the kanji lemma 頷く.
            With ``known_words_match_kana_variants`` on (default), the kana-only
            mined_form falls back to a lemma membership check and the word is
            treated as known instead of minting a same-lexeme duplicate.
            """
            service = WordFilterService(test_config)
            words = [create_word(lemma="頷く", surface="うなずい", pos="動詞", orth_base="うなずく")]
            existing = {"頷く"}

            result = service.filter_unknown(words, existing)

            assert result == []

        def test_kana_fold_disabled_keeps_exact_match_only(self, test_config):
            """Setting off restores the pre-fix exact ``mined_form`` behavior."""
            import dataclasses

            config = dataclasses.replace(test_config, known_words_match_kana_variants=False)
            service = WordFilterService(config)
            words = [create_word(lemma="頷く", surface="うなずい", pos="動詞", orth_base="うなずく")]
            existing = {"頷く"}

            result = service.filter_unknown(words, existing)

            assert len(result) == 1

        def test_kanji_variant_homograph_never_folds_to_lemma(self, test_config):
            """Kanji-spelled variants keep the exact-match rule (Issue #19/#5).

            unidic's canonical lemma collapses kanji variants (殺る→遣る); a
            learner who knows 遣る does not know 殺る, so a kanji mined_form must
            never fall back to the lemma even with the kana-fold setting on.
            """
            service = WordFilterService(test_config)
            words = [create_word(lemma="遣る", surface="殺る", pos="動詞", orth_base="殺る")]
            existing = {"遣る"}

            result = service.filter_unknown(words, existing)

            assert len(result) == 1

        def test_mixed_script_kana_tail_noun_not_folded(self, test_config):
            """Mixed kanji+kana spellings (子ども, lemma 子供) are not kana-only
            and stay on the exact-match rule."""
            service = WordFilterService(test_config)
            words = [create_word(lemma="子供", surface="子ども", pos="名詞")]
            existing = {"子供"}

            result = service.filter_unknown(words, existing)

            assert len(result) == 1

        def test_pure_kana_noun_folds_to_known_kanji_lemma(self, test_config):
            """A pure-kana noun surface (ともだち, lemma 友達) folds too — the
            rule is script-gated, not POS-gated."""
            service = WordFilterService(test_config)
            words = [create_word(lemma="友達", surface="ともだち", pos="名詞")]
            existing = {"友達"}

            result = service.filter_unknown(words, existing)

            assert result == []

    class TestFilterByFrequency:
        """Tests for filter_by_frequency method."""

        def _word_with_freq(self, lemma, rank):
            """Helper to create a word with a frequency rank."""
            word = create_word(lemma)
            word.frequency_rank = rank
            return word

        def test_keeps_words_within_rank(self, test_config):
            """Should keep words within the max frequency rank."""
            service = WordFilterService(test_config)
            words = [
                self._word_with_freq("の", 1),
                self._word_with_freq("食べる", 500),
                self._word_with_freq("飲む", 1000),
            ]

            result = service.filter_by_frequency(words, max_rank=1000)
            assert len(result) == 3

        def test_removes_words_above_rank(self, test_config):
            """Should remove words ranked above the threshold."""
            service = WordFilterService(test_config)
            words = [
                self._word_with_freq("の", 1),
                self._word_with_freq("食べる", 500),
                self._word_with_freq("稀な単語", 50000),
            ]

            result = service.filter_by_frequency(words, max_rank=10000)
            assert len(result) == 2
            assert all(w.frequency_rank <= 10000 for w in result)

        def test_removes_words_with_no_rank_data(self, test_config):
            """Words without frequency data should be excluded when a cutoff is active (Issue #34)."""
            service = WordFilterService(test_config)
            words = [
                self._word_with_freq("の", 1),
                create_word("不明"),  # No frequency rank (None)
            ]

            result = service.filter_by_frequency(words, max_rank=5000)
            assert len(result) == 1
            assert result[0].lemma == "の"

        def test_categorical_only_word_dropped_under_cutoff(self, test_config):
            """A word ranked ONLY by a word-based (categorical) source has
            frequency_rank None (the sentinel is excluded from min), so an active
            cutoff drops it — the documented categorical-only + cutoff behavior."""
            service = WordFilterService(test_config)
            words = [
                self._word_with_freq("食べる", 500),
                create_word("Ｎ５語"),  # categorical-only -> frequency_rank None
            ]
            result = service.filter_by_frequency(words, max_rank=5000)
            assert [w.lemma for w in result] == ["食べる"]

        def test_no_filtering_keeps_unranked_words(self, test_config):
            """max_rank=0 disables filtering entirely; unranked words pass through."""
            service = WordFilterService(test_config)
            words = [self._word_with_freq("の", 1), create_word("不明")]
            assert len(service.filter_by_frequency(words, max_rank=0)) == 2

        def test_no_filtering_when_max_rank_zero(self, test_config):
            """Should return all words when max_rank is 0."""
            service = WordFilterService(test_config)
            words = [
                self._word_with_freq("の", 1),
                self._word_with_freq("稀", 99999),
            ]

            result = service.filter_by_frequency(words, max_rank=0)
            assert len(result) == 2

        def test_no_filtering_when_max_rank_none(self, test_config):
            """Should return all words when max_rank is None."""
            service = WordFilterService(test_config)
            words = [
                self._word_with_freq("の", 1),
                self._word_with_freq("稀", 99999),
            ]

            result = service.filter_by_frequency(words, max_rank=None)
            assert len(result) == 2

        def test_empty_list(self, test_config):
            """Should return empty list when no words provided."""
            service = WordFilterService(test_config)
            result = service.filter_by_frequency([], max_rank=5000)
            assert result == []

        def test_min_rank_drops_the_most_common_words(self, test_config):
            """The minimum drops the common end: rank 5 goes, rank 3000 stays."""
            service = WordFilterService(test_config)
            common = self._word_with_freq("の", 5)
            mid = self._word_with_freq("猫", 3000)

            result = service.filter_by_frequency([common, mid], min_rank=1000)

            assert result == [mid]

        def test_min_rank_is_inclusive(self, test_config):
            """A word sitting exactly on the minimum is inside the band."""
            service = WordFilterService(test_config)
            edge = self._word_with_freq("猫", 1000)

            assert service.filter_by_frequency([edge], min_rank=1000) == [edge]

        def test_min_and_max_keep_only_the_band(self, test_config):
            """Both ends set: only the words between them survive."""
            service = WordFilterService(test_config)
            common = self._word_with_freq("の", 5)
            mid = self._word_with_freq("猫", 3000)
            rare = self._word_with_freq("稀な単語", 90000)

            result = service.filter_by_frequency([common, mid, rare], 10000, min_rank=1000)

            assert result == [mid]

        def test_unranked_words_are_dropped_by_default(self, test_config):
            """Issue #34 default holds for either end of the band."""
            service = WordFilterService(test_config)
            unranked = self._word_with_freq("稀な単語", None)

            assert service.filter_by_frequency([unranked], min_rank=1000) == []
            assert service.filter_by_frequency([unranked], 10000) == []

        def test_keep_unranked_keeps_words_with_no_rank(self, test_config):
            """The opt-in keeps unranked words without weakening the bounds."""
            service = WordFilterService(test_config)
            unranked = self._word_with_freq("稀な単語", None)
            common = self._word_with_freq("の", 5)

            result = service.filter_by_frequency([unranked, common], min_rank=1000, keep_unranked=True)

            assert result == [unranked]

        def test_keep_unranked_is_inert_when_no_bound_is_set(self, test_config):
            """No band at all short-circuits before the unranked question."""
            service = WordFilterService(test_config)
            words = [self._word_with_freq("稀な単語", None)]

            assert service.filter_by_frequency(words, 0, min_rank=0, keep_unranked=False) == words

        def test_an_inverted_band_keeps_nothing(self, test_config):
            """min > max is prevented in the UI; the filter must not invert on it."""
            service = WordFilterService(test_config)
            words = [self._word_with_freq("猫", 3000)]

            assert service.filter_by_frequency(words, 1000, min_rank=5000) == []

    class TestFilterByWordLists:
        """Tests for filter_by_word_lists method."""

        def test_removes_blacklisted_words(self, test_config, tmp_path):
            """Should remove words on the blacklist."""
            bl = tmp_path / "bl.txt"
            bl.write_text("食べる\n", encoding="utf-8")
            wls = WordListService(blacklist_path=bl)
            wls.load()

            service = WordFilterService(test_config)
            words = [create_word("食べる"), create_word("飲む")]

            result = service.filter_by_word_lists(words, wls)
            assert len(result) == 1
            assert result[0].lemma == "飲む"

        def test_ignores_whitelist(self, test_config, tmp_path):
            """filter_by_word_lists no longer consults the whitelist: a word on
            BOTH lists is still dropped here. Whitelist rescue moved upstream to
            partition_whitelisted (force-include), so this method is blacklist-only."""
            bl = tmp_path / "bl.txt"
            bl.write_text("食べる\n", encoding="utf-8")
            wl = tmp_path / "wl.txt"
            wl.write_text("食べる\n", encoding="utf-8")
            wls = WordListService(blacklist_path=bl, whitelist_path=wl)
            wls.load()

            service = WordFilterService(test_config)
            words = [create_word("食べる")]

            result = service.filter_by_word_lists(words, wls)
            assert result == []

        def test_empty_list(self, test_config, tmp_path):
            """Should return empty list for empty input."""
            wls = WordListService()
            wls.load()

            service = WordFilterService(test_config)
            result = service.filter_by_word_lists([], wls)
            assert result == []

        def test_blacklists_on_mined_form_not_lemma(self, test_config, tmp_path):
            """Blacklisting a kanji-variant card front (賭ける) drops that card but
            NOT its distinct homograph. UniDic collapses 賭ける's lemma to 掛ける,
            so keying on lemma alone ignored the blacklist entry (Bug F3)."""
            bl = tmp_path / "bl.txt"
            bl.write_text("賭ける\n", encoding="utf-8")
            wls = WordListService(blacklist_path=bl)
            wls.load()

            service = WordFilterService(test_config)
            # 賭ける card: mined_form == orth_base == 賭ける, lemma collapsed to 掛ける.
            kakeru_bet = TokenizedWord(
                surface="賭ける",
                lemma="掛ける",
                reading="かける",
                sentence="Test",
                start_time=0.0,
                end_time=1.0,
                duration=1.0,
                orth_base="賭ける",
                pos="動詞",
            )
            # Distinct homograph 掛ける: mined_form == lemma == 掛ける.
            kakeru_hang = TokenizedWord(
                surface="掛ける",
                lemma="掛ける",
                reading="かける",
                sentence="Test",
                start_time=0.0,
                end_time=1.0,
                duration=1.0,
                orth_base="掛ける",
                pos="動詞",
            )

            result = service.filter_by_word_lists([kakeru_bet, kakeru_hang], wls)
            assert [w.mined_form for w in result] == ["掛ける"]

        def test_blacklisted_lemma_spares_a_front_with_other_kanji(self, test_config, tmp_path):
            """Blacklisting 返る keeps 帰る: UniDic files 帰る under the lemma 返る,
            but its kanji says it is another word."""
            bl = tmp_path / "bl.txt"
            bl.write_text("返る\n", encoding="utf-8")
            wls = WordListService(blacklist_path=bl)
            wls.load()

            kaeru_home = create_word("返る", surface="帰る", pos="動詞", orth_base="帰る")
            kaeru_back = create_word("返る", pos="動詞", orth_base="返る")

            result = WordFilterService(test_config).filter_by_word_lists([kaeru_home, kaeru_back], wls)
            assert [w.mined_form for w in result] == ["帰る"]

        def test_blacklisted_lemma_drops_its_kana_spelling(self, test_config, tmp_path):
            """Blacklisting 分かる still drops わかる: a kana front writes no kanji
            the lemma lacks, so the lemma names it."""
            bl = tmp_path / "bl.txt"
            bl.write_text("分かる\n", encoding="utf-8")
            wls = WordListService(blacklist_path=bl)
            wls.load()

            wakaru = create_word("分かる", surface="わかっ", pos="動詞", orth_base="わかる")

            assert WordFilterService(test_config).filter_by_word_lists([wakaru], wls) == []

        def test_decomposed_blacklist_matches_composed_mined_form(self, test_config, tmp_path):
            bl = tmp_path / "bl.txt"
            bl.write_text(unicodedata.normalize("NFD", "がくせい") + "\n", encoding="utf-8")
            wls = WordListService(blacklist_path=bl)
            wls.load()

            service = WordFilterService(test_config)

            assert service.filter_by_word_lists([create_word("がくせい")], wls) == []

    class TestPartitionWhitelisted:
        """Tests for partition_whitelisted (whitelist force-include split)."""

        def test_splits_by_lemma(self, test_config, tmp_path):
            """Whitelisted lemmas go to forced, everything else to rest."""
            wl = tmp_path / "wl.txt"
            wl.write_text("食べる\n", encoding="utf-8")
            wls = WordListService(whitelist_path=wl)
            wls.load()

            service = WordFilterService(test_config)
            words = [create_word("食べる"), create_word("飲む")]

            forced, rest = service.partition_whitelisted(words, wls)
            assert [w.lemma for w in forced] == ["食べる"]
            assert [w.lemma for w in rest] == ["飲む"]

        def test_empty_whitelist_everything_in_rest(self, test_config, tmp_path):
            """With no whitelist, all words land in rest and forced is empty."""
            wls = WordListService()
            wls.load()

            service = WordFilterService(test_config)
            words = [create_word("食べる"), create_word("飲む")]

            forced, rest = service.partition_whitelisted(words, wls)
            assert forced == []
            assert [w.lemma for w in rest] == ["食べる", "飲む"]

        def test_force_includes_kanji_variant_on_mined_form(self, test_config, tmp_path):
            """Whitelisting the card front (賭ける) force-includes it even though
            UniDic collapses its lemma to 掛ける. Keying on lemma alone left the
            whitelist entry dead (Bug F3)."""
            wl = tmp_path / "wl.txt"
            wl.write_text("賭ける\n", encoding="utf-8")
            wls = WordListService(whitelist_path=wl)
            wls.load()

            service = WordFilterService(test_config)
            kakeru_bet = TokenizedWord(
                surface="賭ける",
                lemma="掛ける",
                reading="かける",
                sentence="Test",
                start_time=0.0,
                end_time=1.0,
                duration=1.0,
                orth_base="賭ける",
                pos="動詞",
            )
            other = create_word("飲む")

            forced, rest = service.partition_whitelisted([kakeru_bet, other], wls)
            assert [w.mined_form for w in forced] == ["賭ける"]
            assert [w.mined_form for w in rest] == ["飲む"]

        def test_lemma_with_other_kanji_does_not_force_the_front(self, test_config, tmp_path):
            """Whitelist-only mining (a 0-10 frequency band): 返る on the list must
            not force-include 帰る, whose UniDic lemma is 返る. 持ち帰る on the list
            names only itself."""
            wl = tmp_path / "wl.txt"
            wl.write_text("返る\n持ち帰る\n", encoding="utf-8")
            wls = WordListService(whitelist_path=wl)
            wls.load()

            kaeru = create_word("返る", surface="帰る", pos="動詞", orth_base="帰る")
            mochikaeru = create_word("持ち帰る", surface="持ち帰っ", pos="動詞", orth_base="持ち帰る")

            forced, rest = WordFilterService(test_config).partition_whitelisted([kaeru, mochikaeru], wls)
            assert [w.mined_form for w in forced] == ["持ち帰る"]
            assert [w.mined_form for w in rest] == ["帰る"]

        def test_lemma_forces_its_kana_and_okurigana_spellings(self, test_config, tmp_path):
            """A kana front (わかる), a kana-mixed front (のみ込む) and an okurigana
            variant (呼ばる) are still forced through the lemma the list holds."""
            wl = tmp_path / "wl.txt"
            wl.write_text("分かる\n飲み込む\n呼ぶ\n", encoding="utf-8")
            wls = WordListService(whitelist_path=wl)
            wls.load()

            words = [
                create_word("分かる", surface="わかっ", pos="動詞", orth_base="わかる"),
                create_word("飲み込む", surface="のみ込ん", pos="動詞", orth_base="のみ込む"),
                create_word("呼ぶ", surface="呼ばる", pos="動詞", orth_base="呼ばる"),
            ]

            forced, rest = WordFilterService(test_config).partition_whitelisted(words, wls)
            assert [w.mined_form for w in forced] == ["わかる", "のみ込む", "呼ばる"]
            assert rest == []

        def test_decomposed_whitelist_matches_composed_mined_form(self, test_config, tmp_path):
            wl = tmp_path / "wl.txt"
            wl.write_text(unicodedata.normalize("NFD", "がくせい") + "\n", encoding="utf-8")
            wls = WordListService(whitelist_path=wl)
            wls.load()

            word = create_word("がくせい")
            forced, rest = WordFilterService(test_config).partition_whitelisted([word], wls)

            assert forced == [word]
            assert rest == []

        def test_lemma_alias_does_not_force_a_front_the_script_filter_drops(self, test_config, tmp_path):
            """丁度 and 無くなる on the list with kana-only words skipped: their kana
            spellings ちょうど / なくなる match only through the lemma, so they go to
            rest for the script filter instead of being forced past it."""
            wl = tmp_path / "wl.txt"
            wl.write_text("丁度\n無くなる\n", encoding="utf-8")
            wls = WordListService(whitelist_path=wl)
            wls.load()

            words = [
                create_word("丁度", surface="ちょうど", pos="副詞"),
                create_word("無くなる", surface="なくなっ", pos="動詞", orth_base="なくなる"),
                create_word("丁度", surface="丁度", pos="副詞"),
            ]
            forced, rest = WordFilterService(test_config).partition_whitelisted(
                words, wls, script_options=frozenset({"hiragana_only", "katakana_only", "mixed_kana_only"})
            )

            assert [w.mined_form for w in forced] == ["丁度"]
            assert [w.mined_form for w in rest] == ["ちょうど", "なくなる"]

        def test_a_literally_listed_kana_front_stays_forced_past_the_script_filter(self, test_config, tmp_path):
            wl = tmp_path / "wl.txt"
            wl.write_text("ちょうど\n", encoding="utf-8")
            wls = WordListService(whitelist_path=wl)
            wls.load()

            word = create_word("丁度", surface="ちょうど", pos="副詞")
            forced, rest = WordFilterService(test_config).partition_whitelisted(
                [word], wls, script_options=frozenset({"hiragana_only"})
            )

            assert forced == [word]
            assert rest == []

        def test_lemma_alias_still_forces_a_front_the_options_keep(self, test_config, tmp_path):
            """Only the scripts the options name are taken back: ちょうど is
            hiragana, so a katakana-only filter leaves the alias forcing it."""
            wl = tmp_path / "wl.txt"
            wl.write_text("丁度\n", encoding="utf-8")
            wls = WordListService(whitelist_path=wl)
            wls.load()

            word = create_word("丁度", surface="ちょうど", pos="副詞")
            forced, rest = WordFilterService(test_config).partition_whitelisted(
                [word], wls, script_options=frozenset({"katakana_only"})
            )

            assert forced == [word]
            assert rest == []

    class TestLemmaNamesFront:
        """Whether a word list entry for the lemma may name this card front."""

        @pytest.mark.parametrize(
            ("front", "lemma", "names"),
            [
                ("食べる", "食べる", True),
                ("帰る", "返る", False),
                ("撮る", "取る", False),
                ("賭ける", "掛ける", False),
                ("わかる", "分かる", True),
                ("のみ込む", "飲み込む", True),
                ("呼ばる", "呼ぶ", True),
                ("Häuser", "Haus", True),
            ],
        )
        def test_every_kanji_of_the_front_must_be_in_the_lemma(self, front, lemma, names):
            assert lemma_names_front(front, lemma) is names

    class TestWhitelistHits:
        """The entry strings a word matches, under the same OR alias policy
        partition_whitelisted uses."""

        def _wls(self, tmp_path, *entries):
            wl = tmp_path / "wl.txt"
            wl.write_text("\n".join(entries) + "\n", encoding="utf-8")
            wls = WordListService(whitelist_path=wl)
            wls.load()
            return wls

        def test_keys_are_the_front_and_a_lemma_that_names_it(self, tmp_path):
            wls = self._wls(tmp_path, "賭ける", "掛ける", "分かる")
            # 掛ける is another word than 賭ける: its kanji differs.
            assert whitelisted_keys("賭ける", "掛ける", wls) == ("賭ける",)
            assert whitelisted_keys("わかる", "分かる", wls) == ("分かる",)
            assert whitelisted_keys("賭ける", "食べる", wls) == ("賭ける",)
            assert whitelisted_keys("飲む", "飲む", wls) == ()

        def test_hits_name_the_entries_any_pair_matched(self, tmp_path):
            wls = self._wls(tmp_path, "食べる", "走る")
            assert whitelist_hits([("食べる", "食べる"), ("飲む", "飲む")], wls) == {"食べる"}

        def test_partition_and_hits_agree_on_the_card_front_alias(self, test_config, tmp_path):
            """Whitelisting the card front 賭ける (lemma 掛ける) forces it AND reports it."""
            wls = self._wls(tmp_path, "賭ける")
            kakeru_bet = TokenizedWord(
                surface="賭ける",
                lemma="掛ける",
                reading="かける",
                sentence="Test",
                start_time=0.0,
                end_time=1.0,
                duration=1.0,
                orth_base="賭ける",
                pos="動詞",
            )
            words = [kakeru_bet, create_word("飲む")]
            forced, _rest = WordFilterService(test_config).partition_whitelisted(words, wls)
            assert forced == [kakeru_bet]
            assert whitelist_hits([(w.mined_form, w.lemma) for w in words], wls) == {"賭ける"}

    class TestFilterByScriptType:
        """Tests for filter_by_script_type method (Issue #57)."""

        def test_excludes_hiragana_only(self, test_config):
            """Hiragana-only words are dropped when the flag is set."""
            service = WordFilterService(test_config)
            words = [create_word("これ"), create_word("漢字"), create_word("コーヒー")]

            result = service.filter_by_script_type(words, exclude_hiragana_only=True)

            assert [w.lemma for w in result] == ["漢字", "コーヒー"]

        def test_excludes_katakana_only(self, test_config):
            """Katakana-only words (incl. prolonged mark) are dropped when set."""
            service = WordFilterService(test_config)
            words = [create_word("コーヒー"), create_word("漢字"), create_word("これ")]

            result = service.filter_by_script_type(words, exclude_katakana_only=True)

            assert [w.lemma for w in result] == ["漢字", "これ"]

        def test_excludes_both_scripts(self, test_config):
            """Both flags together drop all pure-kana words, keep mixed/kanji."""
            service = WordFilterService(test_config)
            words = [create_word("これ"), create_word("コーヒー"), create_word("漢字"), create_word("お茶")]

            result = service.filter_by_script_type(words, exclude_hiragana_only=True, exclude_katakana_only=True)

            assert [w.lemma for w in result] == ["漢字", "お茶"]

        def test_no_flags_is_noop(self, test_config):
            """With neither flag set, nothing is removed."""
            service = WordFilterService(test_config)
            words = [create_word("これ"), create_word("コーヒー"), create_word("漢字")]

            result = service.filter_by_script_type(words)

            assert len(result) == 3

        def test_tests_mined_form_verb_uses_lemma(self, test_config):
            """A verb is judged by its lemma (mined_form), not its surface.

            Surface ぬすんだ is hiragana-only, but the verb mines as lemma 盗む
            (has kanji) → kept under exclude_hiragana_only.
            """
            service = WordFilterService(test_config)
            words = [create_word("盗む", surface="ぬすんだ", pos="動詞")]

            result = service.filter_by_script_type(words, exclude_hiragana_only=True)

            assert len(result) == 1

        def test_tests_mined_form_noun_uses_surface(self, test_config):
            """A noun is judged by its surface (mined_form).

            Subtitle wrote 全部 as ぜんぶ; the noun mines as surface ぜんぶ
            (hiragana) → dropped under exclude_hiragana_only even though the
            lemma 全部 has kanji.
            """
            service = WordFilterService(test_config)
            words = [create_word("全部", surface="ぜんぶ", pos="名詞")]

            result = service.filter_by_script_type(words, exclude_hiragana_only=True)

            assert result == []

        def test_excludes_hiragana_with_prolonged_mark(self, test_config):
            """すごーい is hiragana-only: ー carries no script of its own.

            Regression: ー (U+30FC) sits in the katakana Unicode block, so the
            old all-in-one-block predicates called such words neither
            hiragana-only nor katakana-only and let them past BOTH flags.
            """
            service = WordFilterService(test_config)
            words = [
                create_word("すごーい", pos="形容詞", orth_base="すごーい"),
                create_word("ずーっと", pos="副詞"),
                create_word("漢字"),
            ]

            result = service.filter_by_script_type(words, exclude_hiragana_only=True)

            assert [w.lemma for w in result] == ["漢字"]

        def test_halfwidth_katakana_dropped_through_filter(self, test_config):
            """Halfwidth loanwords are katakana-only at the filter, not just the util."""
            service = WordFilterService(test_config)
            words = [create_word("ｺｰﾋﾞｰ"), create_word("漢字")]

            result = service.filter_by_script_type(words, exclude_katakana_only=True)

            assert [w.lemma for w in result] == ["漢字"]

        def test_mixed_kana_survives_either_flag_alone(self, test_config):
            """サボる/ヤバい belong to neither script, so one flag never drops them."""
            service = WordFilterService(test_config)
            words = [
                create_word("サボる", pos="動詞", orth_base="サボる"),
                create_word("ヤバい", pos="形容詞", orth_base="ヤバい"),
            ]

            assert len(service.filter_by_script_type(words, exclude_hiragana_only=True)) == 2
            assert len(service.filter_by_script_type(words, exclude_katakana_only=True)) == 2

        def test_mixed_kana_dropped_when_both_flags_set(self, test_config):
            """Both flags on means "kanji-only deck" — mixed-kana loanwords go too."""
            service = WordFilterService(test_config)
            words = [
                create_word("サボる", pos="動詞", orth_base="サボる"),
                create_word("ヤバい", pos="形容詞", orth_base="ヤバい"),
                create_word("お茶"),
            ]

            result = service.filter_by_script_type(words, exclude_hiragana_only=True, exclude_katakana_only=True)

            assert [w.lemma for w in result] == ["お茶"]

        def test_empty_list(self, test_config):
            """Empty input yields empty output."""
            service = WordFilterService(test_config)
            assert service.filter_by_script_type([], exclude_hiragana_only=True) == []

    class TestDeduplicateBySentence:
        """Tests for deduplicate_by_sentence method."""

        def test_removes_duplicate_sentences(self, test_config):
            """Should keep only the first word per sentence."""
            service = WordFilterService(test_config)
            words = [
                create_word("食べる", sentence="今日は良い天気です。"),
                create_word("飲む", sentence="今日は良い天気です。"),
                create_word("走る", sentence="別の文章です。"),
            ]

            result = service.deduplicate_by_sentence(words)
            assert len(result) == 2
            assert result[0].lemma == "食べる"
            assert result[1].lemma == "走る"

        def test_keeps_unique_sentences(self, test_config):
            """Should keep all words when sentences are unique."""
            service = WordFilterService(test_config)
            words = [
                create_word("食べる", sentence="文1"),
                create_word("飲む", sentence="文2"),
                create_word("走る", sentence="文3"),
            ]

            result = service.deduplicate_by_sentence(words)
            assert len(result) == 3

        def test_empty_list(self, test_config):
            """Should return empty list for empty input."""
            service = WordFilterService(test_config)
            result = service.deduplicate_by_sentence([])
            assert result == []

        def test_preserves_order(self, test_config):
            """Should preserve the order of first occurrences."""
            service = WordFilterService(test_config)
            words = [
                create_word("A", sentence="s1"),
                create_word("B", sentence="s2"),
                create_word("C", sentence="s1"),
                create_word("D", sentence="s3"),
                create_word("E", sentence="s2"),
            ]

            result = service.deduplicate_by_sentence(words)
            assert [w.lemma for w in result] == ["A", "B", "D"]

        def test_normalizes_whitespace_and_fullwidth(self, test_config):
            """Sentences differing only by trailing whitespace or NFKC-foldable width."""
            service = WordFilterService(test_config)
            words = [
                create_word("A", sentence="１２時に会う。"),  # full-width digits
                create_word("B", sentence="12時に会う。 "),  # NFKC-folded + trailing space
                create_word("C", sentence="別の文章です。"),
                create_word("D", sentence="別の文章です。"),  # exact duplicate
            ]

            result = service.deduplicate_by_sentence(words)
            assert [w.lemma for w in result] == ["A", "C"]

    class TestFilterBySentenceLength:
        """Tests for filter_by_sentence_length (Issue #33)."""

        def _make_word(self, sentence: str, duration: float):
            """Helper: TokenizedWord with controllable sentence + duration."""
            return TokenizedWord(
                surface="x",
                lemma="x",
                reading="",
                sentence=sentence,
                start_time=0.0,
                end_time=duration,
                duration=duration,
            )

        def test_returns_input_when_no_caps_set(self, test_config):
            service = WordFilterService(test_config)
            words = [self._make_word("any sentence", 99.0)]
            assert service.filter_by_sentence_length(words, max_duration=0.0, max_chars=0) == words

        def test_drops_words_exceeding_duration(self, test_config):
            service = WordFilterService(test_config)
            words = [
                self._make_word("short", 2.0),
                self._make_word("long", 10.0),
            ]
            result = service.filter_by_sentence_length(words, max_duration=5.0, max_chars=0)
            assert [w.duration for w in result] == [2.0]

        def test_drops_words_exceeding_chars(self, test_config):
            service = WordFilterService(test_config)
            words = [
                self._make_word("short", 1.0),
                self._make_word("a" * 60, 1.0),
            ]
            result = service.filter_by_sentence_length(words, max_duration=0.0, max_chars=40)
            assert [w.sentence for w in result] == ["short"]

        def test_both_caps_apply_independently(self, test_config):
            service = WordFilterService(test_config)
            words = [
                self._make_word("ok", 2.0),  # passes both
                self._make_word("ok", 99.0),  # fails duration
                self._make_word("a" * 99, 2.0),  # fails chars
                self._make_word("a" * 99, 99.0),  # fails both
            ]
            result = service.filter_by_sentence_length(words, max_duration=5.0, max_chars=40)
            assert len(result) == 1
            assert result[0].sentence == "ok" and result[0].duration == 2.0

        def test_boundary_inclusive(self, test_config):
            """Word with sentence/duration exactly at the cap is kept."""
            service = WordFilterService(test_config)
            words = [
                self._make_word("a" * 40, 5.0),  # exactly at both caps
            ]
            result = service.filter_by_sentence_length(words, max_duration=5.0, max_chars=40)
            assert result == words

        def test_measure_replaces_the_word_s_own_sentence_and_duration(self, test_config):
            """The automatic cue merge measures the sentence a word is about to carry."""
            service = WordFilterService(test_config)
            short, grown = self._make_word("ok", 2.0), self._make_word("ok", 2.0)
            merged = {id(grown): (12.0, "ok then")}

            result = service.filter_by_sentence_length(
                [short, grown],
                max_duration=5.0,
                max_chars=40,
                measure=lambda word: merged.get(id(word), (word.duration, word.sentence)),
            )
            assert result == [short]

    class TestFilterIPlusOne:
        """Tests for filter_i_plus_one method."""

        @staticmethod
        def _line(
            lemmas: set[str],
            text: str = "line text",
            start: float = 0.0,
            end: float = 1.0,
            sentence_furigana: str = "",
            sentence_reading: str = "",
        ) -> LineLemmas:
            return LineLemmas(
                line_text=text,
                lemmas=frozenset(lemmas),
                start_time=start,
                end_time=end,
                duration=end - start,
                sentence_furigana=sentence_furigana,
                sentence_reading=sentence_reading,
            )

        def test_single_i_plus_one_match(self, test_config):
            """One word, one line with only that lemma — word kept, sentence swapped."""
            service = WordFilterService(test_config)
            word = create_word("X", sentence="original")
            line = self._line({"X"}, text="i+1 sentence", start=10.0, end=12.0)

            result = service.filter_i_plus_one([word], [line])

            assert len(result) == 1
            assert result[0].lemma == "X"
            assert result[0].sentence == "i+1 sentence"
            assert result[0].start_time == 10.0
            assert result[0].end_time == 12.0
            assert result[0].duration == 2.0

        def test_earliest_i_plus_one_wins(self, test_config):
            """Two i+1 lines for the same lemma — earliest is selected."""
            service = WordFilterService(test_config)
            word = create_word("X")
            lines = [
                self._line({"X"}, text="first", start=0.0, end=1.0),
                self._line({"unrelated"}, text="filler1"),
                self._line({"other"}, text="filler2"),
                self._line({"another"}, text="filler3"),
                self._line({"more"}, text="filler4"),
                self._line({"X"}, text="later", start=50.0, end=51.0),
            ]

            result = service.filter_i_plus_one([word], lines)

            assert len(result) == 1
            assert result[0].sentence == "first"

        def test_prefers_i_plus_one_over_non_i_plus_one(self, test_config):
            """Line with i+2 is skipped in favour of a later i+1 line."""
            service = WordFilterService(test_config)
            word_x = create_word("X")
            word_y = create_word("Y")
            lines = [
                self._line({"X", "Y"}, text="i+2 sentence", start=0.0, end=1.0),
                self._line({"unrelated"}, text="filler"),
                self._line({"X"}, text="i+1 sentence", start=20.0, end=22.0),
            ]

            result = service.filter_i_plus_one([word_x, word_y], lines)

            # Y has no i+1 line and is dropped; X picks the i+1 sentence.
            assert [w.lemma for w in result] == ["X"]
            assert result[0].sentence == "i+1 sentence"
            assert result[0].start_time == 20.0

        def test_word_only_in_non_i_plus_one_dropped(self, test_config):
            """Word only present in a multi-unknown line is dropped."""
            service = WordFilterService(test_config)
            word_x = create_word("X")
            word_y = create_word("Y")
            lines = [self._line({"X", "Y"}, text="i+2")]

            result = service.filter_i_plus_one([word_x, word_y], lines)

            assert result == []

        def test_word_with_no_lines_dropped(self, test_config):
            """Word whose lemma never appears in line_index is dropped."""
            service = WordFilterService(test_config)
            word_x = create_word("X")
            lines = [
                self._line({"A"}, text="line a"),
                self._line({"B"}, text="line b"),
            ]

            result = service.filter_i_plus_one([word_x], lines)

            assert result == []

        def test_lemma_only_in_i_plus_2_and_i_plus_3(self, test_config):
            """Word only in i+2 / i+3 lines is dropped."""
            service = WordFilterService(test_config)
            word_x = create_word("X")
            word_y = create_word("Y")
            word_z = create_word("Z")
            lines = [
                self._line({"X", "Y"}, text="i+2"),
                self._line({"X", "Y", "Z"}, text="i+3"),
            ]

            result = service.filter_i_plus_one([word_x, word_y, word_z], lines)

            assert result == []

        def test_up_to_i_plus_2_gives_both_words_their_shared_line(self, test_config):
            """Issue #156: an i+2 line serves each of its two unknown words."""
            service = WordFilterService(test_config)
            lines = [self._line({"X", "Y"}, text="i+2", start=5.0, end=6.0)]

            result = service.filter_i_plus_one([create_word("X"), create_word("Y")], lines, max_unknown=2)

            assert [(w.lemma, w.sentence, w.start_time) for w in result] == [("X", "i+2", 5.0), ("Y", "i+2", 5.0)]

        def test_up_to_i_plus_2_drops_an_i_plus_3_line_and_up_to_i_plus_3_keeps_it(self, test_config):
            service = WordFilterService(test_config)
            words = [create_word("X"), create_word("Y"), create_word("Z")]
            lines = [self._line({"X", "Y", "Z"}, text="i+3")]

            assert service.filter_i_plus_one(words, lines, max_unknown=2) == []
            assert [w.sentence for w in service.filter_i_plus_one(words, lines, max_unknown=3)] == ["i+3"] * 3

        def test_up_to_i_plus_2_takes_the_earliest_line_within_the_cap(self, test_config):
            """The filter is a gate: the earliest line within the cap wins, not the one with fewest unknowns."""
            service = WordFilterService(test_config)
            lines = [
                self._line({"X", "Y", "Z"}, text="i+3 first", start=0.0, end=1.0),
                self._line({"X", "Y"}, text="i+2 second", start=10.0, end=11.0),
                self._line({"X"}, text="i+1 third", start=20.0, end=21.0),
            ]

            result = service.filter_i_plus_one(
                [create_word("X")], lines, all_unknown_lemmas={"X", "Y", "Z"}, max_unknown=2
            )

            assert [w.sentence for w in result] == ["i+2 second"]

        def test_up_to_i_plus_2_counts_unknowns_that_are_not_targets(self, test_config):
            """Issue #74 holds for i+N: a filtered-out unknown still counts toward the cap."""
            service = WordFilterService(test_config)
            lines = [self._line({"X", "Y", "filtered"}, text="three unknowns")]

            result = service.filter_i_plus_one(
                [create_word("X"), create_word("Y")],
                lines,
                all_unknown_lemmas={"X", "Y", "filtered"},
                max_unknown=2,
            )

            assert result == []

        def test_multiple_words_independent(self, test_config):
            """Independent words pick their own earliest i+1 lines.

            X is i+1 in line 0. Y co-occurs with Z (also a mineable unknown)
            in line 1, making that line i+2 for the filter — so Y picks
            line 2 instead. Z has no i+1 coverage and is dropped.
            """
            service = WordFilterService(test_config)
            word_x = create_word("X")
            word_y = create_word("Y")
            word_z = create_word("Z")
            lines = [
                self._line({"X"}, text="line0", start=0.0, end=1.0),
                self._line({"Y", "Z"}, text="line1", start=2.0, end=3.0),
                self._line({"Y"}, text="line2", start=4.0, end=5.0),
            ]

            result = service.filter_i_plus_one([word_x, word_y, word_z], lines)

            assert [w.lemma for w in result] == ["X", "Y"]
            assert result[0].sentence == "line0"
            assert result[1].sentence == "line2"
            assert result[1].start_time == 4.0

        def test_line_with_non_mineable_unknown_rejected(self, test_config):
            """Issue #74 repro: a line holding the target plus an unknown that
            optional filters removed (e.g. outside max_frequency_rank) is NOT
            i+1 — the learner still can't read that other word."""
            service = WordFilterService(test_config)
            word = create_word("心")
            # 拝謁 is unknown but was frequency-filtered out of mineable_unknowns.
            line = self._line({"心", "拝謁"}, text="拝謁させていただき 心より御礼申し上げます")

            result = service.filter_i_plus_one([word], [line], all_unknown_lemmas={"心", "拝謁"})

            assert result == []

        def test_genuine_i_plus_one_line_preferred_over_false_one(self, test_config):
            """Target's earliest line has a hidden (non-mineable) unknown; a
            later line with only known words wins instead."""
            service = WordFilterService(test_config)
            word = create_word("X")
            lines = [
                self._line({"X", "rare"}, text="false i+1", start=0.0, end=1.0),
                self._line({"X"}, text="true i+1", start=20.0, end=22.0),
            ]

            result = service.filter_i_plus_one([word], lines, all_unknown_lemmas={"X", "rare"})

            assert len(result) == 1
            assert result[0].sentence == "true i+1"
            assert result[0].start_time == 20.0

        def test_all_unknown_lemmas_none_falls_back_to_targets(self, test_config):
            """Without all_unknown_lemmas the check degrades to the target set
            (pre-#74 behavior): non-target lemmas on the line are ignored."""
            service = WordFilterService(test_config)
            word = create_word("X")
            line = self._line({"X", "rare"}, text="kept")

            result = service.filter_i_plus_one([word], [line])

            assert len(result) == 1
            assert result[0].sentence == "kept"

        def test_all_unknown_lemmas_missing_target_still_matches(self, test_config):
            """Defensive union: a caller-supplied set that omits a target lemma
            must not make that target unmatchable on its own line."""
            service = WordFilterService(test_config)
            word = create_word("X")
            line = self._line({"X"}, text="solo line")

            result = service.filter_i_plus_one([word], [line], all_unknown_lemmas={"unrelated"})

            assert len(result) == 1
            assert result[0].sentence == "solo line"

        def test_line_with_only_non_target_unknown_sets_no_entry(self, test_config):
            """A line whose single unknown is non-mineable produces no i+1
            entry for anyone — and the target still finds its later line."""
            service = WordFilterService(test_config)
            word = create_word("X")
            lines = [
                self._line({"rare"}, text="non-target solo", start=0.0, end=1.0),
                self._line({"X"}, text="target solo", start=5.0, end=6.0),
            ]

            result = service.filter_i_plus_one([word], lines, all_unknown_lemmas={"X", "rare"})

            assert len(result) == 1
            assert result[0].sentence == "target solo"

        def test_empty_mineable_unknowns(self, test_config):
            """No mineable unknowns — returns []."""
            service = WordFilterService(test_config)
            line = self._line({"X"}, text="anything")

            assert service.filter_i_plus_one([], [line]) == []

        def test_empty_line_index(self, test_config):
            """No line_index — returns []."""
            service = WordFilterService(test_config)
            word = create_word("X")

            assert service.filter_i_plus_one([word], []) == []

        def test_swap_preserves_word_fields(self, test_config):
            """Per-word fields survive the sentence/timing swap."""
            service = WordFilterService(test_config)
            word = TokenizedWord(
                surface="食べた",
                lemma="食べる",
                reading="タベル",
                sentence="original sentence",
                start_time=0.0,
                end_time=1.0,
                duration=1.0,
                expression_furigana="食[た]べる",
                expression_reading="たべる",
                sentence_furigana="original furigana",
                sentence_reading="original reading",
                frequency_rank=42,
            )
            line = self._line(
                {"食べる"},
                text="new sentence",
                start=10.0,
                end=12.5,
                sentence_furigana="new furigana",
                sentence_reading="new reading",
            )

            result = service.filter_i_plus_one([word], [line])

            assert len(result) == 1
            swapped = result[0]
            # Per-word fields preserved.
            assert swapped.surface == "食べた"
            assert swapped.lemma == "食べる"
            assert swapped.reading == "タベル"
            assert swapped.expression_furigana == "食[た]べる"
            assert swapped.expression_reading == "たべる"
            assert swapped.frequency_rank == 42
            # Sentence/timing/sentence_furigana/sentence_reading swapped.
            assert swapped.sentence == "new sentence"
            assert swapped.start_time == 10.0
            assert swapped.end_time == 12.5
            assert swapped.duration == 2.5
            assert swapped.sentence_furigana == "new furigana"
            assert swapped.sentence_reading == "new reading"

        def test_i_plus_one_swap_updates_surface_and_offsets_from_lemma_spans(self, test_config):
            """When LineLemmas carries lemma_spans, the swap replaces surface and offsets
            with the matched lemma's morpheme on the new line (Issue #20)."""
            service = WordFilterService(test_config)
            word = TokenizedWord(
                surface="食べた",
                lemma="食べる",
                reading="タベル",
                sentence="original",
                start_time=0.0,
                end_time=1.0,
                duration=1.0,
                pos="動詞",
                surface_start=0,
                surface_end=3,
            )
            line = LineLemmas(
                line_text="今日も食べる",
                lemmas=frozenset({"食べる"}),
                start_time=10.0,
                end_time=12.0,
                duration=2.0,
                lemma_spans=(("食べる", "食べる", 3, 6, 6),),
            )
            result = service.filter_i_plus_one([word], [line])

            assert len(result) == 1
            swapped = result[0]
            assert swapped.surface == "食べる"  # Replaced with the form that appears on the new line
            assert swapped.surface_start == 3
            assert swapped.surface_end == 6
            assert swapped.sentence == "今日も食べる"
            # Bolded fields are empty because test_config turns the flag off.
            assert swapped.sentence_bolded == ""
            assert swapped.sentence_furigana_bolded == ""

        def test_i_plus_one_skips_same_lemma_different_front(self, test_config):
            service = WordFilterService(test_config)
            word = TokenizedWord(
                surface="取り引き",
                lemma="取引",
                reading="トリヒキ",
                sentence="original",
                start_time=0.0,
                end_time=1.0,
                duration=1.0,
                pos="名詞",
            )
            lines = [
                LineLemmas(
                    line_text="今日の取引",
                    lemmas=frozenset({"取引"}),
                    start_time=10.0,
                    end_time=12.0,
                    duration=2.0,
                    lemma_spans=(("取引", "取引", 3, 5, 5),),
                ),
                LineLemmas(
                    line_text="別の取り引き",
                    lemmas=frozenset({"取引"}),
                    start_time=20.0,
                    end_time=22.0,
                    duration=2.0,
                    lemma_spans=(("取引", "取り引き", 2, 6, 6),),
                ),
            ]

            result = service.filter_i_plus_one([word], lines)

            assert [(item.mined_form, item.sentence) for item in result] == [("取り引き", "別の取り引き")]

        def test_i_plus_one_compatible_surface_swap_recomputes_noun_furigana_reading(self):
            """T-37 recomputation remains active when both noun surfaces select
            the same card front.
            """
            from unittest.mock import MagicMock

            from anki_miner.config import AnkiMinerConfig

            # Mock tagger: returns one token whose surface+kana matches the text
            # it is handed, so generate_furigana/reading reflect the NEW surface.
            kana_by_surface = {"手": "テ"}

            def _tagger(text):
                token = MagicMock()
                token.surface = text
                token.feature.kana = kana_by_surface.get(text, "")
                return [token]

            config = AnkiMinerConfig()  # bold flag off; recompute must NOT depend on it
            service = WordFilterService(config, tagger=_tagger)

            # 手ぇ and 手 both select the same noun card front (手), so this is
            # a compatible surface swap rather than a cross-front identity change.
            word = TokenizedWord(
                surface="手ぇ",
                lemma="手",
                reading="テェ",
                sentence="original",
                start_time=0.0,
                end_time=1.0,
                duration=1.0,
                pos="名詞",
                expression_furigana="stale",
                expression_reading="stale",
            )
            line = LineLemmas(
                line_text="その手",
                lemmas=frozenset({"手"}),
                start_time=10.0,
                end_time=12.0,
                duration=2.0,
                lemma_spans=(("手", "手", 2, 3, 3),),
            )

            result = service.filter_i_plus_one([word], [line])

            assert len(result) == 1
            swapped = result[0]
            assert swapped.mined_form == "手"
            assert swapped.expression_furigana == "手[て]"
            assert swapped.expression_reading == "て"

        def test_i_plus_one_swap_recomputes_bolded_when_flag_on(self):
            """When the bold flag is on and a tagger is supplied, the swap rebuilds
            the bolded sentence + furigana against the new line."""
            from unittest.mock import MagicMock, PropertyMock

            from anki_miner.config import AnkiMinerConfig

            config = AnkiMinerConfig(bold_target_in_sentence=True)

            # Mock tagger that yields three tokens partitioning "今日も食べる".
            def _tok(surface, kana):
                token = MagicMock()
                token.surface = surface
                if kana is None:
                    token.feature = MagicMock(spec=[])
                    type(token.feature).kana = PropertyMock(side_effect=AttributeError)
                else:
                    token.feature.kana = kana
                return token

            tagger = MagicMock(return_value=[_tok("今日", "キョウ"), _tok("も", "モ"), _tok("食べる", "タベル")])
            service = WordFilterService(config, tagger=tagger)

            word = TokenizedWord(
                surface="食べた",
                lemma="食べる",
                reading="タベル",
                sentence="original",
                start_time=0.0,
                end_time=1.0,
                duration=1.0,
                pos="動詞",
            )
            line = LineLemmas(
                line_text="今日も食べる",
                lemmas=frozenset({"食べる"}),
                start_time=10.0,
                end_time=12.0,
                duration=2.0,
                lemma_spans=(("食べる", "食べる", 3, 6, 6),),
            )

            result = service.filter_i_plus_one([word], [line])
            assert len(result) == 1
            swapped = result[0]
            assert swapped.sentence == "今日も食べる"
            assert "<b>食べる</b>" in swapped.sentence_bolded
            assert "<b>" in swapped.sentence_furigana_bolded
            # Okurigana stays outside the bracket, so the bold run is 食[た]べる,
            # not a contiguous "食べる". Anki's ruby delimiter sits INSIDE the
            # bold: `[^ >]` in its filter regex cannot span `<b>`, so a
            # delimiter parked before the tag would survive as a visible space.
            assert "<b> 食[た]べる</b>" in swapped.sentence_furigana_bolded
            rendered = re.sub(r" ?([^ >]+?)\[(.+?)\]", r"\1", swapped.sentence_furigana_bolded)
            assert rendered == "今日も<b>食べる</b>"

        def test_i_plus_one_swap_bolds_full_inflected_form(self):
            """The swapped-in line's bold span uses lemma_spans' highlight_end,
            covering the verb's full inflected form (食べた), not just the
            stem morpheme (食べ)."""
            from unittest.mock import MagicMock

            from anki_miner.config import AnkiMinerConfig

            config = AnkiMinerConfig(bold_target_in_sentence=True)

            def _tok(surface, kana):
                token = MagicMock()
                token.surface = surface
                token.feature.kana = kana
                return token

            tagger = MagicMock(return_value=[_tok("昨日", "キノウ"), _tok("食べ", "タベ"), _tok("た", "タ")])
            service = WordFilterService(config, tagger=tagger)

            word = TokenizedWord(
                surface="食べる",
                lemma="食べる",
                reading="タベル",
                sentence="original",
                start_time=0.0,
                end_time=1.0,
                duration=1.0,
                pos="動詞",
            )
            line = LineLemmas(
                line_text="昨日食べた",
                lemmas=frozenset({"食べる"}),
                start_time=10.0,
                end_time=12.0,
                duration=2.0,
                # (lemma, surface, start, end, highlight_end): the inflected
                # form 食べた spans [2, 5) while the stem morpheme is [2, 4).
                lemma_spans=(("食べる", "食べ", 2, 4, 5),),
            )

            result = service.filter_i_plus_one([word], [line])
            assert len(result) == 1
            swapped = result[0]
            assert swapped.sentence == "昨日食べた"
            assert swapped.surface_end == 4
            assert swapped.highlight_end == 5
            assert "<b>食べた</b>" in swapped.sentence_bolded

        def test_blacklisted_lemma_not_counted_as_unknown(self, test_config):
            """Lemmas absent from target_lemmas (blacklisted upstream) don't count.

            Y was filtered out by the blacklist upstream, so it isn't in
            ``mineable_unknowns``. From the i+1 filter's view, the line
            containing {X, Y} intersects target_lemmas only at X — that is
            i+1 for X, and X is kept.
            """
            service = WordFilterService(test_config)
            word_x = create_word("X")  # Y is NOT in mineable_unknowns
            line = self._line({"X", "Y"}, text="X plus blacklisted Y", start=5.0, end=6.0)

            result = service.filter_i_plus_one([word_x], [line])

            assert len(result) == 1
            assert result[0].lemma == "X"
            assert result[0].sentence == "X plus blacklisted Y"
            assert result[0].start_time == 5.0


class TestAttachSentenceCandidates:
    """Tests for WordFilterService.attach_sentence_candidates."""

    @staticmethod
    def _line(
        lemmas: set[str],
        text: str,
        start: float = 0.0,
        end: float = 1.0,
    ) -> LineLemmas:
        return LineLemmas(
            line_text=text,
            lemmas=frozenset(lemmas),
            start_time=start,
            end_time=end,
            duration=end - start,
        )

    def test_word_on_single_line_gets_no_candidates(self, test_config):
        service = WordFilterService(test_config)
        word = create_word("X", sentence="only line")
        line_index = [self._line({"X"}, text="only line")]

        service.attach_sentence_candidates([word], line_index)

        assert word.sentence_candidates == []

    def test_repeated_word_collects_one_variant_per_line(self, test_config):
        service = WordFilterService(test_config)
        word = create_word("X", sentence="first")
        line_index = [
            self._line({"X"}, text="first", start=1.0, end=2.0),
            self._line({"Y"}, text="unrelated", start=3.0, end=4.0),
            self._line({"X", "Y"}, text="second", start=5.0, end=6.0),
        ]

        service.attach_sentence_candidates([word], line_index)

        assert len(word.sentence_candidates) == 2
        sentences = [c.sentence for c in word.sentence_candidates]
        assert sentences == ["first", "second"]
        # Timing follows each candidate line.
        assert word.sentence_candidates[1].start_time == 5.0
        assert word.sentence_candidates[1].end_time == 6.0

    def test_candidate_variant_drops_the_expansion_intent(self, test_config):
        """A variant belongs to another cue, so the word's line expansion — the
        curator's ± lines or the automatic merge's stamp — cannot ride along."""
        service = WordFilterService(test_config)
        word = create_word("X", sentence="first")
        word.line_expansion = (1, 1)
        line_index = [
            self._line({"X"}, text="first", start=1.0, end=2.0),
            self._line({"X"}, text="second", start=5.0, end=6.0),
        ]

        service.attach_sentence_candidates([word], line_index)

        assert word.sentence_candidates
        assert all(variant.line_expansion == (0, 0) for variant in word.sentence_candidates)

    def test_sentence_candidates_skip_same_lemma_different_front(self, test_config):
        service = WordFilterService(test_config)
        word = TokenizedWord(
            surface="取り引き",
            lemma="取引",
            reading="トリヒキ",
            sentence="元の取り引き",
            start_time=0.0,
            end_time=1.0,
            duration=1.0,
            pos="名詞",
        )
        line_index = [
            LineLemmas(
                line_text="元の取り引き",
                lemmas=frozenset({"取引"}),
                start_time=0.0,
                end_time=1.0,
                duration=1.0,
                lemma_spans=(("取引", "取り引き", 2, 6, 6),),
            ),
            LineLemmas(
                line_text="今日の取引",
                lemmas=frozenset({"取引"}),
                start_time=10.0,
                end_time=12.0,
                duration=2.0,
                lemma_spans=(("取引", "取引", 3, 5, 5),),
            ),
            LineLemmas(
                line_text="別の取り引き",
                lemmas=frozenset({"取引"}),
                start_time=20.0,
                end_time=22.0,
                duration=2.0,
                lemma_spans=(("取引", "取り引き", 2, 6, 6),),
            ),
        ]

        service.attach_sentence_candidates([word], line_index)

        assert [candidate.sentence for candidate in word.sentence_candidates] == [
            "元の取り引き",
            "別の取り引き",
        ]
        assert all(candidate.mined_form == "取り引き" for candidate in word.sentence_candidates)

    def test_current_sentence_is_among_candidates(self, test_config):
        """The word's current pick is always present so the curator can default-select it."""
        service = WordFilterService(test_config)
        word = create_word("X", sentence="line A")
        line_index = [
            self._line({"X"}, text="line A", start=0.0, end=1.0),
            self._line({"X"}, text="line B", start=2.0, end=3.0),
        ]

        service.attach_sentence_candidates([word], line_index)

        assert any(c.sentence == "line A" and c.start_time == 0.0 for c in word.sentence_candidates)

    def test_candidates_are_uncapped_by_default(self, test_config):
        """Every compatible line becomes an option — the curator's picker scrolls."""
        service = WordFilterService(test_config)
        word = create_word("X")
        line_index = [self._line({"X"}, text=f"line {i}", start=float(i), end=float(i) + 1) for i in range(20)]

        service.attach_sentence_candidates([word], line_index)

        assert len(word.sentence_candidates) == 20
        assert [c.sentence for c in word.sentence_candidates] == [f"line {i}" for i in range(20)]

    def test_candidate_count_capped(self, test_config):
        service = WordFilterService(test_config)
        word = create_word("X")
        line_index = [self._line({"X"}, text=f"line {i}", start=float(i), end=float(i) + 1) for i in range(20)]

        service.attach_sentence_candidates([word], line_index, max_candidates=5)

        assert len(word.sentence_candidates) == 5
        # Earliest-first.
        assert [c.sentence for c in word.sentence_candidates] == [f"line {i}" for i in range(5)]

    def test_candidate_variants_are_leaves(self, test_config):
        """Candidate variants must not carry their own candidates (no recursion)."""
        service = WordFilterService(test_config)
        word = create_word("X")
        line_index = [
            self._line({"X"}, text="a", start=0.0, end=1.0),
            self._line({"X"}, text="b", start=2.0, end=3.0),
        ]

        service.attach_sentence_candidates([word], line_index)

        assert all(c.sentence_candidates == [] for c in word.sentence_candidates)

    def test_lines_over_the_caps_are_not_offered(self, test_config):
        """The picker offers only lines the length filter would let the word be mined from."""
        service = WordFilterService(test_config)
        word = create_word("X", sentence="first")
        line_index = [
            self._line({"X"}, text="first", start=0.0, end=1.0),
            self._line({"X"}, text="a much longer line", start=2.0, end=3.0),
            self._line({"X"}, text="second", start=4.0, end=5.0),
            self._line({"X"}, text="slow", start=6.0, end=11.0),
        ]

        service.attach_sentence_candidates([word], line_index, max_duration=2.0, max_chars=10)

        assert [c.sentence for c in word.sentence_candidates] == ["first", "second"]

    def test_with_max_unknown_only_i_plus_one_lines_are_offered(self, test_config):
        """Hand-built lines count lemmas; the word's own lemma counts though the snapshot misses it."""
        service = WordFilterService(test_config)
        word = create_word("X", sentence="first")
        line_index = [
            self._line({"X"}, text="first", start=0.0, end=1.0),
            self._line({"X", "Y"}, text="crowded", start=2.0, end=3.0),
            self._line({"X", "K"}, text="third", start=4.0, end=5.0),
        ]

        service.attach_sentence_candidates(
            [word], line_index, unknown_lemmas={"Y"}, unknown_fronts=set(), max_unknown=1
        )

        assert [c.sentence for c in word.sentence_candidates] == ["first", "third"]

    def test_a_word_left_with_one_line_gets_no_candidates(self, test_config):
        service = WordFilterService(test_config)
        word = create_word("X", sentence="first")
        line_index = [
            self._line({"X"}, text="first", start=0.0, end=1.0),
            self._line({"X", "Y"}, text="crowded", start=2.0, end=3.0),
        ]

        service.attach_sentence_candidates([word], line_index, unknown_lemmas={"X", "Y"}, max_unknown=1)

        assert word.sentence_candidates == []

    def test_empty_line_index_is_noop(self, test_config):
        service = WordFilterService(test_config)
        word = create_word("X")

        service.attach_sentence_candidates([word], [])

        assert word.sentence_candidates == []


class TestAttachOccurrenceCounts:
    """Tests for WordFilterService.attach_occurrence_counts (Issue #88)."""

    def test_sets_counts_keyed_by_card_front(self, test_config):
        service = WordFilterService(test_config)
        # Noun: mined_form is the surface ネコ, and the count keys on it, not on the lemma 猫.
        words = [create_word("食べる"), create_word("猫", surface="ネコ", pos="名詞")]

        service.attach_occurrence_counts(words, {"食べる": 15, "ネコ": 3, "猫": 99})

        assert words[0].occurrence_count == 15
        assert words[1].occurrence_count == 3

    def test_missing_lemma_defaults_to_zero(self, test_config):
        service = WordFilterService(test_config)
        word = create_word("走る")

        service.attach_occurrence_counts([word], {"食べる": 2})

        assert word.occurrence_count == 0

    def test_accepts_counter(self, test_config):
        import collections

        service = WordFilterService(test_config)
        word = create_word("食べる")

        service.attach_occurrence_counts([word], collections.Counter(["食べる", "食べる"]))

        assert word.occurrence_count == 2

    def test_a_language_without_a_fold_keys_on_the_raw_front(self, test_config):
        """No ``dedup_fold`` (ja/ko): two spellings stay two keys."""
        service = WordFilterService(test_config)
        word = create_word("頭髮")

        service.attach_occurrence_counts([word], {"頭髮": 3, "头发": 1})

        assert word.occurrence_count == 3


class TestOccurrenceCountsFoldToWordIdentity:
    """zh: a mined word collects the spellings only it folds onto (S4).

    The parser counts each spelling under the lemma it saw, while the script
    fold makes 頭髮 and 头发 one word — so mixed-script material split that
    word's occurrences across two keys and only one of them was ever read. The
    counts are keyed on the card front each Character Set writes; the restating
    is per mined word, and a spelling two mined words share belongs to neither.
    """

    UNITS = ("她的頭髮很長。", "他的头发很短。", "頭髮還是頭髮。")

    @classmethod
    def _parse(cls, test_config, script_variant):
        pytest.importorskip("jieba")
        pytest.importorskip("opencc")
        config = dataclasses.replace(switch_language(test_config, "zh"), script_variant=script_variant)
        parser = get_profile("zh").create_parser(config)
        units = [ReadingUnit(text=text, index=i, location_label=f"u{i}") for i, text in enumerate(cls.UNITS)]
        words, _line_index, counts = parser.parse_text_units(units, False)
        return config, words, counts

    @staticmethod
    def _service(config):
        return WordFilterService(config, dedup_fold=get_profile("zh").dedup_fold)

    @staticmethod
    def _hair(words):
        hair = [word for word in words if word.mined_form in ("头发", "頭髮")]
        assert len(hair) == 1, [word.mined_form for word in words]
        return hair[0]

    @pytest.mark.parametrize("script_variant", ["simplified", "traditional"])
    def test_a_mixed_script_word_counts_every_spelling(self, test_config, script_variant):
        config, words, counts = self._parse(test_config, script_variant)

        self._service(config).attach_occurrence_counts(words, counts)

        assert self._hair(words).occurrence_count == 4

    @pytest.mark.parametrize("script_variant", ["simplified", "traditional"])
    def test_the_occurrence_floor_reads_the_same_key(self, test_config, script_variant):
        config, words, counts = self._parse(test_config, script_variant)

        kept = self._service(config).filter_by_episode_count(words, dict(counts), min_appearances=4)

        assert any(word is self._hair(words) for word in kept)

    def test_the_counter_keys_on_the_front_each_character_set_writes(self, test_config):
        """Simplified cards both spellings as 头发; As written keeps 頭髮 and 头发 apart, unfolded."""
        _config, _words, simplified = self._parse(test_config, "simplified")
        _config, _words, as_written = self._parse(test_config, "")

        assert simplified["头发"] == 4 and "頭髮" not in simplified
        assert (as_written["頭髮"], as_written["头发"]) == (3, 1)

    @staticmethod
    def _both_spellings(words):
        hair = {word.mined_form: word for word in words if word.mined_form in ("头发", "頭髮")}
        assert sorted(hair) == ["头发", "頭髮"], [word.mined_form for word in words]
        return hair

    def test_as_written_counts_each_card_on_its_own_spelling(self, test_config):
        """Character Set = As written cards both spellings, so neither owns the pair's total."""
        config, words, counts = self._parse(test_config, "")

        self._service(config).attach_occurrence_counts(words, counts)

        hair = self._both_spellings(words)
        assert (hair["頭髮"].occurrence_count, hair["头发"].occurrence_count) == (3, 1)

    def test_an_unmined_spelling_two_cards_share_is_credited_to_neither(self, test_config):
        """裏面 and 裡面 both fold to 里面; crediting a third spelling to both double-counts it."""
        pytest.importorskip("opencc")
        config = dataclasses.replace(switch_language(test_config, "zh"), script_variant="")
        words = [create_word("裏面"), create_word("裡面")]

        self._service(config).attach_occurrence_counts(words, {"裏面": 3, "裡面": 2, "里面": 5})

        assert [word.occurrence_count for word in words] == [3, 2]

    def test_an_unmined_spelling_one_card_owns_is_still_credited_to_it(self, test_config):
        pytest.importorskip("opencc")
        config = dataclasses.replace(switch_language(test_config, "zh"), script_variant="")
        words = [create_word("裏面")]

        self._service(config).attach_occurrence_counts(words, {"裏面": 3, "里面": 5})

        assert words[0].occurrence_count == 8

    def test_as_written_does_not_lift_both_cards_over_the_floor(self, test_config):
        """Crediting each card with 4 would mine a duplicate the floor used to reject."""
        config, words, counts = self._parse(test_config, "")

        kept = self._service(config).filter_by_episode_count(words, dict(counts), min_appearances=2)

        assert [word.mined_form for word in kept if word.mined_form in ("头发", "頭髮")] == ["頭髮"]


class TestOccurrenceCountsKeyOnCardFront:
    """Audit L3-005 (P4): the Reading floor and the curator's Occurrences column judge a card,
    so they count its own front. UniDic files 賭ける under 掛ける's lemma (golden
    variant-kakeru); a lemma count credited the one-off 賭ける with 掛ける's five lines."""

    LINES = ["人生を賭ける。"] + [f"電話を掛ける{'!' * n}" for n in range(1, 6)]

    def _parse(self, test_config):
        config = dataclasses.replace(test_config, language="ja")
        parser = get_profile("ja").create_parser(config)
        units = [ReadingUnit(text=text, index=i, location_label=f"p.{i}") for i, text in enumerate(self.LINES)]
        words, _index, counts = parser.parse_text_units(units, False)
        by_front = {w.mined_form: w for w in words}
        assert by_front["賭ける"].lemma == by_front["掛ける"].lemma == "掛ける"  # golden variant-kakeru
        return config, [by_front["賭ける"], by_front["掛ける"]], counts

    def test_floor_counts_card_front_not_lemma_sibling(self, test_config):
        config, words, counts = self._parse(test_config)

        kept = WordFilterService(config).filter_by_episode_count(words, dict(counts), 3)

        # 賭ける occurs once; only 掛ける (five times) clears a floor of 3.
        assert [w.mined_form for w in kept] == ["掛ける"]

    def test_occurrences_column_shows_each_cards_own_count(self, test_config):
        config, words, counts = self._parse(test_config)

        WordFilterService(config).attach_occurrence_counts(words, counts)

        assert [w.occurrence_count for w in words] == [1, 5]

    def test_the_floor_judges_each_spelling_alone_before_the_collapse(self, test_config):
        """Accepted trade-off (judge F1): the floor runs in phase 2, before the collapse knows that
        よそ見 and 余所見 are one dictionary word, so a word split 2 + 2 across them clears no
        floor of 3. The curator column, read after the collapse, shows the merged card 4."""
        service = WordFilterService(test_config)
        words = [create_word("余所見", surface="よそ見", pos="名詞"), create_word("余所見", pos="名詞")]

        kept = service.filter_by_episode_count(words, {"よそ見": 2, "余所見": 2}, 3)

        assert kept == []


class TestAttachLineUnknownCounts:
    """Tests for WordFilterService.attach_line_unknown_counts."""

    @staticmethod
    def _line(text: str, lemmas: set[str]) -> LineLemmas:
        return LineLemmas(
            line_text=text,
            lemmas=frozenset(lemmas),
            start_time=0.0,
            end_time=2.0,
            duration=2.0,
        )

    def test_counts_distinct_unknowns_on_the_words_own_line(self, test_config):
        service = WordFilterService(test_config)
        line = self._line("猫が魚を食べた", {"猫", "魚", "食べる"})
        word = create_word("魚", sentence="猫が魚を食べた")

        service.attach_line_unknown_counts([word], [line], {"魚", "食べる"})

        assert word.line_unknown_count == 2

    def test_an_i_plus_one_line_counts_one(self, test_config):
        service = WordFilterService(test_config)
        line = self._line("猫が魚を食べた", {"猫", "魚", "食べる"})
        word = create_word("魚", sentence="猫が魚を食べた")

        service.attach_line_unknown_counts([word], [line], {"魚"})

        assert word.line_unknown_count == 1

    def test_a_word_whose_sentence_matches_no_line_stays_zero(self, test_config):
        service = WordFilterService(test_config)
        line = self._line("猫が魚を食べた", {"猫", "魚"})
        word = create_word("犬", sentence="犬が走る")

        service.attach_line_unknown_counts([word], [line], {"犬"})

        assert word.line_unknown_count == 0

    def test_empty_line_index_is_a_no_op(self, test_config):
        service = WordFilterService(test_config)
        word = create_word("魚", sentence="猫が魚を食べた")

        service.attach_line_unknown_counts([word], [], {"魚"})

        assert word.line_unknown_count == 0

    def test_candidates_are_stamped_too(self, test_config):
        """The curator repaints the column from the picked variant."""
        service = WordFilterService(test_config)
        lines = [
            self._line("猫が魚を食べた", {"猫", "魚", "食べる"}),
            self._line("魚だ", {"魚"}),
        ]
        word = create_word("魚", sentence="猫が魚を食べた")
        word.sentence_candidates = [
            create_word("魚", sentence="猫が魚を食べた"),
            create_word("魚", sentence="魚だ"),
        ]

        service.attach_line_unknown_counts([word], lines, {"魚", "食べる"})

        assert [c.line_unknown_count for c in word.sentence_candidates] == [2, 1]


class TestCompoundInteractions:
    """Compound-matched words (dictionary-attested merges) through the filters.

    A compound arrives from the parser as one word whose lemma == mined_form ==
    the dictionary headword (e.g. 走り出す, 結論を出す); its components are not
    separate words for that occurrence. These tests pin the filter semantics
    that the compound-matching feature relies on.
    """

    @staticmethod
    def _line(lemmas: set[str], text: str = "line") -> LineLemmas:
        return LineLemmas(
            line_text=text,
            lemmas=frozenset(lemmas),
            start_time=0.0,
            end_time=1.0,
            duration=1.0,
            sentence_furigana="",
            sentence_reading="",
        )

    def test_compound_mines_even_when_component_is_known(self, test_config):
        """出す already in Anki must not block the 結論を出す compound card —
        dedup keys on the compound's own mined_form."""
        service = WordFilterService(test_config)
        compound = create_word("結論を出す", surface="結論を出し", pos="動詞")
        result = service.filter_unknown([compound], existing_vocabulary={"出す", "結論"})
        assert result == [compound]

    def test_known_compound_filtered_by_its_headword(self, test_config):
        service = WordFilterService(test_config)
        compound = create_word("結論を出す", surface="結論を出し", pos="動詞")
        result = service.filter_unknown([compound], existing_vocabulary={"結論を出す"})
        assert result == []

    def test_i_plus_one_line_with_only_compound_unknown_qualifies(self, test_config):
        """Pre-merge this line had two unknowns (走る + 出す) and failed i+1;
        post-merge the single compound unknown qualifies."""
        service = WordFilterService(test_config)
        compound = create_word("走り出す", surface="走り出し", pos="動詞")
        line = self._line({"走り出す", "彼"}, text="彼は走り出した")

        result = service.filter_i_plus_one([compound], [line], all_unknown_lemmas={"走り出す"})

        assert [w.lemma for w in result] == ["走り出す"]

    def test_i_plus_one_line_with_compound_plus_second_unknown_fails(self, test_config):
        service = WordFilterService(test_config)
        compound = create_word("走り出す", surface="走り出し", pos="動詞")
        line = self._line({"走り出す", "応急処置"}, text="応急処置して走り出した")

        result = service.filter_i_plus_one([compound], [line], all_unknown_lemmas={"走り出す", "応急処置"})

        assert result == []


class TestOverriddenVerbLemmaCorrelation:
    """The じる/ずる resolver overrides only ``orth_base``/``mined_form`` — it
    leaves ``word.lemma`` at the token lemma (感ずる), which is the correlation
    key for every downstream filter. If the lemma were folded to the resolved
    front, the word would miss its own line and be dropped / zeroed.
    Occurrence counts are the exception: the parser counts under the card front
    (count_fronts), so they key on 感じる.
    """

    @staticmethod
    def _overridden_word() -> TokenizedWord:
        # As produced by the parser for 感じた after the resolver override:
        # front = 感じる, but lemma stays the archaic token lemma 感ずる.
        return TokenizedWord(
            surface="感じ",
            lemma="感ずる",
            orth_base="感じる",
            reading="カンジ",
            sentence="そう感じた。",
            start_time=0.0,
            end_time=1.0,
            duration=1.0,
            pos="動詞",
            resolved_reading="かんじる",
            expression_reading="かんじる",
            lemma_reading="かんずる",
        )

    def test_mined_form_diverges_from_lemma(self, test_config):
        word = self._overridden_word()
        assert word.mined_form == "感じる"
        assert word.lemma == "感ずる"

    def test_matches_its_i_plus_one_line_on_lemma(self, test_config):
        service = WordFilterService(test_config)
        word = self._overridden_word()
        # The line index is lemma-keyed (built from line.lemmas), so it carries
        # the token lemma 感ずる, not the resolved front.
        line = LineLemmas(
            line_text="別の感じた文",
            lemmas=frozenset({"感ずる"}),
            start_time=10.0,
            end_time=12.0,
            duration=2.0,
        )
        result = service.filter_i_plus_one([word], [line])
        assert len(result) == 1
        assert result[0].sentence == "別の感じた文"
        # The override survives the swap (front unchanged, lemma unchanged).
        assert result[0].mined_form == "感じる"
        assert result[0].lemma == "感ずる"

    def test_gets_its_occurrence_count_on_the_card_front(self, test_config):
        service = WordFilterService(test_config)
        word = self._overridden_word()
        service.attach_occurrence_counts([word], {"感じる": 3, "感ずる": 99})
        assert word.occurrence_count == 3

    def test_survives_the_reading_floor_on_the_card_front(self, test_config):
        service = WordFilterService(test_config)
        word = self._overridden_word()
        kept = service.filter_by_episode_count([word], {"感じる": 2}, min_appearances=2)
        assert kept == [word]


class TestIPlusOneKeysOnCardFront:
    """P4: i+1 judges a line by the card fronts on it, not by their UniDic lemmas.

    UniDic folds kanji spelling variants onto one lemma (撮る→取る, 賭ける→掛ける,
    聴く→聞く). Known-ness is decided per card front, so i+1 must count and match
    card fronts too. Otherwise a card ships its lemma-sibling's sentence, audio and
    screenshot (audit L2-002/L3-007), or a known sibling blocks a line
    (L2-003/L3-008). Real parser, so the variant lemmas are UniDic's own.
    """

    def _parse(self, test_config, *lines):
        from anki_miner.services.subtitle_parser import SubtitleParserService

        parser = SubtitleParserService(test_config)
        units = [ReadingUnit(text=t, index=i, location_label=f"p.{i}") for i, t in enumerate(lines)]
        words, index, _counts = parser.parse_text_units(units, True)
        return words, index

    def _i_plus_one(self, service, unknown, index):
        # The two bases EpisodeProcessor._phase2_filter snapshots.
        return service.filter_i_plus_one(
            unknown,
            index,
            all_unknown_lemmas={w.lemma for w in unknown},
            all_unknown_fronts={w.mined_form for w in unknown},
        )

    def test_verb_never_takes_a_line_holding_only_its_lemma_sibling(self, test_config):
        words, index = self._parse(test_config, "取れ", "撮るぞ")
        service = WordFilterService(test_config)
        unknown = service.filter_unknown(words, {"取る"})
        assert [(w.mined_form, w.lemma) for w in unknown] == [("撮る", "取る")]  # UniDic folds 撮る onto 取る

        result = self._i_plus_one(service, unknown, index)

        assert [(w.mined_form, w.sentence) for w in result] == [("撮る", "撮るぞ")]

    def test_earlier_sibling_line_does_not_win_the_tie_break(self, test_config):
        words, index = self._parse(test_config, "電話を掛ける。", "人生を賭ける。")
        service = WordFilterService(test_config)
        unknown = service.filter_unknown(words, {"電話", "人生", "掛ける"})
        assert [(w.mined_form, w.lemma) for w in unknown] == [("賭ける", "掛ける")]

        result = self._i_plus_one(service, unknown, index)

        assert [w.sentence for w in result] == ["人生を賭ける。"]

    @pytest.mark.parametrize(
        ("first", "second", "front"),
        [
            ("ワタシは学校に行く。", "私は学校に行く。", "私"),
            ("私は学校に行く。", "ワタシは学校に行く。", "私"),
            ("オマエが悪い。", "お前が悪い。", "お前"),
            ("ワレは王だ。", "我は王だ。", "我"),
            ("手が痛い。", "手ぇが痛い。", "手"),
            ("手ぇが痛い。", "手が痛い。", "手"),
        ],
    )
    def test_a_swap_to_another_spelling_keeps_the_fronts_furigana_and_reading(self, test_config, first, second, front):
        """The front does not change with the line, so its ruby and reading are read from it, not the new surface."""
        from anki_miner.services.subtitle_parser import SubtitleParserService

        parser = SubtitleParserService(test_config)
        units = [ReadingUnit(text=t, index=i, location_label=f"p.{i}") for i, t in enumerate((first, second))]
        words, index, _counts = parser.parse_text_units(units, True)
        word = next(w for w in words if w.mined_form == front)
        service = WordFilterService(test_config, tagger_source=parser._tagger)

        moved = service._swap_word_to_line(word, next(line for line in index if line.line_text == second))

        assert (moved.sentence, moved.mined_form) == (second, front)
        assert moved.surface != word.surface
        assert (moved.expression_furigana, moved.expression_reading) == (
            word.expression_furigana,
            word.expression_reading,
        )

    def test_a_known_lemma_sibling_does_not_count_as_unknown(self, test_config):
        words, index = self._parse(test_config, "撮るぞ", "任せろ、取るから")
        service = WordFilterService(test_config)
        unknown = service.filter_unknown(words, {"取る"})
        assert sorted(w.mined_form for w in unknown) == ["任せる", "撮る"]

        result = self._i_plus_one(service, unknown, index)

        assert ("任せる", "任せろ、取るから") in [(w.mined_form, w.sentence) for w in result]

    def test_sentence_candidates_skip_lemma_sibling_lines(self, test_config):
        words, index = self._parse(test_config, "取れ", "撮るぞ", "また撮る")
        service = WordFilterService(test_config)
        unknown = service.filter_unknown(words, {"取る", "また"})

        service.attach_sentence_candidates(unknown, index)

        toru = next(w for w in unknown if w.mined_form == "撮る")
        assert [v.sentence for v in toru.sentence_candidates] == ["撮るぞ", "また撮る"]

    def test_line_unknown_count_counts_card_fronts(self, test_config):
        words, index = self._parse(test_config, "撮るぞ", "任せろ、取るから")
        service = WordFilterService(test_config)
        unknown = service.filter_unknown(words, {"取る"})

        service.attach_line_unknown_counts(
            unknown, index, {w.lemma for w in unknown}, unknown_fronts={w.mined_form for w in unknown}
        )

        makaseru = next(w for w in unknown if w.mined_form == "任せる")
        assert makaseru.line_unknown_count == 1


class TestScriptTypeFilterAgainstRealParser:
    """End-to-end guard for the Issue #57 follow-up leak.

    Pins the reproduction: with both exclusions on, no card front the real
    tokenizer produces may be kana-only. The unit tests above cover the
    predicates; this one proves the words that actually leaked in the field
    (サボる/ヤバい/ダブる/ハモる via mixed script, すごーい via the prolonged
    sound mark) are gone, and that genuine kanji vocabulary survives.
    """

    LINES = [
        "サボる人が多い。",
        "ヤバい状況だ。",
        "彼はダブる予定。",
        "コーヒーを飲む。",
        "すごーい話だね。",
        "ハモる二人。",
        "ロボットが動く。",
    ]

    def test_no_kana_only_front_survives_both_exclusions(self, test_config):
        import dataclasses

        from anki_miner.models.reading import ReadingUnit
        from anki_miner.services.subtitle_parser import SubtitleParserService
        from anki_miner.utils import is_kana_only

        config = dataclasses.replace(
            test_config,
            exclude_hiragana_only_words=True,
            exclude_katakana_only_words=True,
        )
        parser = SubtitleParserService(config)
        units = [ReadingUnit(text=t, index=i, location_label=f"p.{i}") for i, t in enumerate(self.LINES)]
        words, _index, _counts = parser.parse_text_units(units, want_line_index=False)
        assert words, "parser produced no words — fixture text or POS gate changed"

        service = WordFilterService(config, tagger=parser.tagger)
        kept = service.filter_by_script_type(words, exclude_hiragana_only=True, exclude_katakana_only=True)

        leaked = sorted({w.mined_form for w in kept if is_kana_only(w.mined_form)})
        assert leaked == []
        # The filter must not have simply eaten everything.
        assert "人" in {w.mined_form for w in kept}


# Cue list for the Issue #120 line-expansion tests: three consecutive subtitle
# lines; the middle one is the line the target word was mined from.
EXPANSION_ENTRIES = [
    (1.0, 3.0, "前の行です"),
    (5.0, 7.0, "彼はりんごを食べた"),
    (9.0, 11.0, "次の行です"),
]


def _expansion_word(**overrides) -> TokenizedWord:
    """Word mined from the middle EXPANSION_ENTRIES cue (食べた at chars 6..9)."""
    base = {
        "surface": "食べた",
        "lemma": "食べる",
        "reading": "タベタ",
        "sentence": "彼はりんごを食べた",
        "start_time": 5.0,
        "end_time": 7.0,
        "duration": 2.0,
        "surface_start": 6,
        "surface_end": 9,
        "highlight_end": 9,
        "line_expansion": (1, 0),
    }
    base.update(overrides)
    return TokenizedWord(**base)


class TestFindCueIndex:
    """Tests for the module-level find_cue_index helper."""

    def test_matches_by_text_and_time(self):
        assert find_cue_index(EXPANSION_ENTRIES, 5.0, "彼はりんごを食べた") == 1

    def test_duplicate_text_broken_by_nearest_time(self):
        # OP/ED lyric: the same line at two timestamps.
        entries = [(5.0, 7.0, "同じ歌詞"), (100.0, 102.0, "同じ歌詞")]
        assert find_cue_index(entries, 100.0, "同じ歌詞") == 1

    def test_offset_applied_with_clamp(self):
        # Raw start 1.0 with offset -2.0 clamps to 0.0 on the word timeline,
        # mirroring parse_raw_entries' max(0, ...) — a plain 1.0 + (-2.0) would
        # miss by the clamp delta.
        assert find_cue_index(EXPANSION_ENTRIES, 0.0, "前の行です", offset=-2.0) == 0

    def test_no_match_returns_none(self):
        assert find_cue_index(EXPANSION_ENTRIES, 50.0, "存在しない行") is None


class TestMergeCueWindow:
    """Tests for the module-level merge_cue_window helper."""

    def test_prev_only_prepends_in_file_order(self):
        window = merge_cue_window(EXPANSION_ENTRIES, 1, 1, 0)
        assert window.text == "前の行です" + CUE_JOINER + "彼はりんごを食べた"
        assert window.prefix_len == len("前の行です") + len(CUE_JOINER)

    def test_next_only_appends_prefix_zero(self):
        window = merge_cue_window(EXPANSION_ENTRIES, 1, 0, 1)
        assert window.text == "彼はりんごを食べた" + CUE_JOINER + "次の行です"
        assert window.prefix_len == 0

    def test_counts_clamp_at_file_edges(self):
        assert merge_cue_window(EXPANSION_ENTRIES, 1, 5, 0) == merge_cue_window(EXPANSION_ENTRIES, 1, 1, 0)
        assert merge_cue_window(EXPANSION_ENTRIES, 1, 0, 5) == merge_cue_window(EXPANSION_ENTRIES, 1, 0, 1)

    def test_times_span_min_start_max_end(self):
        window = merge_cue_window(EXPANSION_ENTRIES, 1, 1, 1)
        assert (window.start, window.end) == (1.0, 11.0)

    def test_a_skipped_line_leaves_the_text_and_keeps_the_time(self):
        """A repeated line's copy is left out of the sentence; the window still runs to its end (Z-26)."""
        entries = [(1.0, 2.0, "もう大丈夫だよ"), (2.0, 3.0, "本当？"), (2.0, 3.5, "もう大丈夫だよ")]
        window = merge_cue_window(entries, 0, 0, 2, skip=(2,))
        assert window.text == "もう大丈夫だよ" + CUE_JOINER + "本当？"
        assert (window.start, window.end, window.prefix_len) == (1.0, 3.5, 0)

    def test_a_skipped_line_before_the_chosen_one_shortens_the_prefix(self):
        window = merge_cue_window(EXPANSION_ENTRIES, 1, 1, 1, skip=(-1,))
        assert window.text == "彼はりんごを食べた" + CUE_JOINER + "次の行です"
        assert (window.start, window.prefix_len) == (1.0, 0)

    def test_an_offset_outside_the_merged_lines_skips_nothing(self):
        assert merge_cue_window(EXPANSION_ENTRIES, 1, 0, 1, skip=(-1, 2)) == merge_cue_window(
            EXPANSION_ENTRIES, 1, 0, 1
        )


class TestExpandWordLines:
    """Tests for WordFilterService.expand_word_lines (Issue #120)."""

    def test_expansion_keeps_the_parsers_readings_of_each_line(self, test_config, tmp_path):
        # 不味い reads まずい by curated reading (2026-11-12 ruling); the bare tagger says まじい.
        from anki_miner.services.subtitle_parser import SubtitleParserService

        srt = tmp_path / "a.srt"
        srt.write_text(
            "1\n00:00:01,000 --> 00:00:02,000\nちょっと待って\n\n"
            "2\n00:00:03,000 --> 00:00:04,000\nこの料理は不味い\n\n",
            encoding="utf-8",
        )
        config = dataclasses.replace(test_config, bold_target_in_sentence=True)
        parser = SubtitleParserService(config)
        service = WordFilterService(
            config, tagger_source=parser._tagger, sentence_tokens=parser.sentence_display_tokens
        )
        word = next(w for w in parser.parse_subtitle_file(srt) if w.mined_form == "料理")
        expanded = service.expand_word_lines(
            dataclasses.replace(word, line_expansion=(1, 0)), parser.parse_raw_entries(srt)
        )
        assert word.sentence_furigana.endswith("不味[まず]い")
        assert expanded.sentence_furigana.endswith(word.sentence_furigana)
        assert expanded.sentence_reading.endswith(word.sentence_reading)
        assert "まず" in expanded.sentence_furigana_bolded
        assert expanded.sentence_furigana_bolded.endswith(word.sentence_furigana_bolded)

    def test_zero_expansion_returns_same_object(self, test_config):
        service = WordFilterService(test_config)
        word = _expansion_word(line_expansion=(0, 0))
        assert service.expand_word_lines(word, EXPANSION_ENTRIES) is word

    def test_prev_line_prepends_text_and_shifts_spans(self, test_config):
        service = WordFilterService(test_config)
        result = service.expand_word_lines(_expansion_word(), EXPANSION_ENTRIES)
        assert result.sentence == "前の行です" + CUE_JOINER + "彼はりんごを食べた"
        assert (result.surface_start, result.surface_end) == (12, 15)
        assert result.highlight_end == 15
        assert result.sentence[result.surface_start : result.surface_end] == "食べた"

    def test_next_line_appends_text_keeps_spans(self, test_config):
        service = WordFilterService(test_config)
        result = service.expand_word_lines(_expansion_word(line_expansion=(0, 1)), EXPANSION_ENTRIES)
        assert result.sentence == "彼はりんごを食べた" + CUE_JOINER + "次の行です"
        assert (result.surface_start, result.surface_end) == (6, 9)
        assert result.highlight_end == 9
        assert result.sentence[result.surface_start : result.surface_end] == "食べた"

    def test_sentence_invariant_holds_after_shift(self, test_config):
        service = WordFilterService(test_config)
        result = service.expand_word_lines(_expansion_word(line_expansion=(1, 1)), EXPANSION_ENTRIES)
        assert result.sentence[result.surface_start : result.surface_end] == result.surface

    def test_untracked_spans_stay_sentinel(self, test_config):
        service = WordFilterService(test_config)
        word = _expansion_word(
            surface_start=-1,
            surface_end=-1,
            highlight_end=-1,
            sentence_bolded="<b>stale</b>",
            sentence_furigana_bolded="<b>stale</b>",
        )
        result = service.expand_word_lines(word, EXPANSION_ENTRIES)
        assert (result.surface_start, result.surface_end, result.highlight_end) == (-1, -1, -1)
        assert result.sentence_bolded == ""
        assert result.sentence_furigana_bolded == ""

    def test_times_span_first_to_last_cue(self, test_config):
        service = WordFilterService(test_config)
        result = service.expand_word_lines(_expansion_word(line_expansion=(1, 1)), EXPANSION_ENTRIES)
        assert (result.start_time, result.end_time) == (1.0, 11.0)
        assert result.duration == 10.0

    def test_a_skipped_line_is_left_out_of_the_sentence_not_the_window(self, test_config):
        service = WordFilterService(test_config)
        word = _expansion_word(line_expansion=(1, 1), line_skip=(-1,))
        result = service.expand_word_lines(word, EXPANSION_ENTRIES)
        assert result.sentence == "彼はりんごを食べた" + CUE_JOINER + "次の行です"
        assert result.sentence[result.surface_start : result.surface_end] == "食べた"
        assert (result.start_time, result.end_time) == (1.0, 11.0)
        assert (result.line_expansion, result.line_skip) == ((0, 0), ())

    def test_taggerless_clears_sentence_furigana_and_reading(self, test_config):
        service = WordFilterService(test_config)  # no tagger
        word = _expansion_word(sentence_furigana="stale[furi]", sentence_reading="stale")
        result = service.expand_word_lines(word, EXPANSION_ENTRIES)
        assert result.sentence_furigana == ""
        assert result.sentence_reading == ""

    def test_furigana_reading_regenerated_over_merged_text(self, test_config, monkeypatch):
        calls = []
        monkeypatch.setattr(
            "anki_miner.services.word_filter.generate_furigana_from_tokens",
            lambda tokens, text=None: calls.append(("furigana", text, tokens)) or "merged[furi]",
        )
        monkeypatch.setattr(
            "anki_miner.services.word_filter.generate_reading_from_tokens",
            lambda tokens: calls.append(("reading", tokens)) or "merged-reading",
        )
        service = WordFilterService(test_config, tagger=lambda text: [f"tok:{text}"])
        result = service.expand_word_lines(_expansion_word(), EXPANSION_ENTRIES)
        merged = "前の行です" + CUE_JOINER + "彼はりんごを食べた"
        assert ("furigana", merged, [f"tok:{merged}"]) in calls
        assert ("reading", [f"tok:{merged}"]) in calls
        assert result.sentence_furigana == "merged[furi]"
        assert result.sentence_reading == "merged-reading"

    def test_bolded_variants_rebuilt_when_config_bolds(self, test_config, monkeypatch):
        monkeypatch.setattr(
            "anki_miner.services.word_filter.generate_furigana_from_tokens", lambda tokens, text=None: ""
        )
        monkeypatch.setattr("anki_miner.services.word_filter.generate_reading_from_tokens", lambda tokens: "")
        plain_calls = []
        furi_calls = []
        monkeypatch.setattr(
            "anki_miner.services.word_filter.wrap_target_plain",
            lambda text, start, end: plain_calls.append((text, start, end)) or "<b>plain</b>",
        )
        monkeypatch.setattr(
            "anki_miner.services.word_filter.wrap_target_furigana_from_tokens",
            lambda text, tokens, start, end: furi_calls.append((text, start, end)) or "<b>furi</b>",
        )
        config = dataclasses.replace(test_config, bold_target_in_sentence=True)
        service = WordFilterService(config, tagger=lambda text: [])
        result = service.expand_word_lines(_expansion_word(), EXPANSION_ENTRIES)
        merged = "前の行です" + CUE_JOINER + "彼はりんごを食べた"
        assert plain_calls == [(merged, 12, 15)]
        assert furi_calls == [(merged, 12, 15)]
        assert result.sentence_bolded == "<b>plain</b>"
        assert result.sentence_furigana_bolded == "<b>furi</b>"

    def test_cue_miss_returns_word_unchanged(self, test_config):
        service = WordFilterService(test_config)
        word = _expansion_word(sentence="見つからない行", start_time=999.0)
        assert service.expand_word_lines(word, EXPANSION_ENTRIES) is word

    def test_expand_bails_on_text_mismatched_cue(self, test_config):
        """Time matches within tolerance but text differs → keep the original word."""
        service = WordFilterService(test_config)
        entries = [(0.0, 1.0, "前の行"), (5.0, 6.0, "違う文面"), (10.0, 11.0, "次の行")]
        word = _expansion_word(sentence="本来の文面", start_time=5.0, line_expansion=(1, 0))
        result = service.expand_word_lines(word, entries)
        assert result.sentence == "本来の文面"
        assert result.line_expansion == (1, 0)  # untouched — nothing was absorbed

    def test_result_resets_line_expansion_and_clears_candidates(self, test_config):
        service = WordFilterService(test_config)
        candidate = _expansion_word(line_expansion=(0, 0))
        word = _expansion_word(sentence_candidates=[candidate])
        result = service.expand_word_lines(word, EXPANSION_ENTRIES)
        assert result.line_expansion == (0, 0)
        assert result.sentence_candidates == []

    def test_clip_override_preserved(self, test_config):
        service = WordFilterService(test_config)
        word = _expansion_word(clip_override=(4.0, 8.0))
        result = service.expand_word_lines(word, EXPANSION_ENTRIES)
        assert result.clip_override == (4.0, 8.0)

    def test_screenshot_override_preserved(self, test_config):
        """A merged line is the same scene extended, so the picked frame survives."""
        service = WordFilterService(test_config)
        word = _expansion_word(screenshot_override=6.25)
        result = service.expand_word_lines(word, EXPANSION_ENTRIES)
        assert result.screenshot_override == 6.25


class TestSwapWithoutSentenceAnnotation:
    def test_swap_keeps_parse_time_expression_fields_without_sentence_annotation(self):
        """BA-054: a language with no sentence annotator (ko, zh, yue, th) must not have the
        Japanese furigana/reading generators run over its swapped surface; the parse left
        expression_furigana/expression_reading empty and a swap keeps them as parsed."""
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from anki_miner.config import AnkiMinerConfig

        def _tagger(text):
            token = MagicMock()
            token.surface = text
            token.feature.kana = ""
            return [token]

        service = WordFilterService(
            AnkiMinerConfig(language="ko"),
            tagger=_tagger,
            # Korean fronts are the lemma (듣다), whatever the inflected stem is.
            mined_form=SimpleNamespace(mined_form=lambda pos, orth_base, lemma, surface, pronunciation: lemma),
            expression_tracks_surface=lambda word: True,
            sentence_annotation=False,
        )
        word = TokenizedWord(
            surface="들",
            lemma="듣다",
            reading="",
            sentence="나는 음악을 들었다.",
            start_time=0.0,
            end_time=1.0,
            duration=1.0,
            pos="VV",
            mined_form_override="듣다",
        )
        line = LineLemmas(
            line_text="그는 음악을 듣는다.",
            lemmas=frozenset({"듣다"}),
            start_time=10.0,
            end_time=12.0,
            duration=2.0,
            lemma_spans=(("듣다", "듣", 7, 8, 8),),
        )

        result = service.filter_i_plus_one([word], [line])

        assert len(result) == 1
        assert result[0].surface == "듣"
        assert result[0].mined_form == "듣다"
        assert result[0].expression_furigana == ""
        assert result[0].expression_reading == ""


class TestWordOnLine:
    """The --api word made from its line (Z-2): the sentence picker's swap at a given span."""

    LINE = (812.3, 815.0, "危害を加えるつもりはない")

    def _service(self, test_config, *, bold: bool):
        config = dataclasses.replace(test_config, bold_target_in_sentence=bold)
        return WordFilterService(config, tagger=lambda text: [], sentence_annotation=False)

    def _word(self, front: str) -> TokenizedWord:
        return TokenizedWord(
            surface=front,
            lemma=front,
            reading="",
            sentence=front,
            start_time=0.0,
            end_time=0.0,
            duration=0.0,
            orth_base=front,
            mined_form_override=front,
            sentence_candidates=[],
            line_expansion=(1, 1),
        )

    def test_the_word_lands_on_the_line_at_the_span_bolded(self, test_config):
        word = self._service(test_config, bold=True).word_on_line(self._word("危害"), self.LINE, (0, 2))
        assert (word.sentence, word.start_time, word.end_time) == (self.LINE[2], 812.3, 815.0)
        assert (word.surface, word.surface_start, word.surface_end) == ("危害", 0, 2)
        assert word.sentence_bolded == wrap_target_plain(self.LINE[2], 0, 2)
        assert word.line_expansion == (0, 0) and word.sentence_candidates == []
        assert word.mined_form == "危害"

    def test_no_bold_when_bold_is_off(self, test_config):
        word = self._service(test_config, bold=False).word_on_line(self._word("危害"), self.LINE, (0, 2))
        assert word.sentence_bolded == ""

    def test_a_reading_replaces_the_words_readings(self, test_config):
        word = self._service(test_config, bold=False).word_on_line(
            self._word("危害"), self.LINE, (0, 2), reading="きがい"
        )
        assert (word.reading, word.expression_reading, word.lemma_reading) == ("きがい", "きがい", "きがい")

    def test_the_reading_survives_the_swaps_regenerated_reading(self, test_config):
        """A noun template whose surface differs from the matched text gets its reading regenerated
        by the swap (here: empty, the tagger yields no tokens); the caller's reading must win."""
        config = dataclasses.replace(test_config, bold_target_in_sentence=False)
        service = WordFilterService(config, tagger=lambda text: [], sentence_annotation=True)
        line = (1.0, 2.0, "やくそくだ")
        word = service.word_on_line(self._word("約束"), line, (0, 4), reading="やくそく")
        assert (word.surface, word.expression_reading) == ("やくそく", "やくそく")
