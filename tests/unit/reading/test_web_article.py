"""Tests for the web article extractor and fetcher (F-14).

Every page is a local string: nothing here touches the network (the socket
tripwire in ``tests/_network_tripwire.py`` would fail it).
"""

from __future__ import annotations

import pytest
import requests

from anki_miner.languages.registry import get_profile
from anki_miner.services import audio_fetch_common, resource_updates
from anki_miner.services.reading import web_article
from anki_miner.services.reading.web_article import (
    ArticleFetchError,
    WebArticle,
    decode_page,
    extract_article,
    fetch_article,
    fetch_articles,
    is_web_url,
    parse_url_lines,
)

_NEWS_JA = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html><head><title>猫の話 | 例のニュース</title>
<meta property="og:title" content="猫の話">
<script>var tracking = "吾輩はスクリプトである。";</script></head>
<body>
<header class="site-header"><nav><a href="/">ホーム</a> <a href="/news">ニュース一覧</a></nav></header>
<div id="main"><article><h1>猫の話</h1>
<p>吾輩は猫である。名前はまだ無い。どこで生れたかとんと見当がつかぬ。</p>
<p>何でも薄暗いじめじめした所でニャーニャー泣いていた事だけは記憶している。</p>
<p>吾輩はここで始めて人間というものを見た。しかもあとで聞くとそれは書生という人間中で一番獰悪な種族であったそうだ。</p>
<div class="share-buttons"><a href="#">シェアする</a> <a href="#">ツイートする</a></div>
</article>
<aside><p>関連記事：犬の話、鳥の話、魚の話、そのほかいろいろな話がここに並んでいます。</p></aside>
<div class="comments"><p>コメント：とても面白かったです。続きが読みたいです。次回も楽しみにしています。</p></div>
</div>
<footer><p>Copyright 2026 Example News. All rights reserved. Contact us for more information.</p></footer>
</body></html>
"""

_ARTICLE_JA = (
    "猫の話\n\n"
    "吾輩は猫である。名前はまだ無い。どこで生れたかとんと見当がつかぬ。\n\n"
    "何でも薄暗いじめじめした所でニャーニャー泣いていた事だけは記憶している。\n\n"
    "吾輩はここで始めて人間というものを見た。しかもあとで聞くとそれは書生という人間中で一番獰悪な種族であったそうだ。"
)

_BLOG_ES = """<html><head><title>Un paseo por Madrid - Mi blog</title></head><body>
<div class="menu"><a href="/">Inicio</a> <a href="/sobre-mi">Sobre mí</a></div>
<div class="post-body">El primer párrafo del artículo está partido
en dos líneas del código fuente, y sigue lo bastante para contar.<br>
La segunda línea después de un salto, también larga para contar como bloque.<br>
<p>Un párrafo de verdad con muchas palabras, comas, y un punto al final de la frase.</p>
</div></body></html>"""

_JS_ONLY = (
    '<html><head><title>App</title></head><body><div id="root"></div>'
    '<script src="app.js"></script>'
    "<noscript>Please enable JavaScript to view this page. This site needs JavaScript to run at all.</noscript>"
    "</body></html>"
)


def test_keeps_the_article_and_drops_page_chrome() -> None:
    article = extract_article(_NEWS_JA, "https://www.example.com/neko")

    assert article.text == _ARTICLE_JA
    for chrome in ("ホーム", "シェア", "関連記事", "コメント", "Copyright", "スクリプト"):
        assert chrome not in article.text


def test_title_prefers_og_title_and_site_drops_www() -> None:
    article = extract_article(_NEWS_JA, "https://www.example.com/neko")

    assert (article.title, article.site) == ("猫の話", "example.com")
    assert article.source_label == "猫の話 — example.com"


def test_title_falls_back_to_the_title_tag() -> None:
    article = extract_article(_BLOG_ES, "http://blog.example.org/madrid", rules=get_profile("es").sentence_rules)

    assert article.title == "Un paseo por Madrid - Mi blog"
    assert article.site == "blog.example.org"


def test_a_space_delimited_language_joins_a_wrapped_line_with_a_space() -> None:
    """Review Focus 3: a non-Japanese profile's rules decide the line join."""
    article = extract_article(_BLOG_ES, "http://blog.example.org/madrid", rules=get_profile("es").sentence_rules)

    assert article.text.split("\n\n") == [
        "El primer párrafo del artículo está partido en dos líneas del código fuente, y sigue lo bastante para contar.",
        "La segunda línea después de un salto, también larga para contar como bloque.",
        "Un párrafo de verdad con muchas palabras, comas, y un punto al final de la frase.",
    ]
    assert "Inicio" not in article.text


def test_japanese_joins_a_wrapped_line_without_a_space() -> None:
    page = _NEWS_JA.replace("名前はまだ無い。", "名前は\nまだ無い。")

    article = extract_article(page, "https://www.example.com/neko", rules=get_profile("ja").sentence_rules)

    assert "名前はまだ無い。" in article.text


def test_each_dt_and_dd_is_its_own_paragraph() -> None:
    page = (
        "<html><body><main><div><dl><dt>Interviewer</dt>"
        "<dd>Thank you for joining us today. How long did the film take to make?</dd>"
        "<dt>Director</dt>"
        "<dd>About three years in total. The script alone went through ten full drafts.</dd>"
        "</dl></div></main></body></html>"
    )

    article = extract_article(page, "https://example.com/interview", rules=get_profile("en").sentence_rules)

    assert article.text.split("\n\n") == [
        "Interviewer",
        "Thank you for joining us today. How long did the film take to make?",
        "Director",
        "About three years in total. The script alone went through ten full drafts.",
    ]


def test_a_byline_before_the_first_paragraph_is_its_own_paragraph() -> None:
    body = "今日は朝から雨が降っていました。駅までの道はすっかり濡れていて、傘を差していても足元がびしょびしょになりました。それでも電車は時間どおりに来ました。"
    page = f"<html><body><article><h1>雨の日</h1><time>2024年5月1日</time><p>{body}</p></article></body></html>"

    article = extract_article(page, "https://example.com/rain", rules=get_profile("ja").sentence_rules)

    paragraphs = article.text.split("\n\n")
    assert "2024年5月1日" in paragraphs
    assert body in paragraphs


def test_a_javascript_only_page_reports_no_article_text() -> None:
    with pytest.raises(ArticleFetchError) as excinfo:
        extract_article(_JS_ONLY, "https://spa.example.com/")

    assert excinfo.value.reason == "no_text"
    assert excinfo.value.transient is False
    assert str(excinfo.value) == "No article text found at https://spa.example.com/."


def test_a_prefixed_tag_inside_the_article_keeps_its_text() -> None:
    """HTML from a word processor carries ``<o:p>`` (and widgets ``<fb:like>``); lxml keeps the prefix."""
    page = (
        "<html><body><article>"
        "<p>El primer párrafo del artículo, con comas, y un punto al final.<o:p></o:p></p>"
        "<p>El segundo párrafo, también largo, sigue contando la historia.<fb:like>Me gusta</fb:like></p>"
        "</article></body></html>"
    )

    article = extract_article(page, "https://example.com/a", rules=get_profile("es").sentence_rules)

    assert "El segundo párrafo, también largo, sigue contando la historia." in article.text


@pytest.mark.parametrize("wrapper", ["container has-sidebar", "page menu-closed", "layout ad-free"])
def test_a_junk_word_on_the_articles_wrapper_does_not_lose_the_article(wrapper: str) -> None:
    """A class word like ``sidebar`` on a wrapper around the whole article drops it; a second pass keeps it."""
    page = _NEWS_JA.replace('<div id="main">', f'<div id="main" class="{wrapper}">')

    article = extract_article(page, "https://www.example.com/neko")

    assert "吾輩は猫である。名前はまだ無い。" in article.text


def _wiki_heading(level: int, title: str) -> str:
    """A MediaWiki heading: the h2/h3 plus its ``[編集]`` edit link."""
    return (
        f'<div class="mw-heading mw-heading{level}"><h{level}>{title}</h{level}>'
        '<span class="mw-editsection"><span class="mw-editsection-bracket">[</span>'
        '<a href="/edit">編集</a><span class="mw-editsection-bracket">]</span></span></div>'
    )


def _ref(n: int) -> str:
    return f'<sup class="mw-ref reference"><a href="#cite_note-{n}">[{n}]</a></sup>'


_WIKI_LEAD = "架空島は、架空県の沖合に浮かぶ島である。周囲はおよそ百三十キロで、円に近い形をしている。"
_WIKI_GEO = "島の大部分は山地で、中央には千九百メートルを超える峰がそびえる。海岸から山頂までの高低差が大きい。"
_WIKI_CLIMATE = [
    f"{month}の島は、海から来る湿った風が山にぶつかり、毎日のように雨が降る。山の上では霧も濃くなり、道が見えなくなることもある。"
    for month in ("一月", "三月", "五月", "七月", "九月", "十一月")
]
_WIKI_HISTORY = "古い記録によれば、島には千年以上前から人が暮らしていた。漁業と林業が長く島の暮らしを支えてきた。"

#: A Parsoid page: each heading's part in a <section>, an h3 section inside
#: its h2 section, the lead in section 0 beside an infobox.
_WIKI_PAGE = (
    "<html><head><title>架空島 - 例のウィキ</title></head><body>"
    '<div class="mw-body"><div class="mw-content-ltr mw-parser-output">'
    '<section data-mw-section-id="0">'
    '<div class="pathnavbox"><a href="/w">世界</a> &gt; <a href="/a">アジア</a> &gt; <a href="/k">架空県</a> &gt; <b>架空島</b></div>'
    '<div class="hatnote dablink noprint">「架空」はこの項目へ転送されています。ほかの用法は別の項目を見てください。</div>'
    '<table class="infobox"><tr><th>所在地</th><td>架空県の沖合およそ六十キロの海上</td></tr>'
    "<tr><th>面積</th><td>五百平方キロメートルほどの広さ</td></tr>"
    '<tr class="noprint"><td colspan="2"><a href="/t">テンプレートを表示</a></td></tr></table>'
    f'<p>架空島は、<a href="/k">架空県</a>の沖合に浮かぶ島である{_ref(1)}。周囲はおよそ百三十キロで、円に近い形をしている。</p>'
    "</section>"
    f'<section data-mw-section-id="1">{_wiki_heading(2, "地理")}<p>{_WIKI_GEO}</p>'
    f'<section data-mw-section-id="2">{_wiki_heading(3, "気候")}'
    + "".join(f"<p>{text}{_ref(2)}</p>" for text in _WIKI_CLIMATE)
    + "</section></section>"
    f'<section data-mw-section-id="3">{_wiki_heading(2, "歴史")}<p>{_WIKI_HISTORY}</p></section>'
    f'<section data-mw-section-id="4">{_wiki_heading(2, "脚注")}'
    '<div class="reflist"><ol class="mw-references references">'
    '<li id="cite_note-1"><a href="#r1">↑</a> <span class="mw-reference-text reference-text">架空県『架空島の記録』架空出版、二〇〇一年、十二ページ。</span></li>'
    '<li id="cite_note-2"><a href="#r2">↑</a> <span class="mw-reference-text reference-text">架空気象台『島の雨』架空出版、二〇一〇年、三ページ。</span></li>'
    "</ol></div></section>"
    f'<section data-mw-section-id="5">{_wiki_heading(2, "関連項目")}'
    '<ul><li><a href="/k">架空県</a></li><li><a href="/u">架空の海に浮かぶほかの島々の一覧</a></li></ul>'
    '<div class="side-box sistersitebox noprint">ウィキメディア・コモンズには、架空島に関連するカテゴリがあります。</div>'
    '<div class="side-box sisterproject noprint">ウィキブックスにCookbook関連の解説書・教科書があります。</div>'
    '<div class="navbox"><table><tr><th class="navbox-title">架空県の島</th></tr>'
    '<tr><td class="navbox-list"><a href="/1">架空島</a>・<a href="/2">空想島</a>・<a href="/3">夢見島</a>・<a href="/4">幻島</a></td></tr>'
    "</table></div></section>"
    "</div></div></body></html>"
)


def test_a_sectioned_wiki_page_keeps_the_lead_and_every_prose_section() -> None:
    """The densest block is the h3 section; the article is every prose section around it.

    The lead is one paragraph beside six in 気候: a sibling has to clear a
    fixed floor, not a fraction of the winner, or the lead goes.
    """
    article = extract_article(_WIKI_PAGE, "https://ja.example.org/wiki/x", rules=get_profile("ja").sentence_rules)

    assert article.text.split("\n\n") == [_WIKI_LEAD, "地理", _WIKI_GEO, "気候", *_WIKI_CLIMATE, "歴史", _WIKI_HISTORY]


def test_a_sectioned_wiki_page_drops_its_chrome() -> None:
    article = extract_article(_WIKI_PAGE, "https://ja.example.org/wiki/x", rules=get_profile("ja").sentence_rules)

    for chrome in (
        "編集",
        "世界",
        "転送",
        "所在地",
        "テンプレートを表示",
        "[1]",
        "↑",
        "脚注",
        "関連項目",
        "ウィキメディア・コモンズ",
        "Cookbook",
        "夢見島",
    ):
        assert chrome not in article.text, chrome


_POST = [
    f"On day {day} the trail climbed through pine forest, and the river stayed in sight below us the whole time."
    for day in ("one", "two", "three", "four", "five", "six")
]
_POST_HTML = "".join(f"<p>{text}</p>" for text in _POST)
_POST_BR = "<br><br>".join(_POST)
_POST_ROWS = "".join(f"<tr><td>{text}</td></tr>" for text in _POST)


@pytest.mark.parametrize(
    "page",
    [
        # A lone <section> post body between an intro and an author box.
        '<html><body><div id="page"><div class="blog-intro"><p>Welcome back to my little travel blog.</p></div>'
        f'<section class="post">{_POST_HTML}</section>'
        '<div class="author-profile"><p>I write about hiking every weekend.</p></div></div></body></html>',
        # The post's section inside a wrapper section, beside a widget area.
        f'<html><body><section id="wrapper"><section class="entry">{_POST_HTML}</section>'
        '<div class="widget-area"><div class="widget"><p>Join my mailing list for weekly trail notes.</p></div></div>'
        "</section></body></html>",
    ],
    ids=["intro-and-author-box", "wrapper-and-widget"],
)
def test_one_section_post_keeps_only_its_own_paragraphs(page: str) -> None:
    """The section join is for a run of sections; one section beside other blocks is not one."""
    article = extract_article(page, "https://blog.example.com/hike", rules=get_profile("en").sentence_rules)

    assert article.text.split("\n\n") == _POST


def _wiki_section(n: int, title: str, body: str) -> str:
    return f'<section data-mw-section-id="{n}">{_wiki_heading(2, title)}{body}</section>'


def _wiki_paragraphs(*sections: str, lead: str = "") -> list[str]:
    """The paragraphs of a page with a lead, 歴史 and ``sections`` (``lead`` goes before the lead's text)."""
    page = (
        '<html><body><div class="mw-parser-output">'
        f'<section data-mw-section-id="0">{lead}<p>{_WIKI_LEAD}</p></section>'
        f'{_wiki_section(1, "歴史", "".join(f"<p>{text}</p>" for text in (_WIKI_HISTORY, *_WIKI_CLIMATE)))}'
        f'{"".join(sections)}</div></body></html>'
    )
    article = extract_article(page, "https://ja.example.org/wiki/x", rules=get_profile("ja").sentence_rules)
    return article.text.split("\n\n")


_WIKI_PROSE = [_WIKI_LEAD, "歴史", _WIKI_HISTORY, *_WIKI_CLIMATE]


def test_a_data_table_is_dropped() -> None:
    rows = "".join(
        f"<tr><th>{label}</th>" + "".join(f"<td>{value + n}.5<br>({n})</td>" for n in range(6)) + "</tr>"
        for label, value in (("平均最高気温 °C", 14), ("平均最低気温 °C", 8), ("降水量 mm", 290))
    )
    table = (
        '<table><caption>架空島の気候</caption><tr><th colspan="7">架空島気象観測所（架空郡架空町、標高37m）の気候</th></tr>'
        f'{rows}<tr><td colspan="7">出典：架空気象台（平均値：1991年 - 2020年、極値：1937年 - 現在）</td></tr></table>'
    )

    paragraphs = _wiki_paragraphs(_wiki_section(2, "気候", f"<p>{_WIKI_GEO}</p>{table}"))

    assert paragraphs == [*_WIKI_PROSE, "気候", _WIKI_GEO]


def test_a_data_table_keeps_its_cells_of_prose() -> None:
    """A chronology's "what happened" column is article text; its years and links are not."""
    events = [
        "島に初めての灯台が建てられ、夜の海を行く船の目じるしになった。",
        "港の工事が終わり、本土とのあいだに毎日の定期船が通うようになった。",
        "学校が開かれた。",
    ]
    table = "<table><tr><th>和暦</th><th>西暦</th><th>内容</th></tr>" + "".join(
        f"<tr><td>明治{n}年</td><td>{1867 + n}年</td><td>{text}</td></tr>" for n, text in enumerate(events, 20)
    )

    paragraphs = _wiki_paragraphs(_wiki_section(2, "年表", f"<p>{_WIKI_GEO}</p>{table}</table>"))

    assert paragraphs == [*_WIKI_PROSE, "年表", _WIKI_GEO, *events]


@pytest.mark.parametrize(
    "page",
    [
        # One cell holds the article, beside a menu cell.
        '<html><body><table><tr><td><a href="/">Home</a></td>'
        f"<td><h1>The trail</h1>{_POST_BR}</td></tr></table></body></html>",
        # One row per paragraph, under a short row with the title.
        "<html><body><table><tr><td>The trail</td></tr>" f"{_POST_ROWS}</table></body></html>",
    ],
    ids=["article-cell", "paragraph-rows"],
)
def test_a_layout_table_that_holds_the_article_stays_whole(page: str) -> None:
    article = extract_article(page, "https://old.example.com/trail", rules=get_profile("en").sentence_rules)

    paragraphs = article.text.split("\n\n")
    assert "The trail" in paragraphs
    assert [text for text in paragraphs if text in _POST] == _POST


def test_a_quotation_laid_out_in_a_table_is_kept() -> None:
    quote = "左衛門督 あなかしここのわたりに若紫やさぶらふ とうかがひたまふ"
    table = f"<table><tr><td>「</td><td>{quote}</td><td>」</td></tr><tr><td></td><td>架空の日記</td></tr></table>"

    assert quote in _wiki_paragraphs(_wiki_section(2, "引用", f"<p>{_WIKI_GEO}</p>{table}"))


def test_gallery_and_picture_captions_are_dropped() -> None:
    caption = "太鼓岩から望む島の山々。晴れた日には、遠くの海まで見わたせる。"
    figure = (
        f'<figure typeof="mw:File/Thumb"><a href="/f"><img src="a.jpg"></a><figcaption>{caption}</figcaption></figure>'
    )
    gallery = (
        '<ul class="gallery mw-gallery-traditional"><li class="gallerycaption">島の景色</li>'
        '<li class="gallerybox"><div class="thumb"><img src="b.jpg"></div>'
        f'<div class="gallerytext">{caption}</div></li></ul>'
    )
    old_thumb = (
        '<div class="thumb tright"><div class="thumbinner"><img src="m.png"><div>永田岳</div>'
        f'<div class="thumbcaption">{caption}</div></div></div>'
    )

    paragraphs = _wiki_paragraphs(
        _wiki_section(2, "地理", f"{old_thumb}<p>{_WIKI_GEO}</p>{gallery}"),
        _wiki_section(3, "画像", gallery),
        lead=figure,
    )

    assert paragraphs == [*_WIKI_PROSE, "地理", _WIKI_GEO]


def test_a_metadata_notice_is_dropped_but_a_metadata_title_is_not() -> None:
    notice = "この節には、一部のコンピュータや閲覧ソフトで表示できない文字が含まれています。"
    box = f'<div class="side-box metadata side-box-right"><div class="side-box-text">{notice}</div></div>'
    assert _wiki_paragraphs(lead=box) == _WIKI_PROSE

    body = "".join(f"<p>{text}</p>" for text in _WIKI_CLIMATE)
    page = f'<html><body><div class="metadata"><h1>島の雨</h1><h2>架空太郎</h2></div>{body}</body></html>'
    text = extract_article(page, "https://library.example.jp/1", rules=get_profile("ja").sentence_rules).text
    assert text.split("\n\n") == ["島の雨", "架空太郎", *_WIKI_CLIMATE]


def test_a_section_that_is_only_a_list_of_prose_is_kept() -> None:
    grounds = [
        "方丈 - 本堂にあたる。延宝六年に再建された。",
        "鐘楼 - 鎌倉時代に作られた鐘をつるす。",
        "庭園 - 池を中心にした回遊式の庭で、春には桜が水面に映る。",
        "総門",
    ]
    items = "".join(f"<li>{text}</li>" for text in grounds)

    assert _wiki_paragraphs(_wiki_section(2, "境内", f"<ul>{items}</ul>")) == [*_WIKI_PROSE, "境内", *grounds]


@pytest.mark.parametrize(
    "items",
    [
        # Links, one with a remark longer than all the others together.
        [
            '<a href="/a">架空県</a>',
            '<a href="/b">架空の海に浮かぶほかの島々の一覧</a>',
            '<a href="/c">幻島</a> - 島の北にある小さな島。漁師のほかに訪れる人はなく、古い灯台だけが残っている。',
        ],
        # Whole sentences that are link text.
        [
            '<a href="/d">架空島の観光案内をここで読むことができます。</a>',
            '<a href="/e">架空島の天気を調べられます。</a>',
        ],
        # Bibliography entries, which end on a year, a page or an ISBN.
        [
            "架空太郎『架空島の記録』架空出版、2001年。",
            "架空花子「島の雨」『架空大学紀要』第3号、架空大学、2010年、32-38頁。",
            "架空次郎『島の森』架空書房、1995年。ISBN 4-00-000000-0。",
        ],
    ],
    ids=["links-and-a-remark", "linked-sentences", "bibliography"],
)
def test_a_section_that_is_a_list_of_links_or_books_is_dropped(items: list[str]) -> None:
    section = _wiki_section(2, "一覧", "<ul>" + "".join(f"<li>{item}</li>" for item in items) + "</ul>")

    assert _wiki_paragraphs(section) == _WIKI_PROSE


def _post_text(page: str) -> list[str]:
    article = extract_article(page, "https://news.example.com/hike", rules=get_profile("en").sentence_rules)
    return article.text.split("\n\n")


def test_paragraphs_in_wrapper_boxes_of_their_own_are_all_kept() -> None:
    """BBC News puts each paragraph in three divs of its own; the article is what holds the boxes."""
    blocks = "".join(
        f'<div data-component="text-block"><div class="grid"><div class="grid-item"><p>{text}</p></div></div></div>'
        for text in _POST
    )

    assert _post_text(f"<html><body><main><article>{blocks}</article></main></body></html>") == _POST


_LEAD = [
    "The trail runs along the coast, and most walkers need a week to finish it.",
    "It opened long ago, when the last bridge was built, and it is busy in summer.",
]
_PARTS = [
    "The north end is quiet, with one village and a small harbour for fishing boats.",
    "The south end is steep, and the path turns inland there to avoid the cliffs.",
]
_PARTS_HTML = "".join(f"<section><h2>Part</h2><p>{text}</p></section>" for text in _PARTS)
_LEAD_HTML = "".join(f"<p>{text}</p>" for text in _LEAD)


def test_lead_paragraphs_before_a_run_of_sections_are_kept() -> None:
    page = (
        f'<html><body><article><h1>The trail</h1><div class="byline">By A. Walker</div>{_LEAD_HTML}'
        f"<section><h2>Days</h2>{_POST_HTML}</section>{_PARTS_HTML}</article></body></html>"
    )

    assert _post_text(page) == [*_LEAD, "Days", *_POST, "Part", _PARTS[0], "Part", _PARTS[1]]


def test_a_title_section_around_the_sections_is_the_article() -> None:
    """Sphinx and Read the Docs nest every heading's section in one section for the page title."""
    page = (
        f'<html><body><div itemprop="articleBody"><section id="trail"><h1>The trail</h1>{_LEAD_HTML}'
        f"<section><h2>Days</h2>{_POST_HTML}</section>{_PARTS_HTML}</section></div></body></html>"
    )

    paragraphs = _post_text(page)

    assert [text for text in paragraphs if text in (*_LEAD, *_POST, *_PARTS)] == [*_LEAD, *_POST, *_PARTS]


def test_a_formulas_hidden_tex_source_is_dropped() -> None:
    formula = (
        '<span class="mwe-math-element"><span class="mwe-math-mathml-a11y" style="display: none;">'
        "<math><semantics><mrow><mi>E</mi><mo>=</mo><mi>m</mi></mrow>"
        '<annotation encoding="application/x-tex">{\\displaystyle E=m}</annotation></semantics></math></span></span>'
    )
    page = f"<html><body><article>{_POST_HTML}<p>The walker's law is {formula}, as everyone knows.</p></article></body></html>"

    assert _post_text(page) == [*_POST, "The walker's law is E=m, as everyone knows."]


@pytest.mark.parametrize("tag", ["video", "audio"])
def test_a_players_fallback_line_is_dropped(tag: str) -> None:
    player = f'<{tag} controls><source src="a.mp4">Your browser does not support the {tag} tag.</{tag}>'

    assert _post_text(f"<html><body><article>{player}{_POST_HTML}</article></body></html>") == _POST


_THAI = [
    "มีการสร้างประภาคารแห่งแรกบนเกาะเพื่อช่วยเรือที่แล่นผ่านในเวลากลางคืน",
    "ท่าเรือสร้างเสร็จและมีเรือโดยสารแล่นไปยังแผ่นดินใหญ่ทุกวัน",
    "โรงเรียนแห่งแรกของเกาะเปิดสอนเด็กจากทุกหมู่บ้าน",
]


def _thai_page(section: str) -> list[str]:
    body = "".join(f"<p>{text} {text} {text}</p>" for text in _THAI)
    page = (
        f"<html><body><div><section><p>{_THAI[0]}</p></section><section><h2>เกาะ</h2>{body}</section>"
        f"<section><h2>ประวัติ</h2>{section}</section></div></body></html>"
    )
    article = extract_article(page, "https://th.example.org/wiki/x", rules=get_profile("th").sentence_rules)
    return article.text.split("\n\n")


def test_thai_prose_cells_and_lists_are_kept_without_a_full_stop() -> None:
    """Thai ends a sentence on a space, so its prose is told by length."""
    rows = "".join(f"<tr><td>พ.ศ. {2400 + n}</td><td>{text}</td></tr>" for n, text in enumerate(_THAI))
    table = f"<table><tr><th>ปี</th><th>เหตุการณ์</th></tr>{rows}</table>"
    items = "".join(f"<li>{text}</li>" for text in _THAI)

    assert _thai_page(f"<p>{_THAI[0]}</p>{table}")[-4:] == [_THAI[0], *_THAI]
    assert _thai_page(f"<ul>{items}</ul>")[-4:] == ["ประวัติ", *_THAI]


def test_thai_figures_and_link_lists_are_still_dropped() -> None:
    table = "<table><tr><th>เดือน</th><th>ฝน</th></tr><tr><td>มกราคม</td><td>12</td></tr></table>"
    links = "".join(f'<li><a href="/{n}">{text}</a></li>' for n, text in enumerate(_THAI))

    assert "มกราคม" not in _thai_page(f"<p>{_THAI[0]}</p>{table}")
    assert "ประวัติ" not in _thai_page(f"<ul>{links}</ul>")


def test_source_label_with_only_a_site() -> None:
    assert WebArticle(url="u", title="", site="example.com", text="x").source_label == "example.com"


@pytest.mark.parametrize(
    ("text", "ok"),
    [
        ("https://example.com/a", True),
        ("http://example.com", True),
        ("  https://example.com/a  ", True),
        ("example.com/a", False),
        ("ftp://example.com/a", False),
        ("https://", False),
        ("https://[::1", False),
    ],
)
def test_is_web_url(text: str, ok: bool) -> None:
    assert is_web_url(text) is ok


def test_parse_url_lines_keeps_order_drops_blanks_and_repeats() -> None:
    box = "https://a.example/x\n\n  example.com\nhttps://a.example/x\nftp://f.example/y\nhttp://b.example\n"

    assert parse_url_lines(box) == (
        ["https://a.example/x", "http://b.example"],
        ["example.com", "ftp://f.example/y"],
    )


# --------------------------------------------------------------------------- #
# Fetching, over a fake session (never the network)
# --------------------------------------------------------------------------- #


class _FakeResponse:
    def __init__(self, body: bytes, *, status: int = 200, content_type: str = "text/html", url: str = "") -> None:
        self.status_code = status
        self.headers = requests.structures.CaseInsensitiveDict({"Content-Type": content_type} if content_type else {})
        self.url = url
        self._body = body
        self.closed = False

    def iter_content(self, chunk_size: int):
        for start in range(0, len(self._body), chunk_size):
            yield self._body[start : start + chunk_size]

    def close(self) -> None:
        self.closed = True


class _FakeSession:
    def __init__(self, *responses: _FakeResponse | Exception) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    def get(self, url: str, **kwargs):
        self.calls.append((url, kwargs))
        answer = self._responses.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def close(self) -> None:
        self.closed = True


def test_fetch_decodes_by_the_pages_meta_charset() -> None:
    page = _NEWS_JA.replace('<?xml version="1.0" encoding="utf-8"?>\n', "").replace(
        "<head>", '<head><meta charset="shift_jis">'
    )
    response = _FakeResponse(page.encode("cp932"), url="https://www.example.com/neko")
    session = _FakeSession(response)

    article = fetch_article("https://www.example.com/neko", session=session)

    assert article.text == _ARTICLE_JA
    assert article.url == "https://www.example.com/neko"
    assert response.closed is True
    assert session.closed is False  # a caller's session stays open
    url, kwargs = session.calls[0]
    assert url == "https://www.example.com/neko"
    assert kwargs["stream"] is True and kwargs["timeout"] == (10, 30)


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        ("<html><p>héllo</p></html>", "text/html; charset=undefined"),
        ('<html><head><meta charset="undefined"></head><p>héllo</p></html>', "text/html"),
    ],
    ids=["header", "meta"],
)
def test_a_charset_named_undefined_falls_through_to_the_next_rung(body: str, content_type: str) -> None:
    """Python's ``undefined`` codec raises a plain UnicodeError on every decode."""
    assert decode_page(body.encode("utf-8"), content_type) == body


@pytest.mark.parametrize("label", ["ISO-8859-1", "latin1", "us-ascii"])
@pytest.mark.parametrize("where", ["header", "meta"])
def test_a_declared_latin1_page_decodes_as_windows_1252_like_a_browser(label: str, where: str) -> None:
    """WHATWG maps the Latin-1 and ASCII labels to windows-1252: 0x80-0x9F are curly quotes, not C1."""
    text = "“dit l’homme — x"
    if where == "header":
        raw, content_type = text.encode("cp1252"), f"text/html; charset={label}"
    else:
        raw, content_type = f'<meta charset="{label}"><p>{text}</p>'.encode("cp1252"), "text/html"
        text = f'<meta charset="{label}"><p>{text}</p>'

    assert decode_page(raw, content_type) == text


def test_a_utf8_page_with_one_broken_character_stays_utf8() -> None:
    """A CMS that cuts the description by bytes leaves half a character; a browser replaces only that."""
    body = "<p>" + "Le chemin est long, mais la vue est belle dès l’aube. " * 20 + "</p>"
    raw = b'<html><head><meta charset="utf-8"><meta name="description" content="Au caf\xc3"></head>' + body.encode()

    page = decode_page(raw, "text/html; charset=utf-8")

    assert body in page
    assert page.count("\ufffd") == 1


def test_fetch_prefers_the_header_charset_and_names_the_site_after_redirects() -> None:
    response = _FakeResponse(
        _NEWS_JA.encode("utf-8"), content_type="text/html; charset=UTF-8", url="https://news.example.jp/a/1"
    )

    article = fetch_article("https://example.jp/short", session=_FakeSession(response))

    assert article.site == "news.example.jp"
    assert article.text == _ARTICLE_JA


def test_fetch_without_any_charset_detects_utf8() -> None:
    page = _NEWS_JA.replace('<?xml version="1.0" encoding="utf-8"?>\n', "")
    article = fetch_article("https://example.com/a", session=_FakeSession(_FakeResponse(page.encode("utf-8"))))

    assert article.title == "猫の話"


@pytest.mark.parametrize(("status", "transient"), [(404, False), (403, False), (429, True), (503, True)])
def test_http_errors_say_whether_a_retry_can_help(status: int, transient: bool) -> None:
    session = _FakeSession(_FakeResponse(b"", status=status))

    with pytest.raises(ArticleFetchError) as excinfo:
        fetch_article("https://example.com/a", session=session)

    assert (excinfo.value.reason, excinfo.value.transient) == ("http_status", transient)
    assert str(excinfo.value) == f"https://example.com/a answered HTTP {status}."


def test_a_network_error_is_transient() -> None:
    session = _FakeSession(requests.ConnectionError("connection refused"))

    with pytest.raises(ArticleFetchError) as excinfo:
        fetch_article("https://example.com/a", session=session)

    assert (excinfo.value.reason, excinfo.value.transient) == ("network", True)


def test_a_file_that_is_not_a_web_page_is_refused() -> None:
    session = _FakeSession(_FakeResponse(b"%PDF-1.7", content_type="application/pdf"))

    with pytest.raises(ArticleFetchError) as excinfo:
        fetch_article("https://example.com/a.pdf", session=session)

    assert excinfo.value.reason == "not_html"
    assert str(excinfo.value) == "https://example.com/a.pdf is not a web page (application/pdf)."


def test_a_page_over_the_cap_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_article, "MAX_PAGE_BYTES", 1000)
    session = _FakeSession(_FakeResponse(_NEWS_JA.encode("utf-8")))

    with pytest.raises(ArticleFetchError) as excinfo:
        fetch_article("https://example.com/a", session=session)

    assert excinfo.value.reason == "too_large"


def test_an_invalid_address_never_reaches_the_session() -> None:
    session = _FakeSession()

    with pytest.raises(ArticleFetchError) as excinfo:
        fetch_article("example.com/a", session=session)

    assert excinfo.value.reason == "invalid_url"
    assert session.calls == []


def _record_sends(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str]]:
    """Answer every request a real ``requests.Session`` sends with a page; record (session id, User-Agent)."""
    sent: list[tuple[int, str]] = []

    def send(self: requests.Session, request: requests.PreparedRequest, **kwargs) -> _FakeResponse:
        sent.append((id(self), request.headers["User-Agent"]))
        return _FakeResponse(_NEWS_JA.encode("utf-8"), url=str(request.url))

    def browser_session() -> requests.Session:
        raise AssertionError("web pages are fetched under Anki Miner's own User-Agent")

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr(audio_fetch_common, "new_browser_session", browser_session)
    return sent


def test_an_own_session_names_anki_miner_not_a_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wikipedia answers a bot under a browser's User-Agent with HTTP 429."""
    sent = _record_sends(monkeypatch)

    fetch_article("https://ja.example.org/wiki/neko")

    assert [agent for _session, agent in sent] == [resource_updates._USER_AGENT]
    assert resource_updates._USER_AGENT.startswith("anki-miner ")


def test_fetch_articles_sends_every_address_over_one_named_session(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _record_sends(monkeypatch)

    fetch_articles(["https://a.example/1", "https://b.example/2"])

    assert [agent for _session, agent in sent] == [resource_updates._USER_AGENT] * 2
    assert len({session for session, _agent in sent}) == 1


def test_fetch_articles_keeps_going_after_a_failure() -> None:
    page = _NEWS_JA.encode("utf-8")
    session = _FakeSession(_FakeResponse(page), requests.Timeout("slow"), _FakeResponse(page))

    results = fetch_articles(["https://a.example/1", "https://b.example/2", "https://c.example/3"], session=session)

    assert [type(r).__name__ for r in results] == ["WebArticle", "ArticleFetchError", "WebArticle"]
    assert isinstance(results[1], ArticleFetchError) and results[1].url == "https://b.example/2"


@pytest.mark.parametrize("host", ["www..example.com", "a" * 64 + ".example.com"])
def test_a_host_no_name_lookup_accepts_costs_only_its_own_address(host: str) -> None:
    """urllib3 rejects the host with an error of its own, before any lookup; requests lets it through."""
    session = requests.Session()
    session.trust_env = False  # a proxy would take the bad host's request

    results = fetch_articles([f"https://{host}/a"], session=session)

    assert isinstance(results[0], ArticleFetchError)
    assert (results[0].reason, results[0].transient) == ("invalid_url", False)
