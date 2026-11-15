"""Reading, modifying and writing EPUB containers."""

from __future__ import annotations

import html.entities
import io
import os
import posixpath
import re
import shutil
import tempfile
import zipfile
from urllib.parse import quote, unquote, urlsplit

from lxml import etree

OPF_NS = "http://www.idpf.org/2007/opf"
XHTML_NS = "http://www.w3.org/1999/xhtml"
CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"
ENC_NS = "http://www.w3.org/2001/04/xmlenc#"
NS = {"opf": OPF_NS, "h": XHTML_NS}

MARKER_NAME = "epuboost"
MARKER_VERSION = "2"  # bump when a new fix should reach books already processed in place

XHTML_TYPES = {"application/xhtml+xml", "text/html"}
FONT_EXTS = {".ttf", ".otf", ".woff", ".woff2"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp", ".tif", ".tiff"}
XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
VOID_ELEMENTS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}

_XML_PARSER = etree.XMLParser(resolve_entities=False, huge_tree=True, remove_blank_text=False)
_ENTITY_RE = re.compile(r"&([A-Za-z][A-Za-z0-9]*);")
_XML_DECL_RE = re.compile(r"^\s*<\?xml[^>]*\?>")
_XML_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}
_CSS_URL_RE = re.compile(r"""url\(\s*(['"]?)([^'")]+)\1\s*\)""")
_REF_ATTRS = ("src", "href", "poster", XLINK_HREF)


def _numeric_entity(m: re.Match) -> str:
    name = m.group(1)
    if name in _XML_ENTITIES:
        return m.group(0)
    chars = html.entities.html5.get(name + ";")
    if chars is None:
        return m.group(0)
    return "".join(f"&#{ord(c)};" for c in chars)


def parse_xml(data: bytes) -> etree._ElementTree:
    """Parse XML/XHTML, tolerating HTML named entities like &nbsp;."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return etree.ElementTree(etree.fromstring(data, _XML_PARSER))
    text = _XML_DECL_RE.sub("", text.lstrip("﻿"), count=1)
    text = _ENTITY_RE.sub(_numeric_entity, text)
    return etree.ElementTree(etree.fromstring(text.encode("utf-8"), _XML_PARSER))


_ADDED_META_RE = re.compile(rb"""<meta\s+http-equiv=["']Content-Type["'][^>]*>\s*""", re.I)


# The whole book, not one page of it (a spine item can be pre-paginated on its own).
_FIXED_OPF_RE = re.compile(rb"""property=["']rendition:layout["'][^>]*>\s*pre-paginated""")
_FIXED_APPLE_RE = re.compile(rb"""name=["']fixed-layout["'][^>]*>\s*true""")


class Unsupported(Exception):
    """A book epuboost won't touch (DRM, too big to be a book): reported, never half-done."""


def serialize_xhtml(tree: etree._ElementTree) -> bytes:
    # libxml2 adds a <meta http-equiv="Content-Type"> to XHTML documents that lack one, which
    # epubcheck rejects next to an HTML5 <meta charset>.
    had_meta = any(
        (el.get("http-equiv") or "").lower() == "content-type"
        for el in tree.getroot().iter(f"{{{XHTML_NS}}}meta")
    )
    # Avoid self-closing non-void tags (<a id="x"/>), which HTML parsers misread.
    for el in tree.getroot().iter():
        if (
            isinstance(el.tag, str)
            and el.text is None
            and len(el) == 0
            and etree.QName(el).localname not in VOID_ELEMENTS
        ):
            el.text = ""
    data = etree.tostring(tree, xml_declaration=True, encoding="utf-8")
    return data if had_meta else _ADDED_META_RE.sub(b"", data, count=1)


def serialize_xml(tree: etree._ElementTree) -> bytes:
    return etree.tostring(tree, xml_declaration=True, encoding="utf-8")


def localname(el) -> str:
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def resolve(base_path: str, href: str) -> str | None:
    """Resolve an href found in archive file `base_path` to an archive path.

    Returns None for external URLs and pure fragments.
    """
    parts = urlsplit(href)
    if parts.scheme or parts.netloc or not parts.path:
        return None
    return posixpath.normpath(posixpath.join(posixpath.dirname(base_path), unquote(parts.path)))


def relative_href(from_path: str, to_path: str) -> str:
    start = posixpath.dirname(from_path) or "."
    return quote(posixpath.relpath(to_path, start), safe="/")


def _rewrite_css_urls(css: str, base: str, old: str, new: str) -> str:
    def repl(m: re.Match) -> str:
        if resolve(base, m.group(2)) != old:
            return m.group(0)
        return f"url({m.group(1)}{relative_href(base, new)}{m.group(1)})"
    return _CSS_URL_RE.sub(repl, css)


def _real_name(info: zipfile.ZipInfo) -> str:
    """The entry's name. Old zip tools store UTF-8 names without saying so, and zipfile then
    reads them as cp437: the manifest would point to files that seem to be missing."""
    name = info.filename
    if not info.flag_bits & 0x800 and not name.isascii():
        try:
            name = name.encode("cp437").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return name.replace("\\", "/")


class Book:
    # A book is held in memory: refuse archives that unpack to more than this (a zip bomb, or
    # not a book). `max_bytes=None` lifts the limit.
    MAX_BYTES = 2 << 30
    MAX_FILES = 20_000

    def __init__(self, path: str, max_bytes: int | None = MAX_BYTES):
        self.path = path
        with zipfile.ZipFile(path) as zf:
            entries = [i for i in zf.infolist() if not i.is_dir()]
            if len(entries) > self.MAX_FILES:
                raise Unsupported(f"{len(entries)} files inside: not a book")
            if max_bytes is not None and sum(i.file_size for i in entries) > max_bytes:
                raise Unsupported("unpacks to more than this tool handles")
            if any(i.flag_bits & 0x1 for i in entries):
                raise Unsupported("the zip is password-protected")
            self.infos: dict[str, zipfile.ZipInfo] = {_real_name(i): i for i in entries}
            self.files: dict[str, bytes] = {name: zf.read(info) for name, info in self.infos.items()}
        self.touched: set[str] = set()  # files written by a step
        if "META-INF/container.xml" not in self.files:
            raise Unsupported("not an EPUB (no META-INF/container.xml)")
        container = parse_xml(self.files["META-INF/container.xml"])
        rootfile = container.find(f".//{{{CONTAINER_NS}}}rootfile")
        self.opf_path = unquote(rootfile.get("full-path"))
        self.opf_dir = posixpath.dirname(self.opf_path)
        self.opf = parse_xml(self.files[self.opf_path])
        if self.manifest is None or self.spine is None:
            raise Unsupported("the package file has no manifest or spine")
        self.encrypted = self._encrypted_paths()
        self.changed = False

    def has_drm(self) -> bool:
        """Encrypted text or pictures. Obfuscated fonts alone aren't DRM."""
        return any(posixpath.splitext(p)[1].lower() not in FONT_EXTS for p in self.encrypted) or any(
            name in self.files for name in ("META-INF/rights.xml", "META-INF/sinf.xml"))

    def fixed_layout(self) -> bool:
        """Pages drawn at fixed positions (comics, picture books): fonts and files must stay."""
        display = self.files.get("META-INF/com.apple.ibooks.display-options.xml", b"")
        return bool(
            _FIXED_OPF_RE.search(self.files[self.opf_path]) or _FIXED_APPLE_RE.search(display))

    def is_remote(self, item) -> bool:
        parts = urlsplit(item.get("href", ""))
        return bool(parts.scheme or parts.netloc)

    # -- OPF helpers -----------------------------------------------------

    def _encrypted_paths(self) -> set[str]:
        data = self.files.get("META-INF/encryption.xml")
        if not data:
            return set()
        tree = parse_xml(data)
        return {
            unquote(ref.get("URI"))
            for ref in tree.iter(f"{{{ENC_NS}}}CipherReference")
            if ref.get("URI")
        }

    @property
    def manifest(self):
        return self.opf.find("opf:manifest", NS)

    @property
    def spine(self):
        return self.opf.find("opf:spine", NS)

    def items(self):
        return self.manifest.findall("opf:item", NS)

    def item_path(self, item) -> str:
        return posixpath.normpath(posixpath.join(self.opf_dir, unquote(item.get("href", ""))))

    def path_to_href(self, path: str) -> str:
        return quote(posixpath.relpath(path, self.opf_dir or "."), safe="/")

    def xhtml_paths(self) -> list[str]:
        return [
            self.item_path(i) for i in self.items()
            if i.get("media-type") in XHTML_TYPES and self.item_path(i) in self.files
        ]

    def css_paths(self) -> list[str]:
        return [
            self.item_path(i) for i in self.items()
            if (i.get("media-type") == "text/css" or i.get("href", "").lower().endswith(".css"))
            and self.item_path(i) in self.files
        ]

    def font_paths(self) -> list[str]:
        return [
            p for p in self.files
            if posixpath.splitext(p)[1].lower() in FONT_EXTS and p not in self.encrypted
        ]

    def image_paths(self) -> list[str]:
        return [
            p for p in self.files
            if posixpath.splitext(p)[1].lower() in IMAGE_EXTS and p not in self.encrypted
        ]

    def ncx_path(self) -> str | None:
        for i in self.items():
            if i.get("media-type") == "application/x-dtbncx+xml":
                return self.item_path(i)
        return None

    def _marker(self):
        return next((m for m in self.opf.iter(f"{{{OPF_NS}}}meta") if m.get("name") == MARKER_NAME), None)

    def has_marker(self) -> bool:
        """Whether this version of epuboost already processed the book."""
        marker = self._marker()
        return marker is not None and marker.get("content") == MARKER_VERSION

    def add_marker(self) -> None:
        meta = self._marker()
        if meta is None:
            metadata = self.opf.find("opf:metadata", NS)
            meta = etree.SubElement(metadata, f"{{{OPF_NS}}}meta")
            meta.set("name", MARKER_NAME)
            meta.tail = "\n  "
        meta.set("content", MARKER_VERSION)

    def unique_id(self, base: str) -> str:
        ids = {el.get("id") for el in self.opf.iter() if el.get("id")}
        candidate, n = base, 1
        while candidate in ids:
            candidate, n = f"{base}_{n}", n + 1
        return candidate

    # -- file operations -------------------------------------------------

    def write(self, path: str, data: bytes) -> None:
        if self.files.get(path) != data:
            self.files[path] = data
            self.touched.add(path)
            self.changed = True

    def insert_after(self, existing: str, path: str, data: bytes) -> None:
        """Add a new file placed right after `existing` in the zip order."""
        new_files = {}
        for name, content in self.files.items():
            new_files[name] = content
            if name == existing:
                new_files[path] = data
        new_files.setdefault(path, data)
        self.files = new_files
        self.changed = True

    def remove(self, path: str) -> None:
        if path in self.files:
            del self.files[path]
            self.changed = True
        for item in self.items():
            if self.item_path(item) == path:
                for ref in self.spine.findall("opf:itemref", NS):
                    if ref.get("idref") == item.get("id"):
                        self.spine.remove(ref)
                self.manifest.remove(item)

    def rename(self, old: str, new: str, media_type: str | None = None) -> None:
        """Rename a file and rewrite every reference to it (manifest, XHTML, CSS)."""
        self.files = {(new if name == old else name): data for name, data in self.files.items()}
        if old in self.infos:
            self.infos[new] = self.infos[old]
        self.changed = True
        for item in self.items():
            if self.item_path(item) == old:
                item.set("href", self.path_to_href(new))
                if media_type:
                    item.set("media-type", media_type)
        needle = posixpath.basename(old).encode()
        for path in self.xhtml_paths() + self.css_paths():
            data = self.files[path]
            if needle not in data and quote(needle.decode()).encode() not in data:
                continue
            if path in self.css_paths():
                self.write(path, _rewrite_css_urls(data.decode("utf-8", "replace"), path, old, new).encode("utf-8"))
                continue
            try:
                tree = parse_xml(data)
            except etree.XMLSyntaxError:
                continue
            for el in tree.getroot().iter():
                if not isinstance(el.tag, str):
                    continue
                for attr in _REF_ATTRS:
                    value = el.get(attr)
                    if value and resolve(path, value.split("#", 1)[0]) == old:
                        frag = value[len(value.split("#", 1)[0]):]
                        el.set(attr, relative_href(path, new) + frag)
                if el.get("style"):
                    el.set("style", _rewrite_css_urls(el.get("style"), path, old, new))
                if localname(el) == "style" and el.text:
                    el.text = _rewrite_css_urls(el.text, path, old, new)
            self.write(path, serialize_xhtml(tree))

    def save(self, dest: str | None = None) -> int:
        """Atomically write the book to `dest` (default: replace the original).

        Returns the new size.
        """
        dest = dest or self.path
        self.files[self.opf_path] = serialize_xml(self.opf)
        directory = os.path.dirname(os.path.abspath(dest))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".epuboost-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(self._build_zip())
            with zipfile.ZipFile(tmp) as zf:
                if zf.testzip() is not None:
                    raise RuntimeError("generated zip is corrupt")
            shutil.copymode(self.path, tmp)
            os.replace(tmp, dest)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        return os.path.getsize(dest)

    def _build_zip(self) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            # The mimetype entry must be first and stored uncompressed.
            zf.writestr(zipfile.ZipInfo("mimetype"), b"application/epub+zip", zipfile.ZIP_STORED)
            for name, data in self.files.items():
                if name == "mimetype":
                    continue
                info = zipfile.ZipInfo(name, self.infos[name].date_time if name in self.infos else (2020, 1, 1, 0, 0, 0))
                zf.writestr(info, data, zipfile.ZIP_DEFLATED, compresslevel=9)
        return buf.getvalue()
