"""Split oversized XHTML files and fix every link that points into them."""

from __future__ import annotations

import copy
import posixpath
from urllib.parse import unquote

from lxml import etree

from .epub import NS, OPF_NS, XLINK_HREF, Book, localname, parse_xml, relative_href, resolve, serialize_xhtml, serialize_xml

HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
WRAPPERS = {"div", "section", "article", "main"}
# What Kobo has to load to lay out a page: an <img>, or an SVG <image>.
PICTURES = {"img", "image"}


def count_pictures(el) -> int:
    """The pictures in an element, itself included."""
    return sum(1 for e in el.iter() if isinstance(e.tag, str) and localname(e) in PICTURES)


def file_pictures(data: bytes) -> int:
    """The pictures in an XHTML file, by its tags: cheap enough to run on every file."""
    return data.count(b"<img") + data.count(b"<image") + data.count(b":image ")


def _container_path(body) -> list[int]:
    """Index path from <body> down through single wrapper elements."""
    node, path = body, []
    while True:
        kids = [c for c in node if isinstance(c.tag, str)]
        if (
            len(kids) == 1
            and localname(kids[0]) in WRAPPERS
            and not (node.text or "").strip()
            and not (kids[0].tail or "").strip()
        ):
            path.append(list(node).index(kids[0]))
            node = kids[0]
        else:
            return path


def _follow(node, path):
    for i in path:
        node = node[i]
    return node


def _plan_chunks(container, limit: int, max_pictures: int) -> list[tuple[int, int]]:
    """Group the container's children into [start, end) ranges of ~limit bytes and at most
    max_pictures pictures, starting a new one at a heading once the current one is half full."""
    children = list(container)
    sizes = [len(etree.tostring(c, encoding="utf-8")) for c in children]
    pictures = [count_pictures(c) for c in children]
    ranges, start, current, current_pics = [], 0, 0, 0
    for i, (child, size, pics) in enumerate(zip(children, sizes, pictures)):
        half_full = current > limit // 2 or current_pics > max_pictures // 2
        heading_break = localname(child) in HEADINGS and half_full
        if i > start and (current + size > limit or current_pics + pics > max_pictures or heading_break):
            ranges.append((start, i))
            start, current, current_pics = i, 0, 0
        current += size
        current_pics += pics
    ranges.append((start, len(children)))
    return ranges


def _ids(el) -> set[str]:
    out = set()
    for e in el.iter():
        if not isinstance(e.tag, str):
            continue
        if e.get("id"):
            out.add(e.get("id"))
        if localname(e) == "a" and e.get("name"):
            out.add(e.get("name"))
    return out


def _new_name(book: Book, path: str, n: int) -> str:
    base, ext = posixpath.splitext(path)
    name = f"{base}_split{n:03d}{ext}"
    while name in book.files:
        n += 100
        name = f"{base}_split{n:03d}{ext}"
    return name


def _split_one(book: Book, path: str, limit: int, max_pictures: int):
    """Split one file. Returns (chunk paths, {id: chunk path}) or None."""
    tree = parse_xml(book.files[path])
    body = tree.getroot().find("h:body", NS)
    if body is None:
        return None
    cpath = _container_path(body)
    container = _follow(body, cpath)
    ranges = _plan_chunks(container, limit, max_pictures)
    if len(ranges) < 2:
        return None

    chunk_paths = [path] + [_new_name(book, path, n) for n in range(1, len(ranges))]
    id_map: dict[str, str] = {}
    outputs = []
    for n, (start, end) in enumerate(ranges):
        doc = copy.deepcopy(tree)
        doc_body = doc.getroot().find("h:body", NS)
        doc_container = _follow(doc_body, cpath)
        children = list(doc_container)
        for child in children[:start] + children[end:]:
            doc_container.remove(child)
        # Wrapper elements are repeated in every chunk: keep their ids/text once.
        for depth in range(len(cpath) + 1):
            wrapper = _follow(doc_body, cpath[:depth])
            if n == 0 and wrapper.get("id"):
                id_map.setdefault(wrapper.get("id"), path)
            elif n > 0:
                wrapper.attrib.pop("id", None)
        if n > 0:
            doc_container.text = None
        for child in doc_container:
            for ident in _ids(child):
                id_map.setdefault(ident, chunk_paths[n])
        outputs.append(doc)

    book.write(path, serialize_xhtml(outputs[0]))
    previous = path
    for chunk_path, doc in zip(chunk_paths[1:], outputs[1:]):
        book.insert_after(previous, chunk_path, serialize_xhtml(doc))
        previous = chunk_path
    _register_chunks(book, path, chunk_paths[1:])
    _refresh_properties(book, path)
    return chunk_paths, id_map


def _properties(item, data: bytes) -> str:
    """The manifest properties of a chunk: those of the original that are still true of it."""
    keep = []
    for prop in (item.get("properties") or "").split():
        needle = {"svg": b"<svg", "mathml": b"<math", "scripted": b"<script"}.get(prop)
        if prop not in ("nav", "cover-image") and (needle is None or needle in data or b":" + needle[1:] in data):
            keep.append(prop)
    return " ".join(keep)


def _register_chunks(book: Book, original: str, new_paths: list[str]) -> None:
    item = next(i for i in book.items() if book.item_path(i) == original)
    properties = item.get("properties")
    anchor_item = item
    refs = [r for r in book.spine.findall("opf:itemref", NS) if r.get("idref") == item.get("id")]
    anchor_ref = refs[0] if refs else None
    for new_path in new_paths:
        new_item = etree.Element(f"{{{OPF_NS}}}item")
        new_item.set("id", book.unique_id(f"{item.get('id')}_split"))
        new_item.set("href", book.path_to_href(new_path))
        new_item.set("media-type", item.get("media-type"))
        if properties and (kept := _properties(item, book.files[new_path])):
            new_item.set("properties", kept)
        new_item.tail = anchor_item.tail
        anchor_item.addnext(new_item)
        anchor_item = new_item
        if anchor_ref is not None:
            new_ref = etree.Element(f"{{{OPF_NS}}}itemref")
            new_ref.set("idref", new_item.get("id"))
            if anchor_ref.get("linear"):
                new_ref.set("linear", anchor_ref.get("linear"))
            new_ref.tail = anchor_ref.tail
            anchor_ref.addnext(new_ref)
            anchor_ref = new_ref


def _refresh_properties(book: Book, original: str) -> None:
    item = next(i for i in book.items() if book.item_path(i) == original)
    if item.get("properties") is None:
        return
    special = [p for p in item.get("properties").split() if p in ("nav", "cover-image")]
    kept = " ".join(special + _properties(item, book.files[original]).split())
    if kept:
        item.set("properties", kept)
    else:
        del item.attrib["properties"]


def split_large_files(book: Book, max_bytes: int, log: list[str], max_pictures: int | None = None) -> None:
    """Split files over max_bytes, or with more than max_pictures pictures (None: no limit).

    Kobo lays out a whole file before it shows a page of it, loading every picture in it: a
    chapter of a scanned paper with hundreds of small formula images opens and turns pages slowly
    even when it is small in bytes."""
    max_pictures = max_pictures or 1 << 30
    # A chunk can still be too big when it is one element holding everything: once it is alone
    # in its file, the next pass splits inside it.
    for _ in range(4):
        if not _split_pass(book, max_bytes, max_pictures, log):
            break


def _fixed(book: Book) -> set[str]:
    """Documents that must stay in one file: the navigation and those read aloud in sync."""
    return {
        book.item_path(i) for i in book.items()
        if "nav" in (i.get("properties") or "").split() or i.get("media-overlay")
    }


def _split_pass(book: Book, max_bytes: int, max_pictures: int, log: list[str]) -> bool:
    moved: dict[str, dict[str, str]] = {}
    origin: dict[str, str] = {}  # chunk path -> original path
    fixed = _fixed(book)
    for path in book.xhtml_paths():
        original_size = len(book.files[path])
        pictures = file_pictures(book.files[path])
        if (original_size <= max_bytes and pictures <= max_pictures) or path in fixed:
            continue
        try:
            result = _split_one(book, path, max_bytes, max_pictures)
        except etree.XMLSyntaxError as exc:
            log.append(f"could not split {path}: {exc}")
            continue
        if result is None:
            continue
        chunk_paths, id_map = result
        moved[path] = id_map
        for c in chunk_paths:
            origin[c] = path
        what = f"{original_size // 1024} KB" + (f", {pictures} pictures" if pictures > max_pictures else "")
        log.append(f"split {path} ({what}) into {len(chunk_paths)} files")
    if moved:
        _rewrite_links(book, moved, origin)
    return bool(moved)


def _retarget(href: str, doc: str, doc_origin: str, moved: dict[str, dict[str, str]]) -> str | None:
    if "#" not in href:
        return None
    path_part, frag = href.split("#", 1)
    target = resolve(doc_origin, path_part) if path_part else doc_origin
    if target not in moved:
        return None
    new_target = moved[target].get(frag) or moved[target].get(unquote(frag))
    if new_target is None:
        return None
    new_href = (f"#{frag}" if new_target == doc else f"{relative_href(doc, new_target)}#{frag}")

    return new_href if new_href != href else None


def _rewrite_links(book: Book, moved, origin) -> None:
    for doc in book.xhtml_paths():
        try:
            tree = parse_xml(book.files[doc])
        except etree.XMLSyntaxError:
            continue
        doc_origin = origin.get(doc, doc)
        dirty = False
        for el in tree.getroot().iter():
            if not isinstance(el.tag, str):
                continue
            for attr in ("href", XLINK_HREF):
                value = el.get(attr)
                if value and (new := _retarget(value, doc, doc_origin, moved)):
                    el.set(attr, new)
                    dirty = True
        if dirty:
            book.write(doc, serialize_xhtml(tree))

    ncx = book.ncx_path()
    if ncx and ncx in book.files:
        tree = parse_xml(book.files[ncx])
        dirty = False
        for el in tree.getroot().iter("{*}content"):
            value = el.get("src")
            if value and (new := _retarget(value, ncx, ncx, moved)):
                el.set("src", new)
                dirty = True
        if dirty:
            book.write(ncx, serialize_xml(tree))

    for ref in book.opf.iter(f"{{{OPF_NS}}}reference"):
        value = ref.get("href")
        if value and (new := _retarget(value, book.opf_path, book.opf_path, moved)):
            ref.set("href", new)
            book.changed = True
