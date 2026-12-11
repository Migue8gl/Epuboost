"""The safety net: a book is either the same book after optimizing, or left alone."""

from __future__ import annotations

import io
import zipfile
import sys
from pathlib import Path

import pytest

from conftest import CONTAINER, write_epub
from epuboost.epub import Book, Unsupported, _real_name, parse_xml, serialize_xhtml
from epuboost.fonts import _strip_rules, needs_own_fonts
from epuboost.optimize import Settings, optimize
from epuboost.verify import difference, view

import tinycss2
from PIL import Image

optimize_module = sys.modules["epuboost.optimize"]  # `epuboost.optimize` itself is the function


def rewrite(src: Path, dest: Path, change) -> None:
    """Copy an EPUB, passing every (name, data) through `change` (None drops the file)."""
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dest, "w") as zout:
        for info in zin.infolist():
            out = change(info.filename, zin.read(info))
            if out is not None:
                name, data = out
                zout.writestr(name, data, info.compress_type)


@pytest.fixture
def book(tmp_path: Path) -> Path:
    path = tmp_path / "book.epub"
    write_epub(path)
    return path


def test_a_step_that_changes_the_text_is_undone(book: Path, tmp_path: Path, monkeypatch) -> None:
    def lossy_split(b: Book, limit: int, log: list[str], max_pictures: int | None = None) -> None:
        path = "OEBPS/text/chapter2.xhtml"
        b.write(path, b.files[path].replace(b"Back to", b"Gone to"))
        log.append("split everything")

    monkeypatch.setattr(optimize_module, "split_large_files", lossy_split)
    result = optimize(str(book), str(tmp_path / "out.epub"), Settings())

    assert result.status == "optimized" and result.warnings == ["split"]
    assert any("skipped the split step: the text would change" in line for line in result.log)
    assert "split everything" not in result.log
    with zipfile.ZipFile(tmp_path / "out.epub") as zf:
        assert b"Back to" in zf.read("OEBPS/text/chapter2.xhtml")
        assert not any("_split" in n for n in zf.namelist())
        assert "OEBPS/images/cover.jpg" in zf.namelist()  # the steps before it stand


def test_a_step_that_crashes_is_undone(book: Path, tmp_path: Path, monkeypatch) -> None:
    def boom(*args) -> None:
        raise ValueError("no")

    monkeypatch.setattr(optimize_module, "optimize_images", boom)
    result = optimize(str(book), str(tmp_path / "out.epub"), Settings())

    assert result.status == "optimized" and result.warnings == ["images"]
    with zipfile.ZipFile(tmp_path / "out.epub") as zf:
        assert "OEBPS/images/cover.webp" in zf.namelist()


def test_view_sees_broken_links_and_missing_pictures(book: Path) -> None:
    b = Book(str(book))
    before = view(b)
    assert difference(before, view(b), b) is None

    path = "OEBPS/text/chapter2.xhtml"
    original = b.files[path]
    b.files[path] = original.replace(b"chapter1.xhtml#s3", b"chapter1.xhtml#nowhere")
    assert "links would break" in difference(before, view(b), b)
    b.files[path] = original
    del b.files["OEBPS/images/cover.webp"]
    assert "pictures would break" in difference(before, view(b), b)


def test_drm_is_refused(book: Path, tmp_path: Path) -> None:
    encryption = (
        b'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
        b'xmlns:enc="http://www.w3.org/2001/04/xmlenc#"><enc:EncryptedData><enc:CipherData>'
        b'<enc:CipherReference URI="OEBPS/text/chapter2.xhtml"/></enc:CipherData></enc:EncryptedData></encryption>'
    )
    locked = tmp_path / "locked.epub"
    with zipfile.ZipFile(book) as zin, zipfile.ZipFile(locked, "w") as zout:
        for info in zin.infolist():
            zout.writestr(info.filename, zin.read(info), info.compress_type)
        zout.writestr("META-INF/encryption.xml", encryption)

    result = optimize(str(locked), str(tmp_path / "out.epub"), Settings())

    assert result.status == "error" and "DRM" in result.log[-1]
    assert not (tmp_path / "out.epub").exists()


def test_utf8_names_stored_without_the_flag() -> None:
    # Old zip tools write UTF-8 names without setting the flag; zipfile reads them as cp437, and
    # the chapter would look missing and be dropped from the spine.
    info = zipfile.ZipInfo("x")
    info.filename = "OEBPS/capítulo.xhtml".encode("utf-8").decode("cp437")
    info.flag_bits = 0
    assert _real_name(info) == "OEBPS/capítulo.xhtml"
    info.filename, info.flag_bits = "OEBPS/capítulo.xhtml", 0x800
    assert _real_name(info) == "OEBPS/capítulo.xhtml"
    info.filename, info.flag_bits = "OEBPS/año±.xhtml", 0  # really cp437: not valid UTF-8 once encoded back
    assert _real_name(info) == "OEBPS/año±.xhtml"


def test_zip_bombs_and_non_books_are_refused(book: Path, tmp_path: Path) -> None:
    with pytest.raises(Unsupported):
        Book(str(book), max_bytes=1000)
    plain = tmp_path / "plain.epub"
    with zipfile.ZipFile(plain, "w") as zf:
        zf.writestr("hello.txt", "hi")
    assert optimize(str(plain), str(tmp_path / "out.epub"), Settings()).status == "error"


def test_the_navigation_document_is_never_split(book: Path, tmp_path: Path) -> None:
    entries = "".join(f'<li><a href="text/chapter2.xhtml">Entry {n} {"x" * 200}</a></li>' for n in range(600))
    big = tmp_path / "big.epub"
    rewrite(book, big, lambda name, data: (
        name, data.replace(b"</body>", f'<nav epub:type="landmarks"><ol>{entries}</ol></nav></body>'.encode())
        if name.endswith("nav.xhtml") else data))

    optimize(str(big), str(tmp_path / "out.epub"), Settings())

    with zipfile.ZipFile(tmp_path / "out.epub") as zf:
        assert not any(n.startswith("OEBPS/nav_split") for n in zf.namelist())
        assert any(n.startswith("OEBPS/text/chapter1_split") for n in zf.namelist())


def test_broken_css_does_not_stop_the_book() -> None:
    rules = tinycss2.parse_stylesheet("p { color: red } @font-face { font-family: X; src: url(x.ttf) } ]]",
                                      skip_comments=False, skip_whitespace=False)
    out, changed = _strip_rules(rules)
    assert changed and "@font-face" not in out and "color: red" in out


def test_code_fonts_stay_monospace() -> None:
    rules = tinycss2.parse_stylesheet(".code { font-family: 'Courier New' } .c2 { font-family: Ubuntu Mono, Arial } p { font-family: Georgia }")
    out, _ = _strip_rules(rules)
    assert out.count("font-family: monospace") == 2 and "Georgia" not in out


def test_symbol_fonts_are_kept(book: Path, tmp_path: Path) -> None:
    icons = tmp_path / "icons.epub"
    rewrite(book, icons, lambda name, data: (
        name, data.replace(b"<p>Hidden", "<p></p><p>Hidden".encode()) if name.endswith("chapter2.xhtml") else data))
    assert needs_own_fonts(Book(str(icons))) and not needs_own_fonts(Book(str(book)))

    result = optimize(str(icons), str(tmp_path / "out.epub"), Settings())

    assert any("fonts kept" in line for line in result.log)
    with zipfile.ZipFile(tmp_path / "out.epub") as zf:
        assert "OEBPS/fonts/fancy.ttf" in zf.namelist()


def test_serializing_adds_no_content_type_meta() -> None:
    doc = (b'<!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml"><head><meta charset="utf-8"/>'
           b"<title>t</title></head><body><p>x</p></body></html>")
    assert b"http-equiv" not in serialize_xhtml(parse_xml(doc))
    kept = doc.replace(b'<meta charset="utf-8"/>', b'<meta http-equiv="Content-Type" content="text/html; charset=utf-8"/>')
    assert b"http-equiv" in serialize_xhtml(parse_xml(kept))


def test_16_bit_grays_are_scaled_not_clipped() -> None:
    import io

    from PIL import Image, ImageStat

    from epuboost.images import _optimize_image

    img = Image.new("I;16", (64, 64))
    img.putdata([i * 16 for i in range(4096)])  # an even ramp from black to white
    buf = io.BytesIO()
    img.resize((2000, 2000)).save(buf, "PNG")

    data, fmt = _optimize_image(buf.getvalue(), (1264, 1680), False, 85)

    out = Image.open(io.BytesIO(data))
    assert out.mode == "L" and 110 < ImageStat.Stat(out).mean[0] < 145  # clipped, it was 254


def test_diagrams_get_a_palette_and_photographs_do_not() -> None:
    import io
    import os

    from PIL import Image, ImageDraw, ImageFilter

    from epuboost.images import _as_palette, _optimize_image

    diagram = Image.new("RGB", (900, 600), "white")
    draw = ImageDraw.Draw(diagram)
    for n in range(12):
        draw.rounded_rectangle((40 + 60 * n, 50 + 30 * n, 260 + 60 * n, 150 + 30 * n), 12, fill=(40 + 15 * n, 90, 200 - 10 * n), outline="black", width=3)
    diagram = diagram.filter(ImageFilter.GaussianBlur(0.8))  # antialiased edges: thousands of colours
    assert _as_palette(diagram) is not None
    buf = io.BytesIO()
    diagram.save(buf, "PNG")
    data, fmt = _optimize_image(buf.getvalue(), (1264, 1680), False, 85)
    assert fmt == "PNG" and Image.open(io.BytesIO(data)).mode == "P" and len(data) < len(buf.getvalue()) * 0.9

    noise = Image.frombytes("RGB", (300, 300), os.urandom(300 * 300 * 3)).filter(ImageFilter.GaussianBlur(2))
    assert _as_palette(noise) is None  # a photograph keeps its colours


def test_chapters_crowded_with_pictures_are_split(tmp_path: Path) -> None:
    # A scanned paper: small in bytes, but every formula is a picture, and Kobo loads them all
    # before it shows the first page of the chapter.
    formula = '<img src="m.png" alt="formula" style="height:1em"/> and '
    lines = "".join(f'<p id="p{n}">Line {n} with {formula * 6}words.</p>' for n in range(40))
    body = f'<h2>Results</h2><p>See <a href="#p39">the last line</a>.</p>{lines}'
    opf = """<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">x</dc:identifier></metadata>
  <manifest>
    <item id="ch" href="ch.xhtml" media-type="application/xhtml+xml"/>
    <item id="m" href="m.png" media-type="image/png"/>
  </manifest>
  <spine><itemref idref="ch"/></spine>
</package>"""
    chapter = f"""<?xml version="1.0"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>{body}</body></html>"""
    assert len(chapter) < 80 * 1024  # only the pictures call for a split
    png = io.BytesIO()
    Image.new("L", (30, 20)).save(png, "PNG")
    src = tmp_path / "crowded.epub"
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", CONTAINER)
        zf.writestr("OEBPS/content.opf", opf)
        zf.writestr("OEBPS/ch.xhtml", chapter)
        zf.writestr("OEBPS/m.png", png.getvalue())

    result = optimize(str(src), str(tmp_path / "out.epub"), Settings(steps=frozenset({"split"})))

    assert result.status == "optimized" and not result.warnings, result.log
    assert any("240 pictures" in line for line in result.log)
    with zipfile.ZipFile(tmp_path / "out.epub") as zf:
        pages = {n[6:]: zf.read(n) for n in zf.namelist() if n.startswith("OEBPS/ch")}
    assert sorted(pages) == ["ch.xhtml", "ch_split001.xhtml", "ch_split002.xhtml", "ch_split003.xhtml"]
    assert all(data.count(b"<img") <= 60 for data in pages.values())
    assert b'href="ch_split003.xhtml#p39"' in pages["ch.xhtml"]
    assert b'id="p39"' in pages["ch_split003.xhtml"]
