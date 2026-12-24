"""Service for parsing subtitles and extracting vocabulary."""

import collections
import html
import logging
import re
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pysubs2

from anki_miner.config import AnkiMinerConfig
from anki_miner.exceptions import SetupError, SubtitleParseError
from anki_miner.languages.tagger_provider import get_tagger
from anki_miner.models import LineLemmas, NotMinedReason, TokenizedWord
from anki_miner.models.reading import ReadingUnit
from anki_miner.models.word import resolve_pronoun_fold_reading, select_mined_form
from anki_miner.services.compound_matcher import (
    CompoundDictionaryMatcher,
    CompoundSyntheticToken,
    NameLookup,
    NameSpanMatcher,
    TermLookup,
)
from anki_miner.services.deinflection import (
    TermCommonLookup,
    TermRulesLookup,
    _is_pure_hiragana,
    chain_spelling,
    find_highlight_end,
    find_highlight_end_with_trace,
    get_highlight_deinflector,
    resolve_dictionary_form,
    shadow_span,
    stretched_highlight_end,
)
from anki_miner.services.kana_words import is_interjection_or_adjective, is_kanji_spelled, is_listed
from anki_miner.services.lexical_joiner import LexicalJoiner
from anki_miner.services.lrc_format import register_lrc_format
from anki_miner.services.masu_stem_nominalizer import MasuStemNominalizer
from anki_miner.services.morphology import (
    REJECT_KANA_ONLY,
    REJECT_SCRIPT,
    REJECT_SOUND_EFFECT,
    REJECT_WORD_TYPE,
    AttestLookup,
    FormLookup,
    ReadingLookup,
    SyntheticToken,
    TokenInclusionRule,
    TokenPostPass,
    _edit_distance,
    apply_special_readings,
    attest_merged_readings,
    clear_token_spans,
    drain_attribute_guard_counts,
    extract_lemma,
    extract_orth_base,
    extract_reading,
    iter_token_spans,
    merge_compound_suffixes,
    mining_base,
    read_variants,
    recut_unlisted_kanji_tokens,
    rejoin_adjective_stem_cries,
    rejoin_contracted_adjectives,
    replace_overridden_spans,
    reread_daku_tokens,
    reread_in_context,
    reread_omote_tokens,
    resolve_attested_reading,
    resolve_reading_override,
    retag_mistagged_tokens,
    short_causative_bases,
    source_spelling_fold,
    spoken_front,
    word_surface,
)
from anki_miner.services.number_counters import merge_number_counters
from anki_miner.services.reading.ruby_hints import apply_author_ruby
from anki_miner.services.subtitle_cleaner import midpoint_in_ranges, mining_events
from anki_miner.services.tagger import PREFETCH_BATCH, LockedTagger, get_shared_tagger
from anki_miner.utils import (
    clean_subtitle_text,
    generate_furigana,
    generate_reading,
    hiragana_to_katakana,
    katakana_to_hiragana,
    strip_inline_annotations,
    wrap_target_plain,
)
from anki_miner.utils.ja_normalize import (
    is_cjk_ideograph,
    normalize_for_tokenization,
    standardize_kanji_variants,
)
from anki_miner.utils.logging_ext import capped, log_summary
from anki_miner.utils.subtitle_encoding import _log_decode, load_with_fallback_encoding, script_check_kwarg
from anki_miner.utils.text_utils import (
    _format_furigana,
    collapse_whitespace,
    fold_no_break_spaces,
    generate_furigana_from_tokens,
    generate_reading_from_tokens,
    is_kana_only,
    strip_format_chars,
    strip_subtitle_markup,
    wrap_target_furigana_from_tokens,
)

if TYPE_CHECKING:
    from anki_miner.languages.profile import MinedFormPolicy, ReadingSupport

logger = logging.getLogger(__name__)

# .lrc lyrics load through pysubs2 like any subtitle (MS-08). Idempotent.
register_lrc_format()

#: pysubs2 formats whose content sniffer only checks the file's first characters
#: ('<SAMI>' / 'WEBVTT', case-sensitive, with a UTF-8 BOM left in place).
_PREFIX_SNIFFED_FORMATS = frozenset({"sami", "vtt"})

# Config fields SubtitleParserService actually reads. Callers that reuse a
# parser instance across configs (e.g. a later pass reusing an earlier pass's
# filled per-file tokenization cache) must assert every one of these is
# untouched, or cached tokenization silently goes stale.
# ``subtitle_offset`` is deliberately absent: it is a per-CALL argument on the
# parse entry points, the cached line state is offset-neutral, and the config
# value is only the fallback for calls that pass nothing.
PARSE_RELEVANT_CONFIG_FIELDS = (
    "bold_target_in_sentence",
    "allowed_pos",
    "excluded_subtypes",
    "excluded_wordsets",
    "use_subtitle_regex_filter",
    "subtitle_regex_filter",
    "subtitle_regex_replacement",
    # zh card fronts follow Character Set (the injected mined-form policy).
    "script_variant",
    # The whitelist rescue (R1, the injected force_include) keeps a token the
    # inclusion gate drops; active_whitelist decides it from these three.
    "use_whitelist",
    "whitelist_path",
    "bypass_optional_filters",
    # Songs, signs and drawings leave the loaded events, so the cached line
    # states differ with it (F-08).
    "skip_opening_ending",
    # A number and its counter merge into one cached token (3人).
    "mine_number_counters",
    # A grammar point joins into one cached token (行く|んだ).
    "mine_grammar_points",
    # An interjection row joins into one cached token (あの|ね).
    "mine_interjections",
    # A person's name is a card or not (佐藤, 山田|太郎).
    "mine_person_names",
    # The word after a て-form is a card or not (見て|いただく).
    "mine_te_auxiliaries",
)

# Dictionary-attested compound matching (Yomitan longest-match principle):
# multi-token spans whose joined form is an offline-dictionary headword are
# mined as ONE word (走り出した → 走り出す, 応急処置 stays whole); longest match
# wins and consumed components are not separately mined from that occurrence.
# Requires an injected term_lookup (an enabled indexed offline dictionary);
# without one, mining behavior is unchanged. Always on — previously the hidden
# `config.compound_matching` knob (ARC-004: inlined, never surfaced in any panel).
COMPOUND_MATCHING = True

# Maximum number of files held simultaneously in the per-instance per-file
# tokenization cache.  When the cap is hit the least-recently-used entry
# is evicted so the dict stays bounded while still covering the Phase-1 →
# Phase-2 cross-file reuse pattern for any corpus up to this size.
_LINE_CACHE_MAX_FILES: int = 256

# Bound for the verb-front resolver memo (_front_cache). Each entry is one tiny
# resolved-form string keyed by (inflected_surface, orth_base, cType); the set
# of distinct verb/adjective forms in any corpus is small, but a clear-on-cap
# keeps a whole-corpus run from growing without limit (mirrors the compound
# matcher's existence cache).
_FRONT_CACHE_CAP: int = 200_000

# Bound for the per-parse display-stream memo (_display_tokens_memo): one token list per
# distinct line, so a novel (~6,400 lines) fits many times over; past the cap a line is
# rebuilt on each call, as without the memo.
_DISPLAY_MEMO_CAP: int = 50_000


# Term-OR-reading offline existence probe (DefinitionService.has_offline_definitions:
# lookup_many runs ``WHERE term IN (...) OR reading IN (...)``). Reading-capable on
# purpose — きれい is attested only as 綺麗's READING, so a term-only probe misses it.
# Maps each queried card front to whether any offline dictionary attests it.
KanaAttestLookup = Callable[[list[str]], dict[str, bool]]

# Language-specific token-merge pass (languages/ko/predicate_merge.py), called as
# merge_line(text, tokens, attest). Duck-typed: services keeps no runtime import
# of languages.
TokenMerger = Any

# POS backstop for kana recovery: only inflectional content words are recovered
# from the pure-hiragana script gate. Deliberately EXCLUDES 名詞 — formal nouns
# こと/もの/ため clear content_gate_ok but are grammar noise as bare kana — and
# 副詞/代名詞 (kana adverbs/pronouns are overwhelmingly fragments). The kana
# word list (services/kana_words.py) names the ones that are words (もう, これ).
_KANA_RECOVER_POS1: frozenset[str] = frozenset({"動詞", "形容詞", "形状詞"})

# Auxiliary pos2 subtypes rejected even inside _KANA_RECOVER_POS1. Both classes
# pass the POS set + content_gate_ok as pure-hiragana, JMdict-attested forms:
# - 助動詞語幹: grammaticalized 形状詞 auxiliaries (よう in ようだ, みたい in
#   みたいな/みたいだ, そう in そうだ) — copular/hearsay grammar, not vocabulary.
# - 非自立可能: auxiliary-capable verbs (いる/ある/くれる/おく/しまう). The tag is
#   lexical, so 見ている's いる and 猫がいる's いる are byte-identical tokens — no
#   token-local rule can split aux from main-verb use, and recovering the class
#   would mint an いる card from every ている line (the dominant kana-recovery
#   junk source). Only the words of _KANA_AUX_WORDS come back, and only where
#   the token before them shows the main-word use (_used_as_auxiliary).
#   Kanji-spelled 非自立可能 tokens (見る, 来る) are untouched — they pass
#   should_include and never reach this path.
_KANA_RECOVER_REJECT_POS2: frozenset[str] = frozenset({"助動詞語幹", "非自立可能"})

# The auxiliary-capable kana words mined where the line uses them as its main
# verb or adjective (猫がいる, 時間がない, 水がほしい). する takes a second test,
# as after a noun it is that noun's verb (勉強する), and so do the humble verbs
# おる, いたす, いただく and まいる: _is_not_main_verb. Left out: the honorific
# なさる and くださる; and the aspect auxiliaries (しまう, おく, みる), whose bare
# kana is the auxiliary.
_KANA_AUX_WORDS: frozenset[str] = frozenset(
    {
        "いる",
        "ある",
        "なる",
        "できる",
        "くる",
        "いく",
        "やる",
        "くれる",
        "もらう",
        "ない",
        "いい",
        "よい",
        "ほしい",
        "する",
    }
    | {"おる", "いたす", "いただく", "まいる"}
)

# The only surfaces that are おる and いたす: おりゃ is a shout, and いた|い
# ('ouch') and other stray いた are read as いたす.
_ORU_FORMS: tuple[str, ...] = ("おら", "おり", "おる", "おれ", "おっ", "おろ")
_ITASU_FORMS: tuple[str, ...] = ("いたし", "いたす", "いたせ", "いたさ", "いたそ")

# The other auxiliary-capable kana verbs (あげる, かける, つく, すぎる, みせる) come
# back as a class, under the same test and the full window check. Not these:
# forms of する the tagger lemmatises apart (さす is its Kansai causative), the
# honorific and aspect verbs whose bare kana is the auxiliary, the literary あり
# (the word is ある, above), だす, which is the Kansai です as often as 出す, and
# short verbs the tagger gives to name pieces and dialect endings (きっちゃん,
# えるちゃん, さって, 行かぬか, つくしちゃん, いねがった). A potential of one of
# them or of a word above stays out too (なれる, いける, おれる: the card would
# show 慣れる, 行ける, 折れる). くださる is not named here: _used_as_auxiliary
# refuses it wherever it stands, and only the て-auxiliary switch mines it
# (_is_te_auxiliary_card). いらっしゃる is a word of the class: the honorific
# 'to be, to come, to go' where it is the line's own verb (校長先生がいらっしゃる),
# grammar after て / で as the others are.
_KANA_AUX_CLASS_DENY: frozenset[str] = frozenset(
    {"される", "させる", "せる", "す", "したい", "さす", "ござる", "みる", "しまう", "なさる", "おく"}
    | {"いただける", "くだされる", "らっしゃる"}
    | {"たまう", "あそばす", "やがる", "なはる", "おわす"}
    | {"あり", "だす", "きる", "える", "さる", "ぬく", "つくす", "ねがう"}
)
_POTENTIAL_E_TO_U: dict[str, str] = dict(zip("えけげせてねべめれ", "うくぐすつぬぶむる", strict=True))

# Particles after which する belongs to the phrase before it and is no verb of
# its own: the quoted try or thought (行こうとした, 帰るってした), the listed act
# (見たりした, 掃除とかする) and the choice (行くかしないか).
_SURU_AFTER_PARTICLES: frozenset[str] = frozenset({"と", "って", "たり", "だり", "か", "とか", "やら", "なり"})

# Forms of する the tagger also gives to a piece of another word: しい is the tail
# of an adjective it does not know (キビしい) far more often than the Kansai
# imperative, せい the end of a shout (どっせい), しょう a Sino-Japanese reading.
# Each is the verb only with its particle before it (いいかげんにせい, どれにしょうか).
_SURU_PIECE_FORMS: frozenset[str] = frozenset({"しい", "せい", "せえ", "しょう"})
_SURU_FRAME_PARTICLES: frozenset[str] = frozenset({"格助詞", "係助詞", "副助詞"})

# How a form of する (した, すれば, させ, せず) or its potential できる can start right
# after a noun: where the bold of a する noun may run on (``_suru_noun_highlight_end``).
_SURU_NOUN_TAIL_HEADS: tuple[str, ...] = ("し", "す", "さ", "せ", "でき", "出来")

# What the token before an auxiliary-capable word is when the word is grammar:
# a verb, an adjective or an auxiliary (よくない, 行かなくなる, 静かである), or a
# conjunctive particle (見ている, 来てくれた, やればいい).
_AUX_AFTER_POS1: frozenset[str] = frozenset({"動詞", "形容詞", "助動詞"})

# A joined word ending in the て of する or やる (どうして, として, どうやって) hides
# that て from the check above, so どうしている would card いる. Owner's decision
# of 2026-11-20: after such a join refuse only the words that follow a て as
# grammar; できる, なる and the rest stay the line's own (どうしてできないの).
# Other て-final joins (について, によって) keep これについていい案's いい.
_AUX_AFTER_TE_JOIN: frozenset[str] = frozenset({"いる", "いい", "くれる", "ほしい"})
_TE_JOIN_ENDINGS: tuple[str, ...] = ("して", "やって")

# Cries the tagger reads as an auxiliary-capable word, by their tokens: やった
# ('yes!', not 'did') and いてっ/いたっ ('ouch', 痛っ). Each is a cry only alone
# between pauses: after a line start, a punctuation mark or an interjection.
_AUX_CRIES: tuple[tuple[str, ...], ...] = (
    ("やっ", "た"),
    ("やっ", "たー"),
    ("やっ", "たぁ"),
    ("い", "て", "っ"),
    ("い", "た", "っ"),
)
_AUX_CRY_AFTER_POS1: frozenset[str] = frozenset({"補助記号", "感動詞", "フィラー"})

# Kana verbs the tagger makes by gluing two words together, named by the lemma
# it gives the result: 逸る is は + やる (オレはやる, やる時はやるやつ) and 抗する is
# こう + する (こうするつもり). Each glue shows up only in some contexts, and a real
# 流行る (はやってる) carries its own lemma, so the lemma tells them apart. The
# cost is a real 逸る written in kana (はやる気持ち), which is no longer mined.
# 痛む is いた + んだ/みたい (彼氏いたんだ), 買う the かっ/かい of 違かった, からかう
# and 芝居がかって, 逸する the いっす of ういっす; each costs the kana spelling of
# the real verb (恨みをかう).
_KANA_FUSED_LEMMAS: frozenset[str] = frozenset({"逸る", "抗する", "痛む", "買う", "逸する"}) | frozenset(
    # 凍てる is the cry いてて and the Kansai いてる (いる), 憩う the いこう of
    # 〜といこう, 干る the Kansai negative ひん (できひん), 忌む the いん of いるん
    # (彼氏いんだ), 経る the ふ of ふぬ！ and ちはやふる.
    {"凍てる", "憩う", "干る", "忌む", "経る"}
)

# Cries, dialect words and word pieces the tagger reads as one form of a kana
# verb or adjective, by (token surface, lemma). Only that form is turned away,
# so the word keeps its others (うって, こくなる, あらい, せってる, ほったら): うりゃ
# ('take that!') as 売る, こい (来い) and the dialect けえ as 濃い, the あら of
# あら そう as 粗い, the ぜっ of ぜってえ (絶対) as 競る, ほら and ほりゃ as 放る, and
# as 知れる the tail of a かもしれない that a space or a variant keeps from
# joining (かも しれねえ, やもしれません, かもしんない). A bare ぬ (ぬん！, うぬぬ) is
# read as the classical 寝, and the あしい of じゃかあしい as 悪しい.
_KANA_FUSED_FORMS: frozenset[tuple[str, str]] = frozenset(
    {("うりゃ", "売る"), ("こい", "濃い"), ("けえ", "濃い"), ("あら", "粗い"), ("ぜっ", "競る")}
    | {("ほら", "放る"), ("ほりゃ", "放る"), ("しれ", "知れる"), ("しん", "知れる")}
    | {("ぬ", "寝る"), ("あしい", "悪しい")}
)

# Kana verbs that are mostly a piece of another word, by lemma, with what the
# line names before the token when the verb is the real one: 孵る is
# お|かえんなさい and 帰る in kana unless an egg or a chick comes first, 吊る is
# っつって (と言って), つられて (釣られる) and つりそう (攣る) unless an object or a
# neck does, 繰る is しくった, くっだらない and 停学くった unless an object does
# (ネタをくる), and 生る is 成る and 鳴る in kana unless a fruit does (実がなる).
_KANA_FUSED_UNLESS_AFTER: dict[str, tuple[str, ...]] = {
    "孵る": ("卵", "たまご", "タマゴ", "雛", "ひな", "ヒナ"),
    "吊る": ("を", "首"),
    "繰る": ("を",),
    "生る": ("実",),
}

# Kanji tokens the tagger cuts out of a name, by the lemma it gives them. 助 is
# UniDic's name-forming すけ, whose surfaces 介, 助, 亮 and 佐 end given names
# (雁助, 欧介) and court ranks (上総介); no word a learner wants is spelled with
# it (助手 and 紹介 are their own tokens), and 介 would take JMdict's かい
# 'shell'. The katakana slang スケ shares the lemma and stays.
_KANJI_NAME_PIECE_LEMMAS: frozenset[str] = frozenset({"助"})

# Kanji verbs the tagger makes by gluing a suffix to what follows, by their
# orthBase: 犯る (vulgar やる) is the crime suffix 犯 glued to what follows
# (殺人犯ったら); the verb itself never stands alone in a line. Before a quoting
# って the pair is re-cut on the raw stream instead (morphology._MISSPLITS).
_KANJI_FUSED_ORTH_BASES: frozenset[str] = frozenset({"犯る"})

# Honorific compounds the tagger (or the noun-suffix merge) makes from a name's
# last kanji: 夜|神さん is no 神さん 'wife', 夜|神君 no 神君 'deified Ieyasu',
# 快|人君, 伊豆|守殿. Turned away only right after a kanji, where they are the
# tail of a name; at a clause start (神さん！) they are the word.
_NAME_HONORIFIC_TAILS: frozenset[str] = frozenset({"神さん", "神君", "人君", "守殿", "主殿", "左殿", "内君"})

# An interjection the tagger reads as a kana verb when it stands alone: いえ ('no')
# as the potential いえる or the imperative of 言う. The verb inflects on (いえない,
# いえば, いえます); a bare いえ with nothing after it is the interjection, so only
# the bare token is turned away. The cost is a bare kana imperative いえ ('say it').
_KANA_BARE_INTERJECTIONS: frozenset[str] = frozenset({"いえ"})

# What continues a verb's 促音便 stem (待っ|て, 取っ|たって, 行っ|ちゃう, 放っ|とこ). A
# recovered kana stem cut at っ with none of these after it is a filler or a
# stutter (まっ いいか, もっ もちろん), not the verb.
_SOKUON_CONTINUATIONS: frozenset[str] = frozenset("たてだでちじと")

# How _kana_recovery brought a hiragana word back: by the content gate, or by
# name from the kana word list (services/kana_words.py). A recovered word takes
# the U4 window reject, and so does a listed kana spelling of a kanji-written
# word (ご|ちそう, お|しまい); a word JMdict writes in kana does not, as its
# longer expressions are listed spans, merged or joined before it is judged alone.
_KANA_RECOVERED = "recovered"
_KANA_AUX = "aux"
_KANA_AUX_CLASS = "aux class"
_KANA_LISTED = "listed"
_KANA_LISTED_SPELLING = "listed spelling"

#: The not-mined reason each preference gate reports. REJECT_STRUCTURE is absent
#: on purpose: particles, auxiliaries, symbols and debris are never a word the user seeks.
_PARSE_NOT_MINED: dict[str, NotMinedReason] = {
    REJECT_WORD_TYPE: NotMinedReason.WORD_TYPE,
    REJECT_SOUND_EFFECT: NotMinedReason.SOUND_EFFECT,
    REJECT_KANA_ONLY: NotMinedReason.KANA_ONLY,
    REJECT_SCRIPT: NotMinedReason.SCRIPT,
}


def _unmined_rejects(rejects: dict[str, NotMinedReason], seen_mined_forms: set[str]) -> dict[str, NotMinedReason]:
    """A parse's turned-away fronts minus every front the same parse mined elsewhere."""
    return {front: reason for front, reason in rejects.items() if front not in seen_mined_forms}


def _is_kana_candidate(surface: object) -> bool:
    """Pure hiragana once prolonged-sound marks are set aside (すげー).

    The surface shape kana recovery admits, and the one the whitelist rescue
    keeps recovery's own guards for.
    """
    return isinstance(surface, str) and _is_pure_hiragana(surface.replace("ー", ""))


# U4 lexicalized-expression reject. A kana-recovery candidate that IS an attested
# headword on its own (すむ, しれる) is still junk when it is really a fragment of
# a longer grammaticalized sequence (すみません, かもしれない). The signal: joining
# the candidate's surface with the contiguous FUNCTIONAL particles/auxiliaries
# around it reproduces a form the dictionary attests (as a term OR a reading —
# かもしれない is attested only as the reading of かも知れない). 接頭辞 joins too:
# おかえりなさい = お(接頭辞)+かえり(→かえる)+なさい, and the window おかえり attests
# via お帰り's reading, so the bare かえる recovery is suppressed. Restricting the
# join to 助詞/助動詞/接頭辞 is the false-positive guard: a content neighbor
# (ものすごい's 名詞 もの) never joins, so real vocabulary (すごい) abutting a
# lexicalized homograph is never suppressed.
_KANA_RECOVER_WINDOW_FUNCTIONAL_POS1: frozenset[str] = frozenset({"助詞", "助動詞", "接頭辞"})
# Max contiguous functional neighbors joined on EACH side of the candidate. Bounds
# the window enumeration (and the attestation probe) to O(side^2) joins per rare
# recovery candidate; grammaticalized sequences are short (にとって, かもしれない).
_KANA_RECOVER_WINDOW_MAX_SIDE: int = 3

# U8 ellipsis truncation-fragment reject. Fansub/CC lines cut a word off
# mid-utterance at an ellipsis (欲し…, 合…, タ… イガ…) and the tokenizer strands
# the severed head as a full content word. Applied on BOTH _mine_token branches
# and DICT-FREE (unlike U4/U5), so the video path benefits too. A token qualifies
# only when it DIRECTLY abuts an ellipsis char, tested by SET membership
# (``ch in _ELLIPSIS_CHARS``) — never the substring form ``ch in "…‥"``: the
# line-edge sentinel "" is a substring of every string, so the substring form
# would falsely mark every line-initial token adjacent and reject it.
_ELLIPSIS_CHARS: frozenset[str] = frozenset({"…", "‥"})
# (a) Cut conjugation: a 動詞/形容詞 stranded in a stem/連用/未然/仮定 form is a
# severed inflection (欲し…→欲する). Match the cForm PREFIX — unidic emits
# hyphenated values (連用形-一般, 連用形-促音便), so bare equality would never fire.
_ELLIPSIS_CUT_POS1: frozenset[str] = frozenset({"動詞", "形容詞"})
_ELLIPSIS_CUT_CFORM: frozenset[str] = frozenset({"連用形", "未然形", "語幹", "仮定形"})
# (b) Short fragment (≤5-char all-katakana or single-char surface) inside a
# STUTTER line of ≥2 ellipsis GROUPS, where a group is a maximal ellipsis run:
# ``……`` (the standard fansub double-marker) collapses to ONE group, so a lone
# trailing 夢…… survives while タ… イガ… stays two groups. Five chars is the
# smallest bound retaining the dict-free baseline's trailing プログラム fragment.
_ELLIPSIS_GROUP_RE = re.compile(r"[…‥]+")
_ELLIPSIS_STUTTER_MIN_GROUPS: int = 2
_ELLIPSIS_KATAKANA_FRAGMENT_MAX_CHARS: int = 5

_SUBTITLE_REGEX_MAX_PATTERN_CHARS = 512
_SUBTITLE_REGEX_MAX_REPLACEMENT_CHARS = 512
_REGEX_ATOM = r"(?:\\.|\[(?:\\.|[^\]\\])*\]|[^()[\]\\])"
_NESTED_UNBOUNDED_REPEAT_RE = re.compile(
    r"\(" + _REGEX_ATOM + r"*(?:[*+]|\{\d+,\})" + _REGEX_ATOM + r"*\)(?:[*+]|\{\d+,\})"
)
_REGEX_ALTERNATION_ATOM = r"(?:\\.|\[(?:\\.|[^\]\\])*\]|[^|()[\]\\])"
_QUANTIFIED_ALTERNATION_RE = re.compile(
    r"\((?:\?:)?(?P<body>"
    + _REGEX_ALTERNATION_ATOM
    + r"*(?:\|"
    + _REGEX_ALTERNATION_ATOM
    + r"*)+)\)(?:[*+]|\{\d+,\})(?!\+)"
)


# A character class holding one literal, non-meta character is the character
# (``[a]`` ≡ ``a``). Folding it before the branch comparison keeps the overlap
# check from being defeated by trivially equivalent spellings. Anything richer
# (ranges, negation, multi-char classes) is left alone — the detector stays a
# conservative syntactic screen, not a regex-equivalence prover.
_TRIVIAL_CHAR_CLASS_RE = re.compile(r"\[([^\\\^\]])\]")


def _normalize_alternation_branch(branch: str) -> str:
    return _TRIVIAL_CHAR_CLASS_RE.sub(r"\1", branch)


def _has_overlapping_quantified_alternation(pattern: str) -> bool:
    """Whether a simple quantified alternation has prefix-overlapping branches."""
    for match in _QUANTIFIED_ALTERNATION_RE.finditer(pattern):
        branches: list[str] = []
        start = 0
        escaped = False
        in_class = False
        body = match.group("body")
        for index, char in enumerate(body):
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == "[":
                in_class = True
            elif char == "]":
                in_class = False
            elif char == "|" and not in_class:
                branches.append(body[start:index])
                start = index + 1
        branches.append(body[start:])
        branches = [_normalize_alternation_branch(branch) for branch in branches]
        for index, branch in enumerate(branches):
            if any(branch.startswith(other) or other.startswith(branch) for other in branches[index + 1 :]):
                return True
    return False


def compile_subtitle_regex_filter(pattern: str, replacement: str) -> re.Pattern[str]:
    """Compile a size-bounded subtitle filter and validate its replacement."""
    if len(pattern) > _SUBTITLE_REGEX_MAX_PATTERN_CHARS:
        raise ValueError(f"pattern exceeds {_SUBTITLE_REGEX_MAX_PATTERN_CHARS} characters")
    if len(replacement) > _SUBTITLE_REGEX_MAX_REPLACEMENT_CHARS:
        raise ValueError(f"replacement exceeds {_SUBTITLE_REGEX_MAX_REPLACEMENT_CHARS} characters")
    try:
        compiled = re.compile(pattern)
        compiled.sub(replacement, "")
    except (re.error, IndexError, OverflowError) as e:
        raise ValueError(str(e)) from e
    if _NESTED_UNBOUNDED_REPEAT_RE.search(pattern):
        raise ValueError("nested unbounded repeats are not allowed")
    if _has_overlapping_quantified_alternation(pattern):
        raise ValueError("quantified groups with overlapping alternatives are not allowed")
    # stdlib re has no wall-clock timeout. Size limits plus the nested-repeat and
    # overlapping-alternation rejects cover common stalls, but cannot prove safety.
    return compiled


def _expand_unfolded(match: re.Match[str], template: str, text: str) -> str:
    """``match.expand(template)`` with every group read from ``text``, the line ``match`` ran on unfolded.

    The subtitle filter matches a line with its no-break spaces folded, one
    character for one, so a group's span cuts ``text`` at the same offsets.
    ``re`` itself expands the template (escapes, numbered and named references,
    ``\\g<0>``) against a stand-in match whose groups are single private-use
    characters absent from the template; each is then swapped for its group's
    text on ``text``, an unmatched group for ``""`` as ``re`` expands it.
    """
    if text[match.start() : match.end()] == match.group():
        return match.expand(template)
    pattern = match.re
    markers = [char for char in map(chr, range(0xE000, 0xF900)) if char not in template][: pattern.groups + 1]
    names = {index: name for name, index in pattern.groupindex.items()}
    groups = "".join(
        f"(?P<{names[index]}>{markers[index]})" if index in names else f"({markers[index]})"
        for index in range(1, pattern.groups + 1)
    )
    stand_in = re.match(f"{markers[0]}(?={groups})", "".join(markers))
    assert stand_in is not None  # the stand-in pattern reads its own markers by construction
    captured = {
        ord(markers[index]): text[match.start(index) : match.end(index)] if match.start(index) >= 0 else ""
        for index in range(pattern.groups + 1)
    }
    return stand_in.expand(template).translate(captured)


def _is_katakana_surface_char(ch: str) -> bool:
    """True for any char in the katakana Unicode block U+30A0–U+30FF.

    Whether a char can belong to a katakana *surface* — used by
    ``_is_all_katakana``. The block spans the phonetic kana plus the
    prolonged-sound mark ー (U+30FC) and small tsu ッ (U+30C3), but also the
    non-phonetic separators ゠ (U+30A0) and ・ (U+30FB). Belonging to a surface
    is a broader test than *continuing a run* (``_continues_katakana_run``),
    which excludes those two separators.
    """
    return "゠" <= ch <= "ヿ"


# Non-phonetic katakana-block chars that are author-inserted SEPARATORS, not
# unmerged-run glue: ・ (U+30FB middle dot) and ゠ (U+30A0 double hyphen). A run
# broken by one of these (アイス・ベア, メリット・デメリット) is two intended words,
# not a tokenizer-fragmented compound — so they must not extend a run for the
# fragment guard even though they sit inside the katakana surface block.
_KATAKANA_RUN_SEPARATORS: frozenset[str] = frozenset({"・", "゠"})


def _continues_katakana_run(ch: str) -> bool:
    """True when ``ch`` extends a katakana run for the fragment-guard adjacency test.

    A katakana-block char (``_is_katakana_surface_char``) EXCEPT the author-inserted
    separators ・/゠ (``_KATAKANA_RUN_SEPARATORS``): those mark a deliberate word
    boundary, so a token abutting one is NOT a fragment of a longer run.
    """
    return _is_katakana_surface_char(ch) and ch not in _KATAKANA_RUN_SEPARATORS


def _is_all_katakana(surface: str) -> bool:
    """True when every non-whitespace char of ``surface`` is katakana (>=1 char).

    Mirrors the katakana-loanword branch of ``TokenInclusionRule.should_include``
    (all-katakana ⇒ no kanji): the fragment guard only ever reasons about tokens
    that branch already accepted, and deliberately ignores mixed loanword verbs
    (サボる, ヤバい) whose hiragana okurigana makes them not all-katakana. Uses the
    broad surface-char test (``_is_katakana_surface_char``), NOT the run-continuation
    test — a ・/゠ inside a surface still counts toward all-katakana.
    """
    non_ws = [c for c in surface if not c.isspace()]
    return bool(non_ws) and all(_is_katakana_surface_char(c) for c in non_ws)


def _cue_line_gate(
    has_target_script: Callable[[str], bool] | None, skip_line: Callable[[str], bool] | None
) -> Callable[[str], bool] | None:
    """The bilingual-cue line gate: a line in the mining script that ``skip_line`` does not name."""
    if has_target_script is None or skip_line is None:
        return has_target_script
    return lambda line: has_target_script(line) and not skip_line(line)


def _is_godan_imperative(feature: Any) -> bool:
    """Whether the tagger read the token as a godan verb's 命令形 (持て, 従え)."""
    ctype = getattr(feature, "cType", None)
    cform = getattr(feature, "cForm", None)
    return isinstance(ctype, str) and ctype.startswith("五段") and isinstance(cform, str) and cform.startswith("命令形")


# Godan 未然形 endings before the passive auxiliary れる (刺さ|れ|た, 抜か|れ|た).
_GODAN_MIZEN_A_ROW: frozenset[str] = frozenset("かがさざただなばまらわぱ")
# Honorifics a 未然形 + れ spells by their own conjugation (来て下された is 下さる).
_HONORIFIC_ARU_VERBS: frozenset[str] = frozenset({"下さる"})


def _godan_passive_aru_verb(token: Any, inflected_surface: str) -> str:
    """The -aru verb a godan passive spells (刺さ|れ|た → 刺さる), or ``""``.

    Only a kanji-stem godan 未然形 the tagger split from a れ that inflects on:
    a kana stem is left out (なされた is mostly the honorific なさる), and so are
    the honorific 下さる and a span that ends at れ.
    """
    feature = getattr(token, "feature", None)
    ctype = getattr(feature, "cType", None)
    cform = getattr(feature, "cForm", None)
    surface = getattr(token, "surface", None)
    if not (isinstance(ctype, str) and ctype.startswith("五段") and isinstance(cform, str)):
        return ""
    if not cform.startswith("未然形") or not isinstance(surface, str) or len(surface) < 2:
        return ""
    if surface[-1] not in _GODAN_MIZEN_A_ROW or _is_pure_hiragana(surface):
        return ""
    if not (inflected_surface.startswith(surface + "れ") and len(inflected_surface) > len(surface) + 1):
        return ""
    aru_verb = surface + "る"
    return "" if aru_verb in _HONORIFIC_ARU_VERBS else aru_verb


def _token_morph(token: Any) -> str:
    """A duck token's morphological features, or "" (fugashi nodes have none).

    ``isinstance`` rather than truthiness: a MagicMock token in a test
    auto-creates a truthy ``morph`` attribute.
    """
    morph = getattr(token, "morph", "")
    return morph if isinstance(morph, str) else ""


def _differs_by_okurigana_only(orth_base: str, lemma: str) -> bool:
    """Whether ``orth_base`` is ``lemma`` with only its trailing okurigana changed.

    True iff the two share a common leading prefix and BOTH differing tails are
    pure hiragana — so every kanji sits in the shared stem (呼ばる/呼ぶ → stem 呼,
    tails ばる/ぶ; 抜る/抜く → stem 抜). A kanji difference pushes a kanji into a
    tail and fails (帰れる/返る → stems 帰≠返; 治せる/直す → 治≠直; 殺る/遣る → 殺≠遣).

    This is the load-bearing safety gate for the U3 attest-or-remap guard: unidic's
    canonical ``lemma`` silently collapses kanji-variant homographs (殺る→遣る,
    賭ける→掛ける, 帰れる→返る) onto a DIFFERENT-meaning or different-orthography
    headword. Remapping a card front onto such a lemma would ship the wrong
    homograph's spelling/definition — the exact bug Issues #19/#5 fix at the
    lookup layer by keying on ``mined_form``. Requiring an okurigana-only
    derivation confines the remap to genuine same-kanji suffix collapses (the
    classical passive 呼ばる, not covered by ``morphology._FOLD_SUFFIX_PAIRS``),
    where the base spelling is unambiguous.
    """
    i = 0
    limit = min(len(orth_base), len(lemma))
    while i < limit and orth_base[i] == lemma[i]:
        i += 1
    return _is_pure_hiragana(orth_base[i:]) and _is_pure_hiragana(lemma[i:])


def _apply_sami_timing(subs: pysubs2.SSAFile) -> None:
    """Give a SAMI file one cue per SYNC time, shown until the next SYNC time.

    SAMI states no end: a SYNC's text shows until the next SYNC replaces it,
    and fansub files clear a cue with an ``&nbsp;`` SYNC. pysubs2 instead makes
    one event per SYNC and guesses its end (start + 500 ms + 67 ms a
    character, clamped to the next event's start). The guess cut a Korean line
    off before its clearing SYNC (2.57 s of a cue shown until 3.5 s), and a
    bilingual Korean file, which writes each language class (KRCC, ENCC) as
    its own SYNC at one time, clamped the Korean cue to zero length. Events
    sharing a start are joined line by line, so the language's bilingual-cue
    gate can drop the other language's line; each then ends where the next
    SYNC time begins. The last keeps the latest guess among its events, as
    nothing follows it.
    """
    cues: list[pysubs2.SSAEvent] = []
    for event in subs.events:
        if cues and event.start == cues[-1].start:
            cue = cues[-1]
            cue.text = "\\N".join(text for text in (cue.text, event.text) if text)
            cue.end = max(cue.end, event.end)
            continue
        if cues:
            cues[-1].end = event.start
        cues.append(event)
    subs.events = cues


class SubtitleParserService:
    """Parse subtitles and extract Japanese vocabulary words (stateless service)."""

    def __init__(
        self,
        config: AnkiMinerConfig,
        term_lookup: TermLookup | None = None,
        name_lookup: NameLookup | None = None,
        reading_lookup: ReadingLookup | None = None,
        kana_attest_lookup: KanaAttestLookup | None = None,
        term_common_lookup: TermCommonLookup | None = None,
        term_rules_lookup: TermRulesLookup | None = None,
        form_lookup: FormLookup | None = None,
        *,
        tag_lookup: FormLookup | None = None,
        mined_form_policy: "MinedFormPolicy | None" = None,
        reading_support: "ReadingSupport | None" = None,
        script_gate: Callable[[str], bool] | None = None,
        token_merger: "TokenMerger | None" = None,
        compound_matching: bool = True,
        token_post_pass: TokenPostPass | None = None,
        normalize: Callable[[str], str] | None = None,
        has_target_script: Callable[[str], bool] | None = None,
        skip_line: Callable[[str], bool] | None = None,
        strip_labels: Callable[[str], str] | None = None,
        skip_style_lines: Callable[[Sequence[tuple[str, str]]], Sequence[bool]] | None = None,
        name_piece_rejects: bool = False,
        ellipsis_fragment_guard: bool = True,
        sentence_annotation: bool = True,
        attested_reading_fallback: bool = False,
        force_include: Callable[[str], bool] | None = None,
        defer_tagger: bool = False,
    ):
        """Initialize the subtitle parser.

        Args:
            config: Configuration for parsing
            term_common_lookup: Optional batch commonness probe
                (``DefinitionService.offline_term_commonness``). When provided,
                the verb-front resolver narrows its deinflection override pool to
                headwords a commonness-aware offline dict tags common, so an
                archaic/rare longer-prefix candidate (呼ばる from 呼ばれる) can't
                displace the unidic orthBase. ``None`` (or a chain with no aware
                dict) keeps the resolver byte-identical to pre-commonness.
            term_rules_lookup: Optional rules-aware deinflection attestation
                probe (``DefinitionService.offline_deinflection_terms_exist``).
                Each candidate keeps its terminal condition mask so dictionary
                entry POS rules can reject incompatible headwords. ``None``
                makes resolver overrides fail closed to ``orth_base``.
            kana_attest_lookup: Optional term-OR-reading offline existence probe
                (``DefinitionService.has_offline_definitions``). When provided,
                pure-hiragana content words the script gate would drop (きれい,
                ある, すごい) are recovered iff their mined-form card front is an
                attested dictionary headword (by term OR reading — きれい is only
                a reading). ``None`` (no offline dict) safe-degrades to the
                pre-recovery behavior: all pure-hiragana content words dropped.
            term_lookup: Optional batch headword-existence probe
                (``DefinitionService.offline_terms_exist``). When provided,
                dictionary-attested multi-token spans are merged into single
                words (Yomitan longest-match). ``None`` (no offline dictionary
                or raw-entry-only callers) keeps parsing byte-identical to
                the pre-compound-matching behavior.
            name_lookup: Optional batch exact-membership probe over enabled
                name wordsets (``WordsetService.excluded_terms``). When
                provided, multi-token names are reconstructed from raw token
                surfaces so the later exact wordset filter sees the full name.
                Kept separate from ``term_lookup`` because name candidates
                must never deinflect an adjective-misclassified tail.
            reading_lookup: Optional batch attested-readings probe
                (``DefinitionService.offline_term_readings``). When provided,
                merged-compound kana is corrected to the dictionary's attested
                reading (``morphology.attest_merged_readings`` — the rendaku /
                on-kun junction fix, 2026-07 audit F2). Independent of the
                compound matcher: the morphology merges it serves
                (noun-suffix/prefix/nominalizer) run regardless.
                ``None`` keeps parsing byte-identical.
            mined_form_policy: Optional card-front policy
                (``languages.profile.MinedFormPolicy``) consulted at the emit
                site instead of ``models.word.select_mined_form``. ``None`` runs
                that JA function verbatim, which is what the drift canary pins.
                Duck-typed: ``services`` keeps no runtime import of
                ``languages``.
            reading_support: Optional word-reading provider
                (``languages.profile.ReadingSupport``) that owns the card's
                reading fields outright at the emit site. ``None`` — every JA
                path, since the ja profile's parser factory passes nothing —
                runs today's JA derivation verbatim. Duck-typed like
                ``mined_form_policy``.
            script_gate: Optional final script decision for the inclusion rule
                (``languages.profile.ScriptSupport.contains_target_script``).
                ``None`` — every JA path — keeps ``should_include``'s kanji /
                katakana / loanword ladder exactly as it was; a callable
                replaces only its last step, which is what lets a pure-hangul
                Korean word be mined at all.
            token_merger: Optional language-specific token-merge pass run on the
                merged stream, right after the JA compound-suffix passes
                (``languages.ko.predicate_merge.KoreanPredicateMerger``). Called
                as ``merge_line(text, tokens, attest)`` with the SAME memoised
                existence probe the compound matcher uses. ``None`` — every JA
                and ZH path — and any config with no offline dictionary (no
                probe to pass) skip it entirely, so output stays byte-identical.
                Duck-typed like ``mined_form_policy``.
            compound_matching: Whether the dictionary-attested compound matcher
                may run at all. The matcher joins adjacent tokens with "" and
                reads UniDic POS names, so a space-delimited language passes
                ``False`` through its ``create_parser`` (a spaced match would
                print ``NewYork``), as do zh/yue, whose jieba tags can never
                equal the UniDic POS the matcher stamps its synthetics with.
                ``True`` — every ja path, and ko today — keeps the pre-seam gate
                exactly: built whenever a term lookup is wired.
            form_lookup: Optional batch read of a term's ``(content, tags)`` rows
                from the enabled offline chain (spec R36,
                ``DefinitionService.offline_term_rows``). Handed to
                ``token_post_pass`` as its third argument and read NOWHERE else
                in this service, so only a language that injects a post-pass (or
                whose ``create_parser`` composes it into ``reading_lookup``, as uk
                does for S24) can reach it: every other path — ja/ko/zh included
                — is byte-identical whether this is wired or not. Hebrew's
                ``HebrewLemmaPass`` resolves a card front against the dictionary's
                own form table, which the existence-only ``term_lookup`` cannot do.
            tag_lookup: The same rows for what reads their entry tags
                (``DefinitionService.offline_tagged_term_rows``): a dictionary
                without tags does not hide those of one below it. ``None`` reads
                them from ``form_lookup``.
            token_post_pass: Optional language post-pass over the RAW tagger
                tokens (spec §4.3 item 2(b): separable-verb reattachment gated on
                dictionary attestation). Called once per line as
                ``token_post_pass(raw_tokens, attest, form_lookup)`` — ``attest``
                is the parser's memoised existence probe and ``form_lookup`` the
                R36 row read, both None without a dictionary — before every merge
                pass, and its result IS the line's raw token list. ``None`` —
                every ja/ko/zh path — runs nothing.
            normalize: The mining language's text normaliser for cue text and
                reading units (``LanguageProfile.normalize``), replacing the
                Japanese pair in :func:`clean_subtitle_text`. ``None`` — every
                ja/ko parser — keeps the Japanese pair.
            has_target_script: The mining language's script gate
                (``LanguageProfile.ScriptSupport.contains_target_script``),
                which makes :func:`clean_subtitle_text` drop the lines of a
                multi-line cue written in another script — the English half of
                a bilingual zh subtitle. ``None`` — every ja/ko path — keeps
                every physical line of every cue.
            skip_line: True for a cleaned line that shares the mining language's
                script but is another language (a Chinese line in a Japanese
                file). Such a line is listed and previewed like any other and
                never tokenized, so no word is mined from it. ``None`` — every
                language but ja — tokenizes every line.
            strip_labels: Rewrites a cue's normalized text, its physical lines
                still apart, deleting labels that are not speech (ja: a 〔…〕
                group that names a sound; :func:`clean_subtitle_text`).
                ``None`` — every language but ja — changes nothing.
            skip_style_lines: Given every cue of one file as ``(style, cleaned
                text)``, says for each whether its style marks it as another
                language (ja: a kana-less line in the Chinese style of a
                bilingual ASS file, which ``skip_line`` judges alone and
                misses). Such a cue is listed and never tokenized, like one
                ``skip_line`` names. ``None`` — every language but ja — asks
                nothing.
            name_piece_rejects: Whether a token UniDic cut out of a Japanese
                name is turned away (``_is_kanji_glue``,
                ``_is_name_honorific_tail``): its tables read UniDic lemmas and
                orthBases. ``True`` from the ja factory only; another
                segmenter's 助 or 主殿 is an ordinary word. The same holds for a
                piece UniDic cut out of a run of Latin letters
                (``_is_letter_run_fragment``, ＣＨ|ＰＰ): a Latin-script
                segmenter's gon|na is two pieces of one word, each a card.
            ellipsis_fragment_guard: Whether the U8 truncation-fragment reject
                (``_is_ellipsis_truncation_fragment``) runs at all. Both of its
                signals read Japanese: a severed conjugation is recognised by a
                unidic ``cForm``, and a single-character surface is a cut word
                only where words are usually longer. A character-dense language
                passes ``False`` — 钱…钱不见了… is a line ABOUT 钱 — and the whole
                guard is skipped, neither half being able to mean for its tokens
                what it means for unidic's. ``True`` — every ja path — keeps the
                reject exactly as it was.
            sentence_annotation: Whether to generate the sentence
                furigana/reading fields from the token stream. They assume
                contiguous kana-bearing tokens: for a language with no
                ``LanguageProfile.sentence_annotator`` they print the sentence
                with its spaces deleted, so such a factory passes ``False`` and
                the fields stay empty.
            attested_reading_fallback: Spec S24. With an injected
                ``reading_support`` whose ``word_reading`` answers ``""``, take
                the card front's reading from the dictionary when exactly one
                attested reading exists (``resolve_attested_reading``): ru/uk's
                stressed headword (читать). Furigana and ``resolved_reading``
                stay ``""``. ``False`` — every ja/ko/zh path — leaves the
                injected branch as it was.
            force_include: The run's whitelist probe over a card front
                (``WordListService.is_whitelisted``), or None when the run
                honours no whitelist. A token every inclusion path rejects is
                still mined when its tag is one of the profile's
                ``rescuable_tags`` and this accepts its card front (R1). The
                front is the exact ``mined_form`` the word is emitted with, so a
                rescued word is always force-included in phase 2.
            defer_tagger: Acquire the tokenizer on first use instead of now: a
                caller that only reads lines (``parse_raw_entries``) never
                loads it.
        """
        self.config = config
        # Perf-audit counters (Task 28): cumulative wall-clock spent in offline-
        # dictionary probe calls vs in tagger tokenization for the CURRENT
        # parse_* call. Reset at the start of each public entry point
        # (_reset_perf_counters) and logged at DEBUG at that call's end
        # (_log_parse_probe_timing) — gate data for the PB2 (staged-batching
        # parser) and PB7 (threading.local tagger) rewrite decisions.
        self._probe_time_s: float = 0.0
        self._tokenize_time_s: float = 0.0
        # Card-front policy for the emit site. None ⇒ the JA static runs
        # verbatim (see _resolve_word_identity); the kana-recovery probe stays
        # on the static either way.
        self._mined_form_policy = mined_form_policy
        # Word-reading provider for the emit site. None ⇒ the JA derivation runs
        # verbatim (see _emit_word); the ja profile never injects one.
        self._reading_support = reading_support
        # Language-specific merge pass for the merged stream (ko: 공부 + 하 →
        # 공부하다). Runs only when an offline existence probe exists (see
        # _build_line_state); None ⇒ JA/ZH behaviour verbatim.
        self._token_merger = token_merger
        # Language post-pass over the raw tagger tokens (§4.3 item 2(b)); None ⇒
        # the tagger output is the raw token list, verbatim.
        self._token_post_pass = token_post_pass
        # R36's form lookup, read ONLY as the post-pass's third argument: a parser
        # without a post-pass never touches it, so wiring it changes nothing for
        # any language but the one whose post-pass asks.
        self._form_lookup = form_lookup
        self._tag_lookup = tag_lookup if tag_lookup is not None else form_lookup
        # Cue/unit text normaliser (spec S5); None ⇒ the Japanese pair verbatim.
        self._normalize = normalize
        # U8 truncation-fragment reject; False ⇒ skipped outright, both of its
        # signals being unidic-shaped (see _mine_token).
        self._ellipsis_fragment_guard = ellipsis_fragment_guard
        # UniDic name-piece rejects; False ⇒ skipped (see _mine_token).
        self._name_piece_rejects = name_piece_rejects
        # Bilingual-cue line gate; None ⇒ every physical line of a cue is kept.
        # Injected once per instance, so the per-FILE line cache below can never
        # replay line state tokenized under a different gate.
        # In a multi-line cue a line skip_line names goes with the other-script
        # lines: it is judged per physical line here, before the cue is flattened.
        self._has_target_script = _cue_line_gate(has_target_script, skip_line)
        # Same-script foreign-line reject for the flattened cue (see the
        # skip_line argument): what is left for it is a cue of such lines only.
        self._skip_line = skip_line
        # Non-speech label strip, run inside the text cleaning (see the strip_labels argument).
        self._strip_labels = strip_labels
        # Per-file style reject (see the skip_style_lines argument).
        self._skip_style_lines = skip_style_lines
        # Sentence furigana/reading generation (spec 6.1 #2); False ⇒ the three
        # annotation fields stay "".
        self._sentence_annotation = sentence_annotation
        # Spec S24: a blank injected reading may take a unique attested dictionary reading.
        self._attested_reading_fallback = attested_reading_fallback
        self._reading_lookup = reading_lookup
        # Shared process-wide tagger (see services/tagger.py for the single-flight
        # invariant). __init__ may block ~2-3s on the lazy build if a user triggers
        # the first SubtitleParserService before the background prewarm worker
        # finishes; worst case is the same wait they'd incur anyway, no correctness
        # impact. GUI-thread call sites that only call parse_raw_entries never
        # tokenize, so they don't race the worker thread's .parse() calls on this
        # shared tagger.
        # get_shared_tagger stays a module attribute: the pre-existing tests patch
        # THIS name, so the ja branch must keep calling it here.
        # config_language, never the raw field: the config accepts every code in
        # _LANGUAGE_CODES, including ones with no registered profile yet, and a
        # raw read would take an unregistered code straight into get_tagger's
        # ValueError — out of a constructor every mining path (and the curation
        # dialog, which builds this service directly) runs through.
        # Function-local for the same reason as _load_subtitle_file's import: a
        # module-level registry import here is circular.
        from anki_miner.languages.registry import config_language, get_profile

        language = config_language(config)
        # Deferred, the parser starts in the state release_tagger leaves: _tagger() acquires one on first use.
        self.tagger = None if defer_tagger else (get_shared_tagger() if language == "ja" else get_tagger(language))
        # The language whose tagger this is - NOT config.language: the two part
        # ways on the degrade path, and _warn_if_nothing_mined names both.
        self._tagger_language = language
        # A whitelisted code with no registered profile degrades to ja above so
        # Settings still loads; tokenizing it would mine the wrong language.
        requested = getattr(config, "language", None)
        self._unavailable_language: str | None = (
            requested if isinstance(requested, str) and requested != language else None
        )
        # POS/subtype inclusion gate, snapshotted from the (frozen) config.
        self._inclusion_rule = TokenInclusionRule(
            allowed_pos=frozenset(config.allowed_pos),
            excluded_subtypes=frozenset(config.excluded_subtypes),
            script_gate=script_gate,
            rescuable_tags=frozenset(get_profile(language).pos_defaults.rescuable_tags),
        )
        self._force_include = force_include
        # Settings → Word Filters → Mine numbers with counters (3人 → よにん).
        self._number_counters: bool = config.mine_number_counters
        # The same test Anki's vocabulary scan keeps fronts by: a rescued front
        # outside the mining language's script could never read as known again.
        self._rescue_script = get_profile(language).script.contains_target_script
        # Exact-headword existence serves compound/front remap gates; the sibling
        # rules-aware probe serves deinflection overrides. Keeping them distinct
        # prevents an attested but POS-incompatible headword from winning solely
        # on spelling (see _resolve_front / resolve_dictionary_form).
        self._term_lookup = term_lookup
        self._term_rules_lookup = term_rules_lookup
        # Per-instance MEMOIZED existence probe shared by the compound-merge gate
        # (morphology.merge_compound_suffixes) AND the compound matcher: caches
        # existence per surface so a repeated corpus (count_lemmas's hot path)
        # probes each distinct surface through the underlying
        # offline dictionary at most once. None when no dict is wired — the merge
        # passes then run UNGATED, so the no-dict output is byte-identical to the
        # pre-gate behavior (exactly like the matcher's term_lookup gating).
        self._exist_memo: dict[str, bool] = {}
        self._attest: AttestLookup | None = self._memoized_attest if term_lookup is not None else None
        # Commonness probe for the verb-front resolver (see _memoized_term_common /
        # _resolve_front). None ⇒ the resolver keeps its full attested override
        # pool (pre-commonness behavior). _common_memo caches per-surface verdicts;
        # _common_aware caches the chain-level "is any offline dict commonness-
        # aware" answer (None = not yet probed, False = unaware → always degrade).
        self._term_common_lookup = term_common_lookup
        self._common_memo: dict[str, bool] = {}
        self._common_aware: bool | None = None
        # Dictionary-attested compound matching (see services/compound_matcher.py).
        # Built only when a term lookup is injected (COMPOUND_MATCHING is always
        # on); spans may start at any structurally contentful token (verb-headed
        # nouns like 動く歩道) — the inclusion rule gates the COMPLETED synthetic,
        # not the start token — and the matcher shares the SAME memoized probe so
        # a surface's existence is looked up once across the merge gate and the
        # matcher.
        self._compound_matcher: CompoundDictionaryMatcher | None = None
        if self._attest is not None and COMPOUND_MATCHING and compound_matching:
            self._compound_matcher = CompoundDictionaryMatcher(
                self._attest,
                self._inclusion_rule,
                force_include=force_include,
                # Memoized single-headword probe; the cache it reads is created
                # later in __init__, before any line is merged.
                reading_lookup=self._attested_readings if reading_lookup is not None else None,
                entry_tags=self._entry_tags if self._tag_lookup is not None else None,
            )
        # Masu-stem nominalization (see services/masu_stem_nominalizer.py).
        # Shares the same memoized probe; None when no dict is wired, so the
        # no-dict output stays byte-identical to pre-fix behavior.
        self._masu_stem_nominalizer: MasuStemNominalizer | None = None
        if self._attest is not None:
            self._masu_stem_nominalizer = MasuStemNominalizer(self._attest, self._tag_lookup)
        # Grammar-cut words (思わず, 実は, くだらない; see services/lexical_joiner.py).
        # Attested through the term-OR-reading probe because the kana adjectives
        # are JMdict readings; None without one keeps the no-dict output unchanged.
        # Settings → Word Filters → Mine grammar points decides the list's grammar rows (んだ, ください),
        # Mine interjections its interjection rows (あのね, しまった).
        self._lexical_joiner: LexicalJoiner | None = None
        if kana_attest_lookup is not None:
            self._lexical_joiner = LexicalJoiner(
                kana_attest_lookup,
                self._inclusion_rule.allowed_pos,
                grammar_points=config.mine_grammar_points,
                interjections=config.mine_interjections,
            )
        # The same setting decides the kanji spelling of the ください row (下さい; see _kanji_request_front).
        self._grammar_points: bool = config.mine_grammar_points
        # Name resources define raw-source boundaries independently of the
        # ordinary dictionary. This pass runs before dictionary matching so an
        # exact name remains available to the late exact name-wordset filter;
        # the dictionary matcher then processes only the residual tokens.
        self._name_matcher: NameSpanMatcher | None = None
        if name_lookup is not None:
            self._name_matcher = NameSpanMatcher(name_lookup, self._inclusion_rule)
        # Reading-capable offline existence probe for kana recovery
        # (see _recover_kana_content_word). None ⇒ no recovery, safe degrade.
        self._kana_attest_lookup = kana_attest_lookup
        self._filter_pattern: re.Pattern[str] | None = None
        if config.use_subtitle_regex_filter and config.subtitle_regex_filter:
            try:
                self._filter_pattern = compile_subtitle_regex_filter(
                    config.subtitle_regex_filter, config.subtitle_regex_replacement
                )
            except ValueError as e:
                # Bad pattern at the boundary should not crash mining. Disable
                # and surface in the log; GUI validation should catch this on save.
                logger.warning(
                    "Invalid subtitle_regex_filter %r: %s; filter disabled for this run",
                    config.subtitle_regex_filter,
                    e,
                )
                self._filter_pattern = None
        # Per-parse memo caches; initialised here with type annotations so
        # mypy knows the shapes; reset at the top of each parse_* call via
        # _reset_caches() so a second invocation never sees stale entries.
        self._fg_cache: dict[str, str] = {}
        self._rd_cache: dict[str, str] = {}
        self._reset_caches()
        # Per-FILE tokenization cache (distinct lifetime from the per-parse memo
        # caches above): resolved path -> (stat fingerprint, line-state tuples).
        # Filled on the first _iter_parsed_lines pass over a file and reused by
        # any later pass over the SAME path+mtime_ns+ctime_ns+size (e.g. every
        # mining run's own count_lemmas → parse_subtitle_file double-parse, see
        # EpisodeProcessor._phase1_parse).
        # Survives across parse_* calls; a fingerprint change invalidates the
        # entry. _reset_caches() does NOT touch this — it is not a per-parse cache.
        #
        # Size-bounded: capped at _LINE_CACHE_MAX_FILES entries via LRU
        # eviction (pop the oldest key when full). Prevents unbounded growth during
        # a large whole-corpus run while still caching all files touched in Phase 1
        # for Phase 2 reuse when the corpus fits within the cap.
        self._line_cache: dict[
            Path,
            tuple[tuple[int, int, int], list[tuple[str, list, list, float, float, float]]],
        ] = {}
        # Verb-front resolver memo (distinct lifetime from the per-parse memos,
        # like _line_cache): the deinflect + offline existence lookup is
        # deterministic per (inflected_surface, orth_base, cType), so it survives
        # across parse_* calls and is bounded by clear-on-cap (_FRONT_CACHE_CAP).
        self._front_cache: dict[tuple[str, str, str, bool, str], str] = {}
        # Kana-recovery memo (same lifetime/bounding rationale as _front_cache):
        # the recovery decision — content_gate_ok + the SQLite existence probe —
        # is deterministic per token shape (the key _kana_recovery builds), so
        # _should_include_word runs it once per distinct token instead of once
        # per occurrence (count_lemmas is a hot path: tens of thousands of
        # tokens). Caches misses too.
        self._kana_recover_cache: dict[tuple[str, str, str | None, bool, str, str, bool], str | None] = {}
        # U4 lexicalized-window attestation memo (see _rejected_by_lexicalized_window).
        # Keyed on the JOINED WINDOW STRING, never on (surface, pos1): the window
        # verdict is context-dependent, so the same recovery candidate can be
        # rejected in one line (すみません) and recovered in another (すみます). Same
        # clear-on-cap bounding as the caches above.
        self._kana_window_cache: dict[str, bool] = {}
        # Whether a word before する takes it (_takes_suru), by that word's front.
        self._takes_suru_memo: dict[str, bool | None] = {}
        self._variant_headword_memo: dict[str, int] = {}
        # The line last asked for an emission highlight end, with the ends found on it:
        # (raw tokens, text, {(start, end): (token, highlight end)}). See _emission_highlight_end.
        self._emission_end_line: tuple[Any, str, dict[tuple[int, int], tuple[Any, int]]] = (None, "", {})
        # F-08 step 2: per-file cue spans to leave out, on the file's own
        # timeline (set_skip_ranges). Like _line_cache it survives parse_* calls;
        # unlike it, it is applied at yield, so the cached line states stay whole.
        self._skip_ranges: dict[Path, tuple[tuple[float, float], ...]] = {}
        # The per-file name pass (_name_merged_line_states), which runs where the
        # ja factory passes name_piece_rejects. A plain attribute, so that a
        # measurement can switch the pass off; no setting reads it.
        self._file_name_list: bool = True
        # Verdicts of _katakana_run_is_words, keyed by the run and the shape of its
        # tokens and never by a file's names; bounded like _exist_memo. It also
        # holds _fold_katakana_native_front's dictionary verdict, by surface.
        self._katakana_run_memo: dict[tuple[Any, ...], bool] = {}
        # Whether the dictionary tags a surface as an interjection (_is_listed_interjection),
        # by surface and never by the switch; bounded like _front_cache.
        self._interjection_memo: dict[str, bool] = {}
        # Mine the interjections the dictionary lists (_is_listed_interjection): Settings → Word
        # Filters → Mine interjections. Read at every token, so it can be set after construction.
        self._mine_interjections: bool = config.mine_interjections
        # Mine the words after a て-form that the verb's chain does not take in (_is_te_auxiliary_card:
        # 混ぜてやれ, 渡ってもいい, 研いでくださった): Settings → Word Filters → Mine words after a て-form.
        # Read at every token, so it can be set after construction.
        self._mine_te_auxiliaries: bool = config.mine_te_auxiliaries
        # A person's name as a card (_is_person_name): Settings → Word Filters → Mine person names. Off:
        # a name is no card, even where the subtype settings mine proper nouns. Read at every token.
        self._mine_person_names: bool = config.mine_person_names

    # ------------------------------------------------------------------
    # Per-parse memoization helpers
    # ------------------------------------------------------------------

    def _reset_caches(self) -> None:
        """Assign fresh empty dicts to the per-parse memo caches.

        Called at the start of every public parse_* entry-point so a second
        invocation on the same service instance never serves entries from a
        previous parse run.  Also called from ``__init__`` so the shapes are
        initialised in exactly one place. Only the expression (``mined``) path
        still memoizes furigana/reading; sentence + bold furigana now reuse the
        per-line ``raw_tokens`` directly via the ``*_from_tokens`` helpers.
        """
        self._fg_cache = {}
        self._rd_cache = {}
        self._hw_reading_cache: dict[str, str | None] = {}
        # Separate memo from _hw_reading_cache: same headword key, DIFFERENT
        # selection policy (unique-only vs edit-distance tie-break) — sharing
        # the dict would let one helper serve the other's answer.
        self._unique_reading_cache: dict[str, str | None] = {}
        self._attested_readings_cache: dict[str, list[str]] = {}
        self._ambiguous_readings: set[str] = set()
        # Why this parse turned tokens away, by card front (the "Not mined" report).
        # Replaced by every parse_* call, including the curator's one-sentence
        # parses, so EpisodeProcessor reads it straight after phase 1.
        self.last_parse_rejects: dict[str, NotMinedReason] = {}
        self._reset_perf_counters()
        self._takes_suru_memo = {}
        self._variant_headword_memo = {}
        clear_token_spans()
        self._handed_included: tuple[str, list, list, dict | None, tuple[list, list]] | None = None
        # sentence_display_tokens by stored line (see _remember_display), and the reading parse's own
        # line streams (parse_text_units). A new dict per parse, never cleared in place.
        self._display_tokens_memo: dict[str, list] = {}

    def _reset_perf_counters(self) -> None:
        """Zero the per-parse probe/tokenize cumulative counters (Task 28)."""
        self._probe_time_s = 0.0
        self._tokenize_time_s = 0.0
        self._emission_end_line = (None, "", {})

    def _log_parse_probe_timing(self, subtitle_file: Path | None = None) -> None:
        """DEBUG receipt of this parse's probe-vs-tokenize cost breakdown.

        Gate data for the PB2 (staged-batching parser) and PB7
        (``threading.local`` tagger) rewrites, both deferred pending these
        numbers — see docs/perf_audit_2026-08/measurements.md.
        """
        log_summary(
            logger,
            "Subtitle parse probe timing",
            level=logging.DEBUG,
            file=subtitle_file,
            tokenize_s=f"{self._tokenize_time_s:.4f}",
            probe_s=f"{self._probe_time_s:.4f}",
            # Drained here, not logged per site: every `except AttributeError`
            # in `morphology` is a normal OOV shape one at a time and a
            # wrong-token-class disaster in bulk (see `_ATTRIBUTE_GUARDS`).
            guards=capped(drain_attribute_guard_counts(), 10),
        )

    def _require_engine(self) -> None:
        """Refuse to tokenize a config whose language degraded to ja.

        ``config_language`` maps a whitelisted code with no registered profile
        to "ja" so Settings and previews keep working, but a mining run on that
        config tokenized Chinese/Korean text with the Japanese tagger and then
        reported "No words found in subtitles" - the config's POS whitelist
        rejects every unidic tag. Raised at the tokenizing entry points, not in
        ``__init__``: the GUI builds this service for ``parse_raw_entries``
        previews, which never tokenize and must not fail.
        """
        if self._unavailable_language is None:
            return
        raise SetupError(
            f"Mining language {self._unavailable_language!r} is not available in this installation: "
            "no language profile is registered for it. Install its language pack, or pick another "
            "mining language in Settings -> Mining Language."
        )

    def _warn_if_nothing_mined(
        self, subtitle_file: Path, all_words: list[TokenizedWord], subtitle_offset: float | None
    ) -> None:
        """One WARNING naming why a subtitle with lines mined nothing.

        The GUI says "No words found in subtitles" and the run log only
        ``tokens=0``; the first zh YouTube report (v3.0.0) was undiagnosable
        from either. Every zero-word outcome reproduced so far has one shape -
        every tagger token failing ``TokenInclusionRule`` - with three causes
        that read identically from outside: a POS whitelist belonging to
        another language's tagger (unidic names against jieba flags), a
        language ``config_language`` degraded to ja, or text the engine cannot
        segment (English cues under a Chinese caption code). The mining
        language, the language whose tagger ran, the whitelist and the tags the
        tagger actually emitted tell them apart. Replays the line cache the
        parse just filled, so nothing is re-tokenized; silent when the file had
        no mineable lines at all (that case is reported upstream).
        """
        if all_words:
            return
        lines = raw_tokens = 0
        tags: collections.Counter[str] = collections.Counter()
        for _text, raw, _merged, _start, _end, _duration in self._iter_parsed_lines(subtitle_file, subtitle_offset):
            lines += 1
            raw_tokens += len(raw)
            tags.update(str(getattr(getattr(token, "feature", None), "pos1", "") or "?") for token in raw)
        if lines == 0:
            return
        logger.warning(
            "Subtitle parse mined no words: file=%s language=%s tagger_language=%s allowed_pos=%s "
            "lines=%d raw_tokens=%d top_pos=%s",
            subtitle_file.name,
            getattr(self.config, "language", "?"),
            self._tagger_language,
            ",".join(sorted(self._inclusion_rule.allowed_pos)),
            lines,
            raw_tokens,
            ",".join(f"{pos}:{count}" for pos, count in tags.most_common(5)),
        )

    def _tagger(self) -> Any:
        """The engine, re-acquired when a language switch released it (S23).

        ``release_tagger`` drops the reference so the outgoing language's analyzer can be collected -
        Arabic's holds ~400 MB. Re-acquiring costs nothing while the provider still caches the engine
        (and ja's shared tagger is a module singleton); only an evicted language rebuilds.
        """
        if self.tagger is None:
            self.tagger = get_shared_tagger() if self._tagger_language == "ja" else get_tagger(self._tagger_language)
        return self.tagger

    def release_tagger(self) -> None:
        """Drop the engine reference; the next parse re-acquires one."""
        self.tagger = None

    @property
    def normalize(self) -> Callable[[str], str] | None:
        """The injected normaliser (None = the Japanese pair). Read by the reading worker."""
        return self._normalize

    @property
    def has_target_script(self) -> Callable[[str], bool] | None:
        """The injected bilingual-cue line gate (None = keep every line). Read by the reading worker."""
        return self._has_target_script

    @property
    def token_post_pass(self) -> TokenPostPass | None:
        """The injected post-pass over raw tagger tokens (None = none). Read by the frequency lemmatiser."""
        return self._token_post_pass

    @property
    def ambiguous_reading_count(self) -> int:
        """Number of distinct real-token card fronts needing reading review."""
        return len(self._ambiguous_readings)

    def _prefetch_attested_readings(self, headwords: Sequence[str]) -> None:
        """Batch-fill exact-headword readings not already cached this parse."""
        if self._reading_lookup is None:
            return
        missing = [headword for headword in dict.fromkeys(headwords) if headword not in self._attested_readings_cache]
        if not missing:
            return
        if len(self._attested_readings_cache) + len(missing) > _FRONT_CACHE_CAP:
            self._attested_readings_cache.clear()
        probe_start = time.perf_counter()
        found = self._reading_lookup(missing)
        self._probe_time_s += time.perf_counter() - probe_start
        for headword in missing:
            self._attested_readings_cache[headword] = found.get(headword) or []

    def _attested_readings(self, headword: str) -> list[str]:
        """Return cached exact-headword readings, probing once on cache miss."""
        self._prefetch_attested_readings([headword])
        return self._attested_readings_cache.get(headword, [])

    def _token_attested_readings(self, word_token: Any, headword: str) -> list[str]:
        """The dictionary readings a real token's card and sentence readings are checked against.

        JMdict writes a capital-letter word's reading with ・ between the letter
        names (ＣＤ シー・ディー). The dot marks a boundary, is not read, and the
        tagger leaves it out (シーディー), so for those words it is dropped: the
        tagger's reading then matches, and a reading taken from the dictionary
        carries no dot onto the card or the sentence. Every other word's
        readings come back as the dictionary writes them.
        """
        readings = self._attested_readings(headword)
        if not self._is_attested_acronym(word_token):
            return readings
        return [reading.replace("・", "") for reading in readings]

    def _entry_tags(self, terms: list[str]) -> dict[str, set[str]]:
        """Each term's dictionary entry tags (adv, exp, n, …), for the compound matcher."""
        if self._tag_lookup is None:
            return {}
        rows = self._tag_lookup(terms)
        return {term: {tag for _content, tags in found for tag in tags.split()} for term, found in rows.items()}

    def _furigana(self, s: str) -> str:
        """Return generate_furigana(s, tagger), memoized within the current parse pass."""
        if s not in self._fg_cache:
            if len(self._fg_cache) >= _FRONT_CACHE_CAP:
                self._fg_cache.clear()
            self._fg_cache[s] = generate_furigana(s, self._reread_tagger())
        return self._fg_cache[s]

    def _reread_tagger(self) -> Callable[[str], list]:
        """The tagger with ``reread_in_context`` applied to its tokens.

        A headword read alone (``_furigana``, ``_reading``) takes the readings
        a line's own tokens take, so a card whose reading is re-derived from
        its headword agrees with the sentence.
        """
        tagger = self._tagger()
        return lambda text: reread_in_context(list(tagger(text)))

    @staticmethod
    def _own_base_reading(word_token: Any, mined: str) -> str:
        """Hiragana ``kanaBase`` of a real token whose card front is its own orthBase.

        A front that is the token's potential folded on its own stem takes the
        lemma reading instead. Returns ``""`` for synthetic/compound tokens, any
        other front that is not the token's own ``orthBase`` (folded or
        resolver-overridden), or a missing / ``*`` / non-string ``kanaBase``;
        the caller then re-derives the reading.
        """
        if isinstance(word_token, SyntheticToken) or getattr(word_token, "compound", False) is True:
            return ""
        feature = getattr(word_token, "feature", None)
        orth_base = getattr(feature, "orthBase", None)
        kana_base = getattr(feature, "kanaBase", None)
        if not isinstance(kana_base, str) or kana_base in ("", "*"):
            return ""
        if orth_base == mined:
            return katakana_to_hiragana(kana_base)
        # A potential folded on its own stem (帰せる → 帰す): the fold exists only
        # because the same swap on kanaBase gives the lemma's reading, so that
        # reading is the front's. Tagged alone, 帰す reads きす and 見出す みだす.
        l_form = getattr(feature, "lForm", None)
        if not isinstance(orth_base, str) or not isinstance(l_form, str):
            return ""
        if source_spelling_fold(orth_base, l_form, kana_base) != mined:
            return ""
        return katakana_to_hiragana(l_form)

    def _reading(self, s: str) -> str:
        """Return generate_reading(s, tagger), memoized within the current parse pass."""
        if s not in self._rd_cache:
            if len(self._rd_cache) >= _FRONT_CACHE_CAP:
                self._rd_cache.clear()
            self._rd_cache[s] = generate_reading(s, self._reread_tagger())
        return self._rd_cache[s]

    def _attested_headword_reading(self, headword: str) -> str | None:
        """Best attested reading for a compound HEADWORD, memoized; None on miss.

        Expression-fields fallback for inflected kind-A spans (audit F2): the
        span surface (手っ取り早く) is not a headword, so the token-level
        attestation pass skipped it — but the mined card front IS the headword
        (手っ取り早い), which the dictionary attests (てっとりばやい). Same
        selection policy as ``attest_merged_readings``, anchored on the
        headword re-tokenize concat: keep it when attested, else the single or
        edit-distance-closest attested reading, then the curated
        ``resolve_reading_override`` keyed on the headword (an inflected span's
        surface, そう言っ, is no table key). Returns hiragana. ``None``
        when no reading_lookup is wired or the dictionary attests nothing —
        callers fall back to the re-tokenize reading. Only ever called for
        compound synthetics, so plain tokens add zero lookups.
        """
        if headword not in self._hw_reading_cache:
            attested = self._attested_readings(headword)
            result: str | None = None
            if attested:
                folded = [katakana_to_hiragana(r) for r in attested]
                concat = self._reading(headword)
                if concat in folded:
                    result = concat
                elif len(folded) == 1:
                    result = folded[0]
                else:
                    result = min(folded, key=lambda r: (_edit_distance(r, concat), folded.index(r)))
                result = resolve_reading_override(headword, result) or result
            self._hw_reading_cache[headword] = result
        return self._hw_reading_cache[headword]

    def _attested_unique_reading(self, headword: str) -> str | None:
        """Dictionary reading for *headword* ONLY when it is unambiguous; else None.

        Reading-recovery probe for tokens whose tokenizer reading fell back to
        the kanji surface (OOV: names, slang, neologisms — ``extract_reading``/
        ``generate_reading`` return the surface when unidic has no kana). Such a
        "reading" misses every reading-keyed consumer at once: pitch CSV lookup,
        audio-pack ``reading = ?`` match, JPod101 ``kana=``, custom ``{reading}``
        (the "no pitch ⇒ no word audio" report).

        Deliberately NOT `_attested_headword_reading`: that helper's
        multi-reading tie-break anchors on ``self._reading(headword)`` — which
        in this path IS the kanji surface, so edit distance degenerates to
        dictionary order and would stamp an arbitrary homograph reading
        (中田 なかた/なかだ) onto the card, its furigana, its audio identity,
        and its pitch. Recovering nothing is strictly safer than recovering
        wrong: only a single distinct hiragana-folded attested reading passes.

        Returns hiragana. None when no reading_lookup is wired, the dictionary
        attests nothing, or it attests more than one distinct reading.
        """
        if headword not in self._unique_reading_cache:
            resolution = resolve_attested_reading("", self._attested_readings(headword))
            self._unique_reading_cache[headword] = resolution.reading
        return self._unique_reading_cache[headword]

    def _apply_text_filter(self, text: str) -> str:
        """Apply configured whole-cue and regex filters to a subtitle line.

        Runs after cleanup and normalization so filters operate on human-readable
        text. Whitespace is renormalized because regex deletion can leave double
        spaces behind, with ``clean_subtitle_text``'s rule: only a non-Japanese
        line keeps its no-break spaces.

        A non-Japanese line is matched with its no-break spaces folded, so a
        pattern written with plain spaces (every saved French SDH filter:
        ``JEAN :``) still matches a label typed with NBSP/NNBSP. The fold is one
        character for one, so each match's span cuts the unfolded line and the
        text between matches keeps its no-break spaces. ``finditer`` +
        ``Match.expand`` is ``re.sub`` spelled out: same empty-match rule, same
        replacement template, but a backreference brings back the text it
        captured on the unfolded line (:func:`_expand_unfolded`).
        """
        if self._filter_pattern is None:
            return text
        replacement = self.config.subtitle_regex_replacement
        if self._normalize is None:
            return " ".join(self._filter_pattern.sub(replacement, text).split())
        parts: list[str] = []
        last = 0
        for match in self._filter_pattern.finditer(fold_no_break_spaces(text)):
            parts += (text[last : match.start()], _expand_unfolded(match, replacement, text))
            last = match.end()
        parts.append(text[last:])
        return collapse_whitespace("".join(parts), keep_no_break=True)

    def _tokenizer_text(self, text: str) -> str:
        """The line as the tagger reads it, and as every token offset is computed against.

        A non-Japanese line keeps NBSP/NNBSP for the card (``collapse_whitespace``)
        and is tokenized with both folded to spaces. The fold is one character for
        one, so offsets found on the folded line slice the stored one. Japanese
        (``normalize is None``) is never folded.
        """
        return text if self._normalize is None else fold_no_break_spaces(text)

    def _clean_line_text(self, raw_text: str, *, translation: bool = False) -> str:
        """Full per-line text pipeline shared by the mining and display paths.

        Order: markup strip → JP normalization → the language's label strip
        (only where one was injected) → per-physical-line annotation
        strip (always on) → other-script line drop (only where a language
        injected the gate) → whitespace collapse → ``_apply_text_filter``.
        Applied identically
        by ``_iter_parsed_lines`` (mining) and ``parse_raw_entries`` (display) so
        the shown cue text matches what mining tokenizes. A line that collapses
        to empty is skipped by each caller's existing ``if not text: continue``
        guard. A *translation* line is another language's text, so it skips
        the other-script gate.
        """
        gate = None if translation else self._has_target_script
        labels = None if translation else self._strip_labels
        cleaned = clean_subtitle_text(raw_text, normalize=self._normalize, has_target_script=gate, strip_labels=labels)
        if not translation and self._skips_as_written(cleaned):
            return cleaned
        return self._apply_text_filter(cleaned)

    def _skips_as_written(self, text: str) -> bool:
        """Whether ``skip_line`` names a cue before the regex filter runs, so the cue is kept unfiltered.

        The default filter's speaker-label piece deletes a leading ``role：``, and a
        one-role fansub credit (翻译：小明) has its only Chinese in that label: judged
        after the filter it was mined. Kept as written, the cue is listed as the
        file has it and _build_line_state skips it as before.
        """
        return self._skip_line is not None and self._skip_line(self._tokenizer_text(text))

    def _load_subs(self, subtitle_file: Path, *, encodings: tuple[str, ...] | None = None):
        """Load a subtitle file via pysubs2 with normalized error wrapping.

        Shared by every public parse_* method so error wrapping stays
        consistent regardless of entry point. The UTF-8 default is tried first
        (the ``pysubs2.load`` seam patched by tests); on a decode failure the
        shared fallback (see utils/subtitle_encoding.py) dispatches on a
        UTF-16/32 BOM first, then walks the mining language's own ladder, so
        both UTF-16 and Shift-JIS subtitles parse instead of aborting the
        episode. When *encodings* is not None it is passed straight through
        instead of the profile's ladder; a caller whose file is not in the
        mining language passes ``encodings=()`` to skip the ladder and rely on
        the BOM and the detector.
        """
        # Function-local: languages.profile pulls in services.resource_catalog,
        # whose package __init__ imports definition_service -> this module, so a
        # module-level registry import here is a circular one.
        from anki_miner.languages.registry import config_language, get_profile

        def by_extension_on_sniff_failure(load: Callable[[str | None], Any]) -> Any:
            """``load(None)``; on a failed sniff, ``load`` with the extension's format.

            A UTF-8 BOM, a lowercase <sami> or a leading comment defeats the
            sniffer; the extension names the format, as on the Reading path
            (reading/subtitle_source.py). Shared by the UTF-8 and fallback legs.
            """
            try:
                return load(None)
            except pysubs2.exceptions.FormatAutodetectionError as autodetect_error:
                try:
                    format_ = pysubs2.formats.get_format_identifier(Path(subtitle_file).suffix.lower())
                except pysubs2.exceptions.UnknownFileExtensionError:
                    raise autodetect_error from None
                if format_ not in _PREFIX_SNIFFED_FORMATS:
                    raise
                return load(format_)

        try:
            try:
                subs = by_extension_on_sniff_failure(
                    lambda format_: (
                        pysubs2.load(str(subtitle_file))
                        if format_ is None
                        else pysubs2.load(str(subtitle_file), format_=format_)
                    )
                )
            except UnicodeDecodeError as utf8_error:
                profile = get_profile(config_language(self.config))
                decode_error = utf8_error
                subs = by_extension_on_sniff_failure(
                    lambda format_: load_with_fallback_encoding(
                        subtitle_file,
                        decode_error,
                        encodings=profile.import_encodings if encodings is None else encodings,
                        # An explicit caller ladder (a secondary track, encodings=())
                        # is not in the mining language, so its script says nothing.
                        **(script_check_kwarg(profile.import_encodings, profile.script) if encodings is None else {}),
                        format_=format_,
                    )
                )
            else:
                # The ladder writes its own receipt only when UTF-8 failed; the
                # common case must leave the same trail, or a mojibake report cannot
                # tell "decoded as UTF-8" from "never decoded at all".
                _log_decode(subtitle_file, bom="-", ladder=(), tried=("utf-8",), chosen="utf-8", level=logging.DEBUG)
            if subs.format == "sami":
                _apply_sami_timing(subs)
            if isinstance(subs, pysubs2.SSAFile):
                # Karaoke bursts always collapse (MS-12); songs, signs and drawings
                # go with the F-08 switch. Done in the loader, so mining, the line
                # index, the curator's context lines, line expansion and
                # Readability all read the same lines. A test's MagicMock stand-in
                # for pysubs2.load is not an SSAFile and is left as it is.
                subs.events = mining_events(subs.events, skip_non_dialogue=self.config.skip_opening_ending is True)
            return subs
        except FileNotFoundError as e:
            raise SubtitleParseError(f"Subtitle file not found: {subtitle_file}") from e
        except Exception as e:
            # The wrapped message used to carry only str(e), which for a
            # UnicodeDecodeError names a codec and an offset but not the file —
            # useless in a batch, where the whole question is which subtitle
            # failed. The traceback goes with it: this is the terminal boundary
            # for an unexpected parse failure, and the ladder's own receipt
            # (utils/subtitle_encoding.py) has already recorded the decode.
            logger.warning(
                "Subtitle parse failed: file=%s exc=%s: %s", subtitle_file, type(e).__name__, e, exc_info=True
            )
            raise SubtitleParseError(f"Failed to parse subtitle file {subtitle_file}: {type(e).__name__}: {e}") from e

    def set_skip_ranges(self, subtitle_file: Path, ranges: Sequence[tuple[float, float]], *, offset: float) -> None:
        """Leave out *subtitle_file*'s cues whose midpoint falls in *ranges* (F-08 chapters).

        *ranges* are seconds on the media's timeline (the video's opening and
        ending chapters) and *offset* is the run's subtitle offset, which puts a
        cue on that timeline. They are stored on the file's own timeline, so
        every later parse of the file leaves out the same cues whatever offset
        that call passes: ``parse_raw_entries`` at 0.0 and at the run's offset
        stay line for line, as line expansion and the ``--api`` run need. The
        tokenization cache keeps every line; the ranges apply at yield. An empty
        *ranges* forgets the file.
        """
        key = subtitle_file.resolve()
        if ranges:
            self._skip_ranges[key] = tuple((low - offset, high - offset) for low, high in ranges)
        else:
            self._skip_ranges.pop(key, None)

    def _resolve_offset(self, subtitle_offset: float | None) -> float:
        """Per-call offset, falling back to the config value when None."""
        return self.config.subtitle_offset if subtitle_offset is None else subtitle_offset

    @staticmethod
    def _shifted_line_state(
        line_state: tuple[str, list[Any], list[Any], float, float, float], offset: float
    ) -> tuple[str, list[Any], list[Any], float, float, float]:
        """Apply one parse's offset to an offset-NEUTRAL stored line state.

        The clamp runs after the shift (never baked into the stored state), so
        a line pushed below zero keeps ``duration == end - start``.
        """
        text, raw_tokens, merged_tokens, start, end, _duration = line_state
        shifted_start = max(0.0, start + offset)
        shifted_end = max(shifted_start, end + offset)
        return (text, raw_tokens, merged_tokens, shifted_start, shifted_end, shifted_end - shifted_start)

    def _iter_parsed_lines(
        self, subtitle_file: Path, subtitle_offset: float | None = None
    ) -> Iterator[tuple[str, list[Any], list[Any], float, float, float]]:
        """Yield post-tokenize per-line state for every non-empty subtitle line.

        Yields ``(text, raw_tokens, merged_tokens, start_time, end_time,
        duration)``. ``text`` is the cleaned + regex-filtered line;
        ``raw_tokens`` is the direct output of the tagger over
        ``_tokenizer_text(text)`` (used by
        ``_from_tokens`` helpers so the sentence is tokenized only once);
        ``merged_tokens`` is the full output of ``_merge_compound_suffixes``
        (callers apply ``_should_include_word`` themselves so the index path and
        mining path share identical token selection logic).

        ``subtitle_offset`` shifts the yielded times; ``None`` (default) uses
        ``config.subtitle_offset``. The stored line state is offset-NEUTRAL and
        the shift is applied at yield, so one parser serves parses at different
        offsets (a batch run's per-item offsets) off a single tokenization.

        Per-file cache: keyed by resolved path → (stat fingerprint, line-state
        list), where the fingerprint is ``(mtime_ns, ctime_ns, size)``;
        bounded to ``_LINE_CACHE_MAX_FILES`` entries via oldest-first eviction.
        On a cache HIT for the same path+fingerprint the subtitle file is neither
        reloaded nor re-tokenized — the stored line-state (the very tuples a
        fresh parse would yield, including ``_SyntheticToken``s) is replayed
        with this call's offset applied.
        A fingerprint mismatch (file edited or replaced between passes)
        invalidates the entry and forces a fresh load + tokenize. The multi-entry
        cache supports a Phase-1 (``count_lemmas``) → Phase-2
        (``parse_subtitle_file``) cross-file reuse pattern: every file visited in
        Phase 1 remains cached for Phase 2, eliminating a second full MeCab pass
        over the corpus.
        Consumers MUST NOT mutate the yielded ``merged_tokens`` lists/tokens, as
        they are shared across passes; current consumers only read them.
        """
        offset = self._resolve_offset(subtitle_offset)
        key = subtitle_file.resolve()
        skip = self._skip_ranges.get(key, ())
        try:
            stat_result = subtitle_file.stat()
            fingerprint = (
                stat_result.st_mtime_ns,
                stat_result.st_ctime_ns,
                stat_result.st_size,
            )
        except OSError:
            # Can't stat (e.g. missing file): fall through to _load_subs, which
            # raises the normalized SubtitleParseError. Bypass the cache.
            fingerprint = None

        if fingerprint is not None:
            cached = self._line_cache.get(key)
            if cached is not None and cached[0] == fingerprint:
                self._line_cache.pop(key)
                self._line_cache[key] = cached
                for line_state in cached[1]:
                    if skip and midpoint_in_ranges(line_state[3], line_state[4], skip):
                        continue
                    yield self._shifted_line_state(line_state, offset)
                return
            if cached is not None:
                self._line_cache.pop(key)

        subs = self._load_subs(subtitle_file)
        unmined = self._style_skipped_events(subs)

        # Tokenize lazily and yield each line as it is produced — preserving the
        # exact interleaving of tokenizer calls with any per-word tagger work a
        # consumer does between iterations (real fugashi is stateless, but tests
        # mock it with an order-sensitive side_effect). The cache entry is only
        # committed once the generator is fully consumed, so a consumer that
        # abandons iteration early does not leave a truncated entry.
        line_states: list[tuple[str, list, list, float, float, float]] = []
        if self._name_piece_rejects and self._file_name_list:
            # The name pass reads the whole file before it gives out a line
            # (_name_merged_line_states), so nothing is left for the lazy loop.
            line_states = self._name_merged_line_states(subs, unmined)
            for line_state in line_states:
                if skip and midpoint_in_ranges(line_state[3], line_state[4], skip):
                    continue
                yield self._shifted_line_state(line_state, offset)
            subs = ()
        # A batching engine (spaCy, Kiwi) tags the lines a chunk ahead instead,
        # one call per chunk (_prefetch_chunks); every other engine keeps the lazy
        # order just described, each cue cleaned only when the loop reaches it.
        batch = self._batch_tagger() if subs else None
        cues: Iterable[tuple[Any, str]] = self._cleaned_cues(subs)
        chunks: dict[int, list[str]] = {}
        if batch is not None:
            cues = list(cues)
            chunks = self._prefetch_chunks([None if id(line) in unmined else text for line, text in cues])
        try:
            for position, (line, text) in enumerate(cues):
                if batch is not None and position in chunks:
                    batch.prefetch(chunks[position])
                # Convert timing from milliseconds to seconds. The offset is NOT
                # applied here: what the cache stores must stay offset-neutral so a
                # later parse at a different offset can replay it.
                start, end = line.start / 1000.0, line.end / 1000.0
                if id(line) in unmined:
                    # Listed like any other cue and never tokenized, as a line skip_line names.
                    line_state = (text, [], [], start, end, end - start)
                else:
                    line_state = self._build_line_state(text, start, end)
                line_states.append(line_state)
                # The cache keeps every line; registered chapter spans (F-08) apply
                # here, on the file's own timeline, as in the replay above.
                if skip and midpoint_in_ranges(line_state[3], line_state[4], skip):
                    continue
                yield self._shifted_line_state(line_state, offset)
        finally:
            if batch is not None:
                batch.discard_prefetch()

        # fingerprint is None only when stat() failed, in which case _load_subs
        # above already raised, so this assignment is reachable only with a real
        # fingerprint.
        #
        # Evict the least-recently-used entry at capacity so growth stays bounded
        # (see _LINE_CACHE_MAX_FILES). dict preserves insertion order in Python
        # 3.7+, so next(iter(...)) yields the oldest key.
        if fingerprint is not None:
            if len(self._line_cache) >= _LINE_CACHE_MAX_FILES:
                self._line_cache.pop(next(iter(self._line_cache)))
            self._line_cache[key] = (fingerprint, line_states)

    def _cleaned_cues(self, subs: Iterable[Any]) -> Iterator[tuple[Any, str]]:
        """Each cue of a loaded file the parse lists, with its cleaned text, one at a time."""
        for line in subs:
            # Skip ASS/SSA Comment events (karaoke, sign TL, staff credits…).
            # pysubs2 SSAEvent.is_comment is a bool; we check ``is True`` (strict
            # identity) so that a missing attribute (SRT/VTT, or a mock object
            # whose auto-created attr is a truthy non-bool) never triggers the skip.
            if getattr(line, "is_comment", None) is True:
                continue
            text = self._clean_line_text(line.text)
            if text:
                yield line, text

    def _batch_tagger(self) -> LockedTagger | None:
        """The engine when it tags many lines in one call (spaCy, Kiwi), else ``None``.

        fugashi (ja) and every test double tag line by line, interleaved with
        the consumer's own tagger calls as before. A bare test double answers
        every attribute, hence the ``isinstance`` before ``can_prefetch``.
        """
        tagger = self._tagger()
        return tagger if isinstance(tagger, LockedTagger) and tagger.can_prefetch else None

    def _prefetch_chunks(self, lines: Sequence[str | None]) -> dict[int, list[str]]:
        """The tagger inputs of the lines a loop will tag, in chunks: chunk start position -> inputs.

        ``lines[i]`` is the stored line at position ``i`` of the caller's loop,
        ``None`` where the loop never tags it (a cue of an unmined style). A
        line ``skip_line`` names is left out as well: ``_build_line_state``
        never tags it. The loop prefetches each chunk when it reaches the
        chunk's first line, so at most one chunk of results is held.
        """
        tagged: list[tuple[int, str]] = []
        for position, line in enumerate(lines):
            if line is None:
                continue
            text = self._tokenizer_text(line)
            if self._skip_line is None or not self._skip_line(text):
                tagged.append((position, text))
        return {
            tagged[start][0]: [text for _position, text in tagged[start : start + PREFETCH_BATCH]]
            for start in range(0, len(tagged), PREFETCH_BATCH)
        }

    #: A speaker label at the start of a caption row that carries speech: （凛堂）…, (凛堂)…, 凛堂：…
    _SPEAKER_LABEL_RE = re.compile(r"\s*(?:[（(]([^（）()]{1,14})[）)]|([^「『:：（()）\s]{1,10})[:：](?!\d))\s*\S")
    #: Several speakers on one label (凛堂・瞳), and what a label adds to a name (凛堂の声, 凛堂Ｍ).
    _SPEAKER_LABEL_SPLIT_RE = re.compile(r"[・／/＆&、,]")
    _SPEAKER_LABEL_TAIL_RE = re.compile(r"(?:の声|の心の声|[ＭMＮN])$")
    #: A label for several people names a kind of person far more often than a person (生徒たち).
    _SPEAKER_LABEL_GROUP_RE = re.compile(r"(?:たち|達|ら)$")
    #: One-kanji words for a rank, a kin, a house or a group that follow a name the tagger knows
    #: (葛城|王, 倉本|組): the word stays a word.
    _NAME_TITLE_TAILS: frozenset[str] = frozenset("兄姉父母爺婆姫嬢殿公卿妃帝君様氏王家屋店組隊団軍社会部")
    #: What a name of the file's list is written with, and the kanji it must hold.
    _FILE_NAME_RE = re.compile(r"[ぁ-ゖァ-ヺー一-鿿々〆]{2,6}")
    _FILE_NAME_KANJI_RE = re.compile(r"[一-鿿々〆]")
    #: Parts of speech no piece of a labelled name has.
    _NAME_PIECE_EXCLUDED_POS1: frozenset[str] = frozenset({"助詞", "助動詞", "代名詞", "補助記号", "記号", "空白"})
    #: What links the parts of a name (一ノ瀬, 茅ヶ崎).
    _NAME_CONNECTORS: frozenset[str] = frozenset("ノ之乃ヶケ")
    #: What a name is called with: a suffix (水竜さん) or a title noun (瑠偉斗先生).
    _NAME_HONORIFIC_SUFFIXES: frozenset[str] = frozenset({"さん", "くん", "君", "ちゃん", "様", "さま", "殿", "氏"})
    _NAME_HONORIFIC_NOUNS: frozenset[str] = frozenset({"先生", "先輩"})
    #: A raw token that can be a piece of a name: kanji only, or katakana only.
    _NAME_PIECE_RE = re.compile(r"[一-鿿々〆]+|[ァ-ヺー]+")
    #: Parts of speech of the pieces of a name that only an honorific vouches for.
    _NAME_HONORIFIC_PIECE_POS1: frozenset[str] = frozenset({"名詞", "接尾辞", "形状詞"})
    #: A line that may call a name: kanji or katakana alone between pauses, with an honorific at most.
    _CALLED_NAME_HINT_RE = re.compile(
        r"(?<![ぁ-ゖァ-ヺー一-鿿々〆])[ァ-ヺー一-鿿々〆]{2,7}(?:さん|くん|ちゃん|さま)?(?![ぁ-ゖァ-ヺー一-鿿々〆])"
    )
    _NAME_PAUSE_POS1: frozenset[str] = frozenset({"補助記号", "記号", "空白"})
    #: A katakana run as the fragment guard reads one (no ・, no ゠), and the honorific after a name.
    _KATAKANA_RUN_RE = re.compile(r"[ァ-ヺー-ヿ]{2,}")
    _NAME_HONORIFIC_RE = re.compile(
        "|".join(sorted(_NAME_HONORIFIC_SUFFIXES | _NAME_HONORIFIC_NOUNS, key=len, reverse=True))
    )

    class _NameRunTokens(list[Any]):
        """A line's merged tokens, with the katakana runs of that line which its file uses as names."""

        name_runs: frozenset[str] = frozenset()
        #: Of those, the runs the file also calls with an honorific or puts on a speaker label.
        honorific_runs: frozenset[str] = frozenset()
        #: Where the file's sentence-end tic starts in this line (``_with_line_end_tic``).
        tic_starts: frozenset[int] = frozenset()

    class _FileNameToken(CompoundSyntheticToken):
        """A name its file vouches for, joined from the tagger's pieces (``_merge_file_names``).

        It keeps the pieces from being carded and is never a card itself,
        whatever the subtype settings (``_mine_token``): ``_file_names`` lists
        only names no dictionary has, so there is no definition for it, and its
        kana is the pieces' readings joined (雷|凰 gives かみなり凰), not the name's.
        """

        __slots__ = ()
        file_name = True

    #: One-kanji words that start a word, not a name that is only called (元|父, 新|店).
    _NAME_PREFIX_HEADS: frozenset[str] = frozenset("元新前現全各両副総大小旧故某同本当")

    def _name_merged_line_states(
        self, subs: Any, unmined: frozenset[int]
    ) -> list[tuple[str, list, list, float, float, float]]:
        """Every line state of a file, each name the file itself vouches for joined to one token.

        A name UniDic does not know comes out in pieces (凛|堂), and each piece
        is carded as a common noun. The file says who its people are (on its
        speaker labels, where it calls them さん or 先生, and where it calls
        them by name and nothing else), so the evidence
        is collected over the whole file before any line is given out, and a
        listed name becomes one proper noun wherever it stands
        (``_merge_file_names``).

        One parser serves a batch of files, so everything here is local to one
        call: the list of names is never stored on the parser or under a memo
        key, and a line state is replaced by a new one before it is yielded or
        cached, never changed afterwards. The lines are read exactly as the
        lazy loop of ``_iter_parsed_lines`` reads them; a line the style rule
        skipped gives no evidence.
        """
        line_states: list[tuple[str, list, list, float, float, float]] = []
        labels: collections.Counter[str] = collections.Counter()
        honorifics: collections.Counter[str] = collections.Counter()
        called: collections.Counter[str] = collections.Counter()
        katakana: collections.Counter[str] = collections.Counter()
        honored: set[str] = set()
        repeated: collections.Counter[str] = collections.Counter()
        endings: collections.Counter[str] = collections.Counter()
        ending_lines: collections.defaultdict[str, set[str]] = collections.defaultdict(set)
        shorts: collections.Counter[str] = collections.Counter()
        for line in subs:
            if getattr(line, "is_comment", None) is True:
                continue
            text = self._clean_line_text(line.text)
            if not text:
                continue
            start, end = line.start / 1000.0, line.end / 1000.0
            if id(line) in unmined:
                line_states.append((text, [], [], start, end, end - start))
                continue
            line_state = self._build_line_state(text, start, end)
            line_states.append(line_state)
            if line_state[1]:
                labels.update(self._speaker_label_names(line.text))
                honorifics.update(self._names_before_honorifics(line_state))
                called.update(self._names_called(line_state))
                for run, by_honorific in self._katakana_runs_named(self._tokenizer_text(text)):
                    katakana[run] += 1
                    if by_honorific:
                        honored.add(run)
                repeated.update(self._one_kanji_runs(line_state))
                for surface, _start in self._sentence_end_katakana(line_state):
                    endings[surface] += 1
                    ending_lines[surface].add(text)
                shorts.update(
                    run.group()
                    for run in self._KATAKANA_RUN_RE.finditer(self._tokenizer_text(text))
                    if len(run.group()) <= 4
                )
        names = self._file_names(labels, honorifics, called, repeated)
        if names:
            line_states = [self._merge_file_names(line_state, names) for line_state in line_states]
        # A katakana name is known by the same evidence, whatever its length and its tokens:
        # twice before an honorific or called, or once on a label.
        runs = {run for run, count in katakana.items() if count >= 2}
        runs.update(name for name in labels if self._KATAKANA_RUN_RE.fullmatch(name))
        if runs:
            honored.update(labels)
            line_states = [self._with_name_runs(line_state, runs, honored) for line_state in line_states]
        # A way of speaking: a short katakana word that ends eight different lines right after a
        # predicate, and stands that way in three of five of its uses. A noun at the end of a
        # relative clause does the same a few times in a file, and a sung line many times over.
        tics = {word for word, count in endings.items() if len(ending_lines[word]) >= 8 and count >= 0.6 * shorts[word]}
        if tics:
            line_states = [self._with_line_end_tic(line_state, tics) for line_state in line_states]
        return line_states

    def _katakana_runs_named(self, line: str) -> list[tuple[str, bool]]:
        """Each katakana run of a line that is used as a name: once for an honorific after it, once for standing alone.

        The run is the whole stretch of katakana, so the count is the same
        evidence ``_names_before_honorifics`` and ``_names_called`` read for a
        kanji name. A pause is the line's edge or anything that is no letter.
        Each use comes with whether the honorific makes it.
        """
        named: list[tuple[str, bool]] = []
        for run in self._KATAKANA_RUN_RE.finditer(line):
            honorific = self._NAME_HONORIFIC_RE.match(line, run.end())
            if honorific is not None:
                named.append((run.group(), True))
            end = run.end() if honorific is None else honorific.end()
            if (run.start() == 0 or not line[run.start() - 1].isalnum()) and (
                end == len(line) or not line[end].isalnum()
            ):
                named.append((run.group(), False))
        return named

    def _with_name_runs(
        self, line_state: tuple[str, list, list, float, float, float], runs: set[str], honored: set[str]
    ) -> tuple[str, list, list, float, float, float]:
        """``line_state`` with the file's katakana name runs that stand in the line noted on its merged tokens.

        A new state with a new list (``_NameRunTokens``) of the same tokens.
        ``_katakana_run_is_words`` reads the note and leaves such a run in
        pieces, so the file's verdict travels with the file's own states and is
        never part of a memo key. The runs that are also in ``honored`` (the
        file calls them with an honorific or labels them) are noted apart, for
        ``_is_name_read_as_adjective``.
        """
        text, raw_tokens, merged_tokens, start, end, duration = line_state
        present = frozenset(
            run.group() for run in self._KATAKANA_RUN_RE.finditer(self._tokenizer_text(text)) if run.group() in runs
        )
        if not present or not merged_tokens:
            return line_state
        noted = self._NameRunTokens(merged_tokens)
        noted.name_runs = present
        noted.honorific_runs = present & honored
        return (text, raw_tokens, noted, start, end, duration)

    def _with_line_end_tic(
        self, line_state: tuple[str, list, list, float, float, float], tics: set[str]
    ) -> tuple[str, list, list, float, float, float]:
        """``line_state`` with the places of the file's sentence-end tics in this line noted on its merged tokens.

        A new state with a new list of the same tokens, as in
        ``_with_name_runs`` (whose note it keeps). ``_is_katakana_run_fragment``
        turns the token at such a place away; the same word standing anywhere
        else, in this file or another, is a word.
        """
        places = frozenset(
            start for surface, start in self._sentence_end_katakana(line_state, known=True) if surface in tics
        )
        if not places:
            return line_state
        text, raw_tokens, merged_tokens, start, end, duration = line_state
        noted = self._NameRunTokens(merged_tokens)
        noted.name_runs = getattr(merged_tokens, "name_runs", noted.name_runs)
        noted.honorific_runs = getattr(merged_tokens, "honorific_runs", noted.honorific_runs)
        noted.tic_starts = places
        return (text, raw_tokens, noted, start, end, duration)

    def _speaker_label_names(self, raw_text: str) -> list[str]:
        """What the speaker labels of one cue name (（凛堂）森へ行こう gives 凛堂).

        Read from the cue as the label strip receives it (markup gone,
        normalized, rows apart), because the cleanup pattern deletes a label
        before the line is tokenized. A group alone on its row names a sound,
        not a speaker.
        """
        if not any(mark in raw_text for mark in "（(：:"):
            return []
        text = html.unescape(strip_subtitle_markup(re.sub(r"\\[nN]|\r\n?", "\n", raw_text)))
        text = standardize_kanji_variants(normalize_for_tokenization(strip_format_chars(text)))
        names: list[str] = []
        for row in text.split("\n"):
            label = self._SPEAKER_LABEL_RE.match(row)
            if label is None:
                continue
            for part in self._SPEAKER_LABEL_SPLIT_RE.split(label.group(1) or label.group(2)):
                name = self._SPEAKER_LABEL_TAIL_RE.sub("", part.strip())
                if not self._SPEAKER_LABEL_GROUP_RE.search(name):
                    names.append(name)
        return names

    def _names_before_honorifics(self, line_state: tuple[str, list, list, float, float, float]) -> list[str]:
        """Each name of two raw tokens or more that stands right before an honorific (瑠偉|斗 in 瑠偉斗先生).

        The name is the whole run of kanji-only or katakana-only tokens that
        ends at the honorific, with no space inside and its parts linked by
        ノ, 之, 乃 or ヶ at most. A run of more than 4 tokens or 7 characters is
        no name, and one token before an honorific (社長さん) is a word.
        """
        raw_tokens = line_state[1]
        if not any(self._is_name_honorific(token) for token in raw_tokens):
            return []
        spans = list(self._iter_token_spans(self._tokenizer_text(line_state[0]), raw_tokens))
        names: list[str] = []
        for index, (token, _start, _end) in enumerate(spans):
            if not self._is_name_honorific(token):
                continue
            first = index
            while (
                first > 0
                and spans[first - 1][2] == spans[first][1]
                and self._is_name_piece(spans[first - 1][0], linking=first < index)
            ):
                first -= 1
            while first < index and spans[first][0].surface in self._NAME_CONNECTORS:
                first += 1
            name = "".join(piece.surface for piece, _piece_start, _piece_end in spans[first:index])
            if 2 <= index - first <= 4 and len(name) <= 7:
                names.append(name)
        return names

    def _names_called(self, line_state: tuple[str, list, list, float, float, float]) -> list[str]:
        """Each name of two raw tokens or more that stands alone between pauses (雷|凰 in 雷凰！ 逃げるな).

        A pause is the line's start or end, a space or a punctuation mark. What
        stands between two pauses is a called name when it is nothing but
        kanji-only or katakana-only tokens (linked by ノ, 之, 乃 or ヶ at most),
        with an honorific after them at most, and 7 characters or fewer.
        """
        line = self._tokenizer_text(line_state[0])
        if self._CALLED_NAME_HINT_RE.search(line) is None:
            return []
        names: list[str] = []
        between: list[Any] = []
        previous_end = 0
        for token, start, end in [*self._iter_token_spans(line, line_state[1]), (None, -1, -1)]:
            pause = token is None or getattr(getattr(token, "feature", None), "pos1", None) in self._NAME_PAUSE_POS1
            if pause or start != previous_end:
                if between and self._is_name_honorific(between[-1]):
                    between.pop()
                name = "".join(piece.surface for piece in between)
                if (
                    len(between) >= 2
                    and len(name) <= 7
                    and not {between[0].surface, between[-1].surface} & self._NAME_CONNECTORS
                    and all(self._is_name_piece(piece, linking=True) for piece in between)
                ):
                    names.append(name)
                between = []
            if not pause:
                between.append(token)
            previous_end = end
        return names

    #: A line that can hold a run of one-kanji tokens: two kanji side by side.
    _ONE_KANJI_RUN_HINT_RE = re.compile(r"[一-鿿々〆]{2}")

    def _one_kanji_runs(self, line_state: tuple[str, list, list, float, float, float]) -> list[str]:
        """Each unspaced run of two to four one-kanji nouns of a line (嵐|牙 in 嵐牙が来た).

        A name no dictionary has, that no label and no honorific marks, still
        comes out as a row of one-kanji nouns, each carded as a word. A file
        that writes the same row three times uses it as one word
        (``_file_names``, class ``R``). Read from the merged tokens, where a
        compound the dictionary lists is one token already, and from the tokens
        rather than the cards: every piece is ONE kanji and a noun that is no
        numeral (a pronoun is no noun), and a suffix may close the run, as the
        tagger files the last kanji of many names (蒼|刃). The run is the whole
        row: a longer one is no name, and a part of one is not counted. What
        follows a number is its counter and starts no run (３|年|前).
        """
        line = self._tokenizer_text(line_state[0])
        if self._ONE_KANJI_RUN_HINT_RE.search(line) is None:
            return []
        # A run needs two one-kanji tokens in a row: most lines have none, and need no token spans.
        kanji = self._FILE_NAME_KANJI_RE.match
        single = [len(token.surface) == 1 and kanji(token.surface) is not None for token in line_state[2]]
        if not any(left and right for left, right in zip(single, single[1:], strict=False)):
            return []
        runs: list[str] = []
        run: list[str] = []
        closed = counter = False
        previous_end = -1
        for token, start, end in [*self._iter_token_spans(line, line_state[2]), (None, -1, -1)]:
            feature = getattr(token, "feature", None)
            pos1, numeral = getattr(feature, "pos1", None), getattr(feature, "pos2", None) == "数詞"
            noun = pos1 == "名詞" and not numeral
            piece = (
                token is not None
                and (noun or pos1 == "接尾辞")
                and len(token.surface) == 1
                and self._FILE_NAME_KANJI_RE.match(token.surface) is not None
            )
            if run and (not piece or closed or start != previous_end):
                if 2 <= len(run) <= 4:
                    runs.append("".join(run))
                run = []
            if piece and token is not None and (run or (noun and not counter)):
                run.append(token.surface)
                closed = not noun
            counter = numeral
            previous_end = end
        return runs

    #: A line that may hold a way of speaking: a letter, two to four katakana, and no letter after them.
    _SENTENCE_END_KATAKANA_RE = re.compile(
        r"[ぁ-ゖ一-鿿々][ァ-ヺー]{2,4}(?![ぁ-ゖァ-ヺー一-鿿々〆0-9０-９A-Za-zＡ-Ｚａ-ｚ])"
    )
    #: What a sentence-end tic follows: a predicate, or the particle that closes or links one.
    _TIC_AFTER_POS1: frozenset[str] = frozenset({"動詞", "形容詞", "助動詞"})
    _TIC_AFTER_PARTICLES: frozenset[str] = frozenset({"終助詞", "接続助詞"})
    #: What a word already known as the file's tic also follows (そうゲス, 元気ゲス).
    _TIC_AFTER_LOOSE_POS1: frozenset[str] = frozenset({"副詞", "感動詞", "接続詞", "形状詞"})

    def _sentence_end_katakana(
        self, line_state: tuple[str, list, list, float, float, float], *, known: bool = False
    ) -> list[tuple[str, int]]:
        """Each katakana noun that ends a sentence right after a predicate, with its place (ゲス in 行くでゲス).

        Some characters end their sentences with a word of their own, and the
        tagger reads it as a noun (ゲス, ゾイ). It is one noun token of two to
        four katakana with no space before it and a pause after it (the line's
        end, a space, a punctuation mark), and what stands before it is a verb,
        an adjective, an auxiliary, a sentence-final or conjunctive particle,
        or か (the で of 見たでゲス is a conjunction to the tagger). A noun after
        の, を, が or another noun is the sentence's own last word (私のパン) and
        is not read. ``known``: the word is the file's tic already, and an
        adverb, an interjection, a conjunction or an adjectival noun before it
        will do.
        """
        line = self._tokenizer_text(line_state[0])
        if self._SENTENCE_END_KATAKANA_RE.search(line) is None:
            return []
        found: list[tuple[str, int]] = []
        spans = list(self._iter_token_spans(line, line_state[2]))
        for index, (token, start, end) in enumerate(spans):
            surface = token.surface
            if not (index and 2 <= len(surface) <= 4 and spans[index - 1][2] == start and _is_all_katakana(surface)):
                continue
            if getattr(getattr(token, "feature", None), "pos1", None) != "名詞" or getattr(token, "compound", False):
                continue
            if index + 1 < len(spans) and spans[index + 1][1] == end:
                after = getattr(getattr(spans[index + 1][0], "feature", None), "pos1", None)
                if after not in self._NAME_PAUSE_POS1:
                    continue
            before = spans[index - 1][0]
            feature = getattr(before, "feature", None)
            pos1, pos2 = getattr(feature, "pos1", None), getattr(feature, "pos2", None)
            if (
                pos1 in self._TIC_AFTER_POS1
                or (pos1 == "助詞" and (pos2 in self._TIC_AFTER_PARTICLES or before.surface == "か"))
                or (pos1 == "接続詞" and before.surface == "で")
                or (known and pos1 in self._TIC_AFTER_LOOSE_POS1)
            ):
                found.append((surface, start))
        return found

    def _is_name_honorific(self, token: Any) -> bool:
        """Whether a raw token is what a name is called with: さん and its kin as a suffix, 先生, 先輩."""
        surface = token.surface
        if surface in self._NAME_HONORIFIC_NOUNS:
            return True
        return (
            surface in self._NAME_HONORIFIC_SUFFIXES
            and getattr(getattr(token, "feature", None), "pos1", None) == "接尾辞"
        )

    def _is_name_piece(self, token: Any, *, linking: bool) -> bool:
        """Whether a raw token can be part of a name: kanji only or katakana only, or (``linking``) a link."""
        surface = token.surface
        if linking and surface in self._NAME_CONNECTORS:
            return True
        return (
            surface != "ー"
            and self._NAME_PIECE_RE.fullmatch(surface) is not None
            and getattr(getattr(token, "feature", None), "pos1", None) not in self._NAME_PIECE_EXCLUDED_POS1
        )

    def _file_names(
        self,
        labels: collections.Counter[str],
        honorifics: collections.Counter[str],
        called: collections.Counter[str],
        repeated: collections.Counter[str],
    ) -> dict[str, str]:
        """The names one file vouches for, each with its kind of evidence.

        ``L``: two speaker labels, or one label and two of the others. ``H``:
        the name stands twice before an honorific. ``V``: it is called by name
        and stands before an honorific (水竜さん！ alone is both). A name that is
        only shouted is not listed: a move's name is shouted the same way, and
        its pieces are words. ``R``: a run of one-kanji nouns the file writes
        three times (``_one_kanji_runs``). A name is 2 to 6 characters with
        a kanji and no dictionary headword as written: a role (店員) and a word
        that is also a name (森) stay words. Without a dictionary there is no
        list.
        """
        if self._term_lookup is None:
            return {}
        names: dict[str, str] = {}
        for name in sorted({*labels, *honorifics, *called, *repeated}):
            if not (self._FILE_NAME_RE.fullmatch(name) and self._FILE_NAME_KANJI_RE.search(name)):
                continue
            if labels[name] >= 2 or (labels[name] and honorifics[name] + called[name] >= 2):
                names[name] = "L"
            elif honorifics[name] >= 2:
                names[name] = "H"
            elif called[name] and honorifics[name]:
                names[name] = "V"
            elif repeated[name] >= 3:
                names[name] = "R"
        if not names:
            return {}
        listed = self._memoized_attest(sorted(names))
        return {name: kind for name, kind in names.items() if name not in listed}

    def _merge_file_names(
        self, line_state: tuple[str, list, list, float, float, float], names: dict[str, str]
    ) -> tuple[str, list, list, float, float, float]:
        """``line_state`` with each listed name that the tagger cut into pieces as ONE proper-noun token.

        A new state with a new merged list: the raw tokens are the same objects
        (the sentence display is built from them), and a line that holds no
        listed name comes back as it is. A name is joined only where it stands
        on token boundaries, over two or more tokens that ``_is_name_span``
        accepts; a name that is one token already is never touched.
        """
        text, raw_tokens, merged_tokens, start, end, duration = line_state
        line = self._tokenizer_text(text)
        present = sorted((name for name in names if name in line), key=len, reverse=True)
        if not present:
            return line_state
        spans = list(self._iter_token_spans(line, merged_tokens))
        if len(spans) != len(merged_tokens):
            return line_state
        joined: list[Any] = []
        index = 0
        while index < len(spans):
            token, tok_start, _tok_end = spans[index]
            stop = 0
            for name in present:
                if line.startswith(name, tok_start):
                    stop = self._name_span_stop(spans, index, tok_start + len(name), names[name])
                    if stop:
                        break
            if not stop:
                joined.append(token)
                index += 1
                continue
            kana = "".join(extract_reading(piece) for piece, _start, _end in spans[index:stop])
            joined.append(self._FileNameToken(surface=name, pos1="名詞", pos2="固有名詞", lemma=name, kana=kana))
            index = stop
        if len(joined) == len(merged_tokens):
            return line_state
        return (text, raw_tokens, joined, start, end, duration)

    def _name_span_stop(self, spans: list[tuple[Any, int, int]], index: int, name_end: int, kind: str) -> int:
        """The index after the tokens that spell a name from ``spans[index]`` to ``name_end``, or 0.

        0 when the name ends inside a token, is one token, or its tokens are no
        name's pieces (``_is_name_span``).
        """
        stop = index
        while (
            stop < len(spans) and spans[stop][2] <= name_end and (stop == index or spans[stop][1] == spans[stop - 1][2])
        ):
            stop += 1
        if stop - index < 2 or spans[stop - 1][2] != name_end:
            return 0
        return stop if self._is_name_span([token for token, _start, _end in spans[index:stop]], kind) else 0

    def _is_name_span(self, tokens: list, kind: str) -> bool:
        """Whether ``tokens`` are the pieces of one name: what stops a word from being joined away.

        * No piece is a word of its own: two characters or more (three in
          katakana) that the tagger does not call a proper noun. A role label
          of two words (店員|客) keeps both.
        * A piece holds a kanji; the first piece is no numeral; a lone kana is
          only a connector inside the name (一|ノ|瀬).
        * Not every piece is a proper noun of two characters or more: a family
          name and a given name the tagger knows need no repair.
        * No particle, auxiliary, pronoun or symbol.
        * Not a name the tagger knows and then a one-kanji rank, kin, house or
          group word (``_NAME_TITLE_TAILS``): 王 stays a card in 葛城|王.
        * A name no label gives (``kind`` is not ``L``) is made of nouns, suffixes
          and adjectival nouns, holds no numeral, and never ends in such a rank
          or house word, whatever stands before it: a shop no dictionary lists
          (鯖|屋 in 鯖屋さん) keeps its noun.
        * A name that is only called (``V``) or only repeated (``R``) is one
          kanji per piece and does not start with a prefix word (元|父): a
          shouted compound keeps its words.
        * A repeated run that a suffix closes holds a noun that is no common
          word: a common word and its suffix (娘|達, 時|用) are written three
          times in any file. Without a commonness probe no such run is a name.
        """
        kanji = False
        known = 0
        for position, token in enumerate(tokens):
            surface = token.surface
            feature = getattr(token, "feature", None)
            pos1, pos2 = getattr(feature, "pos1", None), getattr(feature, "pos2", None)
            if surface in self._NAME_CONNECTORS and 0 < position < len(tokens) - 1:
                continue
            if pos1 in self._NAME_PIECE_EXCLUDED_POS1 or (position == 0 and pos2 == "数詞"):
                return False
            if kind != "L" and (pos1 not in self._NAME_HONORIFIC_PIECE_POS1 or pos2 == "数詞"):
                return False
            if pos2 == "固有名詞":
                known += len(surface) >= 2
            elif len(surface) >= (3 if _is_all_katakana(surface) else 2):
                return False
            holds_kanji = self._FILE_NAME_KANJI_RE.search(surface) is not None
            if (len(surface) == 1 or kind in "VR") and not (len(surface) == 1 and holds_kanji):
                return False
            kanji = kanji or holds_kanji
        if tokens[-1].surface in self._NAME_TITLE_TAILS and (kind != "L" or known == len(tokens) - 1):
            return False
        if kind in "VR" and tokens[0].surface in self._NAME_PREFIX_HEADS:
            return False
        if kind == "R" and getattr(getattr(tokens[-1], "feature", None), "pos1", None) == "接尾辞":
            heads = [token.surface for token in tokens[:-1]]
            common = self._memoized_term_common(heads)
            if common is None or all(common.get(head) for head in heads):
                return False
        return kanji and known < len(tokens)

    def _style_skipped_events(self, subs: Any) -> frozenset[int]:
        """The ``id`` of each cue of a loaded file that the injected ``skip_style_lines`` names.

        Asked once per file, and only of a file with more than one style: the
        rule reads how the lines of a style are written as a whole. A test's
        stand-in for a loaded file is left alone, as in ``_load_subs``.
        """
        if self._skip_style_lines is None or not isinstance(subs, pysubs2.SSAFile):
            return frozenset()
        events = [event for event in subs if getattr(event, "is_comment", None) is not True]
        if len({event.style for event in events}) < 2:
            return frozenset()
        named = self._skip_style_lines([(event.style, self._clean_line_text(event.text)) for event in events])
        return frozenset(id(event) for event, skip in zip(events, named, strict=True) if skip)

    def _build_line_state(
        self, text: str, start: float, end: float
    ) -> tuple[str, list[Any], list[Any], float, float, float]:
        """Tokenize one cleaned line into its per-line parse-state 6-tuple.

        Returns ``(text, raw_tokens, merged_tokens, start, end, duration)``:
        ``raw_tokens`` is the direct ``self.tagger(text)`` output,
        ``merged_tokens`` is that run through ``_merge_compound_suffixes``, the
        optional name matcher, the optional compound matcher, and the masu-stem
        and grammar-cut passes; ``duration``
        is ``end - start``. The times are whatever the caller passes: the
        subtitle path passes offset-neutral ones and shifts at yield
        (``_shifted_line_state``), the text-unit path passes final ones.
        Shared by the subtitle path (``_iter_parsed_lines``) and the future
        text-unit path so per-line tokenization stays in one place.
        The returned ``text`` is the stored line; the tagger and the merge
        passes read ``_tokenizer_text(text)``, and so must every consumer that
        locates these tokens in it.
        """
        stored_text, text = text, self._tokenizer_text(text)
        if self._skip_line is not None and self._skip_line(text):
            return (stored_text, [], [], start, end, end - start)
        tokenize_start = time.perf_counter()
        raw_tokens = list(self._tagger()(text))
        self._tokenize_time_s += time.perf_counter() - tokenize_start
        if self._token_post_pass is not None:
            raw_tokens = list(self._token_post_pass(raw_tokens, self._attest, self._form_lookup))
        # Tagger corrections go on the raw stream: the sentence display is built
        # from it, and a correction that re-cuts two tokens (自|分ち) would
        # otherwise leave the raw and merged streams out of step for the line.
        raw_tokens = retag_mistagged_tokens(raw_tokens, self._tag_lookup, self._tagger())
        raw_tokens = rejoin_contracted_adjectives(raw_tokens)
        raw_tokens = rejoin_adjective_stem_cries(raw_tokens, self._tagger(), self._tag_lookup)
        raw_tokens = self._read_variants(text, raw_tokens)
        raw_tokens = recut_unlisted_kanji_tokens(
            text,
            raw_tokens,
            self._tagger(),
            self._memoized_attest if self._attest is not None else None,
            self._memoized_term_common,
            self._term_rules_lookup,
            self._card_front,
            self._mining_base,
        )
        raw_tokens = reread_daku_tokens(raw_tokens)
        raw_tokens = reread_omote_tokens(raw_tokens)
        raw_tokens = reread_in_context(raw_tokens)
        merged_tokens = self._merge_compound_suffixes(raw_tokens)
        # Language-specific merge (ko: 공부 + 하 → 공부하다). Placed with the other
        # merge passes and gated on the same probe; no probe ⇒ no merge.
        if self._token_merger is not None and self._attest is not None:
            merged_tokens = self._token_merger.merge_line(text, merged_tokens, self._attest)
        if self._name_matcher is not None:
            merged_tokens = self._name_matcher.merge_line(text, merged_tokens)
        if self._compound_matcher is not None:
            merged_tokens = self._compound_matcher.merge_line(text, merged_tokens)
        # After the matcher, so a longer attested word keeps its number (一生一度
        # stays whole rather than losing 一度).
        if self._number_counters:
            merged_tokens = merge_number_counters(text, merged_tokens)
        # AFTER the matcher on purpose: a token already covered by an attested
        # compound (ご存じ) is a 名詞 synthetic by now, so this pass skips it and
        # the two can never fight over the same token.
        if self._masu_stem_nominalizer is not None:
            merged_tokens = self._masu_stem_nominalizer.rewrite_line(merged_tokens)
        # Also after the matcher: a longer attested span over the same tokens
        # keeps priority, and the joiner only sees what is still split.
        if self._lexical_joiner is not None:
            merged_tokens = self._lexical_joiner.join_line(text, merged_tokens)
        # Dictionary reading attestation for merged compounds (audit F2): fixes
        # rendaku/junction kana on the synthetics; no-op (and no lookup) when
        # no reading_lookup is wired or the line produced no merges.
        merged_tokens = attest_merged_readings(merged_tokens, self._reading_lookup)
        return (stored_text, raw_tokens, merged_tokens, start, end, end - start)

    def _read_variants(self, text: str, raw_tokens: list) -> list:
        """``read_variants`` with this parser's dictionary; without one the line stays as the tagger read it."""
        if self._kana_attest_lookup is None:
            return raw_tokens
        return read_variants(text, raw_tokens, self._tagger(), self._variant_headword)

    def _variant_headword(self, spelling: str) -> int:
        """What the dictionary says of ``spelling``: 2 a real headword as written, 1 listed, 0 unknown.

        A real headword has an entry with tags, or readings of its own; a row
        without either is a search-only form (すごーい points at すごい), and a
        kana string may be listed only as the reading of another spelling.
        Without the entry lookup the two cannot be told apart, and a listed
        spelling counts as a real headword: nothing listed is then re-read.
        """
        known = self._variant_headword_memo.get(spelling)
        if known is None:
            lookup = self._kana_attest_lookup
            attested = lookup is not None and bool(lookup([spelling]).get(spelling))
            if self._form_lookup is None:
                known = 2 if attested else 0
            else:
                rows = self._form_lookup([spelling]).get(spelling, ())
                readings = self._reading_lookup([spelling]).get(spelling) if self._reading_lookup is not None else None
                real = bool(readings) or any(tags.strip() for _content, tags in rows)
                known = 2 if real else int(bool(rows) or attested)
            if len(self._variant_headword_memo) >= _FRONT_CACHE_CAP:
                self._variant_headword_memo.clear()
            self._variant_headword_memo[spelling] = known
        return known

    @staticmethod
    def _iter_token_spans(text: str, tokens: list) -> Iterator[tuple[Any, int, int]]:
        """Single-source token-span locator (see morphology.iter_token_spans)."""
        return iter_token_spans(text, tokens)

    @staticmethod
    def _build_display_tokens(text: str, raw_tokens: list, merged_tokens: list) -> list:
        """Sentence display stream, shared by BOTH mining entrypoints.

        Order matters: dictionary-attested compound spans are carried into the
        raw stream first (``replace_overridden_spans`` — both kept and corrected
        readings use whole-compound display grouping), then the honorific-kinship
        override (``apply_special_readings``) handles adjacent raw pairs the
        merges didn't consume. Both passes keep the concatenated surface text
        byte-identical, so span/offset math downstream is unaffected. Extracted
        as the single seam so ``parse_subtitle_file`` and
        ``_emit_line_words_and_index`` can never diverge again.
        """
        return apply_special_readings(replace_overridden_spans(text, raw_tokens, merged_tokens))

    def _find_highlight_end(self, text: str, raw_tokens: list, tok_start: int, tok_end: int, word_token: Any) -> int:
        """Full-inflected-form end offset.

        See deinflection.find_highlight_end. Both mining passes call this
        identically so the emitted highlight_end stays byte-identical between
        parse_subtitle_file and _with_index.
        """
        if getattr(getattr(word_token, "feature", None), "written_base", None):
            return self._spoken_idiom_highlight_end(text, raw_tokens, tok_start, tok_end, word_token)
        return find_highlight_end(text, raw_tokens, tok_start, tok_end, word_token)

    @staticmethod
    def _spoken_idiom_highlight_end(text: str, raw_tokens: list, tok_start: int, tok_end: int, word_token: Any) -> int:
        """The highlight end of a join whose headword the line spells otherwise (腹減って for 腹が減る).

        The matcher notes the base as written (腹減る, ``written_base``); the
        line's text deinflects to that, never to the headword.
        """
        end, _chain = find_highlight_end_with_trace(
            text, raw_tokens, tok_start, tok_end, word_token, additional_target=word_token.feature.written_base
        )
        return end

    def _emission_highlight_end(
        self, text: str, raw_tokens: list, tok_start: int, tok_end: int, word_token: Any
    ) -> int:
        """The highlight end a mined token is emitted with.

        The full-inflected-form end, extended to cover a resolved card front
        that differs from the orthBase. Emission and the whitelist rescue both
        resolve ``mined_form`` through it, so a rescued word's front is the one
        it is emitted with (rescued ⇒ forced in phase 2).

        One line asks for the same token's end up to three times (the count
        loop's cover, its card front, then the mining pass), so the ends of the
        line in hand are kept: by the line's own raw-token list and text, and
        by the token object, never across lines or parses.
        """
        line = self._emission_end_line
        if line[0] is not raw_tokens or line[1] != text:
            line = self._emission_end_line = (raw_tokens, text, {})
        known = line[2].get((tok_start, tok_end))
        if known is not None and known[0] is word_token:
            return known[1]
        highlight_end = self._find_highlight_end(text, raw_tokens, tok_start, tok_end, word_token)
        orth_base = self._mining_base(word_token)
        resolved_front = self._resolve_front(word_token, orth_base, text, tok_start, highlight_end)
        if resolved_front != orth_base:
            resolved_end, _ = find_highlight_end_with_trace(
                text,
                raw_tokens,
                tok_start,
                tok_end,
                word_token,
                additional_target=resolved_front,
            )
            highlight_end = max(highlight_end, resolved_end)
        highlight_end = self._chain_highlight_end(
            text,
            raw_tokens,
            tok_start,
            tok_end,
            word_token,
            stretched_highlight_end(text, highlight_end),
            resolved_front if resolved_front != orth_base else None,
        )
        line[2][(tok_start, tok_end)] = (word_token, highlight_end)
        return highlight_end

    def _chain_highlight_end(
        self,
        text: str,
        raw_tokens: list,
        tok_start: int,
        tok_end: int,
        word_token: Any,
        front_end: int,
        additional_target: str | None,
    ) -> int:
        """The end of the word's chain as a reader sees it, where it differs from ``front_end``.

        ``front_end`` is the end the card front is resolved from (today's
        window and table). The chain-end resolver
        (``find_highlight_end_with_trace(chain_end=True)``) knows more about
        where a chain stops: 食べて|よ ends before the particle. Every caller
        resolves the front from the text up to the returned end, so an end
        that would resolve another front is not taken: the resolver moves the
        highlight and never the card.
        """
        feature = getattr(word_token, "feature", None)
        if getattr(feature, "pos1", None) not in ("動詞", "形容詞", "感動詞"):
            return self._suru_noun_highlight_end(text, raw_tokens, tok_start, tok_end, word_token, front_end)
        if getattr(feature, "written_base", None):
            return front_end  # a spoken idiom's end is the one of its written base
        end, _chain = find_highlight_end_with_trace(
            text, raw_tokens, tok_start, tok_end, word_token, additional_target=additional_target, chain_end=True
        )
        end = stretched_highlight_end(text, end)
        if end == front_end:
            return front_end
        orth_base = self._mining_base(word_token)
        if self._resolve_front(word_token, orth_base, text, tok_start, end) != self._resolve_front(
            word_token, orth_base, text, tok_start, front_end
        ):
            return front_end
        return end

    def _suru_noun_highlight_end(
        self, text: str, raw_tokens: list, tok_start: int, tok_end: int, word_token: Any, front_end: int
    ) -> int:
        """The bold of a noun that takes する runs through the する right after it (勉強|している, 返事|しない).

        The noun with its する and that verb's chain is one unit and the card
        is the noun: the bold ends where a card for that する would end
        (``_emission_highlight_end``), and ``できる`` there is its potential
        (勉強|できる) where the noun is known to take する; after any other
        noun it is a word of its own (ごはん|できた, 三人|できた). A particle between them leaves the bold on the noun
        (勉強をしている: there する is the line's own verb and its own card).
        Only the bold moves, never the card front.

        The bold stays on the noun where the noun and its する chain are an
        entry of their own (お願いします: that text is the other entry's, not
        this card's), and where an auxiliary follows the chain's end directly:
        the tagger cut the chain short there (してく|だ|せえ), so its end is no
        unit end.
        """
        feature = getattr(word_token, "feature", None)
        if getattr(feature, "pos1", None) != "名詞" or not text.startswith(_SURU_NOUN_TAIL_HEADS, tok_end):
            return front_end
        spans = [span for span in iter_token_spans(text, raw_tokens) if span[1] >= tok_end]
        if not spans or spans[0][1] != tok_end:
            return front_end
        suru_token, suru_start, suru_end = spans[0]
        suru_base = getattr(getattr(suru_token, "feature", None), "orthBase", None)
        if suru_base not in ("する", "出来る", "できる"):
            return front_end
        if not self._takes_suru_before(word_token, potential=suru_base != "する"):
            return front_end
        end = self._emission_highlight_end(text, raw_tokens, suru_start, suru_end, suru_token)
        if end <= front_end:
            return front_end
        after = next((tok for tok, start, _end in spans if start == end), None)
        if getattr(getattr(after, "feature", None), "pos1", None) == "助動詞":
            return front_end
        if text[tok_start:end] in self._memoized_attest([text[tok_start:end]]):
            return front_end
        orth_base = self._mining_base(word_token)
        if self._resolve_front(word_token, orth_base, text, tok_start, end) != self._resolve_front(
            word_token, orth_base, text, tok_start, front_end
        ):
            return front_end
        return end

    def _card_front(self, word_token: Any, text: str, tok_start: int, tok_end: int, raw_tokens: list) -> str:
        """The ``mined_form`` emission gives an included token: its card front.

        Resolved exactly as ``_emit_word`` resolves it (the emission highlight
        end, then the identity), so a front counted is a front mined (T-38).
        """
        highlight_end = self._emission_highlight_end(text, raw_tokens, tok_start, tok_end, word_token)
        return self._resolve_word_identity(word_token, text, tok_start, highlight_end)[2]

    def _resolve_word_identity(
        self,
        word_token: Any,
        text: str,
        tok_start: int,
        highlight_end: int,
    ) -> tuple[str, str, str, bool]:
        """Return ``(lemma, orth_base, mined_form, front_overridden)``."""
        lemma = self._extract_lemma(word_token)
        orth_base = self._mining_base(word_token)
        resolved_front = self._resolve_front(word_token, orth_base, text, tok_start, highlight_end)
        front_overridden = resolved_front != orth_base
        mined = self._front_for(word_token, resolved_front, lemma)
        mined, front_overridden = self._fold_katakana_native_front(word_token, text, tok_start, mined, front_overridden)
        return lemma, resolved_front, mined, front_overridden

    def _front_for(self, word_token: Any, front: str, lemma: str) -> str:
        """The card front the mined-form policy picks for ``word_token`` given its dictionary form."""
        front = spoken_front(word_token, front)
        pronunciation = getattr(word_token.feature, "pron", "")
        if not isinstance(pronunciation, str):
            pronunciation = ""
        if self._mined_form_policy is None:
            return select_mined_form(
                word_token.feature.pos1,
                front,
                lemma,
                word_surface(word_token),
                pronunciation=pronunciation,
            )
        return self._mined_form_policy.mined_form(
            word_token.feature.pos1,
            front,
            lemma,
            word_surface(word_token),
            pronunciation,
        )

    def _rejected_front(self, word_token: Any) -> str:
        """What the not-mined report names a turned-away token by.

        Its card front without the dictionary front resolver, which probes the
        offline dictionary (``mining_base`` is that resolver's own input), so a
        rejection costs no I/O.
        """
        return self._front_for(word_token, self._mining_base(word_token), self._extract_lemma(word_token))

    def _apply_single_token_sentence_attestation(
        self,
        text: str,
        display_tokens: list,
        included_tokens: list,
        included_spans: list[tuple[int, int, int]],
        mined_forms: list[str | None],
    ) -> list:
        """Apply safe exact-span reading corrections to the sentence stream.

        A dictionary-form reading cannot be pasted onto an inflected surface
        (``食べ`` must not become ``たべる`` inside ``食べた``), so sentence
        propagation is limited to real tokens whose card front equals the exact
        token surface. Expression fields still apply the unique rule to every
        real-token mined form.

        Skipped outright when a ``ReadingSupport`` owns the reading fields: the
        comparison reading below comes from ``feature.kana``, which is ``""`` by
        the LanguageToken contract, so every attested headword compared unequal
        and a multi-reading one was recorded for review the user cannot act on.
        Nothing is lost — those languages set ``sentence_annotator=None``, so
        the corrected stream this returns reaches no field.
        """
        if self._reading_support is not None:
            return display_tokens
        corrections: dict[tuple[int, int], str] = {}
        for token, (tok_start, tok_end, _), mined in zip(
            included_tokens,
            included_spans,
            mined_forms,
            strict=True,
        ):
            if mined is None or mined != token.surface:
                continue
            derived = katakana_to_hiragana(self._extract_reading(token))
            override = resolve_reading_override(mined, derived)
            if override is not None:
                if override != derived:
                    corrections[(tok_start, tok_end)] = override
                continue
            resolution = resolve_attested_reading(derived, self._token_attested_readings(token, mined))
            if resolution.ambiguous:
                self._ambiguous_readings.add(mined)
            elif resolution.reading is not None and resolution.reading != derived:
                corrections[(tok_start, tok_end)] = resolution.reading
        if not corrections:
            return display_tokens

        out: list = []
        cursor = 0
        for token in display_tokens:
            idx = text.find(token.surface, cursor)
            if idx == -1:
                out.append(token)
                continue
            tok_end = idx + len(token.surface)
            cursor = tok_end
            corrected = corrections.get((idx, tok_end))
            if corrected is None:
                out.append(token)
                continue
            out.append(
                SyntheticToken(
                    surface=token.surface,
                    pos1=token.feature.pos1,
                    pos2=token.feature.pos2,
                    lemma=self._extract_lemma(token),
                    kana=hiragana_to_katakana(corrected),
                )
            )
        return out

    def _emit_word(
        self,
        word_token: Any,
        tok_start: int,
        tok_end: int,
        *,
        highlight_end: int,
        text: str,
        sentence: str,
        display_tokens: list,
        start_time: float,
        end_time: float,
        duration: float,
        sentence_furigana: str,
        sentence_reading: str,
        seen_mined_forms: set[str] | None,
    ) -> TokenizedWord | None:
        """Build the ``TokenizedWord`` for one included token, mined_form-deduped.

        Shared tail of ``parse_subtitle_file`` and
        ``parse_subtitle_file_with_index``: mined_form-keyed dedup (first
        occurrence wins, recorded in ``seen_mined_forms``), reading/expression
        assembly and the optional bold-target sentence variants. Returns
        ``None`` when the token's mined_form was already emitted. ``text`` is
        the line the tagger read (``_tokenizer_text``) and ``sentence`` the
        stored line; the offsets index both.
        """
        # Get lemma (dictionary form) for lookups; surface is the raw token.
        surface = word_token.surface

        # mined_form is the card-front spelling: orthBase (source orthography)
        # for verbs/adjectives, surface otherwise (see select_mined_form).
        lemma, orth_base, mined, front_overridden = self._resolve_word_identity(
            word_token,
            text,
            tok_start,
            highlight_end,
        )
        pronunciation = getattr(word_token.feature, "pron", "")
        if not isinstance(pronunciation, str):
            pronunciation = ""

        # Dedup on mined_form, NOT lemma: UniDic collapses kanji-variant
        # homographs onto one canonical lemma (賭ける/掛ける → 掛ける), but they
        # are distinct card fronts driving distinct definition/frequency/audio/
        # known-word lookups, so lemma-keyed dedup silently dropped the second
        # variant. mined_form is the identity every other stage already uses.
        # None keeps every occurrence (parse_text_units' every_occurrence).
        if seen_mined_forms is not None:
            if mined in seen_mined_forms:
                return None
            seen_mined_forms.add(mined)

        if self._reading_support is not None:
            # An injected ReadingSupport owns the reading fields outright. The
            # block below is JA-shaped end to end (furigana assembly, attested-
            # kana recovery, katakana pronoun folds, the lemma-reading retry)
            # and none of it applies to a duck token whose feature.kana is ""
            # by the LanguageToken contract.
            reading = expression_reading = self._reading_support.word_reading(word_token)
            reconcile = getattr(self._reading_support, "reconcile", None)
            if reconcile is not None:
                # Optional support seam (zh): the dictionary and the engine write
                # the same romanisation, so a single attested reading for this
                # exact card front outranks the engine's context-free guess.
                # ``mined``, not the token — the front may be the other script
                # (銀行 -> 银行) and that is what was probed for.
                reading = expression_reading = reconcile(mined, expression_reading, self._attested_readings(mined))
            if not expression_reading and self._attested_reading_fallback and self._reading_lookup is not None:
                # S24: the profile owns the reading fields but has no reading of its own
                # (ru stress); a single attested dictionary reading is the card's
                # stressed headword, several (zamok noun vs zamok verb) leave it blank.
                expression_reading = resolve_attested_reading("", self._attested_readings(mined)).reading or ""
            expression_furigana = ""
            lemma_reading = expression_reading
            resolved_reading = ""
        else:
            # Get reading if available
            reading = self._extract_reading(word_token)
            kana_attested = getattr(word_token.feature, "kana_attested", False) is True
            # Strict ``is True`` (like the is_comment guard above): a MagicMock
            # token auto-creates a truthy ``compound`` attribute in tests.
            if getattr(word_token, "compound", False) is True:
                # Attested span (audit F2): the attestation pass corrected this
                # token's kana against the dictionary — trust it, folded to
                # hiragana (the compound-reading convention: curation Reading
                # column / TSV export show hiragana for compounds). Unattested
                # span (inflected kind-A: 手っ取り早く is not a headword): try the
                # HEADWORD's attested reading — the dictionary form the card
                # front shows — before falling back to the headword re-tokenize
                # (which re-concatenates per-token kana: 気がする → キガシ,
                # 手っ取り早い → てっとりはやい instead of てっとりばやい).
                if kana_attested:
                    reading = katakana_to_hiragana(reading)
                else:
                    reading = self._attested_headword_reading(lemma) or self._reading(lemma)

            # ExpressionFurigana/Reading match the mined card front (computed above):
            # orthBase for verbs/adjectives, surface for nouns (see
            # TokenizedWord.mined_form / select_mined_form for the trade-off).
            # Set by the two curated-reading-override branches so lemma_reading below
            # reuses the corrected value even when the lemma spelling diverges.
            reading_overridden = False
            if mined == surface and getattr(word_token, "compound", False) is not True:
                # Single source of truth for the target reading (Task 1.2). When the
                # card front IS the surface token, keep the context-disambiguated
                # reading this token already carries instead of re-tokenizing the
                # surface in isolation: an isolated pass picks a context-free reading
                # for polyphonic nouns (方 かた/ほう, 中 なか/ちゅう), which would
                # split the card's ExpressionReading, expression furigana, and the
                # JPod101/audio-pack identity pair (mined_form + expression_reading)
                # from what the learner heard. This applies Yomitan's invariant —
                # one reading flows from the matched headword everywhere, and
                # anki-note-builder.js `getReading` overrides the parser token
                # reading with the entry reading (upstream e2ed450) — but inverted:
                # here the MeCab token IS the trustworthy contextual source, so we
                # propagate it outward rather than re-derive. ``reading`` here
                # equals extract_reading(word_token)
                # (only the compound branch above — excluded by the guard — and the
                # curated override just below replace it). Compound synthetics carry wrong
                # concatenated component kana, so they take the else branch and keep
                # the headword-regenerated reading.
                expression_reading = katakana_to_hiragana(reading)
                override = resolve_reading_override(mined, expression_reading)
                if override is not None:
                    # unidic-lite misreads this spelling in every context (一日→ツイタチ,
                    # 仏→フツ, 不味い→マジイ, 込む→ゴム). Take the curated reading and
                    # regenerate ruby from it — a stale per-token furigana would
                    # contradict the corrected reading field (and the corrected value
                    # flows on to the word reading and lemma_reading below).
                    expression_reading = override
                    expression_furigana = _format_furigana(mined, override)
                    reading = hiragana_to_katakana(override)
                    reading_overridden = True
                else:
                    expression_furigana = generate_furigana_from_tokens([word_token])
            elif getattr(word_token, "compound", False) is True and kana_attested and mined == surface:
                # Attested compound whose card front IS the span surface (kind-B, or
                # a kind-A span appearing UNINFLECTED): the dictionary-corrected kana
                # IS the expression reading — re-tokenizing ``mined`` would
                # re-concatenate per-token kana and resurrect the rendaku bug (audit
                # F2). ``reading`` was folded to hiragana in the compound branch
                # above. The ``mined == surface`` guard (U6) is load-bearing: an
                # INFLECTED kind-A span (surface 絶え間なく, mined headword 絶え間ない)
                # can itself be an attested headword (絶え間なく is a JMdict adverb),
                # stamping kana_attested on the span — but its attested kana is the
                # INFLECTED reading (たえまなく), not the headword reading the card
                # front shows. Such spans (mined != surface) fall through to the
                # headword-attestation elif below, which yields たえまない.
                expression_reading = reading
                expression_furigana = _format_furigana(mined, expression_reading)
            elif (
                getattr(word_token, "compound", False) is True
                and (attested_headword := self._attested_headword_reading(mined)) is not None
            ):
                # Inflected kind-A compound (span surface unattested): the mined
                # card front IS the headword, so its attested reading applies to
                # the expression fields even though the sentence span keeps its
                # concat kana (declared residual for sentence ruby only).
                expression_reading = attested_headword
                expression_furigana = _format_furigana(mined, expression_reading)
            else:
                # Verbs/adjectives mine as orthBase, whose reading is genuinely not
                # the surface token's kana (蒔い→蒔く); compound synthetics
                # regenerate from the headword. Both re-derive from ``mined``.
                expression_reading = self._reading(mined)
                override = resolve_reading_override(mined, expression_reading)
                pronoun_reading = resolve_pronoun_fold_reading(surface, mined)
                # A real token whose front is its own orthBase carries that
                # orthBase's reading in the variant the line used (言っ→kanaBase
                # イウ); an isolated re-tokenize of 言う picks ユウ, 得る ウル.
                own_base_reading = self._own_base_reading(word_token, mined)
                if override is not None:
                    # Inflected misread spelling (不味かった→mined 不味い→まじい,
                    # 込んだ→mined 込む→ごむ): apply the curated reading and regenerate
                    # ruby from it, mirroring the mined==surface branch above.
                    expression_reading = override
                    expression_furigana = _format_furigana(mined, override)
                    reading_overridden = True
                elif pronoun_reading is not None:
                    # Katakana 代名詞 folded to kanji by select_mined_form (ワタシ→私,
                    # オマエ→お前): the paired reading is authoritative because
                    # generate_reading gives 私→わたくし and the lemma is 御前→ごぜん.
                    # Regenerate ruby from it, and reading_overridden makes
                    # lemma_reading reuse おまえ instead of the 御前 misreading below.
                    expression_reading = pronoun_reading
                    expression_furigana = _format_furigana(mined, pronoun_reading)
                    reading_overridden = True
                elif own_base_reading:
                    expression_reading = own_base_reading
                    expression_furigana = _format_furigana(mined, own_base_reading)
                else:
                    expression_furigana = self._furigana(mined)

            # Without a curated override, a real token's contextual reading is
            # trusted when the exact card-front headword attests it. On mismatch,
            # one dictionary reading is authoritative; several are unresolved and
            # recorded for review. This deliberately diverges from Yomitan's
            # interactive headword selection: bulk mining has no user-selected row,
            # so it must not guess among homographs by score order or edit distance.
            if not reading_overridden and not isinstance(word_token, SyntheticToken):
                resolution = resolve_attested_reading(
                    expression_reading,
                    self._token_attested_readings(word_token, mined),
                )
                if resolution.ambiguous:
                    self._ambiguous_readings.add(mined)
                elif resolution.reading is not None and resolution.reading != expression_reading:
                    expression_reading = resolution.reading
                    expression_furigana = _format_furigana(mined, resolution.reading)
                    reading_overridden = True
            # Synthetic OOV recovery remains unique-only. Merged compounds have
            # their own contextual attestation path before expression assembly.
            elif not is_kana_only(expression_reading):
                recovered = self._attested_unique_reading(mined)
                if recovered is not None:
                    expression_reading = recovered
                    expression_furigana = _format_furigana(mined, recovered)
                    reading_overridden = True

            # Lemma reading for the JPod101 audio retry: when the mined form
            # misses, the loop retries with the lemma kanji and needs the lemma's
            # OWN reading (探す→さがす), not the surface reading (さがし). For
            # most verb/adjective tokens ``mined`` (orthBase) equals the lemma,
            # so reuse the value; a kanji-variant divergence (乞う vs 請う)
            # recomputes the lemma's reading like the surface-mined case. On a curated
            # reading override the lemma spelling (オマエ→御前) reads the SAME wrong
            # value in isolation, so reuse the corrected reading rather than recompute.
            # A recomputed lemma reading takes the curated table too: a kana front
            # reads as itself, but its lemma (マズい → 不味い) is still misread.
            if mined == lemma or reading_overridden:
                lemma_reading = expression_reading
            else:
                lemma_reading = self._reading(lemma)
                lemma_reading = resolve_reading_override(lemma, lemma_reading) or lemma_reading
            # Same recovery for the lemma fallback used by audio and pitch: a
            # kanji-variant lemma the tokenizer cannot read gets its unique attested
            # reading, or stays on the surface fallback.
            if lemma != mined and not is_kana_only(lemma_reading):
                recovered_lemma = self._attested_unique_reading(lemma)
                if recovered_lemma is not None:
                    lemma_reading = recovered_lemma

            # Pitch fallback realignment: when the resolver diverged the front from
            # the lemma (感じる card, but archaic lemma 感ずる), a lemma-key retry must
            # keep the front's reading (かんじる), not switch to 感ずる→かんずる.
            # Empty when no front override fired.
            resolved_reading = self._reading(mined) if front_overridden else ""

        if self.config.bold_target_in_sentence:
            # Bold the full inflected form (verb/adjective + auxiliary
            # chain), not just the stem morpheme: 蒔いた, not 蒔い.
            sentence_bolded = wrap_target_plain(sentence, tok_start, highlight_end)
            sentence_furigana_bolded = (
                wrap_target_furigana_from_tokens(text, display_tokens, tok_start, highlight_end)
                if self._sentence_annotation
                else ""
            )
        else:
            sentence_bolded = ""
            sentence_furigana_bolded = ""

        return TokenizedWord(
            # The stored line's own slice: the token's surface, except that a
            # no-break space the tagger read folded is kept (fa کار<NBSP>می‌کنم),
            # so sentence[surface_start:surface_end] == surface holds.
            surface=sentence[tok_start:tok_end],
            lemma=lemma,
            orth_base=orth_base,
            reading=reading,
            sentence=sentence,
            start_time=start_time,
            end_time=end_time,
            duration=duration,
            expression_furigana=expression_furigana,
            expression_reading=expression_reading,
            lemma_reading=lemma_reading,
            resolved_reading=resolved_reading,
            pronunciation=pronunciation,
            sentence_furigana=sentence_furigana,
            sentence_reading=sentence_reading,
            pos=word_token.feature.pos1,
            surface_start=tok_start,
            surface_end=tok_end,
            highlight_end=highlight_end,
            sentence_bolded=sentence_bolded,
            sentence_furigana_bolded=sentence_furigana_bolded,
            mined_form_override=mined,
            morph=_token_morph(word_token),
        )

    def _included_tokens(
        self, text: str, raw_tokens: list, merged_tokens: list, rejects: dict[str, NotMinedReason] | None
    ) -> tuple[list, list[tuple[int, int, int]]]:
        """The line's mined tokens and their ``(start, end, highlight_end)`` spans.

        Spans come from the shared locator — same offset and drop rule as
        parse_subtitle_file (Issue #20 / T-38, see _iter_token_spans). The
        highlight end is computed once per token here and reused by the
        emission pass, so parse_subtitle_file and _with_index stay
        output-identical. A token inside the previous mined word's highlight
        is a piece of its chain and is not mined (``_chain_cover``).

        ``parse_text_units`` computes it before the emission and hands it over
        (``_handed_included``, the same line's lists and ``rejects``).
        """
        handed = self._handed_included
        if (
            handed is not None
            and handed[0] == text
            and handed[1] is raw_tokens
            and handed[2] is merged_tokens
            and handed[3] is rejects
        ):
            self._handed_included = None
            return handed[4]
        included_tokens: list = []
        included_spans: list[tuple[int, int, int]] = []
        covered_to = 0
        for word_token, tok_start, tok_end in self._iter_token_spans(text, merged_tokens):
            if not self._mine_token(word_token, text, tok_start, tok_end, merged_tokens, raw_tokens, rejects=rejects):
                continue
            highlight_end = self._emission_highlight_end(text, raw_tokens, tok_start, tok_end, word_token)
            cover = self._chain_cover(covered_to, text, raw_tokens, tok_start, tok_end, word_token, highlight_end)
            if cover is None:
                continue
            covered_to = cover
            self._stop_before_join(text, included_tokens, included_spans, word_token, tok_start)
            included_tokens.append(word_token)
            included_spans.append((tok_start, tok_end, highlight_end))
        return included_tokens, included_spans

    def _stop_before_join(
        self, text: str, included_tokens: list, included_spans: list[tuple[int, int, int]], word_token, tok_start: int
    ) -> None:
        """End the previous word's highlight where a joined entry mined after it starts.

        A row that opens on a token of the verb's chain (泣き|そう|に|なっ|た →
        泣く + そうになる, 認め|ざる|を|えない → 認める + ざるをえない) would
        otherwise leave that token in two highlights. Only the highlight moves:
        where the shorter end resolves another card front, the end stays.
        """
        if not included_spans or not getattr(word_token, "compound", False):
            return
        prev_start, prev_end, prev_highlight = included_spans[-1]
        if not prev_end <= tok_start < prev_highlight:
            return
        prev_token = included_tokens[-1]
        front = self._resolve_word_identity(prev_token, text, prev_start, prev_highlight)[2]
        if self._resolve_word_identity(prev_token, text, prev_start, tok_start)[2] == front:
            included_spans[-1] = (prev_start, prev_end, tok_start)

    def _chain_cover(
        self,
        covered_to: int,
        text: str,
        raw_tokens: list,
        tok_start: int,
        tok_end: int,
        word_token: Any,
        highlight_end: int | None = None,
    ) -> int | None:
        """How far the line's highlights reach once this mined token is taken, or ``None`` when it is no word here.

        A token that lies wholly inside the previous mined word's highlight is
        a piece of that word's chain: the 貰え of 信じて貰えなかった, the 過ぎ of
        買い過ぎた, the 欲しい of 教えて欲しい. The reader sees one highlighted
        word, so the piece is neither mined nor counted: all three loops over
        ``_mine_token`` call this, with ``covered_to`` 0 at the start of a line
        (T-38). A token that only starts inside (the やだ after 死んじゃや) stays
        a word.

        Only a verb or an adjective has a chain, and a noun the する after it
        (``_suru_noun_highlight_end``), so the count loops, which have no
        highlight end at hand, compute it for those alone.
        """
        if tok_end <= covered_to:
            return None
        pos1 = getattr(getattr(word_token, "feature", None), "pos1", None)
        if pos1 not in ("動詞", "形容詞") and not (pos1 == "名詞" and text.startswith(_SURU_NOUN_TAIL_HEADS, tok_end)):
            return max(covered_to, tok_end)
        if highlight_end is None:
            highlight_end = self._emission_highlight_end(text, raw_tokens, tok_start, tok_end, word_token)
        return max(covered_to, highlight_end)

    def _line_display(
        self,
        text: str,
        raw_tokens: list,
        merged_tokens: list,
        included_tokens: list,
        included_spans: list[tuple[int, int, int]],
    ) -> tuple[list, list[str | None]]:
        """The line's sentence display stream, and each included token's prefetched card front.

        A synthetic compound's front is ``None``: it was attested in
        _build_line_state.
        """
        # Probe real-token card fronts as one exact-headword batch per line.
        mined_forms: list[str | None] = []
        for word_token, (tok_start, _, highlight_end) in zip(
            included_tokens,
            included_spans,
            strict=True,
        ):
            if isinstance(word_token, SyntheticToken):
                mined_forms.append(None)
                continue
            _, _, mined, _ = self._resolve_word_identity(
                word_token,
                text,
                tok_start,
                highlight_end,
            )
            mined_forms.append(mined)
        self._prefetch_attested_readings([mined for mined in mined_forms if mined is not None])

        # The sentence-level furigana/reading come from the shared display
        # stream (attested-compound override + honorific-kinship pass; see
        # _build_display_tokens). Surfaces are unchanged, so span/offset math
        # is unaffected.
        display_tokens = self._build_display_tokens(text, raw_tokens, merged_tokens)
        display_tokens = self._apply_single_token_sentence_attestation(
            text,
            display_tokens,
            included_tokens,
            included_spans,
            mined_forms,
        )
        return display_tokens, mined_forms

    def sentence_display_tokens(self, sentence: str) -> list:
        """The token stream a stored line's sentence furigana and kana reading are built from.

        ``sentence`` is one stored line (a ``parse_raw_entries`` cue text). The
        stream is the one mining builds the line's card fields from, so a line
        annotated again later (a line expansion, the ``--api`` word on its
        line, a swapped sentence's bold) reads as its card does, with every
        tagger correction and reading override.

        Memoised per parse (``_remember_display``): the Word Curator asks once
        per (word, line), so a line holding k candidate words was rebuilt k
        times (a novel: 25,841 rebuilds of 6,421 lines, ~57 s). Each call gets
        a new list; the tokens in it are shared between calls.
        """
        self._require_engine()
        known = self._display_tokens_memo.get(sentence)
        if known is not None:
            return list(known)
        _stored, raw_tokens, merged_tokens, *_ = self._build_line_state(sentence, 0.0, 0.0)
        text = self._tokenizer_text(sentence)
        included_tokens, included_spans = self._included_tokens(text, raw_tokens, merged_tokens, None)
        display_tokens, _ = self._line_display(text, raw_tokens, merged_tokens, included_tokens, included_spans)
        self._remember_display(sentence, display_tokens)
        return list(display_tokens)

    def _remember_display(self, sentence: str, display_tokens: list) -> None:
        """Keep ``sentence``'s display stream until the next parse resets the caches (up to ``_DISPLAY_MEMO_CAP``).

        Exact because the stream is a pure function of the line within one cache
        epoch (audited 2026-11-28; re-audit before adding state the chain reads):
        - the engine (``self.tagger``) is re-acquired for the same language after
          ``release_tagger``, and a doc its ``prefetch`` made equals a lone call's;
        - ``_mine_interjections``/``_mine_te_auxiliaries``/``_mine_person_names``
          are set in ``__init__`` and are ``PARSE_RELEVANT_CONFIG_FIELDS`` (a new
          parser per value); the whitelist (``_force_include``) loads once per run;
          ``_file_name_list`` feeds only the subtitle name pass, which this chain
          never runs; ``_common_aware`` is a fixed property of the chain;
        - every other attribute read is a memo of an injected lookup (each entry
          is what the lookup answers), ``_emission_end_line`` (keyed by the token
          list's identity) or ``_handed_included`` (``None`` outside one
          ``parse_text_units`` line);
        - its one write that is read back, ``_ambiguous_readings.add``, feeds
          only ``ambiguous_reading_count``, which the processor reports straight
          after the parse, before any curator, i+1 or expansion call (so a hit
          that skips the add, even of a front author ruby discarded, changes
          nothing anyone reads).
        Consumers only read the tokens: ``WordFilterService._annotation_tokens``
        flattens them into the furigana, reading and bold generators.
        """
        memo = self._display_tokens_memo
        if len(memo) < _DISPLAY_MEMO_CAP:
            memo.setdefault(sentence, display_tokens)

    def _emit_line_words_and_index(
        self,
        line_state: tuple[str, list[Any], list[Any], float, float, float],
        seen_mined_forms: set[str] | None,
        *,
        collect_index: bool,
        rejects: dict[str, NotMinedReason] | None = None,
        remember_display: bool = False,
    ) -> tuple[list[TokenizedWord], LineLemmas | None]:
        """Emit one line's deduped words plus its optional per-line lemma index.

        Returns ``(line_words, line_lemmas)``. ``line_words`` is the list of
        ``TokenizedWord`` objects emitted from this line, mined_form-deduped
        against ``seen_mined_forms`` (first occurrence across the whole file
        wins). The per-line ``line_lemmas`` index stays lemma-keyed (the i+1
        filter counts distinct lemmas, not card fronts).
        ``line_lemmas`` is the line's ``LineLemmas`` index entry when
        ``collect_index`` is set — or ``None`` when ``collect_index`` is set but
        the line has zero content lemmas (skipped, so it returns ``([], None)``),
        or whenever ``collect_index`` is unset. ``collect_index`` gates exactly
        the index-only extras: ``lemma_first_span``, the zero-content-lemma line
        skip, and the ``LineLemmas`` build; word emission is unaffected.
        ``remember_display`` keeps the line's display stream for
        ``sentence_display_tokens`` (``parse_text_units`` only: see there).
        """
        sentence, raw_tokens, merged_tokens, start_time, end_time, duration = line_state
        # Offsets come from the line the tagger read; they slice ``sentence``
        # unchanged (same length), which is what the card and the index store.
        text = self._tokenizer_text(sentence)

        # First pass: collect every content-word lemma/token on this line.
        # _should_include_word handles particle/aux/proper-noun filtering.
        # When collecting the index we also record (surface, start, end) for the
        # FIRST occurrence of each content lemma — the i+1 filter uses this to
        # re-bold against the swapped-in line.
        included_tokens, included_spans = self._included_tokens(text, raw_tokens, merged_tokens, rejects)
        line_lemmas: set[str] = set()
        lemma_first_span: dict[str, tuple[str, int, int, int]] = {}
        for word_token, (tok_start, tok_end, highlight_end) in zip(included_tokens, included_spans, strict=True):
            lemma_here = self._extract_lemma(word_token)
            line_lemmas.add(lemma_here)
            if collect_index:
                # Surfaces are slices of the stored line, as _emit_word's are.
                lemma_first_span.setdefault(
                    lemma_here, (sentence[tok_start:tok_end], tok_start, tok_end, highlight_end)
                )

        # A line with zero content words can never be i+1 — skip it from the
        # index entirely. (Word emission is also skipped trivially.)
        if collect_index and not line_lemmas:
            return [], None

        display_tokens, mined_forms = self._line_display(
            text, raw_tokens, merged_tokens, included_tokens, included_spans
        )
        if remember_display:
            self._remember_display(sentence, display_tokens)
        if self._sentence_annotation:
            sentence_furigana = generate_furigana_from_tokens(display_tokens, text=text)
            sentence_reading = generate_reading_from_tokens(display_tokens)
        else:
            sentence_furigana = sentence_reading = ""

        line_lemmas_entry: LineLemmas | None = None
        if collect_index:
            # Card-front spans: the identity i+1 and the sentence picker judge a
            # line by (UniDic folds 撮る onto 取る's lemma). Synthetic compounds
            # resolve here too; the attestation batch above skips them.
            front_first_span: dict[str, tuple[str, int, int, int]] = {}
            for word_token, prefetched, (tok_start, tok_end, highlight_end) in zip(
                included_tokens, mined_forms, included_spans, strict=True
            ):
                if prefetched is None:
                    _, _, front, _ = self._resolve_word_identity(word_token, text, tok_start, highlight_end)
                else:
                    front = prefetched
                front_first_span.setdefault(front, (sentence[tok_start:tok_end], tok_start, tok_end, highlight_end))
            line_lemmas_entry = LineLemmas(
                line_text=sentence,
                lemmas=frozenset(line_lemmas),
                start_time=start_time,
                end_time=end_time,
                duration=duration,
                sentence_furigana=sentence_furigana,
                sentence_reading=sentence_reading,
                lemma_spans=tuple(
                    (lemma_key, surface, span_start, span_end, span_highlight_end)
                    for lemma_key, (surface, span_start, span_end, span_highlight_end) in lemma_first_span.items()
                ),
                front_spans=tuple((front, *span) for front, span in front_first_span.items()),
                fronts=frozenset(front_first_span),
            )

        # Second pass: emit deduped TokenizedWord entries (mined_form-keyed).
        line_words: list[TokenizedWord] = []
        for word_token, (tok_start, tok_end, highlight_end) in zip(included_tokens, included_spans, strict=True):
            word = self._emit_word(
                word_token,
                tok_start,
                tok_end,
                highlight_end=highlight_end,
                text=text,
                sentence=sentence,
                display_tokens=display_tokens,
                start_time=start_time,
                end_time=end_time,
                duration=duration,
                sentence_furigana=sentence_furigana,
                sentence_reading=sentence_reading,
                seen_mined_forms=seen_mined_forms,
            )
            if word is not None:
                line_words.append(word)

        return line_words, line_lemmas_entry

    def parse_raw_entries(
        self,
        subtitle_file: Path,
        subtitle_offset: float | None = None,
        *,
        encodings: tuple[str, ...] | None = None,
        translation: bool = False,
    ) -> list[tuple[float, float, str]]:
        """Parse subtitle file and return raw timing entries without tokenization.

        Args:
            subtitle_file: Path to subtitle file (.ass, .srt, .ssa)
            subtitle_offset: Seconds to shift the returned times by. ``None``
                (default) uses ``config.subtitle_offset``. Callers that pair
                these entries with mined words (line expansion) must pass the
                offset that parse used, or the two land on different timelines.
            encodings: Forwarded to ``_load_subs``. ``None`` (default) uses the
                mining language's own ladder; a caller whose file is not in
                that language passes ``encodings=()`` to skip the ladder and
                rely on the BOM and charset detection instead.
            translation: The file is a translation track, not the mining
                language: its lines skip the mining language's other-script
                gate (the regex filter still runs), so a kana-only line of a
                Japanese translation survives a Chinese run.

        Returns:
            List of (start_seconds, end_seconds, text) tuples

        Raises:
            SubtitleParseError: If subtitle file cannot be parsed
        """
        offset = self._resolve_offset(subtitle_offset)
        subs = self._load_subs(subtitle_file, encodings=encodings)
        skip = self._skip_ranges.get(subtitle_file.resolve(), ())

        entries = []
        for line in subs:
            # Skip ASS/SSA Comment events (same guard as _iter_parsed_lines).
            if getattr(line, "is_comment", None) is True:
                continue
            text = self._clean_line_text(line.text, translation=translation)
            if not text:
                continue
            # The same rule, on the same file timeline, as _iter_parsed_lines.
            if skip and midpoint_in_ranges(line.start / 1000.0, line.end / 1000.0, skip):
                continue

            start_time = max(0.0, (line.start / 1000.0) + offset)
            end_time = max(start_time, (line.end / 1000.0) + offset)
            entries.append((start_time, end_time, text))

        return entries

    def parse_subtitle_file(self, subtitle_file: Path, subtitle_offset: float | None = None) -> list[TokenizedWord]:
        """Parse subtitle file and extract vocabulary words.

        Args:
            subtitle_file: Path to subtitle file (.ass, .srt, .ssa)
            subtitle_offset: Seconds to shift mined word times by. ``None``
                (default) uses ``config.subtitle_offset``.

        Returns:
            List of TokenizedWord objects

        Raises:
            SubtitleParseError: If subtitle file cannot be parsed
        """
        self._require_engine()
        # Reset per-parse memo caches so a second call on the same instance
        # does not serve entries from a previous parse run.
        self._reset_caches()

        all_words: list[TokenizedWord] = []
        seen_mined_forms: set[str] = set()  # Track unique words by card-front mined_form.
        rejects: dict[str, NotMinedReason] = {}

        for line_state in self._iter_parsed_lines(subtitle_file, subtitle_offset):
            line_words, _ = self._emit_line_words_and_index(
                line_state,
                seen_mined_forms,
                collect_index=False,
                rejects=rejects,
            )
            all_words.extend(line_words)

        self.last_parse_rejects = _unmined_rejects(rejects, seen_mined_forms)
        self._log_parse_probe_timing(subtitle_file)
        self._warn_if_nothing_mined(subtitle_file, all_words, subtitle_offset)
        return all_words

    def parse_subtitle_file_with_index(
        self, subtitle_file: Path, subtitle_offset: float | None = None
    ) -> tuple[list[TokenizedWord], list[LineLemmas]]:
        """Parse a subtitle file and produce both the deduped mining list and a per-line lemma index.

        ``all_words`` is identical to ``parse_subtitle_file(subtitle_file)`` —
        same dedup-by-mined_form semantics, same first-wins ordering.

        ``line_index`` is a parallel structure keyed by line: each entry holds
        every content lemma that appeared on that line (NO dedup against
        previously-seen words — the i+1 filter needs to count actual unknown
        lemmas per line). Lines with zero content lemmas are skipped since
        they can never qualify as i+1.

        Performance: ``sentence_furigana`` and ``sentence_reading`` are
        computed ONCE per line and shared by both ``TokenizedWord`` entries
        emitted from that line and the matching ``LineLemmas`` entry.

        Args:
            subtitle_file: Path to subtitle file (.ass, .srt, .ssa)
            subtitle_offset: Seconds to shift word and line-index times by.
                ``None`` (default) uses ``config.subtitle_offset``.

        Returns:
            Tuple of (deduped word list, per-line lemma index).

        Raises:
            SubtitleParseError: If subtitle file cannot be parsed
        """
        self._require_engine()
        # Reset per-parse memo caches; see parse_subtitle_file for rationale.
        self._reset_caches()

        all_words: list[TokenizedWord] = []
        line_index: list[LineLemmas] = []
        seen_mined_forms: set[str] = set()
        rejects: dict[str, NotMinedReason] = {}

        for line_state in self._iter_parsed_lines(subtitle_file, subtitle_offset):
            line_words, line_lemmas_entry = self._emit_line_words_and_index(
                line_state, seen_mined_forms, collect_index=True, rejects=rejects
            )
            if line_lemmas_entry is not None:
                line_index.append(line_lemmas_entry)
            all_words.extend(line_words)

        self.last_parse_rejects = _unmined_rejects(rejects, seen_mined_forms)
        self._log_parse_probe_timing(subtitle_file)
        self._warn_if_nothing_mined(subtitle_file, all_words, subtitle_offset)
        return all_words, line_index

    def reading_sentence(self, text: str, *, subtitle_cleanup: bool = False) -> str:
        """A reading unit's text as :meth:`parse_text_units` stores it: its card sentence ("" when emptied).

        Reading/OCR text needs the same pre-tokenization JP normalization the
        subtitle path gets via clean_subtitle_text: mokuro OCR emits Kangxi
        radicals (⼝) and halfwidth katakana (ﾊﾟｿｺﾝ) that mis-tokenize into
        garbage otherwise. Order mirrors clean_subtitle_text
        (normalize_for_tokenization then standardize_kanji_variants); an
        injected normaliser replaces exactly that pair, as it does there. The
        markup strip / regex filter it also runs apply to the subtitle-cue kind
        only (``subtitle_cleanup``). No tagger is needed.
        """
        if self._normalize is None:
            text = standardize_kanji_variants(normalize_for_tokenization(text))
        else:
            text = self._normalize(text)
        if subtitle_cleanup:
            # Reading→Subtitles per-cue cleanup remains here for synthetic
            # ReadingUnit callers and is idempotent when the loader already
            # stripped the cue.
            text = strip_inline_annotations(text)
            if not self._skips_as_written(text):
                text = self._apply_text_filter(text)
        return text

    def reading_entries(
        self, units: Sequence[ReadingUnit], *, subtitle_cleanup: bool = False
    ) -> list[tuple[float, float, str]]:
        """The reading counterpart of :meth:`parse_raw_entries`: ``(index, index, sentence)`` per unit.

        Each sentence is the one :meth:`parse_text_units` gives that unit's
        words, at the dummy time it gives them (the unit index), so
        ``find_cue_index`` locates a reading word's unit and ``expand_word_lines``
        merges its neighbours. A unit the cleanup empties is left out, as the
        parse skips it.
        """
        entries = []
        for unit in units:
            text = self.reading_sentence(unit.text, subtitle_cleanup=subtitle_cleanup)
            if text:
                entries.append((float(unit.index), float(unit.index), text))
        return entries

    def _unit_sentences(
        self, units: Sequence[ReadingUnit], subtitle_cleanup: bool
    ) -> Iterator[tuple[ReadingUnit, str]]:
        """Each unit with its :meth:`reading_sentence`, one at a time; a unit the cleanup empties is left out."""
        for unit in units:
            text = self.reading_sentence(unit.text, subtitle_cleanup=subtitle_cleanup)
            if text:
                yield unit, text

    def parse_text_units(
        self,
        units: Sequence[ReadingUnit],
        want_line_index: bool,
        *,
        subtitle_cleanup: bool = False,
        count_by_lemma: bool = False,
        every_occurrence: bool = False,
    ) -> tuple[list[TokenizedWord], list[LineLemmas] | None, collections.Counter[str]]:
        """Parse reading-tab text units into mining words, index, and lemma counts.

        The reading pipeline (manga volumes / novels / per-cue subtitles) hands
        mined text as ``ReadingUnit``s — one paragraph, manga text block, or
        subtitle cue each — instead of a subtitle file. Each unit's ``text`` is
        normalized for tokenization (the same ``normalize_for_tokenization`` +
        ``standardize_kanji_variants`` the subtitle path applies via
        ``clean_subtitle_text`` — mokuro OCR emits Kangxi radicals and halfwidth
        katakana that otherwise mis-tokenize), and that normalized form becomes
        the card sentence. There is no re-windowing, no pysubs2 and no per-file
        line cache on this path. ``unit.index`` (document order) doubles as the
        dummy start AND end time, so ``duration`` is ``0.0`` and every
        duration-based optional filter is inert by design.

        When ``subtitle_cleanup`` is set (the Reading→Subtitles per-cue path),
        each normalized unit additionally gets the subtitle-only annotation strip
        + user regex filter the video path applies via ``_clean_line_text``
        (:423–426), config-gated and order-identical; a cue that collapses to
        empty is skipped, so a whole-line SFX caption produces no word, no count,
        and no line-index entry. Manga/OCR and book units leave it ``False`` and
        are byte-identical to before.

        One tokenize pass per unit: ``_build_line_state`` tokenizes once and both
        the returned Counter and the emitted words reuse its ``merged_tokens``.
        The Counter accumulates over ``_iter_token_spans`` (NOT the raw
        ``merged_tokens``) so a span-undroppable token is excluded from the count
        exactly as it is from mining — the T-38 mine-vs-count consistency guard
        (see ``count_lemmas`` / ``_iter_token_spans``). Emission flows through
        ``_emit_line_words_and_index`` so mining_base folding and lemma-tail
        stripping are inherited, never re-implemented here.

        Args:
            units: Ordered reading units (only ``.text``/``.index`` are read).
            want_line_index: When True, build the per-unit ``LineLemmas`` index
                (i+1 filter input) alongside the words; when False the index
                element of the returned tuple is ``None``.
            subtitle_cleanup: When True (Reading→Subtitles cue kind), apply the
                subtitle-only annotation strip + user regex after normalization,
                mirroring the video path's ``_clean_line_text``; a cue that
                collapses to empty is dropped. Default ``False`` (manga/book).
            count_by_lemma: Key ``counts`` by lemma (``count_lemmas``
                semantics) instead of card front. Readability sets it, so a
                book scores on a subtitle file's basis.
            every_occurrence: Emit a word for every mined occurrence, each
                with its own span, instead of one per card front. For callers
                that score segmentation (the monosashi benchmark adapter),
                where a word's second occurrence in a sentence is a unit too.

        Returns:
            ``(words, line_index, counts)``. ``words`` is mined_form-deduped
            (first-occurrence-wins across the whole call, like the subtitle
            entrypoints) unless ``every_occurrence``; ``line_index`` is the
            ``LineLemmas`` list when
            ``want_line_index`` else ``None``; ``counts`` maps card front
            (``mined_form``), or lemma with ``count_by_lemma``, → total
            included occurrences (``count_fronts`` / ``count_lemmas``
            semantics, no dedup).
        """
        self._require_engine()
        # Public parse_* convention: reset the per-parse memo caches so a
        # multi-volume queue on one shared processor never serves stale
        # furigana/reading entries and cache growth stays bounded across units.
        self._reset_caches()

        all_words: list[TokenizedWord] = []
        line_index: list[LineLemmas] = []
        seen_mined_forms: set[str] | None = None if every_occurrence else set()
        counts: collections.Counter[str] = collections.Counter()
        rejects: dict[str, NotMinedReason] = {}
        # SK-31: a book's own furigana (ReadingUnit.ruby, EPUB only) replaces the
        # tokenizer's reading, for a profile that takes author ruby. Function-local
        # import for the reason __init__ gives: the registry import is circular here.
        from anki_miner.languages.registry import get_profile

        author_ruby = get_profile(self._tagger_language).takes_author_ruby

        # The card sentence of each unit; tokenized as _tokenizer_text(text): the
        # same string for Japanese, the no-break spaces folded for every other
        # language (one character for one, so offsets carry over), as on the
        # subtitle path. A batching engine (spaCy, Kiwi) tags them a chunk ahead,
        # as _iter_parsed_lines does.
        batch = self._batch_tagger() if units else None
        sentences: Iterable[tuple[ReadingUnit, str]] = self._unit_sentences(units, subtitle_cleanup)
        chunks: dict[int, list[str]] = {}
        if batch is not None:
            sentences = list(sentences)
            chunks = self._prefetch_chunks([text for _unit, text in sentences])
        try:
            for position, (unit, text) in enumerate(sentences):
                if batch is not None and position in chunks:
                    batch.prefetch(chunks[position])
                # Dummy timing: the index is both start and end (duration 0.0). No
                # re-windowing exists — the normalized unit text is the card sentence.
                line_state = self._build_line_state(text, float(unit.index), float(unit.index))
                _text, raw_tokens, merged_tokens, *_ = line_state
                text = self._tokenizer_text(text)

                # Count through the SAME locator as the mining loop below (and
                # count_fronts): a token mining drops (find == -1) is counted
                # nowhere it is not mined, or the preview over-promises (T-38 — see
                # _iter_token_spans for the drop-rule rationale).
                # The emission mines the same tokens (a piece of the previous word's chain is
                # neither mined nor counted): its _included_tokens is computed once, here, and
                # handed to it (_handed_included).
                included = self._included_tokens(text, raw_tokens, merged_tokens, rejects)
                for token, (tok_start, tok_end, _highlight_end) in zip(*included, strict=True):
                    key = (
                        self._extract_lemma(token)
                        if count_by_lemma
                        else self._card_front(token, text, tok_start, tok_end, raw_tokens)
                    )
                    counts[key] += 1

                self._handed_included = (text, raw_tokens, merged_tokens, rejects, included)
                try:
                    # remember_display: the stream equals sentence_display_tokens(text) (the same chain
                    # on the same string), so the curator's later calls on this line cost nothing. Not
                    # on the subtitle path: its lines carry the file-level name pass, which
                    # sentence_display_tokens does not run.
                    line_words, line_lemmas_entry = self._emit_line_words_and_index(
                        line_state,
                        seen_mined_forms,
                        collect_index=want_line_index,
                        rejects=rejects,
                        remember_display=True,
                    )
                finally:
                    self._handed_included = None
                unit_ruby = getattr(unit, "ruby", ())
                if author_ruby and unit_ruby:
                    # The author's reading settles a reading the dictionary left ambiguous.
                    for front in apply_author_ruby(line_words, unit_ruby):
                        self._ambiguous_readings.discard(front)
                all_words.extend(line_words)
                if line_lemmas_entry is not None:
                    line_index.append(line_lemmas_entry)
        finally:
            if batch is not None:
                batch.discard_prefetch()

        fronts = seen_mined_forms if seen_mined_forms is not None else {word.mined_form for word in all_words}
        self.last_parse_rejects = _unmined_rejects(rejects, fronts)
        self._log_parse_probe_timing()
        return all_words, (line_index if want_line_index else None), counts

    def count_lemmas(self, subtitle_file: Path) -> collections.Counter[str]:
        """Return raw in-corpus lemma occurrence counts for a subtitle file.

        Unlike ``parse_subtitle_file``, this method counts every occurrence of a
        lemma (including repeats within and across lines) without deduplication.
        The same word-inclusion rules as mining apply — only tokens that
        ``_mine_token`` accepts (including a whitelist rescue) are counted.

        No offset argument: counting reads text and tokens only. It still fills
        and serves the shared (offset-neutral) line cache, so a parse at any
        offset reuses its tokenization.

        Args:
            subtitle_file: Path to subtitle file (.ass, .srt, .ssa)

        Returns:
            Counter mapping lemma → total occurrence count across all lines.

        Raises:
            SubtitleParseError: If subtitle file cannot be parsed
        """
        return self._count_occurrences(subtitle_file, by_front=False)

    def count_fronts(self, subtitle_file: Path) -> collections.Counter[str]:
        """:meth:`count_lemmas`, keyed by card front (``mined_form``) instead of lemma.

        What the curator's Occurrences column reads: it judges a card, and UniDic
        files kanji-variant homographs under one lemma (賭ける and 掛ける under
        掛ける), so a lemma count credits a card with its sibling's lines (audit
        L3-005). Deck Builder ranks and Readability scores by lemma
        (:meth:`count_lemmas`, or ``parse_text_units(count_by_lemma=True)`` for
        a book).
        """
        return self._count_occurrences(subtitle_file, by_front=True)

    def _count_occurrences(self, subtitle_file: Path, *, by_front: bool) -> collections.Counter[str]:
        """The one count loop behind :meth:`count_lemmas` and :meth:`count_fronts`."""
        self._require_engine()
        # Unlike the parse_* entry points above, counting does not call
        # _reset_caches() (it never touches the reading/furigana memos) — but
        # it does tokenize and probe, so it resets the perf counters directly.
        self._reset_perf_counters()
        counts: collections.Counter[str] = collections.Counter()
        for sentence, raw_tokens, merged_tokens, *_ in self._iter_parsed_lines(subtitle_file):
            text = self._tokenizer_text(sentence)
            # Spans come from the SAME locator as the mining loops in
            # parse_subtitle_file* — a token mining drops (find == -1),
            # counting drops too, or the count-vs-mine sets diverge and a
            # reported occurrence count over-promises (T-38). The cursor+find
            # and drop-rule rationale lives on _iter_token_spans; do not
            # inline a divergent copy here.
            covered_to = 0
            for token, tok_start, tok_end in self._iter_token_spans(text, merged_tokens):
                if self._mine_token(token, text, tok_start, tok_end, merged_tokens, raw_tokens):
                    cover = self._chain_cover(covered_to, text, raw_tokens, tok_start, tok_end, token)
                    if cover is None:
                        continue  # a piece of the previous word's chain: not mined, so not counted
                    covered_to = cover
                    key = (
                        self._card_front(token, text, tok_start, tok_end, raw_tokens)
                        if by_front
                        else self._extract_lemma(token)
                    )
                    counts[key] += 1
        self._log_parse_probe_timing(subtitle_file)
        return counts

    # ------------------------------------------------------------------
    # Morphology delegates
    #
    # Implementations live in services/morphology.py (pure token-level
    # logic, no I/O). These one-line wrappers keep the service's private
    # seams stable for tests and patch-based callers.
    # ------------------------------------------------------------------

    def _memoized_attest(self, surfaces: list[str]) -> set[str]:
        """Per-instance memoized offline-existence probe (see __init__).

        Wraps ``self._term_lookup``, caching each surface's existence in
        ``self._exist_memo`` so a repeated corpus probes each distinct surface at
        most once, and returns the attested subset of ``surfaces``. Shared by the
        morphology compound-merge gate and the compound matcher. Clear-on-cap
        bounds the memo on whole-corpus runs (mirrors _front_cache / the
        matcher's existence cache). Only bound to ``self._attest`` when a
        ``term_lookup`` exists; the ``None`` guard is defensive. The returned
        subset comes from a per-call verdict snapshot so a cap clear cannot drop
        a cached hit requested by the current batch.
        """
        if self._term_lookup is None:
            return set()
        deduped = list(dict.fromkeys(surfaces))
        unknown = [s for s in deduped if s not in self._exist_memo]
        verdicts = {s: self._exist_memo[s] for s in deduped if s not in unknown}
        if unknown:
            if len(self._exist_memo) + len(unknown) > _FRONT_CACHE_CAP:
                self._exist_memo.clear()
            probe_start = time.perf_counter()
            hits = self._term_lookup(unknown)
            self._probe_time_s += time.perf_counter() - probe_start
            for s in unknown:
                verdicts[s] = self._exist_memo[s] = s in hits
        return {s for s in surfaces if verdicts[s]}

    def _memoized_term_common(self, surfaces: list[str]) -> dict[str, bool] | None:
        """Per-instance memoized commonness probe (see _resolve_front).

        Wraps ``self._term_common_lookup`` (``offline_term_commonness``), caching
        each surface's common/not-common verdict in ``self._common_memo`` so a
        repeated corpus probes each distinct surface once. The underlying probe
        returns ``None`` when NO offline provider is commonness-aware — a static
        chain property cached in ``self._common_aware`` so later calls
        short-circuit to ``None`` without re-probing (degrade byte-identical).

        Returns ``{surface: bool}`` over the queried surfaces, or ``None``. Reads
        the per-call answer from a local ``verdicts`` snapshot, NEVER by
        re-subscripting the shared cache after the clear-on-cap below (an
        eviction of a key populated earlier this call would KeyError — the same
        cap-clear class the kana-window cache guards against, commit 27a7671).
        """
        if self._term_common_lookup is None or self._common_aware is False:
            return None
        deduped = list(dict.fromkeys(surfaces))
        uncached = [s for s in deduped if s not in self._common_memo]
        verdicts = {s: self._common_memo[s] for s in deduped if s not in uncached}
        if uncached:
            probe_start = time.perf_counter()
            result = self._term_common_lookup(uncached)
            self._probe_time_s += time.perf_counter() - probe_start
            if result is None:
                self._common_aware = False
                return None
            self._common_aware = True
            if len(self._common_memo) + len(uncached) > _FRONT_CACHE_CAP:
                self._common_memo.clear()
            for s in uncached:
                verdicts[s] = self._common_memo[s] = bool(result.get(s))
        return verdicts

    def _merge_compound_suffixes(self, tokens: list) -> list:
        """Run all compound-merge passes (see morphology.merge_compound_suffixes).

        Threads the per-instance memoized attest probe: with
        an offline dict the junk-prone noun-suffix/prefix passes are
        attested-or-bail gated; ``None``
        (no dict) leaves them ungated — output byte-identical to pre-gate.
        The tokens are already tagger-corrected (``_build_line_state``), so no
        form lookup is handed on: the pass's own correction step finds nothing.
        """
        return merge_compound_suffixes(tokens, attest=self._attest)

    def _extract_lemma(self, word_token) -> str:
        """Extract lemma (dictionary form) from a token (see morphology.extract_lemma)."""
        return extract_lemma(word_token)

    def _mining_base(self, word_token) -> str:
        """Source-orthography dictionary form for mining, with derived
        sub-lemma folding (see morphology.mining_base)."""
        return mining_base(word_token)

    def _resolve_front(self, word_token, orth_base: str, text: str, tok_start: int, highlight_end: int) -> str:
        """Modern JMdict dictionary form for a verb/adjective card front.

        Returns ``orth_base`` unchanged for every non-verb/adjective token, for
        ``mining_base`` folds (never un-fold a potential/ra-nuki/ク-form — its
        orth_base is the parent lemma, not the token's own orthBase), when no
        offline lookup path is wired (safe degrade), and whenever the resolver
        can't improve on orth_base. Otherwise the archaic じる/ずる orthBase
        (感ずる) is rewritten to the rules-compatible modern headword (感じる).
        See deinflection.resolve_dictionary_form for the algorithm; the
        deinflect + offline rules lookup is memoized per ``(inflected_surface,
        orth_base, cType)`` so identical tokens never repeat the work.

        Second seam (U3 attest-or-remap): when the deinflection resolver leaves
        orth_base unchanged AND that orth_base matches no dictionary headword,
        ``_attest_or_remap_front`` remaps it to the attested lemma — but only
        when the lemma/orthBase readings diverge, guarding the #19/#5
        same-reading-variant contract. See that method for the full gate.

        Third seam (V7 katakana-verb fold): when both prior seams leave orth_base
        unchanged AND it is an ALL-katakana verb orthBase the dictionary does not
        attest (ヤル), ``_fold_katakana_verb_front`` folds it to its common
        hiragana headword (やる). See that method for the full gate.
        """
        feature = getattr(word_token, "feature", None)
        if getattr(feature, "pos1", None) not in ("動詞", "形容詞"):
            return orth_base
        if self._term_lookup is None:
            return orth_base
        if orth_base != extract_orth_base(word_token):
            return orth_base
        if (request := self._kanji_request_front(word_token, orth_base)) is not None:
            return request
        # The inflected span the resolver deinflects: the token surface plus its
        # rightward highlight extension (感じた), or the bare surface when it did
        # not extend (感じ before a noun) — run either way, else 感じ-before-a-noun
        # keeps the archaic 感ずる.
        inflected_surface = chain_spelling(
            shadow_span(word_token, text, tok_start, highlight_end), len(word_surface(word_token))
        )
        ctype = getattr(feature, "cType", None)
        # A godan imperative (持て, 従え) is never an -eru verb: its e-stem spelling
        # is also the stem of the attested ichidan 持てる/従える, which shares the
        # longer prefix and would win the resolver's rank. The tagger's 命令形
        # already names the verb, so the resolver is skipped for it. Only for a
        # verb the dictionary has: the tagger also reads a line-final ichidan
        # stem (仲間に引き入れ) as the imperative of a godan verb that does not
        # exist (引き入る), and the resolver finds 引き入れる for that.
        godan_imperative = _is_godan_imperative(feature) and self._godan_verb_exists(orth_base)
        # A godan passive (刺さ|れ|た) is never the -aru verb 刺さる whose potential
        # spells 刺される: that one candidate is taken out of the resolver's pool.
        passive_aru = _godan_passive_aru_verb(word_token, inflected_surface)
        key = (inflected_surface, orth_base, ctype if isinstance(ctype, str) else "", godan_imperative, passive_aru)
        cached = self._front_cache.get(key)
        if cached is None:
            cached = (
                orth_base
                if godan_imperative
                else resolve_dictionary_form(
                    inflected_surface,
                    orth_base,
                    self._term_rules_lookup,
                    self._memoized_term_common,
                    excluded=passive_aru,
                    kana_lookup=self._kana_attest_lookup,
                )
            )
            # The deinflection resolver only rewrites じる/ずる (and leaves every
            # other form == orth_base). Where it made no change, run the
            # garbage-orthBase net so a same-kanji derived front the dictionary
            # does not attest (呼ばる → 呼ぶ) collapses onto its attested lemma. A
            # resolver override (感じる) is dictionary-attested by construction,
            # so skip it.
            if cached == orth_base:
                cached = self._attest_or_remap_front(word_token, orth_base)
            # Last net: an all-katakana verb orthBase the dictionary leaves
            # untouched (ヤル) folds to its common hiragana headword (やる) — its
            # equal lForm/kanaBase readings keep both seams above from firing.
            if cached == orth_base:
                verb_lemma = extract_lemma(word_token) if getattr(feature, "pos1", None) == "動詞" else None
                cached = self._fold_katakana_verb_front(orth_base, verb_lemma)
            if len(self._front_cache) >= _FRONT_CACHE_CAP:
                self._front_cache.clear()
            self._front_cache[key] = cached
        return cached

    def _godan_verb_exists(self, orth_base: str) -> bool:
        """Whether the dictionary has *orth_base*; True with no dictionary wired (nothing to ask)."""
        return self._attest is None or orth_base in self._attest([orth_base])

    def _kanji_request_front(self, word_token, orth_base: str) -> str | None:
        """下さい, the request, as its own card front (待って下さい, 水を下さい), or None.

        The kana ください is one token and a grammar row of the kana word list,
        carded ください. The kanji spelling is to the tagger the imperative of
        下さる and was carded 下さる, a verb the line does not use as one: the
        dictionary lists the request under 下さい. Only the imperative: the
        下さい of 下さいます is the verb's stem. With Mine grammar points off the
        kana row is not mined, and the kanji spelling keeps its verb.
        """
        if not self._grammar_points or orth_base != "下さる" or word_token.surface != "下さい":
            return None
        if not _is_godan_imperative(getattr(word_token, "feature", None)):
            return None
        return "下さい" if "下さい" in self._memoized_attest(["下さい"]) else None

    def _attest_or_remap_front(self, word_token, orth_base: str) -> str:
        """Remap a non-attested derived 動詞/形容詞 front to its attested lemma.

        Live-audit net for garbage/derived card fronts that match no dictionary
        headword — e.g. 呼ばる minted from the classical passive 呼ばれる (its ばる/ぶ
        suffix is outside ``morphology._FOLD_SUFFIX_PAIRS``). Such fronts miss the
        exact-term definition/frequency lookup and split dedup/known-word/audio
        identity from the base verb's card.

        Remaps ``orth_base`` → ``lemma`` iff ALL hold:

        * the lemma/orthBase readings DIVERGE (``lForm`` vs ``kanaBase``,
          hiragana-folded). LOAD-BEARING: okurigana spelling variants that read the
          same (変る/変わる, 表す/表わす — both readings equal) must NEVER remap, or
          the card front stops preserving the source orthography (Issue #19/#5).
          Mirrors ``mining_base``'s fold trigger, so an equal-reading token is left
          untouched.
        * ``orth_base`` differs from ``lemma`` by TRAILING OKURIGANA ONLY
          (``_differs_by_okurigana_only`` — same kanji stem). LOAD-BEARING: unidic's
          ``lemma`` canonicalizes kanji-variant homographs onto a different-kanji
          headword (帰れる→返る "can go home" vs "revert", 殺る→遣る, 混ぜる→交ぜる).
          Remapping onto such a lemma would ship the wrong homograph — so a kanji
          change blocks the remap and the source spelling is kept. Its definition
          resolves via direct mined-form lookup or validated deinflection only:
          the different-kanji lemma retry was itself the X2-001 homograph leak
          and is deliberately blocked (see episode_processor's okurigana-only
          guard on lemma retries).
        * the offline dictionary does NOT attest ``orth_base`` as a term (exact
          headword, no kana folding) — an attested front is a real word and is
          always KEPT; attestation, not a fold table, decides.
        * the dictionary DOES attest ``lemma`` — never remap onto an unattested
          target; keep the source spelling when there is nothing better.

        Reached only for a wired ``term_lookup`` and a token whose ``mining_base``
        did not fold (``orth_base`` is the token's own orthBase). Missing / ``*`` /
        non-string readings (synthetic compounds, OOV, MagicMock fakes) cannot
        prove divergence, so the front is conservatively kept. Attestation is
        memoized via the shared ``_memoized_attest`` probe.
        """
        feature = getattr(word_token, "feature", None)
        if getattr(feature, "pos1", None) == "動詞" and not _is_pure_hiragana(orth_base):
            # A short causative is its own -す lexeme to UniDic (行かさ|れ|た: lemma
            # and orthBase 行かす), which no dictionary has: card the base verb in
            # the line's spelling. An attested -asu verb (聞かす, 驚かす) stays.
            bases = short_causative_bases(orth_base)
            if bases:
                attested = self._memoized_attest([orth_base, *bases])
                if orth_base not in attested:
                    for base in bases:
                        if base in attested:
                            return base
        lemma = extract_lemma(word_token)
        if not lemma or lemma == orth_base:
            return orth_base
        l_form = getattr(feature, "lForm", None)
        kana_base = getattr(feature, "kanaBase", None)
        if not isinstance(l_form, str) or not isinstance(kana_base, str):
            return orth_base
        if l_form in ("", "*") or kana_base in ("", "*"):
            return orth_base
        if katakana_to_hiragana(l_form) == katakana_to_hiragana(kana_base):
            # Equal-reading okurigana variant: preserve the source orthography.
            return self._kana_part_front(orth_base, lemma)
        if getattr(feature, "pos1", None) == "動詞" and not _is_pure_hiragana(orth_base):
            # A potential whose lemma is spelled otherwise (帰れる → 返る, やり直せる
            # → 遣り直す) folds on its own stem (帰る, やり直す), never the lemma's
            # kanji; an attested potential spelling (近づける) is a real word and stays.
            # A kana spelling is left alone: the exact-headword probe cannot see
            # that いれる (淹れる), もてる or ほれる are words the tagger misread.
            fold = source_spelling_fold(orth_base, l_form, kana_base)
            if fold is not None:
                attested = self._memoized_attest([orth_base, fold])
                if orth_base not in attested and fold in attested:
                    return fold
        if not _differs_by_okurigana_only(orth_base, lemma):
            # Kanji differs ⇒ unidic lemma canonicalization onto a homograph
            # (帰れる→返る, 殺る→遣る): never let it swap the card front's kanji.
            return orth_base
        attested = self._memoized_attest([orth_base, lemma])
        if orth_base in attested:
            return orth_base  # a real headword — attestation decides, keep it
        if lemma not in attested:
            return orth_base  # no attested target to remap onto
        return lemma

    def _kana_part_front(self, orth_base: str, lemma: str) -> str:
        """The lemma for a front that writes part of the word in kana and no dictionary lists.

        つみ上げる is 積み上げる with its first kanji in kana. The two read the same,
        so ``_attest_or_remap_front`` keeps the source spelling, but no dictionary
        has that spelling as a headword: the card misses the exact-term lookups
        and is filed apart from the 積み上げる card. The lemma is taken only when

        * it holds every kanji of ``orth_base`` in order and at least one more.
          An okurigana variant (変る for 変わる) adds no kanji and keeps the
          source spelling whatever the dictionary lists (Issue #19/#5), and a
          lemma written with other kanji (とり換える, lemma 取り替える) is never taken;
        * the rest of ``orth_base`` is hiragana. A katakana part is a spelling
          choice of its own, and its lemma is often a rare kanji form
          (ブッ飛ばす, lemma 打っ飛ばす);
        * the dictionary does not attest ``orth_base`` (やり直す, ぶち壊す stay);
        * the dictionary attests the lemma.
        """
        own = [ch for ch in orth_base if "一" <= ch <= "鿿"]
        theirs = [ch for ch in lemma if "一" <= ch <= "鿿"]
        if (
            not own
            or len(theirs) <= len(own)
            or not _is_pure_hiragana("".join(ch for ch in orth_base if ch not in own))
        ):
            return orth_base
        rest = iter(theirs)
        if not all(ch in rest for ch in own):
            return orth_base
        attested = self._memoized_attest([orth_base, lemma])
        if orth_base in attested or lemma not in attested:
            return orth_base
        return lemma

    def _fold_katakana_verb_front(self, orth_base: str, lemma: str | None = None) -> str:
        """Fold an all-katakana verb orthBase to its common hiragana headword.

        unidic-lite tags a katakana-written verb spelling (ヤル for やる) with its
        own all-katakana orthBase (ヤル) whose lForm/kanaBase readings are equal
        (both ヤル), so ``mining_base`` and ``_attest_or_remap_front`` both keep
        it — the card front ships as ヤル, splitting definition/frequency/dedup/
        audio from the やる card the learner already has. Two call sites: the
        mining path reaches it only after ``resolve_dictionary_form`` and
        ``_attest_or_remap_front`` both left ``orth_base`` unchanged (a
        動詞/形容詞 with a wired ``term_lookup``); ``_is_katakana_run_fragment``
        (X3-004) probes it BEFORE those seams to prove a katakana verb token
        folds to a non-katakana common front and must survive the run-fragment
        guard.

        Folds ``orth_base`` → its hiragana reading iff ALL hold:

        * ``orth_base`` is ALL katakana. LOAD-BEARING: a mixed-script loanword
          verb (ハメる: katakana stem + hiragana okurigana る) is NOT all-katakana,
          so the gate never fires — its orthBase is the correct card front and is
          kept untouched.
        * the offline dictionary does NOT attest the katakana ``orth_base`` as a
          verb (exact headword with verb rules). An attested katakana verb (イク)
          is a real word and is KEPT — attestation, not a fold table, decides. A
          katakana entry of another part of speech does not keep it: フル is the
          adjective 'full', never the verb of フラれた. With no rules-aware probe
          wired, any attestation keeps it.
        * and EITHER the dictionary attests the hiragana fold as a term that a
          commonness-aware dict tags common (ヤル → やる; a chain with no aware
          dict cannot prove commonness), OR the tagger's ``lemma`` is attested
          with the fold as its reading (フル, lemma 振る read ふる; ツク, lemma 付く):
          the hiragana front then follows that lemma for its definition. Never
          fold onto a reading nothing attests.

        ``lemma`` is passed for a 動詞 token only: without it (a katakana
        adjective such as カワイイ, which stays katakana by ruling, or the
        ``_is_katakana_run_fragment`` probe) any attestation keeps the front and
        only the common-headword fold applies.
        """
        if not _is_all_katakana(orth_base):
            return orth_base
        fold = katakana_to_hiragana(orth_base)
        if fold == orth_base:
            return orth_base
        attested = self._memoized_attest([orth_base, fold])
        if orth_base in attested and (lemma is None or self._attested_as_verb(orth_base)):
            return orth_base
        if fold in attested:
            common = self._memoized_term_common([fold])
            if common is not None and common.get(fold):
                return fold
        if lemma and fold in (katakana_to_hiragana(reading) for reading in self._attested_readings(lemma)):
            return fold
        return orth_base

    #: Closed word classes whose katakana spelling is the hiragana word in another dress (アンタ, ザックリ).
    _KATAKANA_NATIVE_POS1: frozenset[str] = frozenset({"代名詞", "連体詞", "副詞", "接続詞", "形状詞"})
    #: The origins (UniDic goshu) of a native word: Japanese, Sino-Japanese, mixed. Never a loanword.
    _KATAKANA_NATIVE_GOSHU: frozenset[str] = frozenset({"和", "漢", "混"})

    def _fold_katakana_native_front(
        self, word_token: Any, text: str, tok_start: int, mined: str, front_overridden: bool
    ) -> tuple[str, bool]:
        """``(mined, front_overridden)``, a closed-class native word written in katakana folded to hiragana.

        アンタ, アイツ and ザックリ are あんた, あいつ and ざっくり written for emphasis.
        No dictionary lists the katakana, so the card missed its definition and
        stood apart from the hiragana card. The front becomes the hiragana of
        the surface (never the lemma: オマエ's is 御前) when all of this holds:

        * the front is still the surface (the pronoun table did not take it),
          and the token is one all-katakana tagger token of three kana or more
          (コレ and ソレ fold by the table in ``models/word.py``; two kana are as
          often a name: ソノ, ユキ);
        * a pronoun, pre-noun adjective, adverb, conjunction or adjectival noun
          that the tagger reads as a native word (``goshu``): a loanword
          (コーヒー) and a noun (アリ, a name) never enter;
        * the katakana is no listed spelling (サイコ stays) and the hiragana is
          listed, as a spelling or as a reading;
        * no katakana, ・, ゠ or ＝ stands beside it (a piece of a longer name),
          and no honorific follows it.

        The front is reported as overridden, as the verb fold's is, so the
        lemma retries keep the front's own reading.
        """
        surface = word_token.surface
        feature = getattr(word_token, "feature", None)
        if (
            mined != surface
            or len(surface) < 3
            or not _is_all_katakana(surface)
            or getattr(word_token, "compound", False) is True
            or getattr(feature, "pos1", None) not in self._KATAKANA_NATIVE_POS1
            or getattr(feature, "goshu", None) not in self._KATAKANA_NATIVE_GOSHU
        ):
            return mined, front_overridden
        end = tok_start + len(surface)
        beside = text[max(tok_start - 1, 0) : tok_start] + text[end : end + 1]
        if any(_is_katakana_surface_char(char) or char in "＝=" for char in beside):
            return mined, front_overridden
        if self._NAME_HONORIFIC_RE.match(text, end) is not None:
            return mined, front_overridden
        fold = katakana_to_hiragana(surface)
        key = ("fold", surface)
        listed = self._katakana_run_memo.get(key)
        if listed is None:
            reads = self._kana_attest_lookup
            listed = (
                reads is not None
                and fold != surface
                and surface not in self._memoized_attest([surface])
                and bool(reads([fold]).get(fold))
            )
            if len(self._katakana_run_memo) >= _FRONT_CACHE_CAP:
                self._katakana_run_memo.clear()
            self._katakana_run_memo[key] = listed
        return (fold, True) if listed else (mined, front_overridden)

    def _attested_as_verb(self, term: str) -> bool:
        """Whether a dictionary entry for ``term`` carries verb rules (True when no rules-aware probe is wired)."""
        if self._term_rules_lookup is None:
            return True
        return term in self._term_rules_lookup([(term, get_highlight_deinflector().condition_flags("v"))])

    def _extract_reading(self, word_token) -> str:
        """Extract kana reading from a token (see morphology.extract_reading)."""
        return extract_reading(word_token)

    def _should_include_word(self, word_token) -> bool:
        """POS/subtype/script inclusion gate, plus JMdict-attested kana recovery.

        Tokens the pure morphology rule accepts (kanji / katakana loanwords) pass
        straight through. Anything it rejects gets ONE more chance:
        ``_recover_kana_content_word`` re-admits a pure-hiragana 動詞/形容詞/形状詞,
        or a word on the kana word list, whose mined-form card front is an attested
        dictionary headword — recovering real kana vocabulary (きれい, すごい, わかる,
        もう, この) that the script gate drops by default. count_lemmas and both mining passes call this method, so the
        recovery is identical across count and mine (the T-38 parity guard).
        """
        if self._inclusion_rule.should_include(word_token):
            return True
        if self._is_attested_mimetic(word_token) or self._is_attested_acronym(word_token):
            return True
        return self._recover_kana_content_word(word_token)

    def _mine_token(
        self,
        word_token,
        text: str,
        tok_start: int,
        tok_end: int,
        tokens: list,
        raw_tokens: list,
        *,
        rejects: dict[str, NotMinedReason] | None = None,
    ) -> bool:
        """Context-aware mining acceptance: inclusion, minus fragment reject layers.

        The SINGLE acceptance seam every token-span call site routes through —
        the mining pass (``_emit_line_words_and_index``), ``count_lemmas`` and
        ``parse_text_units``' count loop — so a token counted is a token mined and
        the T-38 count==mine parity can never break. All three pass ``tokens``
        (the full per-line ``merged_tokens`` list) so the recovery path can
        inspect the candidate's functional neighbors, and ``raw_tokens`` so the
        whitelist rescue resolves the card front exactly as emission does.

        Three disjoint acceptance paths, each with its own reject layer, plus the
        dict-free U8 ellipsis truncation-fragment reject (``_ellipsis_reject``,
        off for a parser whose factory closed that seam) applied on ALL. A name
        the tagger read as an adjective's stem (``_is_name_read_as_adjective``)
        or as a verb (``_is_name_read_as_verb``) is turned away before any of them:

        - ``should_include`` accepts (kanji / katakana loanword): apply ONLY the
          U5 katakana run-fragment guard (``_is_katakana_run_fragment``). The U4
          window reject never touches a morphology-accepted token.
        - ``should_include`` rejects → ``_recover_kana_content_word``
          (hiragana content word — pure hiragana once prolonged-sound marks are
          set aside for the script check, e.g. すげー — attested as its own
          front). On a recovery acceptance, apply the U4 lexicalized-window
          reject (``_rejected_by_lexicalized_window``); a word taken by name
          from the kana word list skips it, as これは would reject これ.
          Recovery surfaces are
          never all-katakana, so the katakana guard can never fire on this
          branch.
        - both reject → last-chance ``_whitelist_rescues`` (R1): a token of a
          rescuable tag whose card front is on the run's whitelist. It keeps
          recovery's own guards for kana surfaces and then the katakana and
          ellipsis guards: a whitelist entry overrides preferences, never
          structure.

        ``_should_include_word`` stays the token-only, span-free gate that unit
        tests use directly; it reproduces the first two paths in order. The
        rescue needs the line, so only this method runs it.

        ``rejects`` is the mining pass's not-mined record: a token turned away
        by a preference gate and rescued by nothing is noted there by card
        front. The count loops pass none, and it never changes the verdict
        (T-38). Fragment guards and window rejects record nothing.
        """
        # A number + counter (3人, ３つ) the setting merged: 数詞 is an excluded
        # subtype and ３つ has no kanji, so it is taken before the gate.
        if getattr(getattr(word_token, "feature", None), "number_counter", False) is True:
            return not self._ellipsis_reject(word_token, text, tok_start, tok_end)
        # An all-kana entry of content words the dictionary matcher joined (うまくいく): taken by name.
        if getattr(getattr(word_token, "feature", None), "kana_entry", False) is True:
            return not self._ellipsis_reject(word_token, text, tok_start, tok_end)
        # A name the tagger read as an adjective's stem (ハク|様) or as a verb (あき|ちゃん), on every path:
        # kana stems are recovered.
        if self._name_piece_rejects and (
            self._is_name_read_as_adjective(word_token, text, tok_start, tok_end, tokens, raw_tokens)
            or self._is_name_read_as_verb(word_token, text, tok_start, tok_end, raw_tokens)
        ):
            return False
        rejection = self._inclusion_rule.rejection(word_token)
        if rejection is not None and self._is_attested_mimetic(word_token):
            rejection = None
        if rejection == REJECT_SCRIPT and self._is_attested_acronym(word_token):
            rejection = None
        if rejection is None:
            if getattr(word_token, "file_name", False) is True:
                return False
            if self._is_person_name(word_token, text, tok_start, tok_end, raw_tokens):
                return False
            if self._name_piece_rejects and self._is_kanji_before_name(word_token, text, tok_end, raw_tokens):
                return False
            if self._is_katakana_run_fragment(word_token, text, tok_start, tok_end, tokens):
                return False
            if self._name_piece_rejects and self._is_letter_run_fragment(word_token, text, tok_start, tok_end):
                return False
            if self._name_piece_rejects and (
                self._is_kanji_glue(word_token) or self._is_name_honorific_tail(word_token, text, tok_start)
            ):
                return False
            return not self._ellipsis_reject(word_token, text, tok_start, tok_end)
        how = self._kana_recovery(word_token)
        if how is not None:
            after_conditional = how == _KANA_AUX and self._is_good_after_conditional(word_token, tokens)
            after_conditional = after_conditional or self._is_te_auxiliary_card(word_token, tokens)
            if (
                how in (_KANA_AUX, _KANA_AUX_CLASS)
                and not after_conditional
                and self._used_as_auxiliary(word_token, tokens)
            ):
                return False
            if how == _KANA_AUX and self._is_not_main_verb(word_token, tokens):
                return False
            if how == _KANA_AUX and self._is_piece_of_adverbial_entry(word_token, tokens):
                return False
            if how == _KANA_AUX_CLASS and self._aux_class_word_is_out_of_place(word_token, tokens, text, tok_end):
                return False
            if how == _KANA_AUX_CLASS and self._aux_class_word_is_piece(word_token, tokens):
                return False
            if how in (_KANA_LISTED, _KANA_LISTED_SPELLING) and self._listed_word_is_out_of_place(word_token, tokens):
                return False
            if (
                how != _KANA_LISTED
                and not after_conditional
                and self._rejected_by_lexicalized_window(
                    word_token, tokens, from_left=how == _KANA_AUX, listed_spelling=how == _KANA_LISTED_SPELLING
                )
            ):
                return False
            if self._is_kana_glue(word_token, text, tok_start, tok_end):
                return False
            if (
                word_token.surface in _KANA_BARE_INTERJECTIONS
                and self._find_highlight_end(text, raw_tokens, tok_start, tok_end, word_token) == tok_end
                and not self._is_listed_interjection(word_token, text, tok_start, tok_end)
            ):
                return False
            if self._is_cut_sokuon_stem(word_token, text, tok_end):
                return False
            return not self._ellipsis_reject(word_token, text, tok_start, tok_end)
        if self._is_listed_interjection(word_token, text, tok_start, tok_end):
            return not self._ellipsis_reject(word_token, text, tok_start, tok_end)
        if not self._whitelist_rescues(word_token, text, tok_start, tok_end, tokens, raw_tokens):
            if rejects is not None:
                self._note_parse_reject(rejects, word_token, rejection)
            return False
        if self._is_katakana_run_fragment(word_token, text, tok_start, tok_end, tokens):
            return False
        return not self._ellipsis_reject(word_token, text, tok_start, tok_end)

    #: Small kana add no mora of their own (あぁ and きゃ are one mora).
    _INTERJECTION_SMALL_KANA: frozenset[str] = frozenset("ぁぃぅぇぉゃゅょゎァィゥェォャュョヮ")

    @staticmethod
    def _is_word_character(ch: str) -> bool:
        """Whether ``ch`` belongs to a word: kana, kanji, a letter, a digit, the long mark or a wave dash.

        The empty string (a line edge) is none.
        """
        return ch.isalnum() or ch in ("〜", "～")

    def _is_listed_interjection(self, word_token, text: str, tok_start: int, tok_end: int) -> bool:
        """Whether the interjection switch mines this token (``_mine_interjections``, off by default).

        Every interjection the dictionary lists is a card with the switch on:
        fillers and calls (えっと, ねえ), gasps down to one mora (あっ, あ) and
        laughs (ははは), whatever the inclusion rule said about the token. What
        keeps the garbage out:

        - the tagger calls the token an interjection, and the dictionary tags
          the surface ``int``: a shout with no entry is no card;
        - it stands alone: the line edge, a space or punctuation on both sides.
          Glued to a word it is a piece of it (あり|えへん, いただき|まー|す) or of
          a name (うー|ちゃん);
        - it is no stammer: a token of one mora with no っ whose kana also opens
          the next word or closes the one before (あ、ありがとう).
        - it is no letter of a word written with spaces (``_is_spaced_letter``),
          and no spelling that names another word (``_INTERJECTION_HOMOGRAPHS``).

        It changes acceptance only; the caller still runs the ellipsis guard.
        """
        if not self._mine_interjections:
            return False
        surface = word_token.surface
        if (
            getattr(getattr(word_token, "feature", None), "pos1", None) != "感動詞"
            or getattr(word_token, "compound", False) is True
            or text[tok_start:tok_end] != surface
        ):
            return False
        is_word = self._is_word_character
        if is_word(text[tok_start - 1 : tok_start]) or is_word(text[tok_end : tok_end + 1]):
            return False
        if katakana_to_hiragana(surface) in self._INTERJECTION_HOMOGRAPHS:
            return False
        if self._is_spaced_letter(text, tok_start, tok_end):
            return False
        core = surface.rstrip("っッー")
        morae = sum(ch not in self._INTERJECTION_SMALL_KANA for ch in core)
        if core and morae <= 1 and not surface.endswith(("っ", "ッ")):
            kana = katakana_to_hiragana(core)
            following = "".join(ch for ch in text[tok_end:] if is_word(ch))[: len(core)]
            preceding = "".join(ch for ch in text[:tok_start] if is_word(ch))[-len(core) :]
            if kana in (katakana_to_hiragana(following), katakana_to_hiragana(preceding)):
                return False
        if surface not in self._interjection_memo:
            if len(self._interjection_memo) >= _FRONT_CACHE_CAP:
                self._interjection_memo.clear()
            self._interjection_memo[surface] = "int" in self._entry_tags([surface]).get(
                surface, ()
            ) or self._is_listed_interjection_variant(surface)
        return self._interjection_memo[surface]

    #: Spellings the dictionary tags ``int`` for a sense the card would not show: the entry
    #: a learner gets for あい is 愛, for オラ the Spanish greeting. The call and the shout stay out.
    _INTERJECTION_HOMOGRAPHS: frozenset[str] = frozenset({"あい", "おら"})

    @classmethod
    def _is_spaced_letter(cls, text: str, tok_start: int, tok_end: int) -> bool:
        """Whether a one-kana token is a letter of a word written with a space after every letter (い ま さ ら).

        It stands in a run of three or more single kana, one space between each.
        Two are as often two sounds (え あ ごちそうさま).
        """
        if tok_end - tok_start != 1:
            return False

        def lone(at: int) -> bool:
            return (
                0 <= at < len(text)
                and "ぁ" <= text[at] <= "ヺ"
                and not cls._is_word_character(text[max(at - 1, 0) : at])
                and not cls._is_word_character(text[at + 1 : at + 2])
            )

        run = 1
        at = tok_start - 2
        while at >= 0 and text[at + 1].isspace() and lone(at):
            run += 1
            at -= 2
        at = tok_end + 1
        while at < len(text) and text[at - 1].isspace() and lone(at):
            run += 1
            at += 2
        return run >= 3

    #: ッ and the small vowels of a variant spelling, with the plain kana each stands for (あぁ is ああ).
    _INTERJECTION_PLAIN_KANA = str.maketrans("ッぁぃぅぇぉァィゥェォ", "っあいうえおアイウエオ")

    def _is_listed_interjection_variant(self, surface: str) -> bool:
        """Whether ``surface`` is a small-vowel or ッ spelling of a listed interjection, itself a headword.

        あぁ, いやぁ and フフッ are headwords with no tags of their own, spelling
        rows of ああ, いやあ and フフ: the plain spelling carries ``int``, in
        either script and with or without its final っ. The card front stays
        the spelling as written. A variant that is no headword (えッ, うわぁ)
        would need the listed spelling as its front, and stays out.
        """
        plain = surface.translate(self._INTERJECTION_PLAIN_KANA)
        if plain == surface or self._term_lookup is None or surface not in self._memoized_attest([surface]):
            return False
        spellings = {plain, katakana_to_hiragana(plain)}
        spellings |= {spelling.rstrip("っ") for spelling in spellings}
        spellings.discard("")
        tags = self._entry_tags(sorted(spellings))
        return any("int" in tags.get(spelling, ()) for spelling in spellings)

    #: Kana that never make up a mimetic word's doubled half: the long mark, the small kana.
    _MIMETIC_EXCLUDED_KANA: frozenset[str] = frozenset("ーッァィゥェォャュョヮ")
    _MIMETIC_VOWELS: frozenset[str] = frozenset("アイウエオ")

    def _is_attested_mimetic(self, word_token) -> bool:
        """Whether a katakana adverb turned away as a sound effect is a mimetic word the dictionary has.

        The inclusion rule drops every short katakana adverb of one or two
        distinct kana as a sound effect, and with them the doubled mimetic words
        a learner meets all the time (ドキドキ, ギリギリ, ワクワク), which are mined
        when written in hiragana. Only the doubled two-kana shape (ABAB, no long
        mark or small kana: ハァハァ and ゴーゴー stay out) that is a dictionary
        headword as written comes back; フッ, ドン and パッ stay sound effects, and
        a doubled call made of vowels alone (オイオイ) is no mimetic word.
        Without a dictionary nothing changes.
        """
        surface = word_token.surface
        if (
            self._term_lookup is None
            or len(surface) != 4
            or surface[:2] != surface[2:]
            or surface[0] == surface[1]
            or not _is_all_katakana(surface)
            or not self._MIMETIC_EXCLUDED_KANA.isdisjoint(surface)
            or self._MIMETIC_VOWELS.issuperset(surface)
        ):
            return False
        if self._inclusion_rule.rejection(word_token) != REJECT_SOUND_EFFECT:
            return False
        return surface in self._memoized_attest([surface])

    def _is_attested_acronym(self, word_token) -> bool:
        """Whether a noun written in capital Latin letters is a word the dictionary has (ＣＤ, ＯＫ, ＮＧ, ＤＶＤ).

        The script gate turns away every token without kanji or kana, and with
        it the letter words Japanese uses as nouns. Two or more capital letters,
        full-width or not, that are a dictionary headword as written come back;
        a single letter, lower-case English in a line (ｙｏｕ, ｔｈｅ) and letters
        the dictionary does not list stay out. Without a dictionary nothing changes.
        """
        surface = word_token.surface
        if (
            self._term_lookup is None
            or len(surface) < 2
            or not all("Ａ" <= ch <= "Ｚ" or "A" <= ch <= "Z" for ch in surface)
            or getattr(getattr(word_token, "feature", None), "pos1", None) != "名詞"
        ):
            return False
        if self._inclusion_rule.rejection(word_token) != REJECT_SCRIPT:
            return False
        return surface in self._memoized_attest([surface])

    @staticmethod
    def _is_kanji_glue(word_token) -> bool:
        """Whether a kanji token is a piece the tagger cuts out of a name or glues into a verb.

        ``_KANJI_NAME_PIECE_LEMMAS`` by lemma (katakana surfaces stay), ``_KANJI_FUSED_ORTH_BASES`` by orthBase.
        """
        feature = getattr(word_token, "feature", None)
        if getattr(feature, "orthBase", None) in _KANJI_FUSED_ORTH_BASES:
            return True
        return getattr(feature, "lemma", None) in _KANJI_NAME_PIECE_LEMMAS and not _is_all_katakana(word_token.surface)

    def _is_name_read_as_adjective(
        self, word_token, text: str, tok_start: int, tok_end: int, tokens: list, raw_tokens: list
    ) -> bool:
        """Whether an adjective's bare stem is a name the tagger read as one (ハク|様 would card ハクい, 広|ちゃん 広い).

        UniDic reads some names as the stem of an adjective, cut off with no
        ending. Such a stem is a name, at every setting (the card would be the
        adjective, not the name):

        * where a name suffix (さん, くん, 様 and the rest of
          ``_NAME_HONORIFIC_SUFFIXES``) follows it: no adjective takes one.
          先生 and 先輩 are nouns, and a stem before them is a prefix (若先生);
        * where it is the whole of a katakana run that its file calls with an
          honorific or puts on a speaker label (``honorific_runs``,
          ``_with_name_runs``): the tagger reads the same name as the stem in
          other places too (ハクだよ, ハクね). A katakana stem the file never
          calls so is the slang word (ヤバ！).
        """
        feature = getattr(word_token, "feature", None)
        if getattr(feature, "pos1", None) != "形容詞" or not str(getattr(feature, "cForm", "")).startswith("語幹"):
            return False
        if word_token.surface in getattr(tokens, "honorific_runs", ()) and not (
            _continues_katakana_run(text[tok_start - 1 : tok_start])
            or _continues_katakana_run(text[tok_end : tok_end + 1])
        ):
            return True
        return bool(self._name_suffix_after(text, tok_end, raw_tokens))

    def _name_suffix_after(self, text: str, tok_end: int, raw_tokens: list) -> str:
        """The name suffix (``_NAME_HONORIFIC_SUFFIXES``) that starts at ``tok_end`` as a raw token, or ""."""
        if self._NAME_HONORIFIC_RE.match(text, tok_end) is None:
            return ""
        for token, start, _end in self._iter_token_spans(text, raw_tokens):
            if start >= tok_end:
                surface = token.surface if start == tok_end and self._is_name_honorific(token) else ""
                return surface if surface in self._NAME_HONORIFIC_SUFFIXES else ""
        return ""

    #: A verb token that can be a name the tagger misread: kana only.
    _NAME_READ_AS_VERB_RE = re.compile(r"[ぁ-ゖァ-ヺー]+")

    def _is_name_read_as_verb(self, word_token, text: str, tok_start: int, tok_end: int, raw_tokens: list) -> bool:
        """Whether a kana verb right before a name suffix is a name the tagger read as one (あき|ちゃん would card あく).

        UniDic reads many kana names as a verb form, whatever stands before
        them. The card would be the verb, so such a token is turned away at
        every setting, but not where the verb can be real:

        * after the polite prefix the stem is a noun (お|つれ|様, お|のぼり|さん);
        * a verb written with a kanji is the word the line means: a noun made
          from it (裏切り|くん), a dialect negative (済ま|さん), or a contracted
          て form (見|ちゃん|ない for 見てみなさい, 待っ|ちゃん|せ). The few names
          written so stay cards with them (勝っ|ちゃん);
        * 君 is also the pronoun, and 様, さま and 殿 are also nouns, each after a
          relative clause (うかぶ|君, くたばる|様): there only a 連用形 is a name.
          さん, ちゃん and くん follow no finite verb.
        """
        feature = getattr(word_token, "feature", None)
        if (
            getattr(feature, "pos1", None) != "動詞"
            or getattr(word_token, "compound", False) is True
            or self._NAME_READ_AS_VERB_RE.fullmatch(word_token.surface) is None
        ):
            return False
        suffix = self._name_suffix_after(text, tok_end, raw_tokens)
        if not suffix:
            return False
        if suffix not in ("さん", "ちゃん", "くん") and not str(getattr(feature, "cForm", "")).startswith("連用形"):
            return False
        before = next(
            (token for token, _start, end in self._iter_token_spans(text, raw_tokens) if end == tok_start), None
        )
        return getattr(getattr(before, "feature", None), "pos1", None) != "接頭辞"

    def _is_kanji_before_name(self, word_token, text: str, tok_end: int, raw_tokens: list) -> bool:
        """Whether a one-kanji common noun is glued right before a person's name in kanji: its first piece (桶|次郎).

        UniDic cuts a name it does not know into a common noun and a name it
        does, and the noun would be carded. The next raw token must be tagged
        固有名詞-人名 and start where the noun ends. A prefix word stays
        (元|村井, ``_NAME_PREFIX_HEADS``), at every setting.
        """
        surface = word_token.surface
        feature = getattr(word_token, "feature", None)
        if (
            len(surface) != 1
            or self._FILE_NAME_KANJI_RE.match(surface) is None
            or getattr(word_token, "compound", False) is True
            or getattr(feature, "pos1", None) != "名詞"
            or getattr(feature, "pos2", None) != "普通名詞"
            or surface in self._NAME_PREFIX_HEADS
        ):
            return False
        for token, start, _end in self._iter_token_spans(text, raw_tokens):
            if start >= tok_end:
                following = getattr(token, "feature", None)
                # Not before a name in katakana: there the noun is mostly a title, a kin word or a
                # word of its own (王|name, 父|name, 半|ライス). Measured on 3,600 corpus files: about 100
                # real words lost for 17 junk cards, against about 500 name pieces for 35 words here.
                return (
                    start == tok_end
                    and getattr(following, "pos2", None) == "固有名詞"
                    and getattr(following, "pos3", None) == "人名"
                    and not _is_all_katakana(token.surface)
                )
        return False

    @staticmethod
    def _is_name_honorific_tail(word_token, text: str, tok_start: int) -> bool:
        """Whether an honorific compound (``_NAME_HONORIFIC_TAILS``) ends a name: a kanji right before it."""
        return word_token.surface in _NAME_HONORIFIC_TAILS and tok_start > 0 and is_cjk_ideograph(text[tok_start - 1])

    def _is_person_name(self, word_token, text: str, tok_start: int, tok_end: int, raw_tokens: list) -> bool:
        """Whether an included token is a person's name, which is no card (``_mine_person_names``, off by default).

        The tagger's own tag decides: 固有名詞-人名 (佐藤, 美咲, タケシ). It reads
        the context, so 森 is a name in 森さん and a noun in 森の中. Where it calls
        a common dictionary word a name (悪魔が来た, and フン… for the common
        ふん) the word stays, unless a name honorific follows it. So does the
        katakana spelling of an interjection or adjective on the kana word
        list, common or not (ヤダ for やだ). A name on the user's whitelist is
        mined. A refused name is no preference reject: the
        caller records nothing.

        A proper noun of another kind is a person where it is called like one:
        a place or a firm right before a name honorific (奈良ちゃん, 松下君).
        And a span the matcher joined is a person where every token under it
        is a tagged name (``_is_joined_person_name``).

        The switch governs what rests on the tagger's tag. A noun the tagger
        does not call a name is one by the line's own evidence, at every
        setting (``_is_noun_called_by_name``).
        """
        feature = getattr(word_token, "feature", None)
        if getattr(word_token, "compound", False) is True:
            if self._mine_person_names or not self._is_joined_person_name(
                word_token, text, tok_start, tok_end, raw_tokens
            ):
                return False
        elif getattr(feature, "pos2", None) != "固有名詞":
            if not self._is_noun_called_by_name(word_token, text, tok_end, raw_tokens):
                return False
        elif self._mine_person_names:
            return False
        elif getattr(feature, "pos3", None) != "人名":
            if not self._name_honorific_follows(text, tok_end, raw_tokens):
                return False
        else:
            surface = word_token.surface
            kana = katakana_to_hiragana(surface)
            common = self._memoized_term_common([surface, kana])
            if (
                (common and (common.get(surface) or common.get(kana)))
                or (kana != surface and is_interjection_or_adjective(kana))
            ) and not self._name_honorific_follows(text, tok_end, raw_tokens):
                return False
        return not (
            self._force_include is not None
            and self._force_include(self._card_front(word_token, text, tok_start, tok_end, raw_tokens))
        )

    def _is_joined_person_name(self, word_token, text: str, tok_start: int, tok_end: int, raw_tokens: list) -> bool:
        """Whether a joined span is a person's full name: two raw tokens or more, each tagged 固有名詞-人名 (山田|太郎).

        The synthetic token carries no such tag, so the raw tokens under the
        span are read. One piece that is no tagged name keeps the card (神|様),
        and so does a span with no kanji: a katakana word the dictionary lists
        is a word the tagger cut into name-like pieces (ハック|ション).
        """
        surface = word_token.surface
        if self._NAME_PIECE_RE.fullmatch(surface) is None or _is_all_katakana(surface):
            return False
        pieces = [
            getattr(token, "feature", None)
            for token, start, end in self._iter_token_spans(text, raw_tokens)
            if tok_start <= start and end <= tok_end
        ]
        return len(pieces) >= 2 and all(
            getattr(piece, "pos2", None) == "固有名詞" and getattr(piece, "pos3", None) == "人名" for piece in pieces
        )

    #: The suffixes only a person's name takes. さん, 様 and 殿 also follow a role (社長さん, お客様).
    _NAME_ONLY_SUFFIXES: tuple[str, ...] = ("ちゃん", "くん", "君")

    def _is_noun_called_by_name(self, word_token, text: str, tok_end: int, raw_tokens: list) -> bool:
        """Whether a noun that is no common word stands right before ちゃん / くん / 君: somebody's name (瀧くん).

        The tagger calls a name it does not know a plain noun. The raw token
        after it must be the suffix (君 after a word can be the pronoun), and
        the word no numeral. A common dictionary word stays a card, as written
        or in hiragana for a katakana spelling: a pet or a role is called the
        same way (猫ちゃん, 新人くん), and the line alone cannot tell the name 心
        from the word. Without a dictionary that knows common words, nothing is
        refused.
        """
        if not text.startswith(self._NAME_ONLY_SUFFIXES, tok_end):
            return False
        feature = getattr(word_token, "feature", None)
        if getattr(feature, "pos1", None) not in ("名詞", "形状詞") or getattr(feature, "pos2", None) == "数詞":
            return False
        suffix = next(
            (token for token, start, _end in self._iter_token_spans(text, raw_tokens) if start == tok_end), None
        )
        if (
            suffix is None
            or suffix.surface not in self._NAME_ONLY_SUFFIXES
            or getattr(getattr(suffix, "feature", None), "pos1", None) != "接尾辞"
        ):
            return False
        surface = word_token.surface
        kana = katakana_to_hiragana(surface)
        common = self._memoized_term_common([surface, kana])
        return common is not None and not (common.get(surface) or common.get(kana))

    def _name_honorific_follows(self, text: str, tok_end: int, raw_tokens: list) -> bool:
        """Whether the raw token that starts at ``tok_end`` is what a name is called with (``_is_name_honorific``)."""
        for token, start, _end in self._iter_token_spans(text, raw_tokens):
            if start >= tok_end:
                return start == tok_end and self._is_name_honorific(token)
        return False

    @staticmethod
    def _used_as_auxiliary(word_token, tokens: list) -> bool:
        """Whether an auxiliary-capable kana word is grammar here, by the tokens around it.

        After a verb, an adjective, an auxiliary or a conjunctive particle
        (``_AUX_AFTER_POS1``), or after て/で + も/は (食べてもいい, 学生ではない).
        At the line start, or after a case particle, a noun or an adverb, it is
        the line's own word (猫がいる, 問題ない, もういい). A cry the tagger reads
        as the word (``_AUX_CRIES``) is no word either, when it stands alone
        between pauses (やった！, いてっ！) and not after a word (上で やった).
        After a subtitle space the word opens a phrase of its own
        (``_is_predicate_after_space``).
        And なる after an honorific stem + に is that stem's honorific
        (お尋ねになる, ``_is_honorific_stem``). くださる is the honorific
        wherever it stands: only the て-auxiliary switch mines it
        (``_is_te_auxiliary_card``), and then this test is not asked.
        """
        idx = next((i for i, tok in enumerate(tokens) if tok is word_token), None)
        if idx is None:
            return False
        if getattr(word_token.feature, "orthBase", None) == "くださる":
            return True
        prev = getattr(tokens[idx - 1], "feature", None) if idx else None
        pos1 = getattr(prev, "pos1", None)
        if pos1 in _AUX_AFTER_POS1 or (pos1 == "助詞" and getattr(prev, "pos2", None) == "接続助詞"):
            return not (
                SubtitleParserService._is_own_predicate(word_token, tokens, idx)
                or SubtitleParserService._is_predicate_after_space(word_token, tokens, idx)
            )
        if idx >= 2 and tokens[idx - 1].surface in ("も", "は") and tokens[idx - 2].surface in ("て", "で"):
            return True
        if (
            getattr(tokens[idx - 1], "compound", False)
            and tokens[idx - 1].surface.endswith(_TE_JOIN_ENDINGS)
            and getattr(word_token.feature, "orthBase", None) in _AUX_AFTER_TE_JOIN
        ):
            return True
        if (
            idx >= 2
            and getattr(word_token.feature, "orthBase", None) == "なる"
            and tokens[idx - 1].surface == "に"
            and SubtitleParserService._is_honorific_stem(tokens, idx - 2)
        ):
            return True
        if pos1 not in (None, *_AUX_CRY_AFTER_POS1):
            return False
        for cry in _AUX_CRIES:
            end = idx + len(cry)
            if tuple(tok.surface for tok in tokens[idx:end]) == cry and (
                end == len(tokens) or getattr(tokens[end].feature, "pos1", None) == "補助記号"
            ):
                return True
        return False

    @staticmethod
    def _is_own_predicate(word_token, tokens: list, idx: int) -> bool:
        """Whether an auxiliary-capable word right after a verb, adjective, auxiliary or conjunctive particle is the line's own predicate.

        ``_used_as_auxiliary`` takes every word in that place for grammar. One
        frame each where it is the predicate, a card of its own:

        - なる after an adjective's く form (暗くなる) and after the auxiliary に
          of an adjectival noun (夢中になる), but not after an honorific stem +
          に (お尋ねになる). So it is after a verb's negative or たい in く form
          (行かなくなる, 帰りたくなった): the listed なくなる 'to be lost' is the
          adjective ない + なる, which the matcher joins. Two longer entries
          nothing joins stay out, as なる would be a piece of them: よく + なる
          (良くなる in kana) and そう + に + なる (そうになる).
        - する after お / ご + a verb's continuative, the humble form
          (お持ちします, and お待たせしました over the causative せ). Not before
          たい: し + たい takes the front したい, which the dictionary has only
          as the reading of other words (死体).
        - いい after a particle that closes a clause of its own (寒いけどいい,
          休むからいい, 安いしいい). After て, で, ば, と and ても it is the
          grammar frame (食べていい) and stays out, and so it does after が:
          見るがいい is the pattern がいい, not a clause and its predicate.
          Before から it opens the listed いいから (いいから いいから こっちに来て).
        - ない after the auxiliary に (降りそうにない).
        - いる after the copula's で (学生のままでいたい, 友達でいよう): 'to stay',
          where the で of a verb's て-form is a particle (読んでいる).
        - する and やる after an adjective's く form (早くしろ, 楽しくやろう) and
          after the copula's に (きれいにする, 元気にやってる): the adverbial
          says how, the verb is what the line says. Not after よく, and not
          after an honorific stem + に. Not after なく: なく|し|た is 無くす
          'to lose'. Nor a す before ん + だ: 無事に|す|ん|だ is 済んだ as often
          as するんだ. After a noun or adverb that takes する (何とかする,
          ちゃんとしろ) nothing changes: ``_is_not_main_verb``. A verb that
          is a piece of an entry listed with its adverbial is turned away
          next (``_is_piece_of_adverbial_entry``).
        """
        base = getattr(word_token.feature, "orthBase", None)
        prev = tokens[idx - 1]
        pos1 = getattr(getattr(prev, "feature", None), "pos1", None)
        if base in ("する", "やる"):
            if word_token.surface == "す" and [tok.surface for tok in tokens[idx + 1 : idx + 3]] == ["ん", "だ"]:
                return False
            if pos1 == "形容詞":
                return (
                    bool(prev.surface.endswith("く"))
                    and prev.surface != "よく"
                    and getattr(prev.feature, "lemma", None) != "無い"
                )
            if pos1 == "助動詞" and prev.surface == "に":
                return not (idx >= 2 and SubtitleParserService._is_honorific_stem(tokens, idx - 2))
        if base == "なる":
            if pos1 == "形容詞":
                return bool(prev.surface.endswith("く")) and prev.surface != "よく"
            if pos1 == "助動詞" and prev.surface == "に":
                return not (
                    idx >= 2
                    and (tokens[idx - 2].surface == "そう" or SubtitleParserService._is_honorific_stem(tokens, idx - 2))
                )
            if pos1 == "助動詞" and prev.surface in ("なく", "たく"):
                return True
        if base == "いる":
            return pos1 == "助動詞" and prev.surface == "で"
        if base == "する":
            stem = idx - 2 if pos1 == "助動詞" and prev.surface in ("せ", "させ") else idx - 1
            if stem < 1 or getattr(getattr(tokens[stem], "feature", None), "pos1", None) != "動詞":
                return False
            following = tokens[idx + 1] if idx + 1 < len(tokens) else None
            if getattr(getattr(following, "feature", None), "lemma", None) == "たい":
                return False
            head = tokens[stem - 1]
            return head.surface in ("お", "ご") and getattr(getattr(head, "feature", None), "pos1", None) == "接頭辞"
        if base in ("いい", "良い", "よい") and pos1 == "助詞":
            if idx + 1 < len(tokens) and tokens[idx + 1].surface == "から":
                return False
            return prev.surface in ("から", "けど", "けれど", "けれども", "し", "ので", "のに")
        if base in ("ない", "無い"):
            return pos1 == "助動詞" and prev.surface == "に"
        return False

    @staticmethod
    def _is_predicate_after_space(word_token, tokens: list, idx: int) -> bool:
        """Whether an auxiliary-capable word that opens a phrase after a subtitle space is the line's own predicate.

        A space in a subtitle is a pause or a row break, and what follows it
        opens a phrase of its own (半額なら いいよ, 練習すれば できる, 見習って
        できる範囲で). ``_used_as_auxiliary`` reads the word before the space
        as if nothing stood between. Across the space the word stays grammar
        only in a frame that is one unit however it is spaced:

        - after a verb's て-form (て, で, って and the contracted ちゃ / じゃ):
          every auxiliary-capable word but できる (磨いて もらいたい, 聞いて
          ないよ);
        - ない after the copula's じゃ / で and after a く form: the negative
          (学生じゃ ない, 寒く ない, 行きたく ない);
        - いらっしゃる after the copula's で, the honorific copula (先生で
          いらっしゃいます);
        - いい / よい before から: it opens the listed いいから; and なく before
          なる, the listed なくなる 'to be lost' (本当だ なくなってる);
        - a cry (``_AUX_CRIES``: 勝った やった！).

        ある, くる, おる and なる keep the old test. After a pause the tagger
        gives their short forms to other words as readily as to the verb: あれ
        and ある to the pronoun and the pre-noun 或る, あら to the cry, き and
        こ to a cut-off word, おら to the shout, な|なる to a stammered なるほど.
        So does an いる that is a cry of pain being stammered
        (``_is_stammered_cry``).
        """
        if not getattr(word_token, "white_space", ""):
            return False
        base = getattr(word_token.feature, "orthBase", None)
        if base in ("ある", "くる", "おる", "なる"):
            return False
        if base == "いる" and SubtitleParserService._is_stammered_cry(tokens, idx):
            return False
        for cry in _AUX_CRIES:
            end = idx + len(cry)
            if tuple(tok.surface for tok in tokens[idx:end]) == cry and (
                end == len(tokens) or getattr(tokens[end].feature, "pos1", None) == "補助記号"
            ):
                return False
        prev = tokens[idx - 1]
        pos1 = getattr(getattr(prev, "feature", None), "pos1", None)
        if pos1 == "助詞" and prev.surface in ("て", "で", "って", "ちゃ", "じゃ"):
            return base == "できる"
        if base == "いらっしゃる" and prev.surface == "で":
            return False
        if base in ("ない", "無い"):
            if word_token.surface == "なく" and idx + 1 < len(tokens) and tokens[idx + 1].surface.startswith("な"):
                return getattr(tokens[idx + 1].feature, "orthBase", None) != "なる"
            return not ((pos1 == "助動詞" and prev.surface in ("じゃ", "で")) or prev.surface.endswith("く"))
        return not (base in ("いい", "よい") and idx + 1 < len(tokens) and tokens[idx + 1].surface == "から")

    @staticmethod
    def _is_stammered_cry(tokens: list, idx: int) -> bool:
        """Whether a kana いる after a subtitle space is 痛い being stammered (荷物が重い いっ いたたたた 腰が).

        The tagger reads the い of the cry as the verb. Two shapes give it
        away: the phrase before the space opens on the same い (いっ, いてっ),
        or the い goes on in a run of its own た / て that no inflection makes
        (い|た|たたた, い|て|て|て).
        """
        start = idx - 1
        while (
            start > 0
            and not getattr(tokens[start], "white_space", "")
            and getattr(getattr(tokens[start - 1], "feature", None), "pos1", None) != "補助記号"
        ):
            start -= 1
        if tokens[start].surface.rstrip("っッ") == tokens[idx].surface:
            return True
        tail = tokens[idx + 1 : idx + 3]
        return (
            len(tail) == 2
            and tail[0].surface in ("た", "て")
            and not getattr(tail[1], "white_space", "")
            and set(tail[1].surface) <= {tail[0].surface, "っ", "ー"}
        )

    def _is_piece_of_adverbial_entry(self, word_token, tokens: list) -> bool:
        """Whether する or やる after an adverbial is a piece of an entry the dictionary lists with that adverbial.

        うまく|やる is 上手くやる, 若く|し|て the adverb 若くして and
        ばか|に|する 馬鹿にする. The matcher joins such an entry where the line
        writes its kanji; in kana nothing joins it, and the verb alone would
        be a piece of it. Asked of the dictionary, as a term or a reading: the
        adverbial as it stands with the verb's dictionary form, and with the
        verb and its て.
        """
        base = getattr(word_token.feature, "orthBase", None)
        if base not in ("する", "やる"):
            return False
        idx = next((i for i, tok in enumerate(tokens) if tok is word_token), None)
        if not idx:
            return False
        prev = tokens[idx - 1]
        pos1 = getattr(getattr(prev, "feature", None), "pos1", None)
        if pos1 == "形容詞" and prev.surface.endswith("く"):
            head = prev.surface
        elif pos1 == "助動詞" and prev.surface == "に" and idx >= 2:
            head = tokens[idx - 2].surface + "に"
        else:
            return False
        windows = [head + base]
        if idx + 1 < len(tokens) and tokens[idx + 1].surface == "て":
            windows.append(head + word_token.surface + "て")
        return bool(self._kana_windows_attested(windows))

    def _is_not_main_verb(self, word_token, tokens: list) -> bool:
        """Whether kana する is not the line's own verb where it stands (宿題をする is; 勉強する is not).

        The humble verbs take the same test: いたす in full, as it stands where
        する does (失礼いたします); おる, いただく and まいる only the particle
        and the suffix or prefix part, and おる and いたす only in their own
        forms (``_ORU_FORMS``, ``_ITASU_FORMS``). おる and いただく after a
        joined word that ends in て are that て's auxiliary (どうして|おられる,
        について|おります), and いたし before かた is the noun 致し方.

        ``_used_as_auxiliary`` has already refused it after a verb, an adjective,
        an auxiliary or a て. Left are the places where it is another word's
        verb or a piece of grammar:

        - after a quoting, listing or choosing particle (``_SURU_AFTER_PARTICLES``),
          and after に when て + は / も follows (彼にしては, 子供にしても);
        - after a noun or adverb that takes する: the tagger's サ変可能, a number,
          a dictionary entry tagged ``vs`` (びっくりした), and a noun with no entry
          at all, which is more often a name or a piece than an object;
        - after a suffix, a prefix or an adjectival-noun stem;
        - after a kana the tagger calls a symbol: 臭ぇ is cut 臭|ぇ, and the し
          after it is the particle, not する.

        And three forms are the verb only in their own frame, as the tagger
        gives them to stray kana too: さ glued to its れる / せる (あのさ is the
        particle), a bare し with a case, topic or adverbial particle before it
        or an auxiliary, a particle or なさい after it (よぉし 行くぞ, a garbled しかし),
        and the forms of ``_SURU_PIECE_FORMS`` right after such a particle.
        """
        base = getattr(word_token.feature, "orthBase", None)
        if base not in ("する", "おる", "いたす", "いただく", "まいる"):
            return False
        if base == "おる" and (word_token.surface.startswith("おりゃ") or word_token.surface[:2] not in _ORU_FORMS):
            return True
        if base == "いたす" and word_token.surface[:3] not in _ITASU_FORMS:
            return True
        idx = next((i for i, tok in enumerate(tokens) if tok is word_token), None)
        if idx is None:
            return False
        prev = tokens[idx - 1] if idx else None
        after = tokens[idx + 1] if idx + 1 < len(tokens) else None
        feature = getattr(prev, "feature", None)
        pos1 = getattr(feature, "pos1", None)
        surface = word_token.surface
        framed = pos1 == "助詞" and getattr(feature, "pos2", None) in _SURU_FRAME_PARTICLES
        glued = after is not None and not getattr(after, "white_space", "") and after.surface.startswith(("れ", "せ"))
        after_pos1 = getattr(getattr(after, "feature", None), "pos1", None)
        polite = after is not None and after_pos1 == "動詞" and after.surface.startswith("なさ")
        if base == "する" and (
            (surface == "さ" and not glued)
            or (surface in _SURU_PIECE_FORMS and not framed)
            or (surface == "し" and not framed and after_pos1 not in ("助詞", "助動詞") and not polite)
        ):
            return True
        if base == "いたす" and after is not None and after.surface.startswith(("かた", "方")):
            return True
        if prev is None:
            return False
        if base in ("おる", "いただく") and getattr(prev, "compound", False) and prev.surface.endswith(("て", "で")):
            return True
        if pos1 == "助詞":
            if prev.surface in _SURU_AFTER_PARTICLES:
                return True
            after = [tok.surface for tok in tokens[idx + 1 : idx + 3]]
            return (
                base == "する"
                and prev.surface == "に"
                and len(after) == 2
                and after[0] == "て"
                and after[1] in ("は", "も")
            )
        if base not in ("する", "いたす"):
            return pos1 in ("接尾辞", "接頭辞")
        if pos1 in ("接尾辞", "接頭辞", "形状詞"):
            return True
        if pos1 == "補助記号":
            return _is_kana_candidate(prev.surface)
        return self._takes_suru_before(prev)

    def _takes_suru(self, front: str) -> bool | None:
        """Whether the dictionary tags ``front`` as a する word (``vs``); None when it has no entry."""
        if front not in self._takes_suru_memo:
            if len(self._takes_suru_memo) >= _FRONT_CACHE_CAP:
                self._takes_suru_memo.clear()
            tags = self._entry_tags([front]).get(front)
            self._takes_suru_memo[front] = any(tag.startswith("vs") for tag in tags) if tags else None
        return self._takes_suru_memo[front]

    def _takes_suru_before(self, prev: Any, *, potential: bool = False) -> bool:
        """Whether the noun or adverb ``prev`` takes a する after it (the tagger's サ変可能, a number, a ``vs`` entry, no entry).

        ``potential`` asks it for a できる, which is also a verb of its own ('to
        be ready', 'to get'): only サ変可能 or a ``vs`` entry counts then. A noun
        in kana often has no entry under that spelling (ともだち is a reading of
        友達), and a number takes both verbs.
        """
        feature = getattr(prev, "feature", None)
        if getattr(feature, "pos1", None) not in ("名詞", "副詞"):
            return False
        if getattr(feature, "pos3", None) == "サ変可能":
            return True
        if getattr(feature, "pos2", None) == "数詞":
            return not potential
        fronts = [prev.surface]
        if not getattr(prev, "compound", False):
            fronts.insert(0, getattr(feature, "orthBase", None) or prev.surface)
        takes = self._takes_suru(fronts[0])
        if takes is None and fronts[-1] != fronts[0]:
            takes = self._takes_suru(fronts[-1])
        return takes is True if potential else takes is not False

    @staticmethod
    def _aux_class_word_is_out_of_place(word_token, tokens: list, text: str, tok_end: int) -> bool:
        """Whether an auxiliary-capable kana verb of the class (あげる, かける, つく) is no word of its own here.

        ``_used_as_auxiliary`` has refused it after a verb, an adjective, an
        auxiliary or a て. Left are a 撥音便 stem that nothing continues, as a
        cut 促音便 stem; a bare 連用形 at the line end or before a shout, which
        is another verb's imperative (ウソつけ！ is つく, read as つける); any
        such verb right after an adjectival noun; and すぎる glued to the word
        before it (静か|すぎる, バカ|すぎる, 突然|すぎて), that word's tail as
        it is after a verb. And いらっしゃい that no ます continues, or only
        a bare まし, is the greeting 'welcome' (いらっしゃい, いらっしゃいまし),
        an entry of its own, not いらっしゃる.
        """
        feature = word_token.feature
        c_form = getattr(feature, "cForm", None) or ""
        following = text[tok_end : tok_end + 1]
        if word_token.surface == "いらっしゃい":
            tail = text[tok_end : tok_end + 3]
            if not tail.startswith("ま") or (tail.startswith("まし") and tail[2:] not in ("た", "て")):
                return True
        if c_form.startswith("連用形-撥音便") and following not in ("だ", "で", "じ"):
            return True
        if c_form.startswith("連用形") and following in ("", "！", "!"):
            return True
        idx = next((i for i, tok in enumerate(tokens) if tok is word_token), None)
        if not idx:
            return False
        before = getattr(getattr(tokens[idx - 1], "feature", None), "pos1", None)
        if before == "形状詞":
            return True
        return (
            getattr(feature, "orthBase", None) == "すぎる"
            and before in ("名詞", "代名詞", "副詞", "接尾辞")
            and not getattr(word_token, "white_space", "")
        )

    def _aux_class_word_is_piece(self, word_token, tokens: list) -> bool:
        """Whether a kana verb of the auxiliary-capable class is a piece of a dictionary word made with the content word beside it.

        The window check joins functional neighbours only, so two shapes never
        meet it:

        - a bare 連用形 glued to the noun or verb after it, where the two are
          one word: つけ|もの is 漬物, つけ|こん|で is 付け込む;
        - the verb after a noun and を or に, where the noun, the particle and
          the godan verb this one is the potential of are one expression:
          職に|つけ|ない is 職に就く 'cannot find work', うそを|つけ the
          imperative of 嘘をつく, both read as つける. Not after が: there the
          verb is the transitive one made potential or passive
          (決着が|つけ|られる is つける, though 決着がつく is an entry).
        """
        idx = next((i for i, tok in enumerate(tokens) if tok is word_token), None)
        if idx is None:
            return False

        def tag(tok, field: str) -> str:
            return str(getattr(getattr(tok, "feature", None), field, None) or "")

        windows: list[str] = []
        after = tokens[idx + 1] if idx + 1 < len(tokens) else None
        if (
            after is not None
            and tag(word_token, "cForm").startswith("連用形")
            and tag(after, "pos1") in ("名詞", "動詞")
            and not getattr(after, "white_space", "")
        ):
            windows.append(word_token.surface + (extract_orth_base(after) or after.surface))
        form = tag(word_token, "orthBase")
        if (
            idx >= 2
            and len(form) >= 3
            and form.endswith("る")
            and form[-2] in _POTENTIAL_E_TO_U
            and tokens[idx - 1].surface in ("を", "に")
            and tag(tokens[idx - 1], "pos2") == "格助詞"
            and tag(tokens[idx - 2], "pos1") == "名詞"
        ):
            noun = katakana_to_hiragana(extract_reading(tokens[idx - 2]) or "")
            if noun:
                windows.append(noun + tokens[idx - 1].surface + form[:-2] + _POTENTIAL_E_TO_U[form[-2]])
        return bool(windows) and bool(self._kana_windows_attested(windows))

    @staticmethod
    def _is_good_after_conditional(word_token, tokens: list) -> bool:
        """Whether いい / よい follows a conditional as the line's own predicate (読めばいい, 聞いたらいい, すりゃいい).

        After ば, たら or a contracted conditional (すりゃ, 行きゃ, なきゃ) the
        adjective is what the line says: 'it would be good if'. The window check
        is skipped with the auxiliary one, as ばいい and たらいい are dictionary
        expressions that would take it.
        """
        if getattr(word_token.feature, "orthBase", None) not in ("いい", "よい"):
            return False
        idx = next((i for i, tok in enumerate(tokens) if tok is word_token), None)
        if not idx:
            return False
        prev = tokens[idx - 1]
        if prev.surface == "ば" and getattr(prev.feature, "pos2", None) == "接続助詞":
            return True
        if prev.surface in ("たら", "だら") and getattr(prev.feature, "pos1", None) == "助動詞":
            return True
        c_form = getattr(prev.feature, "cForm", None)
        return isinstance(c_form, str) and c_form.startswith("仮定形-融合")

    #: The words after a て-form that a verb's chain stops before, each with a dictionary entry of its own.
    _TE_AUXILIARY_CARDS: frozenset[str] = frozenset({"やる", "いただく", "くださる", "いい", "よい"})

    def _is_te_auxiliary_card(self, word_token, tokens: list) -> bool:
        """Whether the て-auxiliary switch mines this word (``_mine_te_auxiliaries``, on by default).

        A verb's chain takes in the auxiliaries that only shade it (ている,
        てしまう, ておく, てみる, てくる, てくれる, てもらう, てあげる, てほしい):
        those are no cards, whatever the switch says. The chain stops before
        やる, いただく and くださる (混ぜて|やれ, 見て|いただく, 教えて|くださった)
        and before いい / よい after て, ても and でも (少なくて|いい,
        渡っても|いい, どこでも|いい). Each is a word with an entry of its
        own that some learners want as a card and others call grammar, so the
        switch decides. With it on the word is mined right after a て-form,
        and いい / よい also after ても / でも; the auxiliary test and the
        window test are skipped with it, as after a conditional (てもいい is a
        listed expression that would take the word).
        """
        if not self._mine_te_auxiliaries:
            return False
        base = getattr(word_token.feature, "orthBase", None)
        if base not in self._TE_AUXILIARY_CARDS:
            return False
        idx = next((i for i, tok in enumerate(tokens) if tok is word_token), None)
        if not idx:
            return False
        prev = tokens[idx - 1]
        if base in ("いい", "よい") and idx >= 2 and prev.surface == "も":
            return tokens[idx - 2].surface in ("て", "で")
        feature = getattr(prev, "feature", None)
        return (
            prev.surface in ("て", "で")
            and getattr(feature, "pos1", None) == "助詞"
            and getattr(feature, "pos2", None) == "接続助詞"
        )

    @staticmethod
    def _listed_word_is_out_of_place(word_token, tokens: list) -> bool:
        """Whether a kana word mined by name is no word where it stands.

        ちょうだい after a verb's て (``_is_request_after_te``); よろしゅう before
        ございます, the adjective よろしい in its う form, where よろしゅう頼む is
        the adverb; and おら anywhere but before a case or topic particle or a
        plural (おらは, おらの, おらたち): bare, or before よ, it is the shout
        (立てよ、おら！ おらよ). ちと glued to the word before it is cut from that
        word (俺っ|ちと, 俺ん|ちと); the adverb follows a space, a line start or a
        particle. とき glued to a verb's 連用形 is the contracted ておき
        (待っ|とき, やめ|とき); the noun follows a 連体形 (待つとき, 決めたとき).
        うぬ is held to おら's rule: the pronoun takes a particle or a plural
        (うぬは, うぬの, うぬら); bare, or in うぬぬ, it is a growl.
        """
        surface = word_token.surface
        if surface == "ちょうだい":
            return SubtitleParserService._is_request_after_te(word_token, tokens)
        if surface == "なん":
            return SubtitleParserService._nan_is_cut_from_a_verb(word_token, tokens)
        if surface not in ("おら", "よろしゅう", "ちと", "とき", "うぬ"):
            return False
        idx = next((i for i, tok in enumerate(tokens) if tok is word_token), None)
        if idx is None:
            return False
        if surface == "とき":
            stem = getattr(tokens[idx - 1], "feature", None) if idx else None
            return (
                getattr(stem, "pos1", None) == "動詞"
                and str(getattr(stem, "cForm", "")).startswith("連用形")
                and not getattr(word_token, "white_space", "")
            )
        if surface == "ちと":
            if not idx:
                return False
            prev = tokens[idx - 1]
            before = getattr(prev.feature, "pos1", None)
            # A stray kana the tagger calls a symbol (俺|っ|ちと) is no pause.
            pause = before == "助詞" or (before == "補助記号" and not _is_kana_candidate(prev.surface))
            return not pause and not getattr(word_token, "white_space", "")
        after = tokens[idx + 1].feature if idx + 1 < len(tokens) else None
        if surface == "よろしゅう":
            return getattr(after, "lemma", None) == "御座る"
        pos1 = getattr(after, "pos1", None)
        return not (
            pos1 == "接尾辞" or (pos1 == "助詞" and getattr(after, "pos2", None) in ("格助詞", "係助詞", "副助詞"))
        )

    @staticmethod
    def _nan_is_cut_from_a_verb(word_token, tokens: list) -> bool:
        """Whether a kana なん is a piece of a contracted verb, not the word 何.

        迷惑になんなよ is になるな and 気になんない is にならない; the Kansai かなんわ is
        かなわんわ. The tagger cuts なん out of each as the pronoun. 私になんの用 and
        これかなんの話 keep the word. So is the なん of a longer word the tagger
        shreds: なん|や|かん|や, なん|ちっ|て (なんちゃって said short).
        """
        idx = next((i for i, tok in enumerate(tokens) if tok is word_token), None)
        if idx is None:
            return False
        after = tokens[idx + 1] if idx + 1 < len(tokens) else None
        if after is not None and (
            (after.surface == "や" and idx + 2 < len(tokens) and tokens[idx + 2].surface == "かん")
            or (after.surface in ("ちっ", "ちゃっ") and getattr(after.feature, "pos1", None) == "助動詞")
        ):
            return True
        if not idx:
            return False
        before = tokens[idx - 1].surface
        if before == "か":
            pos = getattr(after, "feature", None)
            return after is None or getattr(pos, "pos2", None) == "終助詞" or getattr(pos, "pos1", None) == "補助記号"
        return (
            before in ("に", "く") and after is not None and after.surface in ("な", "ない", "ねえ", "なく", "なかっ")
        )

    @staticmethod
    def _is_request_after_te(word_token, tokens: list) -> bool:
        """Whether ちょうだい is the request after a verb's て (待ってちょうだい), not the noun (お茶をちょうだい).

        After て it stands where ください does: grammar, as ごらん always is
        (見てごらん), which is why that one is no list row at all. Elsewhere it
        is the line's own word, 'give me'.
        """
        if word_token.surface != "ちょうだい":
            return False
        idx = next((i for i, tok in enumerate(tokens) if tok is word_token), None)
        if not idx:
            return False
        before = idx - 1
        while before and not tokens[before].surface.strip("…‥・"):  # 行かせて… ちょうだい
            before -= 1
        prev = tokens[before]
        if getattr(prev.feature, "pos1", None) not in ("助詞", "助動詞"):
            return False
        # って and てって are the same て said fast (持ってってちょうだい).
        return prev.surface.endswith("て") or (
            prev.surface == "で" and getattr(prev.feature, "pos2", None) == "接続助詞"
        )

    #: The kana a verb's 連用形 ends in (尋ね, 帰り, 休み, 越し, 考え).
    _RENYOU_ENDINGS: frozenset[str] = frozenset("いきぎしちにびみりえけげせてねべめれ")
    #: Nouns of that shape whose なる is the line's own 'become' (お金持ちになりたい).
    _HONORIFIC_STEM_NOUNS: frozenset[str] = frozenset({"金持ち", "気に入り", "開き", "祭り", "知り合い", "年寄り"})

    @staticmethod
    def _is_honorific_stem(tokens: list, idx: int) -> bool:
        """Whether ``tokens[idx]`` is the stem of an honorific お〜になる (お尋ね, お帰り, お|読み).

        There なる is grammar, the honorific of the stem's verb (お尋ねになる is
        尋ねる), not the line's own 'become'. The stem is a verb's 連用形 written
        with a kanji and its okurigana after the prefix お or ご, either joined
        with it by the prefix merge (お尋ね) or still its own token (お|読み). A
        noun without okurigana keeps its なる (お金になる, 医者になる), and so do
        the nouns made from a verb that ``_HONORIFIC_STEM_NOUNS`` names.
        """
        surface = tokens[idx].surface
        if len(surface) > 2 and surface[0] in "おご御":
            stem = surface[1:]
        elif (
            idx
            and tokens[idx - 1].surface in ("お", "ご", "御")
            and getattr(tokens[idx - 1].feature, "pos1", None) == "接頭辞"
        ):
            stem = surface
        else:
            return False
        if stem in SubtitleParserService._HONORIFIC_STEM_NOUNS:
            return False
        return len(stem) >= 2 and is_cjk_ideograph(stem[0]) and stem[-1] in SubtitleParserService._RENYOU_ENDINGS

    @staticmethod
    def _is_cut_sokuon_stem(word_token, text: str, tok_end: int) -> bool:
        """Whether a recovered kana verb is a 促音便 stem nothing continues (まっ, もっ before a space)."""
        cform = getattr(getattr(word_token, "feature", None), "cForm", None)
        if not isinstance(cform, str) or not cform.startswith("連用形-促音便"):
            return False
        return tok_end >= len(text) or text[tok_end] not in _SOKUON_CONTINUATIONS

    def _is_kana_glue(self, word_token, text: str, tok_start: int, tok_end: int) -> bool:
        """Whether a recovered kana verb or adjective is a cry, a dialect word or a piece of another word here.

        One form of the word (``_KANA_FUSED_FORMS``), or a lemma whose real
        verb the line shows by what comes before it (``_KANA_FUSED_UNLESS_AFTER``).
        Three more by the text around the token: わい is 沸く only before
        た/て/ち (わいてきた) and else the Kansai 'I' or a sentence ending;
        出でる is お|いで and 騒|いでる except a clause-opening いでよ ('come
        forth'); 愛でる right after お is おめでと; 駆る is a piece of 見っかった,
        行けんかろ or 机の上から except right after に (不安にかられた).
        """
        surface = word_token.surface
        lemma = self._extract_lemma(word_token)
        if (surface, lemma) in _KANA_FUSED_FORMS:
            return True
        before = text[:tok_start]
        if lemma == "沸く":
            return surface == "わい" and text[tok_end : tok_end + 1] not in ("た", "て", "ち")
        if lemma == "出でる":
            return surface != "いでよ" or before[-1:].isalnum()
        if lemma == "愛でる":
            return before.endswith("お")
        if lemma == "駆る":
            return not before.endswith("に")
        marks = _KANA_FUSED_UNLESS_AFTER.get(lemma)
        return marks is not None and not any(mark in before for mark in marks)

    def _rescue_eligible(self, word_token) -> bool:
        """Whether any whitelist entry could rescue this token: ``_whitelist_rescues``' token-only checks.

        A tag the profile rescues (its content-class allowlist), minus the kana
        auxiliary-capable forms recovery also refuses. The not-mined report keys
        on it: a token no whitelist can reach is a function word, number or affix.
        """
        if not self._inclusion_rule.rescuable(word_token):
            return False
        return not (
            _is_kana_candidate(word_token.surface)
            and getattr(word_token.feature, "pos2", None) in _KANA_RECOVER_REJECT_POS2
        )

    def _note_parse_reject(self, rejects: dict[str, NotMinedReason], word_token, rejection: str) -> None:
        """Record why a token every inclusion path turned away was not mined; first reason per front wins.

        Only what a whitelist entry could rescue: ``_rescue_eligible`` plus the
        front's own script check (``_whitelist_rescues`` refuses a front outside
        the mining language's script, so an all-Latin ``OK`` in Japanese, or an
        English name in Korean subtitles, is never listed).
        """
        reason = _PARSE_NOT_MINED.get(rejection)
        if reason is None or not self._rescue_eligible(word_token):
            return
        front = self._rejected_front(word_token)
        if front and self._rescue_script(front):
            rejects.setdefault(front, reason)

    def _whitelist_rescues(
        self, word_token, text: str, tok_start: int, tok_end: int, tokens: list, raw_tokens: list
    ) -> bool:
        """Whether the run's whitelist rescues a token every inclusion path rejected (R1).

        Cheap checks first: no whitelist and no commonness probe, a tag the
        profile never rescues, or a kana surface in the recovery's aux reject
        (いる/ある in ている) (``_rescue_eligible``). Then the card front,
        resolved exactly as emission resolves it, must be on the list or be a
        common place name (``_common_place_name``). The lexicalized-window probe
        (I/O) runs last, for rescued tokens only.
        """
        if (self._force_include is None and self._term_common_lookup is None) or not self._rescue_eligible(word_token):
            return False
        kana = _is_kana_candidate(word_token.surface)
        mined = self._card_front(word_token, text, tok_start, tok_end, raw_tokens)
        if not self._rescue_script(mined):
            return False
        if not (self._force_include is not None and self._force_include(mined)) and not self._common_place_name(
            word_token, mined
        ):
            return False
        return not (kana and self._rejected_by_lexicalized_window(word_token, tokens))

    def _common_place_name(self, word_token, front: str) -> bool:
        """Whether a 固有名詞 place token is also an everyday dictionary word (日本, 北海道, パリ).

        The place name is a word the learner needs, as a person's name is not:
        only pos3 地名, and only a front a commonness-aware dictionary marks
        common, which JMdict does for its own place entries and never for a
        JMnedict-only name (秋葉原).
        """
        feature = getattr(word_token, "feature", None)
        if getattr(feature, "pos2", None) != "固有名詞" or getattr(feature, "pos3", None) != "地名":
            return False
        common = self._memoized_term_common([front])
        return bool(common and common.get(front))

    def _ellipsis_reject(self, word_token, text: str, tok_start: int, tok_end: int) -> bool:
        """The U8 guard, or ``False`` outright for a parser that closed the seam.

        One place, so the two ``_mine_token`` branches can never disagree about
        whether the guard runs. ``_is_ellipsis_truncation_fragment`` itself stays
        the unconditional rule the ja tests call directly.
        """
        if not self._ellipsis_fragment_guard:
            return False
        return self._is_ellipsis_truncation_fragment(word_token, text, tok_start, tok_end)

    def _rejected_by_lexicalized_window(
        self, word_token, tokens: list, *, from_left: bool = False, listed_spelling: bool = False
    ) -> bool:
        """Whether a recovered kana fragment sits inside an attested lexicalized expression.

        ``listed_spelling`` narrows the windows for a listed kana spelling of a
        kanji-written word (``_listed_spelling_windows``).

        ``from_left`` is the check for an auxiliary-capable word. Only the windows
        that open before it count: joined with its own inflection it is often
        another word's reading (い|た is 板, き|た is 北), while しか|ない is the
        expression. And only a window a dictionary spells that way counts: one that
        is just the reading of a word written otherwise is a homophone across the
        word boundary (猫が|いる reads ガイル, ここに|い|た reads 兄, それが|いい 害意).

        Runs ONLY on a kana-recovery acceptance (see ``_mine_token``). Locates the
        candidate in ``tokens`` by identity — it is an element of that list (yielded
        from ``iter_token_spans`` over it) — then joins its surface with the
        contiguous functional neighbors (``_lexicalized_window_surfaces``) into every
        window that strictly contains it. If ANY joined window is attested via the
        term-OR-reading probe, the recovery is a lexicalized fragment → reject.

        Attestation is memoized on the joined WINDOW STRING (``_kana_window_cache``),
        never on ``(surface, pos1)``: the verdict is context-dependent. The uncached
        windows for one candidate are batched into a SINGLE probe call. No probe
        wired ⇒ unreachable (recovery already returned False) but guarded for safety.
        """
        lookup = self._kana_attest_lookup
        if lookup is None:  # unreachable via _mine_token (recovery gates on the probe)
            return False
        idx = next((i for i, tok in enumerate(tokens) if tok is word_token), None)
        if idx is None:  # defensive: candidate not in the list ⇒ no context to judge
            return False
        windows = self._lexicalized_window_surfaces(tokens, idx, from_left=from_left)
        windows = self._kana_window_choice(tokens, idx, windows, own_word=not (from_left or listed_spelling))
        windows = self._windows_past_own_particle(tokens, idx, windows) if from_left else windows
        if not windows:
            return False
        if from_left:
            return self._attest is not None and bool(self._attest(windows))
        if listed_spelling:
            windows = self._listed_spelling_windows(tokens, idx, windows)
        windows = windows if listed_spelling else self._own_negative_windows(tokens, idx, windows)
        uncached = [w for w in windows if w not in self._kana_window_cache]
        # Snapshot the already-cached verdicts BEFORE the clear-on-cap below can
        # evict a window this candidate still needs: the shared cache may be wiped
        # mid-call, so the per-call answer is read from this local dict — never
        # re-read from the (possibly emptied) cache, which would KeyError on an
        # evicted pre-cached window. Mirrors _memoized_attest's memoize-then-decide
        # shape, but keeps a local verdict so eviction can't drop an attested hit.
        verdicts = {w: self._kana_window_cache[w] for w in windows if w not in uncached}
        if uncached:
            if len(self._kana_window_cache) + len(uncached) > _FRONT_CACHE_CAP:
                self._kana_window_cache.clear()
            probe_start = time.perf_counter()
            hits = lookup(uncached)
            self._probe_time_s += time.perf_counter() - probe_start
            for w in uncached:
                verdicts[w] = self._kana_window_cache[w] = bool(hits.get(w))
        return any(verdicts[w] for w in windows)

    #: The case particles that mark a verb's own argument: its object, its result, its place, its subject.
    _VERB_CASE_PARTICLES: frozenset[str] = frozenset({"を", "に", "で", "と", "が"})

    def _windows_past_own_particle(self, tokens: list, idx: int, windows: list[str]) -> list[str]:
        """The windows left against an auxiliary-capable kana verb once its own case particle is set aside.

        A window that opens on a case particle left of the verb is that particle
        and the verb, not the entry a dictionary lists under the same kana:
        練習を|し|て is 練習をする and no をして 'by the hand of', 婿に|し|て is
        にする, 敵と|なる is なる. The verb is the line's own, so such a window
        does not turn it away. An entry of that shape that is one word in the
        line was joined before this is asked (として, について, にしては), and a
        window that opens on any other particle still counts (しか|ない,
        言え|や|し|ない). The copula's に before the verb is the same case:
        きれいに|し|て is にする. An adjective keeps every window: it takes no
        object, and どこ|と|なく is no ない. And a window stays where the
        entry goes on to the left of the particle
        (``_entry_goes_on_before_particle``).
        """
        if getattr(tokens[idx].feature, "pos1", None) != "動詞":
            return windows
        headed: set[str] = set()
        for start in range(max(0, idx - _KANA_RECOVER_WINDOW_MAX_SIDE), idx):
            head = tokens[start]
            if (
                head.surface in SubtitleParserService._VERB_CASE_PARTICLES
                and getattr(head.feature, "pos2", None) == "格助詞"
            ) or (head.surface == "に" and getattr(head.feature, "pos1", None) == "助動詞"):
                opening = "".join(word_surface(tok) for tok in tokens[start : idx + 1])
                own = [window for window in windows if window.startswith(opening)]
                if own and not self._entry_goes_on_before_particle(tokens, start, idx, own):
                    headed.update(own)
        return [window for window in windows if window not in headed]

    def _entry_goes_on_before_particle(self, tokens: list, start: int, idx: int, windows: list[str]) -> bool:
        """Whether the particle at ``tokens[start]`` and the verb at ``tokens[idx]`` are not a verb and its own argument.

        Two cases where the particle-headed window is the entry after all:

        - the word before the particle makes a listed entry with it, as the
          line writes it or with the verb's dictionary form: いいかげん|に|しろ
          is いい加減にする, いずれ|に|せよ and いざ|と|なっ|たら are entries.
          部下を人質|に|しろ is none, and keeps its verb;
        - a predicate stands before the particle: no verb, adjective or
          auxiliary in its final form is a verb's argument, so 行く|に|しろ and
          寒くない|に|せよ are the concessive and 引っ越す|と|なる|と is となると.
          A stem is a noun there (言い触らし|を|し|て).

        Another particle before this one opens no entry: 洗って|から|に|しろ
        only reads like 空にする.

        A joined entry carries no inflection: it is a predicate in its final
        form where the line ends it as its headword ends (雨が降る|と|なる|と).

        And と with no word before it marks no noun, so with the verb as a
        condition it is the entry (``_takes_up_the_line_before``).
        """
        if self._takes_up_the_line_before(tokens, start, idx):
            return True
        if not start:
            return False
        before = tokens[start - 1]
        pos1 = getattr(getattr(before, "feature", None), "pos1", None)
        if pos1 == "助詞":
            return False
        if pos1 in ("動詞", "形容詞", "助動詞"):
            if getattr(before, "compound", False):
                headword = getattr(before.feature, "lemma", None) or ""
                return bool(headword) and word_surface(before)[-1:] == headword[-1:]
            c_form = getattr(before.feature, "cForm", None)
            return isinstance(c_form, str) and c_form.startswith(("終止形", "連体形"))
        head = word_surface(before)
        base = getattr(tokens[idx].feature, "orthBase", None) or ""
        wider = [head + window for window in windows]
        wider.append(head + "".join(word_surface(tok) for tok in tokens[start:idx]) + base)
        return bool(self._kana_windows_attested(wider))

    #: What makes a condition of the verb before it: なる|と, なれ|ば, なっ|たら.
    _CONDITION_ENDINGS: frozenset[str] = frozenset({"と", "ば", "たら"})

    @staticmethod
    def _takes_up_the_line_before(tokens: list, start: int, idx: int) -> bool:
        """Whether と at ``tokens[start]`` has no word to mark and the verb at ``tokens[idx]`` right after it is a condition.

        と that opens the line or follows a pause (a space, a comma, a bracket)
        takes up what was said before, and the verb as a condition after it is
        the listed phrase, not the line's own verb: と|なる|と 鍵は…,
        、と|なれ|ば, 」と|なっ|たら. A plain と|なる there stays the verb of a
        sentence the line before began, and so does the verb after any other
        particle (を|し|て, に|し|て).
        """
        if tokens[start].surface != "と" or start + 1 != idx or idx + 1 >= len(tokens):
            return False
        ending = tokens[idx + 1]
        if ending.surface not in SubtitleParserService._CONDITION_ENDINGS or bool(getattr(ending, "white_space", "")):
            return False
        if not start or bool(getattr(tokens[start], "white_space", "")):
            return True
        return getattr(getattr(tokens[start - 1], "feature", None), "pos1", None) in ("補助記号", "記号", "空白")

    def _kana_window_choice(self, tokens: list, idx: int, windows: list[str], *, own_word: bool) -> list[str]:
        """The windows that are still a candidate against the kana word at ``tokens[idx]``.

        Two kinds of window are no expression around the word, whatever a
        dictionary reads into them, and are left out for every recovered word:

        - one that ends at the word while the word's own inflection goes on
          (に|やっ|て reads にやっ, が|し|た the suffix がし): the string is cut
          inside a word. A final form keeps its windows (そう|や|ない|です is
          やない). So does the cut of a recovered word whose dictionary form is
          a word too: と|ぼけ|ない is とぼける, a longer verb the tagger split.
          Unless that word is this one with its particle (と|いい|ます: という
          is と言う), by the test below;
        - one that opens on the auxiliary tail of the word before it
          (決め|た|とき reads たとき): that た belongs to the verb.

        With ``own_word`` (a recovered word, not a listed spelling or an
        auxiliary-capable one), a window that is only a reading also yields
        when it is the word itself with one particle: re-spelled with the
        word's own kanji it is a headword (と言う, って言う, 可哀想に), and it
        takes in exactly one token that is neither a prefix nor the word's own
        tail. The card is then the word. A window a dictionary spells in kana
        still wins (しかない, について), and so does a homophone of another
        word (で|すき is 出好き) or an expression of two or more other tokens
        (か|も|しれ|ない, と|は|いえ).
        """
        token = tokens[idx]

        def pos1(tok) -> str | None:
            return getattr(getattr(tok, "feature", None), "pos1", None)

        def is_tail(tok) -> bool:
            return pos1(tok) == "助動詞" or (pos1(tok) == "助詞" and getattr(tok.feature, "pos2", None) == "接続助詞")

        inflects = pos1(token) in ("動詞", "形容詞")
        c_form = getattr(token.feature, "cForm", None)
        goes_on = (
            inflects
            and idx + 1 < len(tokens)
            and is_tail(tokens[idx + 1])
            and not (isinstance(c_form, str) and c_form.startswith(("終止形", "連体形", "命令形")))
        )
        wanted = set(windows)
        dropped: set[str] = set()
        spans: list[tuple[int, int, str]] = []
        base, lemma = extract_orth_base(token) or "", extract_lemma(token) or ""
        in_kanji = lemma if any(is_cjk_ideograph(ch) for ch in lemma) else ""
        cuts: dict[str, tuple[str, str]] = {}
        for start in range(max(0, idx - _KANA_RECOVER_WINDOW_MAX_SIDE), idx + 1):
            on_tail = (
                0 < start < idx
                and pos1(tokens[start]) == "助動詞"
                and pos1(tokens[start - 1]) in _AUX_AFTER_POS1
                and not getattr(tokens[start], "white_space", "")
            )
            for end in range(idx, min(len(tokens) - 1, idx + _KANA_RECOVER_WINDOW_MAX_SIDE) + 1):
                window = "".join(tok.surface for tok in tokens[start : end + 1])
                if window not in wanted:
                    continue
                if on_tail or end == idx and goes_on and not own_word:
                    dropped.add(window)
                elif end == idx and goes_on:
                    left = window[: len(window) - len(token.surface)]
                    particle = sum(1 for tok in tokens[start:idx] if pos1(tok) != "接頭辞") == 1
                    cuts[window] = (left + base, left + in_kanji if particle and in_kanji else "")
                elif own_word:
                    spans.append((start, end, window))
        if cuts:
            # One probe for the cuts' dictionary forms and the windows the caller reads next.
            words = self._kana_windows_attested([*windows, *(whole for whole, _ in cuts.values())])
            own = [spelled for whole, spelled in cuts.values() if spelled and whole in words]
            listed = self._attest([*own, *words]) if own and self._attest is not None else set()
            for window, (whole, spelled) in cuts.items():
                if whole not in words or (spelled in listed and whole not in listed):
                    dropped.add(window)
        kanji = self._kana_own_kanji(token) if spans and self._attest is not None else ""
        respelled: dict[str, str] = {}
        for start, end, window in spans if kanji else ():
            if start < idx and pos1(tokens[start]) == "接頭辞":
                continue
            foreign = sum(1 for tok in tokens[start:idx] if pos1(tok) != "接頭辞")
            own_tail = inflects
            for tok in tokens[idx + 1 : end + 1]:
                own_tail = own_tail and is_tail(tok)
                foreign += not own_tail
            if foreign == 1:
                respelled[window] = (
                    "".join(tok.surface for tok in tokens[start:idx])
                    + kanji
                    + "".join(tok.surface for tok in tokens[idx + 1 : end + 1])
                )
        if respelled and self._attest is not None:
            listed = self._attest([*respelled, *respelled.values()])
            dropped.update(w for w, spelled in respelled.items() if w not in listed and spelled in listed)
        return [w for w in windows if w not in dropped]

    def _kana_windows_attested(self, windows: list[str]) -> set[str]:
        """The ``windows`` a dictionary has as a term or a reading, through the window memo."""
        lookup = self._kana_attest_lookup
        if lookup is None:
            return set()
        unknown = [w for w in dict.fromkeys(windows) if w not in self._kana_window_cache]
        verdicts = {w: self._kana_window_cache[w] for w in windows if w not in unknown}
        if unknown:
            if len(self._kana_window_cache) + len(unknown) > _FRONT_CACHE_CAP:
                self._kana_window_cache.clear()
            hits = lookup(unknown)
            for w in unknown:
                verdicts[w] = self._kana_window_cache[w] = bool(hits.get(w))
        return {w for w, attested in verdicts.items() if attested}

    def _kana_own_kanji(self, token) -> str:
        """The kana token as its lemma spells it (いい → 言い, かわいそう → 可哀想), "" when the lemma has no kanji."""
        spelled = self._own_form_in_kanji(token, "")
        if spelled:
            return spelled
        lemma = extract_lemma(token) or ""
        if token.surface == (extract_orth_base(token) or "") and any(is_cjk_ideograph(ch) for ch in lemma):
            return str(lemma)
        return ""

    def _listed_spelling_windows(self, tokens: list, idx: int, windows: list[str]) -> list[str]:
        """The windows that can turn away a listed kana spelling of a kanji-written word (ほう, わけ, あと).

        Such a word takes the window check for one reason: it may be the tail of
        a longer kana word the tagger cut after お/ご (ご|ちそう, お|しまい). So a
        window that opens with a 接頭辞 counts as for any recovered word, by term
        or reading. Every other window counts only when a dictionary spells it
        that way (もんか, もんで): one that is just the reading of a word written
        otherwise is a homophone across the word boundary (た|わけ reads 戯け,
        ほう|が 邦画, た|うえ 田植え) or the noun's own particle phrase (あと|で 後で).
        """
        spelled = self._attest(windows) if self._attest is not None else set()
        openers = [
            "".join(tok.surface for tok in tokens[start : idx + 1])
            for start in range(max(0, idx - _KANA_RECOVER_WINDOW_MAX_SIDE), idx)
            if getattr(getattr(tokens[start], "feature", None), "pos1", None) == "接頭辞"
        ]
        return [w for w in windows if w in spelled or any(w.startswith(opener) for opener in openers)]

    def _own_negative_windows(self, tokens: list, idx: int, windows: list[str]) -> list[str]:
        """The windows that can turn away a recovered kana verb followed by its own negative (やま|ない, かまい|ませ|ん).

        The dictionary lists many negatives as words of their own in kanji (止まない,
        構いません), so the kana verb plus its own ない / ん / ぬ / ません
        read as one of them and the verb got no card, while the kanji spelling
        cards the verb. Such a window does not count when the entry is this
        verb's own negative (``_own_form_in_kanji``: 止む gives 止まない) and no
        dictionary spells it in kana. A homophone keeps the reject (やけ|ん is 野犬,
        no 焼けん), and so does a 撥音便 stem (わかん|ない: the joiner makes it
        the listed contraction わかんない, never a second card わかる). ず is no tail here:
        かかわら|ず is the adverb. And くだら, つまら, たまら and すま never come back
        this way: their negatives are the adjectives and the apology the joiner
        names (くだらない, すまぬ), also where a space or an unlisted ending kept
        it from joining (くだら ない, たまりません). Nor do すぐれ and いたら, whose
        negatives are words of their own (優れない 'unwell', 至らない
        'inadequate'), nor かなわ: the tagger gives every kana かなわ 敵う
        'to match', also the wish not granted (叶う), and no context tells the
        two apart.
        """
        feature = getattr(tokens[idx], "feature", None)
        c_form = getattr(feature, "cForm", None)
        if getattr(feature, "pos1", None) != "動詞" or not isinstance(c_form, str) or "撥音便" in c_form:
            return windows
        if extract_orth_base(tokens[idx]) in ("くだる", "つまる", "たまる", "すむ", "かなう", "すぐれる", "いたる"):
            return windows
        tail = [tok.surface for tok in tokens[idx + 1 : idx + 3]]
        if c_form.startswith("未然形") and tail[:1] and tail[0] in ("ない", "ねえ", "ねぇ", "ん", "ぬ"):
            negative = tail[0]
        elif c_form.startswith("連用形") and tail == ["ませ", "ん"]:
            negative = "ません"
        else:
            return windows
        own = tokens[idx].surface + negative
        spelled = self._own_form_in_kanji(tokens[idx], negative)
        if own not in windows or not spelled or self._attest is None:
            return windows
        listed = self._attest([own, spelled])
        return [w for w in windows if w != own] if spelled in listed and own not in listed else windows

    @staticmethod
    def _own_form_in_kanji(token, tail: str) -> str:
        """A kana verb token + ``tail`` as its lemma spells them (なくし + て → 無くして), "" when the lemma has no kanji."""
        lemma, base = extract_lemma(token) or "", extract_orth_base(token) or ""
        shared = 0
        while shared < min(len(lemma), len(base)) and lemma[-1 - shared] == base[-1 - shared]:
            shared += 1
        kana_head = base[: len(base) - shared]
        if not shared or not kana_head or not token.surface.startswith(kana_head):
            return ""
        return str(lemma[: len(lemma) - shared] + token.surface[len(kana_head) :] + tail)

    def _lexicalized_window_surfaces(self, tokens: list, idx: int, *, from_left: bool = False) -> list[str]:
        """Joined surfaces of every functional-neighbor window strictly containing ``tokens[idx]``.

        Walks up to ``_KANA_RECOVER_WINDOW_MAX_SIDE`` contiguous FUNCTIONAL neighbors
        (``pos1 ∈ _KANA_RECOVER_WINDOW_FUNCTIONAL_POS1``) on each side, stopping at
        the first non-functional token or the line edge, then enumerates every
        contiguous ``[left, right]`` span with ``left ≤ idx ≤ right`` and
        ``(left, right) != (idx, idx)`` — i.e. windows that keep the candidate but
        add at least one neighbor. Returns the joined token surfaces, order-preserving
        de-duplicated. Empty when the candidate has no functional neighbor (ものすごい:
        the content-noun もの is not functional, so no window forms and すごい survives).
        """
        left = idx
        while (
            left - 1 >= 0
            and idx - (left - 1) <= _KANA_RECOVER_WINDOW_MAX_SIDE
            and self._is_functional_token(tokens[left - 1])
        ):
            left -= 1
        right = idx
        last = len(tokens) - 1
        while (
            right + 1 <= last
            and (right + 1) - idx <= _KANA_RECOVER_WINDOW_MAX_SIDE
            and self._is_functional_token(tokens[right + 1])
        ):
            right += 1
        windows: list[str] = []
        for start in range(left, idx if from_left else idx + 1):
            # No lexicalized sequence starts with a topic は attached to the word
            # before it, and one that does is a homophone across a word boundary
            # (嘘は|やめて reads はやめ 早め, お金は|いらん 入らん). A window through
            # it (とはいえ) still counts, and so does a は that starts the line or
            # follows a space: that は may be a word's first kana (はかない).
            if (
                0 < start < idx
                and tokens[start].surface == "は"
                and getattr(tokens[start].feature, "pos2", None) == "係助詞"
                and not getattr(tokens[start], "white_space", "")
            ):
                continue
            for end in range(idx, right + 1):
                if start == idx and end == idx:
                    continue
                windows.append("".join(word_surface(tokens[i]) for i in range(start, end + 1)))
        return list(dict.fromkeys(windows))

    @staticmethod
    def _is_functional_token(token) -> bool:
        """True when ``token`` is a functional particle/auxiliary/prefix (pos1 ∈ 助詞/助動詞/接頭辞)."""
        pos1 = getattr(getattr(token, "feature", None), "pos1", None)
        return pos1 in _KANA_RECOVER_WINDOW_FUNCTIONAL_POS1

    def _is_katakana_run_fragment(
        self, word_token, text: str, tok_start: int, tok_end: int, tokens: list | None = None
    ) -> bool:
        """Whether an accepted all-katakana token is a fragment of a longer katakana run.

        Post-acceptance REJECT layer (runs AFTER ``_should_include_word`` accepts)
        closing the katakana tokenizer-fragment junk class (デット←アンデット,
        ベア←アイスベア glossed "increase in basic salary", live-audit 2026-07):
        when an unknown katakana name/compound is short-unit segmented, its
        dictionary-matching pieces (ベア, レッド, ヒヒ are real JMdict headwords)
        clear ``should_include``'s >=2-char katakana floor. Attestation cannot
        catch them — the only signal is positional: the token sits INSIDE a longer
        unmerged katakana run in the raw line.

        Active ONLY with an offline dictionary wired, gated on the compound matcher
        (the seam that is ``None`` without a dict). Rationale: without a dict the
        matcher (see ``compound_matcher.merge_line``) can never merge a legit full
        run (スマホケース-class) into one synthetic upstream, so this positional
        rule would then reject BOTH halves of every real unspaced compound. No
        dict ⇒ returns ``False`` ⇒ mining is byte-identical to pre-guard behavior.

        A ``CompoundSyntheticToken`` is never a fragment: its span IS the merged
        full run (the matcher ran in ``_build_line_state`` before this guard), so
        it is exempt even when an unmerged katakana neighbor abuts it
        (アンデッド|ゾンビ — the synthetic survives, the residual ゾンビ is dropped).

        Rejects when the surface is all-katakana AND the raw-text char immediately
        adjacent on either side CONTINUES the katakana run (``_continues_katakana_run``:
        a katakana-block char covering ー/ッ, but NOT the author-inserted separators
        ・/゠). Whitespace, ・, ゠ or any non-katakana between katakana does NOT
        continue a run — アイ ウォン stays two tokens, アイス・ベア keeps both halves,
        スマホ|と|バッグ keeps バッグ. An all-katakana verb is exempt only when the
        existing guarded front fold proves a non-katakana common headword
        (ゲーム|ヤラれた → やる); a front that stays katakana gets no exemption.
        Deliberate precision-over-recall (plan-decided): an attested katakana word
        abutting an unbroken run (アイス|ベア) is rejected, and legit adjacent
        loanword bigrams whose full run is no headword lose both halves. One
        gated carve-out: with the line's ``tokens``, a run that is a row of common
        dictionary words as the tagger cut it is mined as those words
        (``_katakana_run_is_words``: サード|インパクト).
        """
        if self._compound_matcher is None:
            return False
        if getattr(word_token, "compound", False) is True:
            return False
        surface = getattr(word_token, "surface", None)
        if not isinstance(surface, str) or not _is_all_katakana(surface):
            return False
        # The file's way of ending a sentence (_with_line_end_tic), turned away where it stands so.
        if tok_start in getattr(tokens, "tic_starts", ()):
            return True
        left = text[tok_start - 1] if tok_start > 0 else ""
        right = text[tok_end] if tok_end < len(text) else ""
        if not (_continues_katakana_run(left) or _continues_katakana_run(right)):
            return False
        feature = getattr(word_token, "feature", None)
        if getattr(feature, "pos1", None) == "動詞":
            orth_base = self._mining_base(word_token)
            folded = self._fold_katakana_verb_front(orth_base)
            if folded != orth_base and not _is_all_katakana(folded):
                return False
        return not self._katakana_run_is_words(text, tok_start, tok_end, tokens)

    #: Katakana titles before a name (キャプテン|フック): such a run is a name, not two words.
    _KATAKANA_TITLES: frozenset[str] = frozenset(
        {
            "キャプテン",
            "プリンス",
            "プリンセス",
            "キング",
            "クイーン",
            "ドクター",
            "ミスター",
            "ミス",
            "ミセス",
            "マスター",
            "レディ",
            "サー",
            "ロード",
            "シスター",
            "ブラザー",
            "プロフェッサー",
        }
    )

    #: Katakana number words: after a word they make a call sign or a model (チーム|セブン), not two words.
    _KATAKANA_NUMBER_WORDS: frozenset[str] = frozenset(
        {
            "ゼロ",
            "ワン",
            "ツー",
            "スリー",
            "フォー",
            "ファイブ",
            "シックス",
            "セブン",
            "エイト",
            "ナイン",
            "テン",
            "イレブン",
        }
    )

    def _katakana_run_is_words(self, text: str, tok_start: int, tok_end: int, tokens: list | None) -> bool:
        """Whether the katakana run around a token is a row of common dictionary words, as the tagger cut it.

        サードインパクト is no headword, and the fragment guard turns サード and
        インパクト away with the pieces of every unknown name. The run is mined
        as its words only when all of this holds; no boundary moves and the
        tagger is not called:

        * the whole run is exactly two or more tokens of the line;
        * each is an all-katakana noun of three kana or more (no proper noun,
          no numeral) that the dictionary lists by spelling. One at least is
          tagged common, and one that is not has four kana or more
          (シールド|タックル): a rare short word inside an unknown name
          (ライド|ウォッチ, アース|ガロン) fails here. A
          token the compound matcher made counts as listed, and a katakana verb
          the front fold cards (ゲーム|ヤラれた) is covered;
        * the pieces are not one word said over (ベリーベリー), the first is no
          title (``_KATAKANA_TITLES``), and none is a number word: a word and
          a number are a call sign (チーム|セブン);
        * the run as a whole is listed neither by spelling nor as a reading;
        * no ・ or ゠ stands beside the run, and no honorific, suffix or one-kanji
          word follows it (スカイハートさん, ミクロリサーチ社);
        * the file does not use the run as a name (``_with_name_runs``). That
          check reads the line's own token list and stays outside the memo.

        Without the commonness or the reading probe nothing is accepted.
        """
        if tokens is None or self._term_common_lookup is None or self._kana_attest_lookup is None:
            return False
        run_start, run_end = tok_start, tok_end
        while run_start > 0 and _continues_katakana_run(text[run_start - 1]):
            run_start -= 1
        while run_end < len(text) and _continues_katakana_run(text[run_end]):
            run_end += 1
        run = text[run_start:run_end]
        if run in getattr(tokens, "name_runs", ()):
            return False
        inside: list[Any] = []
        following = None
        covered = run_start
        for token, start, end in self._iter_token_spans(text, tokens):
            if end <= run_start:
                continue
            if start >= run_end:
                following = token if start == run_end else None
                break
            if start != covered:
                return False
            covered = end
            inside.append(token)
        if len(inside) < 2 or covered != run_end:
            return False
        key = (
            run,
            tuple(self._katakana_run_token_shape(token) for token in inside),
            None if following is None else self._katakana_run_token_shape(following),
            text[run_start - 1 : run_start],
            text[run_end : run_end + 1],
        )
        verdict = self._katakana_run_memo.get(key)
        if verdict is None:
            if len(self._katakana_run_memo) >= _FRONT_CACHE_CAP:
                self._katakana_run_memo.clear()
            verdict = self._katakana_run_memo[key] = self._katakana_run_words(run, inside, following, key[3], key[4])
        return verdict

    def _katakana_run_token_shape(self, token: Any) -> tuple[str, str | None, str | None, bool, str]:
        """What ``_katakana_run_words`` reads of one token: the memo key's part for it."""
        feature = getattr(token, "feature", None)
        pos1 = getattr(feature, "pos1", None)
        return (
            token.surface,
            pos1,
            getattr(feature, "pos2", None),
            getattr(token, "compound", False) is True,
            self._mining_base(token) if pos1 == "動詞" else "",
        )

    def _katakana_run_words(self, run: str, inside: list, following: Any, before: str, after: str) -> bool:
        """The verdict of ``_katakana_run_is_words`` for one run, from its tokens and the dictionary alone."""
        reads = self._kana_attest_lookup
        if reads is None or before in _KATAKANA_RUN_SEPARATORS or after in _KATAKANA_RUN_SEPARATORS:
            return False
        words: list[str] = []
        for token in inside:
            surface, pos1, pos2, compound, orth_base = self._katakana_run_token_shape(token)
            if pos1 == "動詞":
                folded = self._fold_katakana_verb_front(orth_base)
                if folded == orth_base or _is_all_katakana(folded):
                    return False
                continue
            if len(surface) < 3 or (not compound and (pos1 != "名詞" or pos2 in ("固有名詞", "数詞"))):
                return False
            words.append(surface)
        if not words or (len(words) > 1 and len(set(words)) == 1) or words[0] in self._KATAKANA_TITLES:
            return False
        if self._KATAKANA_NUMBER_WORDS.intersection(words):
            return False
        if following is not None:
            surface, pos1 = following.surface, getattr(getattr(following, "feature", None), "pos1", None)
            if (
                pos1 == "接尾辞"
                or surface in self._NAME_HONORIFIC_SUFFIXES
                or surface in self._NAME_HONORIFIC_NOUNS
                or (len(surface) == 1 and self._FILE_NAME_KANJI_RE.search(surface) is not None)
            ):
                return False
        common = self._memoized_term_common(words)
        if common is None or not any(common.get(word) for word in words):
            return False
        if any(len(word) < 4 for word in words if not common.get(word)):
            return False
        if len(self._memoized_attest(words)) != len(set(words)):
            return False
        return run not in self._memoized_attest([run]) and not reads([run]).get(run)

    @staticmethod
    def _is_letter_run_fragment(word_token, text: str, tok_start: int, tok_end: int) -> bool:
        """Whether a capital-letter word is a piece of a longer run of letters (ＣＨ|ＰＰ).

        The letter twin of ``_is_katakana_run_fragment``: the tagger cuts a run
        of letters it does not know into pieces, and a piece the dictionary
        lists (ＰＰ) is no word of the line. A Latin letter of either width
        right before or after the token continues the run; a joined compound
        is the whole run, and a run that only repeats the word (ＯＫＯＫ) is
        that word said twice.
        """
        surface = getattr(word_token, "surface", None)
        if not isinstance(surface, str) or not surface or getattr(word_token, "compound", False) is True:
            return False

        def letter(ch: str) -> bool:
            return bool(ch) and ((ch.isascii() and ch.isalpha()) or "Ａ" <= ch <= "Ｚ" or "ａ" <= ch <= "ｚ")

        if not all(letter(ch) for ch in surface):
            return False
        start, end = tok_start, tok_end
        while start > 0 and letter(text[start - 1]):
            start -= 1
        while end < len(text) and letter(text[end]):
            end += 1
        run = text[start:end]
        return run != surface * (len(run) // len(surface))

    def _is_ellipsis_truncation_fragment(self, word_token, text: str, tok_start: int, tok_end: int) -> bool:
        """Whether an accepted token is a word cut off mid-utterance at an ellipsis.

        Post-acceptance REJECT layer shared by BOTH ``_mine_token`` branches and,
        unlike the U4/U5 rejects, DICT-FREE (positional + POS/cForm only) so it
        fires on the video path too. Rejects only a token DIRECTLY followed by an
        ellipsis char (``…``/``‥``) that also matches one truncation signal. The
        cut-off piece is always left of the ellipsis; the word after it is the
        restart, complete (ボ……僕 drops ボ and keeps 僕, ……待って keeps 待つ):

        (a) a 動詞/形容詞 stranded in a cut conjugation — its ``cForm`` PREFIX is
            one of 連用形/未然形/語幹/仮定形 (欲し…→欲する). unidic emits hyphenated
            cForms (連用形-一般), so the prefix split is load-bearing. A verb
            buffered from the ellipsis by a 助詞/接尾辞 (待って…, 続いて…) never
            abuts, so it survives; 意志推量形 (行こう…) is not a cut form, so it
            survives too.
        (b) a short fragment (≤5-char all-katakana or single-char surface) in a
            STUTTER line of ≥2 ellipsis groups (合…/タ… イガ…). ``……`` is one
            group, so a single trailing 夢…… survives.

        Adjacency is SET membership; the line-edge sentinel "" (a token at the
        line end) is not a member, so a boundary token is never falsely adjacent.
        Deliberate recall loss (plan ledger): trailing 連用中止法 (飲み…→飲む) and
        single-char content nouns in ≥2-group lines (声, 年) — all common words
        mined elsewhere.
        """
        right = text[tok_end] if tok_end < len(text) else ""
        if right not in _ELLIPSIS_CHARS:
            return False
        feature = getattr(word_token, "feature", None)
        # (a) severed inflectional tail of a verb/adjective.
        if getattr(feature, "pos1", None) in _ELLIPSIS_CUT_POS1:
            c_form = getattr(feature, "cForm", None)
            if isinstance(c_form, str) and c_form.split("-", 1)[0] in _ELLIPSIS_CUT_CFORM:
                return True
        # (b) short fragment in a stutter line (≥2 ellipsis groups).
        surface = getattr(word_token, "surface", None)
        return (
            isinstance(surface, str)
            and (
                len(surface) == 1
                or (len(surface) <= _ELLIPSIS_KATAKANA_FRAGMENT_MAX_CHARS and _is_all_katakana(surface))
            )
            and len(_ELLIPSIS_GROUP_RE.findall(text)) >= _ELLIPSIS_STUTTER_MIN_GROUPS
        )

    def _recover_kana_content_word(self, word_token) -> bool:
        """Whether an otherwise-rejected hiragana content word is recoverable."""
        return self._kana_recovery(word_token) is not None

    def _kana_recovery(self, word_token) -> str | None:
        """How an otherwise-rejected hiragana word comes back: ``_KANA_RECOVERED``, ``_KANA_AUX``, ``_KANA_AUX_CLASS``, ``_KANA_LISTED``, ``_KANA_LISTED_SPELLING`` or None.

        Gate (ALL must hold; cheap checks first so the SQLite probe is the last
        resort and only distinct tokens ever reach it):

        1. A reading-capable offline probe is wired — else safe-degrade to no
           recovery (``None`` ⇒ today's behavior).
        2. Removing ``ー`` leaves non-empty pure hiragana — the script gate also
           drops colloquial hiragana words containing the prolonged-sound mark.
           Removal is only for this check; cache/mining/attestation keep the
           original surface.
        3. Either ``pos1 ∈ {動詞, 形容詞, 形状詞}`` and ``pos2 ∉ {助動詞語幹,
           非自立可能}`` (recovered) — the junk backstop that excludes 名詞 formal
           nouns (こと/もの/ため), grammaticalized 形状詞 auxiliaries (よう/みたい in
           ようだ/みたいな) and auxiliary-capable verbs (いる/ある/くれる in
           ている/てくれる) content_gate_ok alone would let through — or the card
           front is on the kana word list (listed: もう, この, いつも).
        4. The tagger's lemma is not one it gives two glued words
           (``_KANA_FUSED_LEMMAS``).
        5. A recovered word passes ``content_gate_ok``, a listed one
           ``structural_ok``, and the mined-form card front is attested
           (memoized per token shape — steps 5+ run once per distinct token,
           never per occurrence).
        """
        if self._kana_attest_lookup is None:
            return None
        surface = word_surface(word_token)
        if not _is_kana_candidate(surface):
            return _KANA_LISTED if self._is_katakana_to_adverb(word_token) else None
        feature = getattr(word_token, "feature", None)
        pos1 = getattr(feature, "pos1", None)
        if not isinstance(pos1, str):
            return None
        # ようだ/みたいな stems + いる/ある-class auxiliary-capable verbs are
        # grammar, not vocabulary; the list names the few words among them.
        pos2 = getattr(feature, "pos2", None)
        recoverable = pos1 in _KANA_RECOVER_POS1 and pos2 not in _KANA_RECOVER_REJECT_POS2
        lemma = self._extract_lemma(word_token)
        if lemma in _KANA_FUSED_LEMMAS:
            return None
        merged = getattr(word_token, "compound", False) is True
        # pos2 is part of the key: the auxiliary-capable つける (気をつける) and the
        # main verb つける share surface and pos1 but not the verdict, nor do the
        # noun ちどり and the name ちどり (固有名詞, an excluded subtype).
        # So are the orthBase and the lemma, which the probed card front is built
        # from: つかめ is the imperative of つかむ and the stem of the potential
        # つかめる. The memo outlives a parse, so a key without them lets the first
        # file of a batch decide the word for every later one.
        # A godan imperative skips the front resolver (_resolve_front), so it is
        # keyed apart from the same spelling in another form (やれ, やれば's やれ).
        key = (surface, pos1, pos2, merged, extract_orth_base(word_token), lemma, _is_godan_imperative(feature))
        if key not in self._kana_recover_cache:
            if len(self._kana_recover_cache) >= _FRONT_CACHE_CAP:
                self._kana_recover_cache.clear()
            self._kana_recover_cache[key] = self._probe_kana_recovery(word_token, pos1, surface, recoverable, merged)
        return self._kana_recover_cache[key]

    def _is_katakana_to_adverb(self, word_token) -> bool:
        """Whether a と-adverb written with a katakana stem is a word the dictionary has as written (ホッと, ボーッと).

        The script check above keeps kana recovery to hiragana, so the mimetic
        と-adverbs a subtitle writes with a katakana stem are lost while their
        hiragana spelling is mined (ほっと). One 副詞 token of a katakana stem +
        と comes back when it is a dictionary headword as written, and the card
        front stays as written. A sound without と (フッ, ドン) stays out, and so
        does a spelling the dictionary has only in hiragana (ジッと).
        """
        surface = word_token.surface
        if (
            self._term_lookup is None
            or len(surface) < 3
            or not surface.endswith("と")
            or not _is_all_katakana(surface[:-1])
            or getattr(getattr(word_token, "feature", None), "pos1", None) != "副詞"
        ):
            return False
        return surface in self._memoized_attest([surface])

    def _aux_word(self, word_token, pos1: str, surface: str, form: str, merged: bool) -> bool:
        """Whether a 非自立可能 kana token is one of ``_KANA_AUX_WORDS``, spelled as that word.

        The surface must start as the card front does: ねぇ is the spoken ない and
        づける the voiced tail of a compound (景気づける), neither the word on the
        card. A カ変 or サ変 verb is the exception, as its own stem changes
        (きた, こい; した, せよ).
        くん is the honorific after a nickname the tagger does not know (あっくん)
        as often as it is a contracted くれ.
        """
        feature = word_token.feature
        if merged or pos1 not in _KANA_RECOVER_POS1 or getattr(feature, "pos2", None) != "非自立可能":
            return False
        if form not in _KANA_AUX_WORDS and not self._is_aux_class_word(feature, pos1, surface, form):
            return False
        if surface == "くん" or not self._inclusion_rule.content_gate_ok(word_token):
            return False
        c_type = getattr(feature, "cType", None)
        return surface[0] == form[0] or (isinstance(c_type, str) and c_type.startswith(("カ行変格", "サ行変格")))

    @staticmethod
    def _is_aux_class_word(feature, pos1: str, surface: str, form: str) -> bool:
        """Whether a 非自立可能 kana verb outside ``_KANA_AUX_WORDS`` is mined as one of its class (あげる, かける, つく).

        Not a word of ``_KANA_AUX_CLASS_DENY`` nor the potential of one or of a
        listed word; at least two kana; and the surface starts as the lemma
        reads, which a voiced tail does not (ぎる, づける).
        """
        if pos1 != "動詞" or form in _KANA_AUX_CLASS_DENY or len(surface) < 2:
            return False
        potential_of = ""
        if len(form) >= 3 and form.endswith("る") and form[-2] in _POTENTIAL_E_TO_U:
            potential_of = form[:-2] + _POTENTIAL_E_TO_U[form[-2]]
        if potential_of in _KANA_AUX_WORDS or potential_of in _KANA_AUX_CLASS_DENY:
            return False
        return katakana_to_hiragana(str(getattr(feature, "lForm", "") or ""))[:1] == surface[:1]

    def _probe_kana_recovery(self, word_token, pos1: str, surface: str, recoverable: bool, merged: bool) -> str | None:
        """The content gate (recovered) or list membership (listed), then attestation of the front.

        The form probed is the exact card front ``_emit_word`` would mint
        (``_resolve_front`` then ``select_mined_form``): the surface for 形状詞
        (きれい), the resolved orthBase dictionary form for 動詞/形容詞
        (かんじた's かんじ token → かんじる). Existence-gated only — the probe
        never reads ``entries.score`` (uniformly 0 on the bundled dict).
        """
        lookup = self._kana_attest_lookup
        if lookup is None:  # unreachable via _kana_recovery; narrows for mypy
            return None
        if recoverable:
            if not self._inclusion_rule.content_gate_ok(word_token):
                return None
        # A listed word overrides allowed_pos and the interjection skip, never
        # an excluded subtype: a kana given name (さくら 固有名詞) stays out.
        elif not self._inclusion_rule.structural_ok(word_token) or (
            getattr(word_token.feature, "pos2", None) in self._inclusion_rule.excluded_subtypes
        ):
            return None
        orth_base = self._mining_base(word_token)
        resolved_front = self._resolve_front(word_token, orth_base, surface, 0, len(surface))
        lemma = self._extract_lemma(word_token)
        form = select_mined_form(pos1, resolved_front, lemma, surface)
        if not form:
            return None
        aux = not recoverable and self._aux_word(word_token, pos1, surface, form, merged)
        spelled = False
        if not recoverable and not aux and not is_listed(form, pos1, merged=merged):
            spelled = self._is_long_kana_spelling(word_token, pos1, surface, merged) or self._is_long_kana_adverb(
                pos1, surface, merged
            )
            if not spelled:
                return None
        probe_start = time.perf_counter()
        attested = bool(lookup([form]).get(form))
        self._probe_time_s += time.perf_counter() - probe_start
        if not attested:
            return None
        # A joined list row (かもしれない, しょうがない) is a listed word even when its
        # tag is recoverable: its window is its own inflection (かもしれません).
        if recoverable and not (merged and is_listed(form, pos1, merged=True)):
            return _KANA_RECOVERED
        if aux:
            return _KANA_AUX if form in _KANA_AUX_WORDS else _KANA_AUX_CLASS
        return _KANA_LISTED_SPELLING if spelled or (not merged and is_kanji_spelled(form, pos1)) else _KANA_LISTED

    #: Long kana nouns that are no word where the tagger finds them: the rows the
    #: list builder leaves out by name (scripts/build_kana_words.py EXCLUDED) and
    #: pieces of a longer word cut at a word the window check stops at
    #: (ひとたまり|も|ない, かけがえ|の|ない, のっぴき|なら|ない).
    _LONG_KANA_SPELLING_REJECTS: frozenset[str] = frozenset(
        {"いやいや", "ちんちん", "きちがい", "ひとたまり", "かけがえ", "のっぴき"}
    )

    def _is_long_kana_spelling(self, word_token, pos1: str, surface: str, merged: bool) -> bool:
        """Whether an unlisted kana noun is the kana spelling of a kanji-written word (ぬいぐるみ, しきたり).

        The list names a kana spelling only when JMdict gives it a priority tag,
        which leaves out the long tail subtitles write in kana (かくれんぼ,
        とっておき, いきさつ). One common-noun token of four or more kana whose
        tagger lemma is a kanji-written word is that word, so it counts as a
        listed kana spelling and takes the same window check. A shorter one
        stays by name: at that length a kana noun is as often the tail of a
        longer word or a given name (ひかり).

        Only a native or mixed word (the tagger's 語種 和 or 混). A piece the
        tagger cuts out of a kana run is nearly always read as a Sino-Japanese
        word (具|もうまい as 蒙昧, 早う|せんかい as 旋回, こうげ|きりょく as 気力),
        so those stay by name too (ちきしょう, ないしょ, まんじゅう). A noun the
        suffix merge built (おっ|さん) has no 語種 of its own and is a dictionary
        word by that merge's own check.
        """
        if merged or pos1 != "名詞" or len(surface) < 4 or surface in self._LONG_KANA_SPELLING_REJECTS:
            return False
        feature = word_token.feature
        if getattr(feature, "pos2", None) != "普通名詞" or getattr(feature, "goshu", None) not in ("和", "混", None):
            return False
        lemma = self._extract_lemma(word_token)
        return isinstance(lemma, str) and lemma != surface and any(is_cjk_ideograph(ch) for ch in lemma)

    #: Long kana adverbs that are no word where the tagger finds them: とんでも is
    #: cut from とんでもねえ and とんでもありません, かったん is a dialect past's tail.
    _LONG_KANA_ADVERB_REJECTS: frozenset[str] = frozenset({"とんでも", "かったん"})

    def _is_long_kana_adverb(self, pos1: str, surface: str, merged: bool) -> bool:
        """Whether an unlisted kana adverb is long enough to be mined without a list row (まさしく, さぞかし, ばったり).

        As with the nouns above, the list names an adverb only when JMdict gives
        it a priority tag, which leaves out the spoken, mimetic and literary ones
        (やっぱし, ちゃっかり, おのずと). One adverb token of four or more kana
        that the dictionary has counts as a listed kana spelling. Left to the
        list: a doubled pair (あらあら, おうおう, ちょちょ), as often an
        interjection, a sound or a stutter as a word; a surface with a long mark
        or a final っ, a sound drawn out or cut short (じゃーん, どかーん); and one
        ending in ちゃん, a sound that is as often cut from a nickname (す|がちゃん).
        """
        if merged or pos1 != "副詞" or len(surface) < 4 or surface in self._LONG_KANA_ADVERB_REJECTS:
            return False
        half = len(surface) // 2
        if "ー" in surface or surface.endswith(("っ", "ちゃん")):
            return False
        return not (len(surface) % 2 == 0 and surface[:half] == surface[half:])
