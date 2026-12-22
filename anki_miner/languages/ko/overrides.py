"""What the ko tagger corrects in kiwi's shipped model (kiwipiepy 0.26).

KO_PRE_ANALYZED_FORMS     the -세요 form of three honorific verbs. Bare kiwi reads
                          계세요 as 계세/NNG (안녕히 계세요 whole as a name) and
                          주무세요 as 주무/NNG (主務 "being in charge") in every
                          frame measured, and 드세요 as 드세/VA (드세다 "tough") in
                          some (드세요. / 힘이 드세요?), while other forms of the
                          same verbs (계셨어요, 주무시고) come out right. Each row is
                          kiwi's OWN analysis of the forms it gets right, with the
                          overlapping character spans it gives them, registered
                          through Kiwi.add_pre_analyzed_word in
                          tokenizer._create_kiwi.

KO_PRE_ANALYZED_SCORE     the score each row is registered with, and the window is
                          narrow. A row also matches at the end of a longer word:
                          from -2 up 힘드세요 (힘들다) splits into 힘 + 드세요. At -5
                          힘이 드세요? is read as 드세다 again.

KO_USER_WORDS             words added to kiwi's dictionary, with the score that
                          wins in every frame measured. Bare kiwi cuts 대박
                          ("jackpot, awesome") into 대 + 박 ("gourd").

KO_SPLIT_VERBS            compound verbs the 0.26 model reads as one word although
                          KRDICT has no headword for them, so the line made no
                          card. Blocked, each comes out as the words KRDICT does
                          have: 도와드리다 is 돕다 + 드리다, 켜지다 is 켜다 + 지다.
                          A compound KRDICT lists (도와주다, 물어보다) stays whole.
                          드시다 is 들다 + -시-: KRDICT gives "eat (honorific)" as a
                          sense of 들다 and has no 드시다. 오시다 is 오다 + -시-.

KO_CONTRACTED_VERBS       one-syllable verb forms kiwi can mistake for the
                          interjection spelled the same: 와 (오다 / "wow") and 자
                          (자다 / "come on"). A particle right before one settles it:
                          눈이 와… still needs its predicate.

KO_VERB_STEMS             the same mix-up with the verb's ending still attached
                          (아시죠? read as 아 "ah" + 시죠). No ending attaches to an
                          interjection.
"""

from __future__ import annotations

from collections.abc import Mapping

#: One morpheme of a pre-analysed form: (form, Sejong tag, start, end), the
#: character span inside the registered eojeol.
PreAnalyzedMorpheme = tuple[str, str, int, int]

# eojeol -> the morphemes kiwi should return for it.
KO_PRE_ANALYZED_FORMS: Mapping[str, tuple[PreAnalyzedMorpheme, ...]] = {
    "계세요": (("계시", "VV", 0, 2), ("어요", "EF", 1, 3)),
    "주무세요": (("주무시", "VV", 0, 3), ("어요", "EF", 2, 4)),
    "드세요": (("들", "VV", 0, 1), ("세요", "EF", 1, 3)),
}

KO_PRE_ANALYZED_SCORE = -3.0

#: (word, Sejong tag, score), the arguments of ``Kiwi.add_user_word``.
KO_USER_WORDS: tuple[tuple[str, str, float], ...] = (("대박", "NNG", 4.0),)

#: (stem, Sejong tag) pairs, the shape of kiwi's ``blocklist``.
KO_SPLIT_VERBS: tuple[tuple[str, str], ...] = tuple(
    (stem, "VV")
    for stem in (
        "걸어다니",
        "귀찮아하",
        "내버려두",
        "데려다주",
        "도와드리",
        "돌려보",
        "돌이켜보",
        "드시",
        "뛰어들어가",
        "붉어지",
        "사놓",
        "쉬워지",
        "예뻐지",
        "예뻐하",
        "오시",
        "이뻐하",
        "잊혀지",
        "켜지",
        "펴놓",
    )
)

# surface -> the verb's dictionary form.
KO_CONTRACTED_VERBS: Mapping[str, str] = {"와": "오다", "자": "자다"}
KO_VERB_STEMS: Mapping[str, str] = {"아": "알다", "자": "자다"}
