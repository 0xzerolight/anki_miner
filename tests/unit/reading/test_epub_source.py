"""Tests for the EPUB → ReadingDocument loader.

Every fixture builds a mini ``.epub`` in ``tmp_path`` with ``zipfile`` (a
container + OPF + XHTML strings), so the loader is exercised end-to-end against
real zip bytes with no on-disk sample files.
"""

from __future__ import annotations

import lzma
import zipfile
from pathlib import Path

import pytest

from anki_miner.exceptions import SetupError
from anki_miner.languages.registry import get_profile
from anki_miner.models.reading import ImageRef, ReadingSourceRef
from anki_miner.services.reading.epub_source import load

# --------------------------------------------------------------------------- #
# Fixture builders
# --------------------------------------------------------------------------- #

_CONTAINER = (
    '<?xml version="1.0"?>\n'
    '<container version="1.0" '
    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
    "  <rootfiles>\n"
    '    <rootfile full-path="OEBPS/content.opf" '
    'media-type="application/oebps-package+xml"/>\n'
    "  </rootfiles>\n"
    "</container>\n"
)

# 8-byte PNG signature + filler — passes the magic-byte peek, never decoded.
_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
_JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 32


def _build_epub(tmp_path: Path, files: dict[str, bytes | str], name: str = "book.epub") -> Path:
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", _CONTAINER)
        for arc, data in files.items():
            zf.writestr(arc, data.encode("utf-8") if isinstance(data, str) else data)
    return path


def _ref(path: Path) -> ReadingSourceRef:
    return ReadingSourceRef(kind="epub", path=path, image_root=None, title=path.stem, volume=None)


def _opf(
    manifest_items: list[tuple[str, str, str, str]],
    spine: list[tuple[str, str | None]],
    *,
    title: str | None = "作品タイトル",
    metas: str = "",
    spine_toc: str | None = None,
) -> str:
    man = "\n    ".join(
        f'<item id="{i}" href="{h}" media-type="{mt}"' + (f' properties="{pr}"' if pr else "") + "/>"
        for (i, h, mt, pr) in manifest_items
    )
    sp = "\n    ".join(f'<itemref idref="{ir}"' + (f' linear="{ln}"' if ln else "") + "/>" for (ir, ln) in spine)
    toc_attr = f' toc="{spine_toc}"' if spine_toc else ""
    title_el = f"<dc:title>{title}</dc:title>" if title is not None else ""
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
        'unique-identifier="pub-id">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f"    {title_el}\n"
        "    <dc:creator>著者名</dc:creator>\n"
        f"    {metas}\n"
        "  </metadata>\n"
        f"  <manifest>\n    {man}\n  </manifest>\n"
        f"  <spine{toc_attr}>\n    {sp}\n  </spine>\n"
        "</package>\n"
    )


def _xhtml(body_inner: str, *, epub_type: str | None = None) -> str:
    et = f' epub:type="{epub_type}"' if epub_type else ""
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops">\n'
        "<head><title>x</title></head>\n"
        f"<body{et}>\n{body_inner}\n</body>\n</html>\n"
    )


def _nav(entries: list[tuple[str, str]]) -> str:
    lis = "\n".join(f'<li><a href="{h}">{lbl}</a></li>' for (h, lbl) in entries)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops">\n'
        "<head><title>toc</title></head>\n"
        f'<body>\n<nav epub:type="toc"><ol>{lis}</ol></nav>\n</body>\n</html>\n'
    )


def _ncx(entries: list[tuple[str, str]]) -> str:
    pts = "\n".join(
        f'<navPoint id="np{n}"><navLabel><text>{lbl}</text></navLabel><content src="{src}"/></navPoint>'
        for n, (src, lbl) in enumerate(entries)
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        f"<navMap>{pts}</navMap>\n</ncx>\n"
    )


def _encryption(algorithm: str, uri: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"\n'
        '            xmlns:enc="http://www.w3.org/2001/04/xmlenc#">\n'
        "  <enc:EncryptedData>\n"
        f'    <enc:EncryptionMethod Algorithm="{algorithm}"/>\n'
        "    <enc:CipherData>\n"
        f'      <enc:CipherReference URI="{uri}"/>\n'
        "    </enc:CipherData>\n"
        "  </enc:EncryptedData>\n"
        "</encryption>\n"
    )


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #


def test_basic_load_metadata_spine_and_chapters(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [
                ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
                ("c1", "ch1.xhtml", "application/xhtml+xml", ""),
                ("c2", "ch2.xhtml", "application/xhtml+xml", ""),
            ],
            [("c1", None), ("c2", None)],
        ),
        "OEBPS/nav.xhtml": _nav([("ch1.xhtml", "第一章"), ("ch2.xhtml", "第二章")]),
        "OEBPS/ch1.xhtml": _xhtml("<p>吾輩は猫である。名前はまだ無い。</p>"),
        "OEBPS/ch2.xhtml": _xhtml("<p>どこで生れたか。</p>"),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    assert doc.kind == "book"
    assert doc.series == "Books"
    assert doc.title == "作品タイトル"
    assert doc.episode == "作品タイトル"
    assert [u.text for u in doc.units] == ["吾輩は猫である。", "名前はまだ無い。", "どこで生れたか。"]
    assert [u.index for u in doc.units] == [0, 1, 2]
    assert [u.location_label for u in doc.units] == ["第一章", "第一章", "第二章"]
    assert all(u.image_ref is None for u in doc.units)


def test_ruby_rt_rp_stripped_to_base_text(tmp_path: Path) -> None:
    body = (
        "<p>私は<ruby>漢字<rt>かんじ</rt></ruby>が好きだ。</p>"
        "<p><ruby>本<rp>(</rp><rt>ほん</rt><rp>)</rp></ruby>を読む。</p>"
    )
    files = {
        "OEBPS/content.opf": _opf(
            [("c1", "ch1.xhtml", "application/xhtml+xml", "")],
            [("c1", None)],
        ),
        "OEBPS/ch1.xhtml": _xhtml(body),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    texts = [u.text for u in doc.units]
    assert texts == ["私は漢字が好きだ。", "本を読む。"]
    joined = "".join(texts)
    assert "かんじ" not in joined
    assert "ほん" not in joined
    assert "(" not in joined and ")" not in joined


def test_cover_epub3_property_on_every_unit(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [
                ("cov", "cover.png", "image/png", "cover-image"),
                ("c1", "ch1.xhtml", "application/xhtml+xml", ""),
            ],
            [("c1", None)],
        ),
        "OEBPS/cover.png": _PNG_BYTES,
        "OEBPS/ch1.xhtml": _xhtml("<p>本文一。本文二。</p>"),
    }
    epub_path = _build_epub(tmp_path, files)
    doc = load(_ref(epub_path))

    expected = ImageRef(epub_path, "OEBPS/cover.png")
    assert len(doc.units) == 2
    assert all(u.image_ref == expected for u in doc.units)
    assert doc.warnings == []


def test_cover_epub2_meta_fallback(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [
                ("cover-img", "img/cover.jpg", "image/jpeg", ""),
                ("c1", "ch1.xhtml", "application/xhtml+xml", ""),
            ],
            [("c1", None)],
            metas='<meta name="cover" content="cover-img"/>',
        ),
        "OEBPS/img/cover.jpg": _JPEG_BYTES,
        "OEBPS/ch1.xhtml": _xhtml("<p>本文。</p>"),
    }
    epub_path = _build_epub(tmp_path, files)
    doc = load(_ref(epub_path))

    assert doc.units[0].image_ref == ImageRef(epub_path, "OEBPS/img/cover.jpg")


def test_corrupt_cover_warns_and_mines_without_picture(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [
                ("cov", "cover.svg", "image/svg+xml", "cover-image"),
                ("c1", "ch1.xhtml", "application/xhtml+xml", ""),
            ],
            [("c1", None)],
        ),
        "OEBPS/cover.svg": "<svg xmlns='http://www.w3.org/2000/svg'></svg>",
        "OEBPS/ch1.xhtml": _xhtml("<p>本文。</p>"),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    assert doc.units and all(u.image_ref is None for u in doc.units)
    assert any("cover" in w.lower() for w in doc.warnings)


def test_drm_content_encryption_raises(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [("c1", "ch1.xhtml", "application/xhtml+xml", "")],
            [("c1", None)],
        ),
        "OEBPS/ch1.xhtml": _xhtml("<p>本文。</p>"),
        "META-INF/encryption.xml": _encryption("http://www.w3.org/2001/04/xmlenc#aes256-cbc", "OEBPS/ch1.xhtml"),
    }
    epub_path = _build_epub(tmp_path, files, name="protected.epub")
    with pytest.raises(SetupError) as exc:
        load(_ref(epub_path))
    msg = str(exc.value)
    assert "DRM" in msg
    assert "protected.epub" in msg


def test_font_obfuscation_encryption_proceeds(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [
                ("c1", "ch1.xhtml", "application/xhtml+xml", ""),
                ("font", "fonts/gothic.otf", "font/otf", ""),
            ],
            [("c1", None)],
        ),
        "OEBPS/ch1.xhtml": _xhtml("<p>本文。</p>"),
        "OEBPS/fonts/gothic.otf": b"\x00\x01\x00\x00font",
        "META-INF/encryption.xml": _encryption("http://www.idpf.org/2008/embedding", "OEBPS/fonts/gothic.otf"),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))
    assert [u.text for u in doc.units] == ["本文。"]


def test_font_obfuscation_accepts_extensionless_manifest_font(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [
                ("c1", "ch1.xhtml", "application/xhtml+xml", ""),
                ("font", "fonts/main", "font/otf", ""),
            ],
            [("c1", None)],
        ),
        "OEBPS/ch1.xhtml": _xhtml("<p>本文。</p>"),
        "OEBPS/fonts/main": b"\x00\x01\x00\x00font",
        "META-INF/encryption.xml": _encryption("http://www.idpf.org/2008/embedding", "OEBPS/fonts/main"),
    }

    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.text for u in doc.units] == ["本文。"]


def test_font_obfuscation_accepts_sfnt_media_type(tmp_path: Path) -> None:
    """application/font-sfnt (deprecated EPUB 3.3 alias) counts as a manifest font."""
    files = {
        "OEBPS/content.opf": _opf(
            [
                ("c1", "ch1.xhtml", "application/xhtml+xml", ""),
                ("font", "fonts/main", "application/font-sfnt", ""),
            ],
            [("c1", None)],
        ),
        "OEBPS/ch1.xhtml": _xhtml("<p>本文。</p>"),
        "OEBPS/fonts/main": b"\x00\x01\x00\x00font",
        "META-INF/encryption.xml": _encryption("http://www.idpf.org/2008/embedding", "OEBPS/fonts/main"),
    }

    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.text for u in doc.units] == ["本文。"]


def test_font_obfuscation_rejects_manifest_non_font_with_font_suffix(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [("c1", "chapter.otf", "application/xhtml+xml", "")],
            [("c1", None)],
        ),
        "OEBPS/chapter.otf": _xhtml("<p>本文。</p>"),
        "META-INF/encryption.xml": _encryption("http://www.idpf.org/2008/embedding", "OEBPS/chapter.otf"),
    }
    epub_path = _build_epub(tmp_path, files)

    with pytest.raises(SetupError):
        load(_ref(epub_path))


@pytest.mark.parametrize(
    ("algorithm", "uri", "allowed"),
    [
        ("http://www.idpf.org/2008/embedding", "OEBPS/fonts/gothic.otf", True),
        ("http://www.idpf.org/2008/embedding", "OEBPS/ch1.xhtml", False),
        ("http://www.idpf.org/2008/embedding", "OEBPS/ch1.xhtml#.otf", False),
        ("http://www.idpf.org/2008/embedding", "OEBPS/ch1.xhtml?x=.otf", False),
        ("http://www.w3.org/2001/04/xmlenc#aes256-cbc", "OEBPS/fonts/gothic.otf", False),
        ("http://www.w3.org/2001/04/xmlenc#aes256-cbc", "OEBPS/ch1.xhtml", False),
        (None, None, False),
    ],
    ids=(
        "allowed-font",
        "allowed-xhtml",
        "fragment-disguised-xhtml",
        "query-disguised-xhtml",
        "other-font",
        "other-xhtml",
        "malformed-xml",
    ),
)
def test_epub_encryption_requires_allowed_algorithm_and_font_uri(
    tmp_path: Path,
    algorithm: str | None,
    uri: str | None,
    allowed: bool,
) -> None:
    encryption = (
        _encryption("http://www.idpf.org/2008/embedding", "OEBPS/fonts/gothic.otf").removesuffix("</encryption>\n")
        if algorithm is None or uri is None
        else _encryption(algorithm, uri)
    )
    files = {
        "OEBPS/content.opf": _opf(
            [
                ("c1", "ch1.xhtml", "application/xhtml+xml", ""),
                ("font", "fonts/gothic.otf", "font/otf", ""),
            ],
            [("c1", None)],
        ),
        "OEBPS/ch1.xhtml": _xhtml("<p>本文。</p>"),
        "OEBPS/fonts/gothic.otf": b"\x00\x01\x00\x00font",
        "META-INF/encryption.xml": encryption,
    }
    epub_path = _build_epub(tmp_path, files)

    if allowed:
        assert [unit.text for unit in load(_ref(epub_path)).units] == ["本文。"]
    else:
        with pytest.raises(SetupError):
            load(_ref(epub_path))


def test_gaiji_image_contributes_no_text_and_warns(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [("c1", "ch1.xhtml", "application/xhtml+xml", "")],
            [("c1", None)],
        ),
        "OEBPS/ch1.xhtml": _xhtml('<p>外字<img src="gaiji.png" alt=""/>あり。</p>'),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.text for u in doc.units] == ["外字あり。"]
    assert any("gaiji" in w.lower() for w in doc.warnings)


def test_boilerplate_spine_files_skipped(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [
                ("cov", "p-cover.xhtml", "application/xhtml+xml", ""),
                ("colo", "p-colophon.xhtml", "application/xhtml+xml", ""),
                ("sec", "p-titlepage.xhtml", "application/xhtml+xml", ""),
                ("c1", "p-001.xhtml", "application/xhtml+xml", ""),
            ],
            [("cov", None), ("colo", None), ("sec", None), ("c1", None)],
        ),
        "OEBPS/p-cover.xhtml": _xhtml("<p>表紙テキスト。</p>"),
        "OEBPS/p-colophon.xhtml": _xhtml("<p>奥付テキスト。</p>"),
        "OEBPS/p-titlepage.xhtml": _xhtml("<p>扉テキスト。</p>", epub_type="cover"),
        "OEBPS/p-001.xhtml": _xhtml("<p>本編の一文。</p>"),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    texts = [u.text for u in doc.units]
    assert texts == ["本編の一文。"]
    joined = "".join(texts)
    assert "表紙" not in joined and "奥付" not in joined and "扉" not in joined


def test_boilerplate_name_matching_uses_tokens_not_substrings(tmp_path: Path) -> None:
    # ``protocol`` contains "toc" and ``discover-chapter`` contains "cover" as raw
    # substrings — token matching must mine them, while true boilerplate is skipped.
    files = {
        "OEBPS/content.opf": _opf(
            [
                ("proto", "protocol.xhtml", "application/xhtml+xml", ""),
                ("disc", "discover-chapter.xhtml", "application/xhtml+xml", ""),
                ("toc", "toc.xhtml", "application/xhtml+xml", ""),
                ("colo", "p-colophon.xhtml", "application/xhtml+xml", ""),
                ("ad", "p-ad-001.xhtml", "application/xhtml+xml", ""),
                ("cov", "cover.xhtml", "application/xhtml+xml", ""),
            ],
            [
                ("proto", None),
                ("disc", None),
                ("toc", None),
                ("colo", None),
                ("ad", None),
                ("cov", None),
            ],
        ),
        "OEBPS/protocol.xhtml": _xhtml("<p>プロトコル本文。</p>"),
        "OEBPS/discover-chapter.xhtml": _xhtml("<p>発見の章。</p>"),
        "OEBPS/toc.xhtml": _xhtml("<p>目次テキスト。</p>"),
        "OEBPS/p-colophon.xhtml": _xhtml("<p>奥付テキスト。</p>"),
        "OEBPS/p-ad-001.xhtml": _xhtml("<p>広告テキスト。</p>"),
        "OEBPS/cover.xhtml": _xhtml("<p>表紙テキスト。</p>"),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.text for u in doc.units] == ["プロトコル本文。", "発見の章。"]


def test_pretty_printed_paragraph_collapsed_to_single_line(tmp_path: Path) -> None:
    body = "<p>\n  これは\n  テストの文です。\n</p>"
    files = {
        "OEBPS/content.opf": _opf(
            [("c1", "ch1.xhtml", "application/xhtml+xml", "")],
            [("c1", None)],
        ),
        "OEBPS/ch1.xhtml": _xhtml(body),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.text for u in doc.units] == ["これはテストの文です。"]


def test_unmatched_opener_paragraph_splits_into_sentences(tmp_path: Path) -> None:
    # Shared-splitter fix: a paragraph whose 「 is never closed used to collapse
    # into one over-long unit (same "wall of text" defect as manga); it now
    # splits on the internal 。.
    files = {
        "OEBPS/content.opf": _opf(
            [("c1", "ch1.xhtml", "application/xhtml+xml", "")],
            [("c1", None)],
        ),
        "OEBPS/ch1.xhtml": _xhtml("<p>「あの人は言った。それから去った</p>"),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.text for u in doc.units] == ["「あの人は言った。", "それから去った"]


def test_balanced_quote_with_attribution_stays_one_unit(tmp_path: Path) -> None:
    # A matched 「」 still suppresses its internal terminator: quote plus
    # attribution remains a single mining unit (no over-splitting).
    files = {
        "OEBPS/content.opf": _opf(
            [("c1", "ch1.xhtml", "application/xhtml+xml", "")],
            [("c1", None)],
        ),
        "OEBPS/ch1.xhtml": _xhtml("<p>「行くぞ。」と彼は言った。</p>"),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.text for u in doc.units] == ["「行くぞ。」と彼は言った。"]


def test_chapter_fallback_to_spine_index(tmp_path: Path) -> None:
    # Nav lists only boilerplate labels → fewer than two usable → ch.{i}.
    files = {
        "OEBPS/content.opf": _opf(
            [
                ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
                ("c1", "ch1.xhtml", "application/xhtml+xml", ""),
                ("c2", "ch2.xhtml", "application/xhtml+xml", ""),
            ],
            [("c1", None), ("c2", None)],
        ),
        "OEBPS/nav.xhtml": _nav([("ch1.xhtml", "目次"), ("ch2.xhtml", "表紙")]),
        "OEBPS/ch1.xhtml": _xhtml("<p>一つ目。</p>"),
        "OEBPS/ch2.xhtml": _xhtml("<p>二つ目。</p>"),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.location_label for u in doc.units] == ["ch.0", "ch.1"]


def test_chapters_from_ncx(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [
                ("ncx", "toc.ncx", "application/x-dtbncx+xml", ""),
                ("c1", "ch1.xhtml", "application/xhtml+xml", ""),
                ("c2", "ch2.xhtml", "application/xhtml+xml", ""),
            ],
            [("c1", None), ("c2", None)],
            spine_toc="ncx",
        ),
        "OEBPS/toc.ncx": _ncx([("ch1.xhtml", "序章"), ("ch2.xhtml", "終章")]),
        "OEBPS/ch1.xhtml": _xhtml("<p>はじめ。</p>"),
        "OEBPS/ch2.xhtml": _xhtml("<p>おわり。</p>"),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.location_label for u in doc.units] == ["序章", "終章"]


def test_linear_no_spine_item_skipped(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [
                ("c1", "ch1.xhtml", "application/xhtml+xml", ""),
                ("aux", "aux.xhtml", "application/xhtml+xml", ""),
            ],
            [("c1", None), ("aux", "no")],
        ),
        "OEBPS/ch1.xhtml": _xhtml("<p>本編。</p>"),
        "OEBPS/aux.xhtml": _xhtml("<p>補助資料。</p>"),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.text for u in doc.units] == ["本編。"]


def test_href_percent_encoding_unquoted(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [("c1", "ch%20one.xhtml", "application/xhtml+xml", "")],
            [("c1", None)],
        ),
        "OEBPS/ch one.xhtml": _xhtml("<p>空白入り。</p>"),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.text for u in doc.units] == ["空白入り。"]


def test_u3000_leading_stripped_internal_kept(tmp_path: Path) -> None:
    body = "<p>　インデント有り。</p><p>前　後ろ。</p>"
    files = {
        "OEBPS/content.opf": _opf(
            [("c1", "ch1.xhtml", "application/xhtml+xml", "")],
            [("c1", None)],
        ),
        "OEBPS/ch1.xhtml": _xhtml(body),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    texts = [u.text for u in doc.units]
    assert texts == ["インデント有り。", "前　後ろ。"]


def test_br_splits_paragraphs(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [("c1", "ch1.xhtml", "application/xhtml+xml", "")],
            [("c1", None)],
        ),
        "OEBPS/ch1.xhtml": _xhtml("<p>一行目<br/>二行目。</p>"),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.text for u in doc.units] == ["一行目", "二行目。"]


def test_inline_text_before_a_block_is_its_own_paragraph(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [("c1", "ch1.xhtml", "application/xhtml+xml", "")],
            [("c1", None)],
        ),
        "OEBPS/ch1.xhtml": _xhtml("<div>扉の言葉<p>本文の一行目。</p></div>"),
    }
    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.text for u in doc.units] == ["扉の言葉", "本文の一行目。"]


def test_missing_container_raises(tmp_path: Path) -> None:
    path = tmp_path / "broken.epub"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("OEBPS/content.opf", "<package/>")
    with pytest.raises(SetupError):
        load(_ref(path))


def test_non_zip_raises_setup_error(tmp_path: Path) -> None:
    path = tmp_path / "broken.epub"
    path.write_bytes(b"not a zip")

    with pytest.raises(SetupError, match="not a valid EPUB"):
        load(_ref(path))


def test_missing_declared_opf_raises_setup_error(tmp_path: Path) -> None:
    path = _build_epub(tmp_path, {})

    with pytest.raises(SetupError, match="not a valid EPUB"):
        load(_ref(path))


def test_title_falls_back_to_ref(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [("c1", "ch1.xhtml", "application/xhtml+xml", "")],
            [("c1", None)],
            title=None,
        ),
        "OEBPS/ch1.xhtml": _xhtml("<p>本文。</p>"),
    }
    epub_path = _build_epub(tmp_path, files, name="源氏物語.epub")
    doc = load(_ref(epub_path))

    assert doc.title == "源氏物語"
    assert doc.episode == "源氏物語"


# --------------------------------------------------------------------------- #
# Member-size caps (decompression-bomb guard)
# --------------------------------------------------------------------------- #


def test_load_validates_declared_archive_total(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from anki_miner.services.reading import epub_source

    path = _build_epub(tmp_path, _two_chapter_files("本文です。", "続きです。"))

    def _reject_declared_total(zf: zipfile.ZipFile, tmp_root: Path) -> None:
        assert Path(zf.filename) == path
        assert tmp_root == path.parent
        raise SetupError("declared archive total rejected")

    monkeypatch.setattr(epub_source, "validate_zip_safe", _reject_declared_total, raising=False)

    with pytest.raises(SetupError, match="declared archive total rejected"):
        load(_ref(path))


def test_cumulative_member_budget_rejects_many_spine_documents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from anki_miner.services.reading import epub_source

    chapter_entries = [f"ch{i}.xhtml" for i in range(3)]
    opf = _opf(
        [(f"c{i}", entry, "application/xhtml+xml", "") for i, entry in enumerate(chapter_entries)],
        [(f"c{i}", None) for i in range(3)],
    )
    chapters = {f"OEBPS/{entry}": _xhtml(f"<p>{i}章です。</p>") for i, entry in enumerate(chapter_entries)}
    path = _build_epub(tmp_path, {"OEBPS/content.opf": opf, **chapters})
    first_two = sum(len(chapters[f"OEBPS/{entry}"].encode("utf-8")) for entry in chapter_entries[:2])
    budget = len(_CONTAINER.encode("utf-8")) + len(opf.encode("utf-8")) + first_two
    monkeypatch.setattr(epub_source, "_MAX_TOTAL_MEMBER_BYTES", budget, raising=False)

    with pytest.raises(SetupError, match="is too large to mine"):
        load(_ref(path))


def test_cumulative_member_budget_counts_repeated_spine_idrefs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from anki_miner.services.reading import epub_source

    opf = _opf(
        [("c1", "chapter.xhtml", "application/xhtml+xml", "")],
        [("c1", None), ("c1", None)],
    )
    chapter = _xhtml("<p>繰り返す章です。</p>")
    path = _build_epub(tmp_path, {"OEBPS/content.opf": opf, "OEBPS/chapter.xhtml": chapter})
    budget = len(_CONTAINER.encode("utf-8")) + len(opf.encode("utf-8")) + len(chapter.encode("utf-8"))
    monkeypatch.setattr(epub_source, "_MAX_TOTAL_MEMBER_BYTES", budget, raising=False)
    parse_calls = 0
    real_parse_content = epub_source._parse_content

    def _count_parse_calls(raw: bytes):
        nonlocal parse_calls
        parse_calls += 1
        return real_parse_content(raw)

    monkeypatch.setattr(epub_source, "_parse_content", _count_parse_calls)

    with pytest.raises(SetupError, match="is too large to mine"):
        load(_ref(path))

    assert parse_calls == 1


def _two_chapter_files(ch1_body: str, ch2_body: str) -> dict[str, bytes | str]:
    return {
        "OEBPS/content.opf": _opf(
            [
                ("c1", "ch1.xhtml", "application/xhtml+xml", ""),
                ("c2", "ch2.xhtml", "application/xhtml+xml", ""),
            ],
            [("c1", None), ("c2", None)],
        ),
        "OEBPS/ch1.xhtml": _xhtml(f"<p>{ch1_body}</p>"),
        "OEBPS/ch2.xhtml": _xhtml(f"<p>{ch2_body}</p>"),
    }


def test_oversized_spine_member_skipped_with_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from anki_miner.services.reading import epub_source

    monkeypatch.setattr(epub_source, "_MAX_MEMBER_BYTES", 2048)
    path = _build_epub(tmp_path, _two_chapter_files("あ" * 4000, "短い文です。"))

    doc = load(_ref(path))

    # The oversized chapter is skipped with a warning; the small one still mines.
    assert any("ch1.xhtml" in w and "oversized" in w.lower() for w in doc.warnings), doc.warnings
    texts = [u.text for u in doc.units]
    assert "短い文です。" in texts
    assert not any("あああ" in t for t in texts)


@pytest.mark.parametrize("error", [zipfile.BadZipFile("bad CRC"), lzma.LZMAError("bad stream")])
def test_damaged_epub_member_skipped_book_still_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    from anki_miner.services.reading import epub_source

    path = _build_epub(tmp_path, _two_chapter_files("壊れた章です。", "読める章です。"))
    real_read_member = epub_source._read_member

    def _read_with_damaged_member(zf, entry, epub_path):
        if entry == "OEBPS/ch1.xhtml":
            raise error
        return real_read_member(zf, entry, epub_path)

    monkeypatch.setattr(epub_source, "_read_member", _read_with_damaged_member)

    doc = load(_ref(path))

    assert [unit.text for unit in doc.units] == ["読める章です。"]
    assert len([warning for warning in doc.warnings if "ch1.xhtml" in warning]) == 1


def test_distinct_damaged_members_with_same_basename_each_warn_once(tmp_path: Path, monkeypatch) -> None:
    from anki_miner.services.reading import epub_source

    files = {
        "OEBPS/content.opf": _opf(
            [
                ("c1", "a/ch.xhtml", "application/xhtml+xml", ""),
                ("c2", "b/ch.xhtml", "application/xhtml+xml", ""),
                ("c3", "good.xhtml", "application/xhtml+xml", ""),
            ],
            [("c1", None), ("c2", None), ("c3", None)],
        ),
        "OEBPS/a/ch.xhtml": _xhtml("<p>壊れた一章です。</p>"),
        "OEBPS/b/ch.xhtml": _xhtml("<p>壊れた二章です。</p>"),
        "OEBPS/good.xhtml": _xhtml("<p>読める章です。</p>"),
    }
    path = _build_epub(tmp_path, files)
    real_read_member = epub_source._read_member

    def _read_with_damaged_members(zf, entry, epub_path):
        if entry in {"OEBPS/a/ch.xhtml", "OEBPS/b/ch.xhtml"}:
            raise zipfile.BadZipFile("bad CRC")
        return real_read_member(zf, entry, epub_path)

    monkeypatch.setattr(epub_source, "_read_member", _read_with_damaged_members)

    doc = load(_ref(path))

    assert [unit.text for unit in doc.units] == ["読める章です。"]
    assert len([warning for warning in doc.warnings if "ch.xhtml" in warning]) == 2


def test_oversized_opf_raises_setup_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from anki_miner.services.reading import epub_source

    # Cap above container.xml (~250 B) but below the OPF: structural member
    # over the cap must abort, like the DRM gate.
    monkeypatch.setattr(epub_source, "_MAX_MEMBER_BYTES", 400)
    path = _build_epub(tmp_path, _two_chapter_files("本文です。", "続きです。"))

    with pytest.raises(SetupError):
        load(_ref(path))


def test_oversized_nav_falls_back_to_spine_labels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from anki_miner.services.reading import epub_source

    monkeypatch.setattr(epub_source, "_MAX_MEMBER_BYTES", 4096)
    files = _two_chapter_files("一章の本文です。", "二章の本文です。")
    files["OEBPS/content.opf"] = _opf(
        [
            ("c1", "ch1.xhtml", "application/xhtml+xml", ""),
            ("c2", "ch2.xhtml", "application/xhtml+xml", ""),
            ("nv", "nav.xhtml", "application/xhtml+xml", "nav"),
        ],
        [("c1", None), ("c2", None)],
    )
    # Nav document alone exceeds the cap → chapter labels degrade to spine index.
    files["OEBPS/nav.xhtml"] = _nav([("ch1.xhtml", "第一章" + "あ" * 5000), ("ch2.xhtml", "第二章")])
    path = _build_epub(tmp_path, files)

    doc = load(_ref(path))

    labels = {u.location_label for u in doc.units}
    assert labels == {"ch.0", "ch.1"}, labels


def test_read_member_bounded_read_on_underdeclared_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """A zip whose central directory under-declares a member's size must still
    be stopped by the bounded read (cap+1), not balloon memory."""
    import io
    from types import SimpleNamespace

    from anki_miner.services.reading import epub_source

    monkeypatch.setattr(epub_source, "_MAX_MEMBER_BYTES", 100)

    class _LyingZip:
        def getinfo(self, entry):
            return SimpleNamespace(file_size=10)  # claims tiny...

        def open(self, entry):
            return io.BytesIO(b"x" * 500)  # ...streams big

    with pytest.raises(SetupError):
        epub_source._read_member(_LyingZip(), "chapter.xhtml", Path("book.epub"))


# --------------------------------------------------------------------------- #
# Front/back matter skip (TS-08, R22)
# --------------------------------------------------------------------------- #

_ES_RULES = get_profile("es").sentence_rules


def _matter_book(chapters: int, *, extra: dict[str, str], spine_extra: list[tuple[int, str]]) -> dict[str, str]:
    """``chapters`` Spanish chapters ``c1..cN``; ``spine_extra`` inserts (position, id) matter documents."""
    manifest = [("nav", "nav.xhtml", "application/xhtml+xml", "nav")]
    spine: list[tuple[str, str | None]] = [(f"c{n}", None) for n in range(1, chapters + 1)]
    files: dict[str, str] = {}
    for n in range(1, chapters + 1):
        manifest.append((f"c{n}", f"c{n}.xhtml", "application/xhtml+xml", ""))
        files[f"OEBPS/c{n}.xhtml"] = _xhtml(f"<p>Capítulo {n}. El gato duerme.</p>")
    for position, item_id in spine_extra:
        if item_id != "nav":  # the nav document is already in the manifest
            manifest.append((item_id, f"{item_id}.xhtml", "application/xhtml+xml", ""))
        spine.insert(position, (item_id, None))
    files["OEBPS/content.opf"] = _opf(manifest, spine, title="Libro")
    files.update(extra)
    return files


def _landmarks_nav(chapters: int, landmarks: list[tuple[str, str]]) -> str:
    toc = "".join(f'<li><a href="c{n}.xhtml">Capítulo {n}</a></li>' for n in range(1, chapters + 1))
    marks = "".join(f'<li><a epub:type="{kind}" href="{href}">{kind}</a></li>' for kind, href in landmarks)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">\n'
        "<head><title>nav</title></head>\n<body>\n"
        f'<nav epub:type="toc"><ol>{toc}</ol></nav>\n'
        f'<nav epub:type="landmarks"><ol>{marks}</ol></nav>\n'
        "</body>\n</html>\n"
    )


def _texts(doc) -> list[str]:
    return [u.text for u in doc.units]


def test_a_landmark_copyright_page_at_the_back_is_skipped(tmp_path: Path) -> None:
    files = _matter_book(
        6,
        spine_extra=[(6, "legal")],
        extra={
            "OEBPS/nav.xhtml": _landmarks_nav(6, [("copyright-page", "legal.xhtml")]),
            "OEBPS/legal.xhtml": _xhtml("<p>Editorial Ejemplo. Todos los derechos reservados.</p>"),
        },
    )

    doc = load(_ref(_build_epub(tmp_path, files)), rules=_ES_RULES)

    assert "Todos los derechos reservados." not in _texts(doc)
    assert _texts(doc)[-1] == "El gato duerme."
    assert len(doc.units) == 12


def test_an_epub2_guide_toc_at_the_front_is_skipped(tmp_path: Path) -> None:
    files = _matter_book(
        6,
        spine_extra=[(0, "contents")],
        extra={
            "OEBPS/nav.xhtml": _nav([(f"c{n}.xhtml", f"Capítulo {n}") for n in range(1, 7)]),
            "OEBPS/contents.xhtml": _xhtml("<p>Índice general del libro entero.</p>"),
        },
    )
    files["OEBPS/content.opf"] = files["OEBPS/content.opf"].replace(
        "</package>", '<guide><reference type="toc" title="Índice" href="contents.xhtml"/></guide>\n</package>'
    )

    doc = load(_ref(_build_epub(tmp_path, files)), rules=_ES_RULES)

    assert _texts(doc)[0] == "Capítulo 1."
    assert "Índice general del libro entero." not in _texts(doc)


def test_a_matter_typed_document_in_the_middle_is_kept(tmp_path: Path) -> None:
    """The zone guard: a mis-typed chapter at position 5 of 10 is the work."""
    files = _matter_book(
        9,
        spine_extra=[(5, "odd")],
        extra={
            "OEBPS/nav.xhtml": _landmarks_nav(9, [("copyright-page", "odd.xhtml")]),
            "OEBPS/odd.xhtml": _xhtml("<p>Un capítulo mal etiquetado.</p>", epub_type="index"),
        },
    )

    doc = load(_ref(_build_epub(tmp_path, files)), rules=_ES_RULES)

    assert "Un capítulo mal etiquetado." in _texts(doc)


_NOTICES = [
    "お断り作品の電子書籍化に際し、一部の漢字が略字体で、ルビおよび記号等が異なった表記になっている場合があります。",
    "本作品は縦書きでレイアウトされています。リーディングシステムにより、表示の差が認められることがあります。",
    "本書（電子版）の著作権は、株式会社例に帰属しています。複製・転載することはできません。",
]


def _novel(*pages: str) -> dict[str, str]:
    """A Japanese book of ``pages`` in spine order, none of them marked as front matter."""
    ids = [f"p{n}" for n in range(len(pages))]
    files = {f"OEBPS/{i}.xhtml": _xhtml(f"<p>{page}</p>") for i, page in zip(ids, pages, strict=True)}
    manifest = [(i, f"{i}.xhtml", "application/xhtml+xml", "") for i in ids]
    files["OEBPS/content.opf"] = _opf(manifest, [(i, None) for i in ids], title="本")
    return files


@pytest.mark.parametrize("notice", _NOTICES)
def test_the_e_book_notice_before_the_story_is_skipped_and_said(tmp_path: Path, notice: str) -> None:
    doc = load(
        _ref(_build_epub(tmp_path, _novel("題名", "著者", notice, "猫が寝ている。", "犬が走る。", "鳥が鳴く。")))
    )

    assert _texts(doc) == ["題名", "著者", "猫が寝ている。", "犬が走る。", "鳥が鳴く。"]
    assert doc.warnings == ["Skipped the e-book notice page before the story."]


@pytest.mark.parametrize(
    "pages",
    [
        pytest.param(("猫が寝ている。", "画面に電子書籍が表示された。", "犬が走る。"), id="one-topic"),
        pytest.param(("猫が寝ている。", _NOTICES[1] + "犬が走った。" * 100, "犬が走る。"), id="long-page"),
        pytest.param((*["猫が寝ている。"] * 8, _NOTICES[1]), id="not-an-opening-page"),
        pytest.param((_NOTICES[1],), id="only-page"),
    ],
)
def test_a_page_that_is_not_clearly_the_notice_is_mined(tmp_path: Path, pages: tuple[str, ...]) -> None:
    doc = load(_ref(_build_epub(tmp_path, _novel(*pages))))

    assert "".join(_texts(doc)) == "".join(pages)
    assert doc.warnings == []


def test_a_one_document_book_is_never_skipped(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf([("c1", "c1.xhtml", "application/xhtml+xml", "")], [("c1", None)]),
        "OEBPS/c1.xhtml": _xhtml("<p>Todo el libro en una página.</p>", epub_type="titlepage"),
    }

    doc = load(_ref(_build_epub(tmp_path, files)), rules=_ES_RULES)

    assert _texts(doc) == ["Todo el libro en una página."]


def test_a_matter_href_with_a_fragment_does_not_skip_its_whole_file(tmp_path: Path) -> None:
    """Cover + one main file: guide and landmark ``toc`` point into the main file, which is still mined.

    With two content documents both positions lie in the zone, so a fragment
    href that marked its whole file would leave the book with no units.
    """
    files = _matter_book(
        1,
        spine_extra=[(0, "front")],
        extra={
            "OEBPS/nav.xhtml": _landmarks_nav(1, [("toc", "c1.xhtml#toc")]),
            "OEBPS/front.xhtml": _xhtml("<p>Portada.</p>", epub_type="cover"),
        },
    )
    files["OEBPS/content.opf"] = files["OEBPS/content.opf"].replace(
        "</package>", '<guide><reference type="toc" title="Índice" href="c1.xhtml#toc"/></guide>\n</package>'
    )

    doc = load(_ref(_build_epub(tmp_path, files)), rules=_ES_RULES)

    assert _texts(doc) == ["Capítulo 1.", "El gato duerme."]


def test_a_body_typed_index_at_the_back_is_skipped(tmp_path: Path) -> None:
    files = _matter_book(
        6,
        spine_extra=[(6, "idx")],
        extra={
            "OEBPS/nav.xhtml": _nav([(f"c{n}.xhtml", f"Capítulo {n}") for n in range(1, 7)]),
            "OEBPS/idx.xhtml": _xhtml("<p>Gato, 12. Perro, 40.</p>", epub_type="backmatter index"),
        },
    )

    doc = load(_ref(_build_epub(tmp_path, files)), rules=_ES_RULES)

    assert "Perro, 40." not in _texts(doc)


def test_a_section_typed_copyright_page_is_skipped(tmp_path: Path) -> None:
    files = _matter_book(
        6,
        spine_extra=[(0, "legal")],
        extra={
            "OEBPS/nav.xhtml": _nav([(f"c{n}.xhtml", f"Capítulo {n}") for n in range(1, 7)]),
            "OEBPS/legal.xhtml": _xhtml(
                '<section epub:type="copyright-page"><p>ISBN 978-0-00-000000-0. Impreso en España.</p></section>'
            ),
        },
    )

    doc = load(_ref(_build_epub(tmp_path, files)), rules=_ES_RULES)

    assert not any("ISBN" in text for text in _texts(doc))


def test_the_nav_document_in_the_spine_is_skipped_through_its_toc_type(tmp_path: Path) -> None:
    files = _matter_book(
        6,
        spine_extra=[(0, "nav")],
        extra={"OEBPS/nav.xhtml": _nav([(f"c{n}.xhtml", f"Capítulo {n}") for n in range(1, 7)])},
    )

    doc = load(_ref(_build_epub(tmp_path, files)), rules=_ES_RULES)

    assert _texts(doc)[0] == "Capítulo 1."
    assert len(doc.units) == 12


def test_a_spine_nav_document_with_landmarks_is_skipped(tmp_path: Path) -> None:
    """A real nav document holds a landmarks nav beside its toc; it is still matter."""
    files = _matter_book(
        6,
        spine_extra=[(0, "nav")],
        extra={"OEBPS/nav.xhtml": _landmarks_nav(6, [("bodymatter", "c1.xhtml")])},
    )

    doc = load(_ref(_build_epub(tmp_path, files)), rules=_ES_RULES)

    assert _texts(doc)[0] == "Capítulo 1."
    assert len(doc.units) == 12


def test_a_file_that_opens_with_a_title_page_section_keeps_its_chapter(tmp_path: Path) -> None:
    """Only a file made entirely of typed matter sections is skipped."""
    files = _matter_book(
        6,
        spine_extra=[(6, "last")],
        extra={
            "OEBPS/nav.xhtml": _nav([(f"c{n}.xhtml", f"Capítulo {n}") for n in range(1, 7)]),
            "OEBPS/last.xhtml": _xhtml(
                '<section epub:type="titlepage"><p>Epílogo.</p></section>' "<section><p>El perro ladra.</p></section>"
            ),
        },
    )

    doc = load(_ref(_build_epub(tmp_path, files)), rules=_ES_RULES)

    assert _texts(doc)[-1] == "El perro ladra."


# --------------------------------------------------------------------------- #
# Author furigana rides on its sentence (SK-31)
# --------------------------------------------------------------------------- #


def test_ruby_pairs_ride_on_the_sentence_that_holds_their_base(tmp_path: Path) -> None:
    body = (
        "<p><ruby>今日<rt>こんにち</rt></ruby>は良い天気だ。"
        "<ruby>漢<rt>かん</rt>字<rt>じ</rt></ruby>を読む。</p>"
        "<p><ruby>本<rp>(</rp><rt>ほん</rt><rp>)</rp></ruby>を買う。</p>"
        "<p>次の文。</p>"
    )
    files = {
        "OEBPS/content.opf": _opf([("c1", "ch1.xhtml", "application/xhtml+xml", "")], [("c1", None)]),
        "OEBPS/ch1.xhtml": _xhtml(body),
    }

    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [(u.text, u.ruby) for u in doc.units] == [
        ("今日は良い天気だ。", (("今日", "こんにち"),)),
        ("漢字を読む。", (("漢字", "かんじ"),)),
        ("本を買う。", (("本", "ほん"),)),
        ("次の文。", ()),
    ]


def test_a_book_without_ruby_has_empty_hints(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf([("c1", "ch1.xhtml", "application/xhtml+xml", "")], [("c1", None)]),
        "OEBPS/ch1.xhtml": _xhtml("<p>El gato duerme. El perro come.</p>"),
    }

    doc = load(_ref(_build_epub(tmp_path, files)), rules=_ES_RULES)

    assert [u.ruby for u in doc.units] == [(), ()]


_XHTML11_DOCTYPE = '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" "http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">\n'


@pytest.mark.parametrize("doctype", [_XHTML11_DOCTYPE, "<!DOCTYPE html>\n"], ids=["xhtml11", "html5"])
def test_named_html_entities_resolve_like_a_reader(tmp_path: Path, doctype: str) -> None:
    """The XML parse leaves undeclared entities unresolved (XXE hardening), so such a file is read as HTML."""
    chapter = _xhtml("<p>dit l&rsquo;homme du caf&eacute;&nbsp;x &amp; y &lt;z&gt;</p>").replace(
        "<html", doctype + "<html", 1
    )
    files = {
        "OEBPS/content.opf": _opf([("c1", "ch1.xhtml", "application/xhtml+xml", "")], [("c1", None)]),
        "OEBPS/ch1.xhtml": chapter,
    }

    doc = load(_ref(_build_epub(tmp_path, files)), rules=_ES_RULES)

    assert [u.text for u in doc.units] == ["dit l’homme du café\u00a0x & y <z>"]


def test_html_syntax_spine_document_keeps_text_after_unclosed_void_elements(tmp_path: Path) -> None:
    chapter = (
        "<html><head><title>x</title></head><body>"
        '<p>朝になった。<br>彼は窓を開けた。</p><p>空は<img src="g.png">青かった。</p>'
        "</body></html>"
    )
    files = {
        "OEBPS/content.opf": _opf([("c1", "ch1.html", "text/html", "")], [("c1", None)]),
        "OEBPS/ch1.html": chapter,
    }

    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.text for u in doc.units] == ["朝になった。", "彼は窓を開けた。", "空は青かった。"]


def test_chapter_labels_follow_fragments_and_carry_over_unlisted_files(tmp_path: Path) -> None:
    files = {
        "OEBPS/content.opf": _opf(
            [
                ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
                ("a", "a.xhtml", "application/xhtml+xml", ""),
                ("a2", "a2.xhtml", "application/xhtml+xml", ""),
                ("b", "b.xhtml", "application/xhtml+xml", ""),
            ],
            [("a", None), ("a2", None), ("b", None)],
        ),
        "OEBPS/nav.xhtml": _nav([("a.xhtml", "第一章"), ("b.xhtml#c2", "第二章"), ("b.xhtml#c3", "第三章")]),
        "OEBPS/a.xhtml": _xhtml("<p>朝に家を出た。</p>"),
        "OEBPS/a2.xhtml": _xhtml("<p>駅まで歩いた。</p>"),
        "OEBPS/b.xhtml": _xhtml('<h1 id="c2">旅</h1><p>電車に乗った。</p><h1 id="c3">帰宅</h1><p>家に帰った。</p>'),
    }

    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [(u.location_label, u.text) for u in doc.units] == [
        ("第一章", "朝に家を出た。"),
        ("第一章", "駅まで歩いた。"),
        ("第二章", "旅"),
        ("第二章", "電車に乗った。"),
        ("第三章", "帰宅"),
        ("第三章", "家に帰った。"),
    ]


def test_a_mathml_formulas_tex_source_is_not_text(tmp_path: Path) -> None:
    formula = (
        '<math xmlns="http://www.w3.org/1998/Math/MathML"><semantics><mrow><mi>E</mi><mo>=</mo><mi>m</mi></mrow>'
        '<annotation encoding="application/x-tex">{\\displaystyle E=m}</annotation></semantics></math>'
    )
    files = {
        "OEBPS/content.opf": _opf([("a", "a.xhtml", "application/xhtml+xml", "")], [("a", None)]),
        "OEBPS/a.xhtml": _xhtml(f"<p>式は{formula}である。</p>"),
    }

    doc = load(_ref(_build_epub(tmp_path, files)))

    assert [u.text for u in doc.units] == ["式はE=mである。"]
