"""Fetch a web page and keep its main article text (Reading → Text, ``mine reading``).

An own extractor on ``lxml`` (already a runtime dependency) instead of
trafilatura, which would add about 41 MB to every install (F-14, master plan).
The method is the classic text-density one: drop what is never article text
(scripts, navigation, asides, footers, forms, share and comment blocks,
captions, the figures and labels of data tables), score each paragraph-like
block by its length and punctuation, credit the score to the block's parent
and half to its grandparent (a ``div`` around one block is no parent), discount a container by how much of its text is
link text, and keep the best container's paragraphs. The paragraphs come from
the EPUB loader's own walker (``epub_source._walk_body``), so a web page and a
book chapter break into paragraphs the same way.

No per-site rules (D-008 calls them fragile) and no headless browser: a page
whose article is drawn by JavaScript has no text in its HTML and is reported
as ``no_text``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

import requests
from charset_normalizer import from_bytes
from lxml import etree, html  # type: ignore[import-untyped]
from urllib3.exceptions import LocationValueError

from anki_miner.services.reading._util import _line_join
from anki_miner.services.reading.epub_source import _walk_body
from anki_miner.utils.logging_ext import log_summary
from anki_miner.utils.subtitle_encoding import is_utf8_codec, mostly_utf8
from anki_miner.utils.url_redaction import split_loggable_url

if TYPE_CHECKING:
    from anki_miner.languages.profile import SentenceRules

logger = logging.getLogger(__name__)

#: Fewer article characters than this is a page with no article (a JavaScript
#: shell, a login wall, an index of links).
MIN_ARTICLE_CHARS = 80
#: A block shorter than this scores nothing (a caption, a byline, a button).
_MIN_BLOCK_CHARS = 25

ArticleFailure = Literal["invalid_url", "network", "http_status", "not_html", "too_large", "no_text"]

#: Elements whose whole subtree is never article text.
_DROP_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "nav",
        "aside",
        "footer",
        "form",
        "button",
        "iframe",
        "svg",
        "select",
        "input",
        "textarea",
        "object",
        "embed",
        "canvas",
        "video",
        "audio",
    }
)
_DROP_ROLES = frozenset({"navigation", "banner", "contentinfo", "complementary", "search", "dialog"})
#: class/id words of blocks that are never article text, matched as whole
#: ``-``/``_``/space-separated words so "header-image" or "shadow" never match.
#: The last two lines are MediaWiki's chrome, which any wiki carries: edit
#: links, infoboxes, navigation boxes and breadcrumbs (pathnavbox), footnote
#: markers and lists, sister-project boxes, ``noprint``, its own mark for what
#: is not content, and its picture frames (gallery items, and the thumbnail
#: boxes that hold a caption or a map's labels).
_JUNK_WORD = re.compile(
    r"(?:^|[-_\s])(?:comments?|share|sharing|social|related|recommend(?:ed|ations)?|promo|advert(?:isement)?|ads?"
    r"|cookies?|consent|newsletter|subscribe|sidebar|breadcrumbs?|menu|nav|navbar|footer|masthead|popup|modal"
    r"|editsection|infobox|(?:path)?navbox|references?|reflist|noprint|sistersitebox"
    r"|gallerybox|gallerycaption|thumbinner)(?:$|[-_\s])",
    re.IGNORECASE,
)
#: MediaWiki's class for a notice about the article ("this section needs
#: sources", "some browsers cannot show these characters"). Elsewhere the same
#: class can hold the article's own title (every Aozora Bunko page), so a box
#: with a heading in it stays.
_NOTICE_CLASS = "metadata"
_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
#: Blocks whose own text scores for their container. A ``div`` with no block
#: inside it scores too: many pages write paragraphs as ``div`` + ``br``.
_SCORED_TAGS = frozenset({"p", "pre", "blockquote", "td", "dd"})
_BLOCK_TAGS = frozenset(
    {"p", "div", "section", "article", "ul", "ol", "table", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6"}
)
_PUNCTUATION = re.compile(r"[,.!?;:、。，．！？；：]")
#: A sentence end: a full stop, question or exclamation mark. The ASCII ones
#: only after a word of two letters or more and before a space, a closing mark
#: or the end, so "25.3", "F. catus" and "example.com" hold none.
_SENTENCE_END = re.compile(r"[。｡．！？؟۔।။។]|(?<=\w\w)[.!?](?=$|[\s\"'”’»)\]])")
#: Text that ends on a number, give or take a unit ("1959年。", "pp. 67-84.",
#: an ISBN): how a bibliography entry ends, and a sentence seldom does.
_ENDS_ON_NUMBER = re.compile(r"\d\W?\w?\W*$")
_SPACES = re.compile(r"[ \t 　]+")
_XML_DECLARATION = re.compile(r"^\s*<\?xml[^>]*\?>")


@dataclass(frozen=True)
class WebArticle:
    """One fetched article: its address, title, site and plain text.

    ``text`` holds one paragraph per block, separated by a blank line, the
    shape the Text loader splits (``text_source.load``).
    """

    url: str
    title: str
    site: str
    text: str

    @property
    def source_label(self) -> str:
        """The card Source: ``title — site``, or whichever of the two exists."""
        return " — ".join(part for part in (self.title, self.site) if part)


class ArticleFetchError(Exception):
    """A page could not be fetched, or held no article text.

    ``reason`` says which (the GUI words it in the interface language; the
    message is the English text the command line reports). ``transient`` is
    true for a failure a later retry can fix: a network error, HTTP 429 or 5xx.
    ``status`` is the HTTP status of an ``http_status`` failure.
    """

    def __init__(
        self, url: str, reason: ArticleFailure, message: str, *, transient: bool = False, status: int | None = None
    ) -> None:
        super().__init__(message)
        self.url = url
        self.reason: ArticleFailure = reason
        self.transient = transient
        self.status = status


def is_web_url(text: str) -> bool:
    """True for an absolute ``http``/``https`` address with a host."""
    try:
        parts = urlsplit(text.strip())
        host = parts.hostname
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(host)


def parse_url_lines(text: str) -> tuple[list[str], list[str]]:
    """Split a one-address-per-line box into ``(addresses, rejected lines)``.

    Blank lines are ignored, and a repeated address is kept once, in
    first-seen order.
    """
    urls: list[str] = []
    rejected: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not is_web_url(line):
            rejected.append(line)
        elif line not in urls:
            urls.append(line)
    return urls, rejected


def _site(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _clean(text: str) -> str:
    return _SPACES.sub(" ", text).strip()


def _title(doc) -> str:
    for xpath in ('//meta[@property="og:title"]/@content', '//meta[@name="twitter:title"]/@content'):
        found = doc.xpath(xpath)
        if found and _clean(str(found[0])):
            return _clean(str(found[0]))
    titles = doc.xpath("//title")
    if titles and _clean(titles[0].text_content()):
        return _clean(titles[0].text_content())
    headings = doc.xpath("//h1")
    return _clean(headings[0].text_content()) if headings else ""


def _is_junk(el, *, by_marker: bool) -> bool:
    if not isinstance(el.tag, str):
        return False
    if el.tag.lower() in _DROP_TAGS:
        return True
    if (el.get("role") or "").lower() in _DROP_ROLES:
        return True
    if el.get("aria-hidden") == "true" or el.get("hidden") is not None:
        return True
    if not by_marker:
        return False
    if el.tag.lower() == "figcaption":
        return True
    if _NOTICE_CLASS in (el.get("class") or "").split() and next(el.iter(*_HEADINGS), None) is None:
        return True
    marker = f"{el.get('class') or ''} {el.get('id') or ''}"
    return _JUNK_WORD.search(marker) is not None


def _drop_junk(body, *, by_marker: bool) -> None:
    for el in list(body.iter()):
        if el is body or el.getparent() is None:
            continue
        if _is_junk(el, by_marker=by_marker):
            el.drop_tree()


def _holds_sentence(text: str, rules: SentenceRules | None) -> bool:
    """True when ``text`` holds a sentence: a sentence end, however short the text.

    A language that ends a sentence on a space (Thai) writes no mark to look
    for, so there a text as long as a scoring block counts too.
    """
    if _SENTENCE_END.search(text):
        return True
    return rules is not None and rules.split_on_whitespace and len(text) >= _MIN_BLOCK_CHARS


def _drop_data_cells(body, rules: SentenceRules | None) -> None:
    """Drop the cells of each data table under ``body``, but for those that hold prose.

    Old sites lay the article out in a table, so a table is told by its shape,
    never dropped for being one. It is a layout table, and stays whole, when
    one cell holds at least half of its text (the article beside a menu, a
    quotation between its marks), or when it has neither a header cell nor a
    caption and prose cells hold at least half. Any other is a data table: its
    figures and labels go, and a cell of prose (the "what happened" column of
    a chronology) stays. Prose is a cell that holds a sentence, however short
    (:func:`_holds_sentence`): 猫が好きです。 is one. Nested tables are settled first.
    """
    for table in reversed(list(body.iter("table"))):
        texts = {
            cell: _clean(cell.text_content())
            for cell in table.iter("td", "th")
            if next(cell.iterancestors("table")) is table
        }
        total = sum(map(len, texts.values()))
        longest = max(map(len, texts.values()), default=0)
        if longest >= _MIN_BLOCK_CHARS and longest * 2 >= total:
            continue
        prose = {cell for cell, text in texts.items() if _holds_sentence(text, rules)}
        captions = table.findall("caption")
        if not prose:
            table.drop_tree()
            continue
        labelled = bool(captions) or any(cell.tag == "th" for cell in texts)
        if not labelled and sum(len(texts[cell]) for cell in prose) * 2 >= total:
            continue
        for el in [*captions, *(cell for cell in texts if cell not in prose)]:
            el.drop_tree()


def _link_density(el) -> float:
    total = len(_clean(el.text_content()))
    if not total:
        return 1.0
    linked = sum(len(_clean(a.text_content())) for a in el.iter("a"))
    return min(1.0, linked / total)


def _is_leaf_div(el) -> bool:
    if el.tag != "div":
        return False
    return not any(isinstance(child.tag, str) and child.tag.lower() in _BLOCK_TAGS for child in el.iterdescendants())


def _scored_blocks(root) -> Iterator[tuple[Any, float]]:
    """Each block under ``root`` whose own text scores, with its score.

    A block scores 1, plus one per punctuation mark, plus one per 100
    characters up to three.
    """
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        if el.tag.lower() not in _SCORED_TAGS and not _is_leaf_div(el):
            continue
        text = _clean(el.text_content())
        if len(text) >= _MIN_BLOCK_CHARS:
            yield el, 1.0 + len(_PUNCTUATION.findall(text)) + min(len(text) // 100, 3)


def _holds_other_text(parent, el) -> bool:
    """True when ``parent`` holds text outside its child ``el``."""
    if _clean(parent.text or ""):
        return True
    return any(
        _clean(child.tail or "") or (child is not el and isinstance(child.tag, str) and _clean(child.text_content()))
        for child in parent
    )


def _holder(el, body):
    """The parent of ``el``, past each ``div`` that holds no text but ``el``'s (at most ``body``).

    A box around one paragraph is part of the paragraph, not what holds the
    article: BBC News wraps each one in three divs of its own, and credit that
    stopped on those boxes kept only the longest paragraph of the page. Only
    ``div`` boxes: a table row left with one cell must keep its credit, or a
    wiki's biggest table outscores the article.
    """
    if el is body:
        return None
    parent = el.getparent()
    while parent is not None and parent.tag == "div" and parent is not body and not _holds_other_text(parent, el):
        el, parent = parent, parent.getparent()
    return parent


def _best_container(body):
    scores: dict[object, float] = {}
    for el, score in _scored_blocks(body):
        parent = _holder(el, body)
        if parent is None:
            continue
        scores[parent] = scores.get(parent, 0.0) + score
        grandparent = _holder(parent, body)
        if grandparent is not None:
            scores[grandparent] = scores.get(grandparent, 0.0) + score / 2
    if not scores:
        return None
    return max(scores, key=lambda el: scores[el] * (1.0 - _link_density(el)))


def _join_sections(container, rules: SentenceRules | None):
    """The article around a ``<section>`` container: its run of sibling sections.

    A page that wraps each heading's part in a ``<section>`` (MediaWiki nests
    them: an h2 section holds its h3 sections) splits the article, so the
    densest (sub)section wins on its own and the lead and every other part are
    lost. From a container that is a section or sits directly in one, climb
    through the enclosing sections to the first ancestor that is not one, and
    take the highest of them that holds a run of sections (two or more): that
    ancestor, or the one section Sphinx puts around a whole page. Keep each section
    whose blocks, each discounted by its link density, add up to one block's
    base score or whose list items are prose (:func:`_is_prose_list`), and judge
    its other children the same way: prose sections and lead paragraphs before
    them stay, and sections of links, bare lists and leftover headings go. A lone section (a blog post's body beside an
    intro or a widget area) is no split article, and the container stays as it
    was.

    A fixed floor, not Readability's fifth of the winner's score: a wiki lead
    is one to four link-heavy paragraphs, weighing 7 to 32 on twelve
    ja.wikipedia articles beside a winning section of 98 to 577, and that
    fraction drops the lead on eleven of them.
    """
    top = container if container.tag == "section" else container.getparent()
    if top is None or top.tag != "section":
        return container
    article = None
    el = top
    while el.tag == "section" and (parent := el.getparent()) is not None:
        if sum(child.tag == "section" for child in parent) >= 2:
            article, top = parent, el
        el = parent
    if article is None:
        return container
    for child in list(article):
        if child is top or not isinstance(child.tag, str):
            continue
        if _link_weight(child) < 1.0 and not _is_prose_list(child, rules):
            child.drop_tree()
    return article


def _link_weight(el) -> float:
    """``el``'s block scores, each discounted by the block's link density."""
    return sum(score * (1.0 - _link_density(block)) for block, score in _scored_blocks(el))


def _is_prose_list(el, rules: SentenceRules | None) -> bool:
    """True when at least two thirds of ``el``'s list items are prose.

    A temple's buildings or a writer's life in dates is written as a list of
    sentences, often short ones ("1985: founds the studio."), so an item needs
    no minimum length. It holds a sentence, is mostly not link text, and does
    not end on a number, which tells it from a bibliography entry. Items are
    counted, not their characters: a "See also" list of links with one long
    remark in it is still a list of links. Over the list sections of 47
    wiki pages the count parts the two kinds: 71 % and up for prose, 59 % and
    down for nearly every "See also", link and book list.
    """
    items = list(el.iter("li"))
    prose = 0
    for item in items:
        text = _clean(item.text_content())
        if _holds_sentence(text, rules) and not _ENDS_ON_NUMBER.search(text) and _link_density(item) < 0.5:
            prose += 1
    return prose > 0 and prose * 3 >= len(items) * 2


def extract_article(page: str, url: str, *, rules: SentenceRules | None = None) -> WebArticle:
    """Keep the main article text of one decoded HTML page.

    ``rules`` is the mining language's sentence policy; it decides how a
    source line wrap inside a paragraph is joined (a space, or nothing for
    CJK) and what counts as a sentence in a table cell or list item. The title
    is ``og:title``, then ``twitter:title``, then ``<title>``, then the first
    ``<h1>``; the site is the host without ``www.``. Raises
    :class:`ArticleFetchError` (``no_text``) when the page holds fewer than
    :data:`MIN_ARTICLE_CHARS` characters of article text.
    """
    try:
        doc = _parse(page)
    except (etree.ParserError, etree.XMLSyntaxError, ValueError) as exc:
        raise ArticleFetchError(url, "no_text", f"No article text found at {url}.") from exc
    title = _title(doc)
    text = _article_text(doc, rules, by_marker=True)
    if len(text) < MIN_ARTICLE_CHARS:
        # A class or id word can sit on a wrapper around the whole article
        # ("container has-sidebar", "page menu-closed"), and dropping it loses
        # the article. Readability retries without that rule the same way.
        text = _article_text(_parse(page), rules, by_marker=False)
    if len(text) < MIN_ARTICLE_CHARS:
        raise ArticleFetchError(url, "no_text", f"No article text found at {url}.")
    return WebArticle(url=url, title=title, site=_site(url), text=text)


def _parse(page: str):
    return html.document_fromstring(_XML_DECLARATION.sub("", page, count=1))


def _article_text(doc, rules: SentenceRules | None, *, by_marker: bool) -> str:
    """The best container's paragraphs, one blank line apart (mutates ``doc``).

    ``by_marker`` also drops blocks whose class or id names page chrome,
    captions, and the cells of data tables.
    """
    body = doc.find("body")
    if body is None:
        body = doc
    _drop_junk(body, by_marker=by_marker)
    if by_marker:
        _drop_data_cells(body, rules)
    container = _best_container(body)
    if container is None:
        return ""
    walked, _images = _walk_body(_join_sections(container, rules), line_join=_line_join(rules))
    return "\n\n".join(cleaned for cleaned in (_clean(p) for p in walked) if cleaned)


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #

#: Largest page body read. A long article is well under 1 MiB of HTML.
MAX_PAGE_BYTES = 5 * 1024 * 1024
#: (connect, read) timeout in seconds.
_TIMEOUT = (10, 30)
_ACCEPT = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5"
_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_.:-]+)""", re.IGNORECASE)


# The WHATWG Encoding Standard labels a browser decodes as a different codec:
# a page that says Latin-1 or ASCII is read as windows-1252, so its bytes
# 0x80-0x9F are curly quotes and dashes, not C1 control characters.
_WHATWG_LABEL_CODECS = {
    "iso-8859-1": "cp1252",
    "iso8859-1": "cp1252",
    "iso_8859-1": "cp1252",
    "latin1": "cp1252",
    "l1": "cp1252",
    "us-ascii": "cp1252",
    "ascii": "cp1252",
    "iso-8859-9": "cp1254",
    "latin5": "cp1254",
    "tis-620": "cp874",
    "iso-8859-11": "cp874",
}


def _declared_charset(content_type: str) -> str | None:
    for param in content_type.split(";")[1:]:
        key, _, value = param.partition("=")
        if key.strip().lower() == "charset" and value.strip().strip("\"'"):
            return value.strip().strip("\"'")
    return None


def decode_page(raw: bytes, content_type: str = "") -> str:
    """Decode a page body: a UTF-8 BOM, the header's charset, ``<meta charset>``, then detection.

    A named charset that is unknown or does not fit the bytes falls through to
    the next rung, but a page named UTF-8 that is UTF-8 save a few stray bytes
    (a description cut in mid-character) stays UTF-8, or detection garbles
    every accent on it; charset-normalizer (already a dependency) is the last
    guess, and UTF-8 with replacement characters the floor.
    """
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    candidates: list[str] = []
    declared = _declared_charset(content_type)
    if declared:
        candidates.append(declared)
    meta = _META_CHARSET.search(raw[:4096])
    if meta:
        candidates.append(meta.group(1).decode("ascii", errors="replace"))
    for encoding in candidates:
        encoding = _WHATWG_LABEL_CODECS.get(encoding.strip().lower(), encoding)
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeError):  # UnicodeError: the "undefined" codec
            if is_utf8_codec(encoding) and mostly_utf8(raw):
                return raw.decode("utf-8", errors="replace")
    best = from_bytes(raw).best()
    if best is not None:
        return str(best)
    return raw.decode("utf-8", errors="replace")


def _loggable_host(url: str) -> str:
    split = split_loggable_url(url)
    return split[1] if split is not None else "<redacted>"


def _new_session() -> requests.Session:
    """A session whose User-Agent names Anki Miner, not a browser.

    Wikimedia's User-Agent policy treats bot-like traffic under a browser's
    User-Agent as malicious, and Wikipedia answered the spoofed Chrome string
    with HTTP 429. The honest one gets the same answer as Chrome from the news
    and blog sites probed with it.
    """
    # Imported here: resource_updates loads the dictionary importers.
    from anki_miner.services.resource_updates import _USER_AGENT

    session = requests.Session()
    session.headers.update({"User-Agent": _USER_AGENT})
    return session


def _read_capped(response: requests.Response, url: str) -> bytes:
    chunks: list[bytes] = []
    size = 0
    try:
        for chunk in response.iter_content(chunk_size=64 * 1024):
            size += len(chunk)
            if size > MAX_PAGE_BYTES:
                raise ArticleFetchError(url, "too_large", f"{url} is too large to read (over 5 MB).")
            chunks.append(chunk)
    except requests.RequestException as exc:
        raise ArticleFetchError(url, "network", f"Could not read {url}: {exc}", transient=True) from exc
    return b"".join(chunks)


def fetch_article(
    url: str,
    *,
    rules: SentenceRules | None = None,
    session: requests.Session | None = None,
) -> WebArticle:
    """Fetch ``url`` and keep its article text (see :func:`extract_article`).

    ``requests`` honours the system proxy settings (``HTTP(S)_PROXY``) the
    way every other fetcher in the app does, and a frozen build's TLS trust
    comes from the boot-time truststore injection. Without a ``session`` one
    session (:func:`_new_session`) is opened and closed here. Raises
    :class:`ArticleFetchError`; the article's ``url`` is the address after
    redirects, which also names the site.
    """
    if not is_web_url(url):
        raise ArticleFetchError(url, "invalid_url", f"Not a web address: {url}")
    own_session = session is None
    if session is None:
        session = _new_session()
    host = _loggable_host(url)
    try:
        try:
            response = session.get(url, timeout=_TIMEOUT, stream=True, headers={"Accept": _ACCEPT})
        except LocationValueError as exc:
            # A host with an empty or over-long label ("www..example.com"), which
            # requests passes on and does not turn into an error of its own.
            log_summary(logger, "Web article fetch failed", level=logging.WARNING, host=host, error=type(exc).__name__)
            raise ArticleFetchError(url, "invalid_url", f"Not a web address: {url}") from exc
        except requests.RequestException as exc:
            log_summary(logger, "Web article fetch failed", level=logging.WARNING, host=host, error=type(exc).__name__)
            raise ArticleFetchError(url, "network", f"Could not reach {url}: {exc}", transient=True) from exc
        try:
            status = int(response.status_code)
            if status >= 400:
                log_summary(logger, "Web article fetch failed", level=logging.WARNING, host=host, status=status)
                raise ArticleFetchError(
                    url,
                    "http_status",
                    f"{url} answered HTTP {status}.",
                    transient=status == 429 or status >= 500,
                    status=status,
                )
            content_type = str(response.headers.get("Content-Type") or "")
            if content_type and not any(kind in content_type.lower() for kind in ("html", "xml")):
                kind = content_type.split(";")[0].strip()
                raise ArticleFetchError(url, "not_html", f"{url} is not a web page ({kind}).")
            raw = _read_capped(response, url)
            final_url = str(getattr(response, "url", "") or url)
        finally:
            response.close()
    finally:
        if own_session:
            session.close()
    article = extract_article(decode_page(raw, content_type), final_url, rules=rules)
    log_summary(logger, "Web article fetched", host=host, bytes=len(raw), chars=len(article.text))
    return article


def fetch_articles(
    urls: Sequence[str],
    *,
    rules: SentenceRules | None = None,
    session: requests.Session | None = None,
) -> list[WebArticle | ArticleFetchError]:
    """Fetch every address in order, over one session.

    A failure takes its address's place in the result instead of stopping the
    rest, so one dead link never costs the other articles.
    """
    own_session = session is None
    if session is None:
        session = _new_session()
    results: list[WebArticle | ArticleFetchError] = []
    try:
        for url in urls:
            try:
                results.append(fetch_article(url, rules=rules, session=session))
            except ArticleFetchError as exc:
                results.append(exc)
    finally:
        if own_session:
            session.close()
    return results
