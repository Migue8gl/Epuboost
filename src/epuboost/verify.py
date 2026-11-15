"""The safety net: what a reader sees of a book, compared before and after every step.

A step may only change how the book is stored, never what it says. After each one, the words
of the book in reading order, the place every link lands and the pictures it shows must be what
they were; otherwise `optimize` undoes that step and leaves the book as it was before it.
"""

from __future__ import annotations

import copy
import io
import re
from dataclasses import dataclass

from lxml import etree
from PIL import Image

from .epub import NS, XLINK_HREF, Book, localname, parse_xml, resolve

_SPACE = re.compile(r"\s+")
_NO_TEXT = {"script", "style", "head"}


@dataclass
class View:
    text: str  # every word in reading order, without whitespace
    links: list[bool | None]  # per link, in order: lands on an existing file and id (None: external)
    images: list[bool | None]  # per picture, in order: the file is there
    unparsed: dict[str, bytes]  # documents that aren't XML, which no step may touch


def _documents(book: Book) -> list[str]:
    """Content documents: the spine in reading order, then the rest (the nav, notes...)."""
    by_id = {i.get("id"): book.item_path(i) for i in book.items()}
    spine = [by_id.get(r.get("idref")) for r in book.spine.findall("opf:itemref", NS)]
    docs = set(book.xhtml_paths())
    ordered = [p for p in spine if p in docs]
    return list(dict.fromkeys(ordered + sorted(docs - set(ordered))))


def view(book: Book) -> View:
    trees, unparsed = {}, {}
    for path in _documents(book):
        try:
            trees[path] = parse_xml(book.files[path])
        except etree.XMLSyntaxError:
            unparsed[path] = book.files[path]
    ids = {
        path: {v for el in tree.iter() if isinstance(el.tag, str) for v in (el.get("id"), el.get("name")) if v}
        for path, tree in trees.items()
    }

    def lands(doc: str, href: str) -> bool | None:
        target = resolve(doc, href.split("#", 1)[0]) if not href.startswith("#") else doc
        if target is None:
            return None
        if target not in book.files:
            return False
        frag = href.split("#", 1)[1] if "#" in href else ""
        return not frag or target not in ids or frag in ids[target]

    words, links, images = [], [], []
    for path, tree in trees.items():
        body = tree.getroot().find("h:body", NS)
        if body is not None:
            # Document order: an element's text when it opens, its tail when it closes.
            for event, el in etree.iterwalk(body, events=("start", "end")):
                if not isinstance(el.tag, str):
                    if event == "end" and el.tail:
                        words.append(el.tail)
                elif event == "start":
                    if el.text and localname(el) not in _NO_TEXT:
                        words.append(el.text)
                elif el.tail and el is not body:
                    words.append(el.tail)
        for el in tree.getroot().iter():
            name = localname(el)
            if name == "a" and el.get("href"):
                links.append(lands(path, el.get("href")))
            elif name in ("img", "image"):
                src = el.get("src") or el.get(XLINK_HREF) or el.get("href")
                target = resolve(path, src.split("#", 1)[0]) if src else None
                images.append(None if target is None else target in book.files)
    ncx = book.ncx_path()
    if ncx in book.files:
        try:
            for el in parse_xml(book.files[ncx]).getroot().iter("{*}content"):
                if el.get("src"):
                    links.append(lands(ncx, el.get("src")))
        except etree.XMLSyntaxError:
            pass
    text = _SPACE.sub("", "".join(words))
    return View(text, links, images, unparsed)


def difference(before: View, after: View, book: Book) -> str | None:
    """Why `after` isn't the same book as `before`, or None when it is."""
    if before.text != after.text:
        return f"the text would change ({len(before.text)} -> {len(after.text)} characters)"
    for what, old, new in (("links", before.links, after.links), ("pictures", before.images, after.images)):
        if len(old) != len(new):
            return f"the number of {what} would change ({len(old)} -> {len(new)})"
        broken = sum(1 for a, b in zip(old, new) if a and b is False)
        if broken:
            return f"{broken} {what} would break"
    for path, data in before.unparsed.items():
        if book.files.get(path) != data:
            return f"{path} isn't valid XML and would be rewritten"
    for path in book.image_paths():
        if path in book.touched:
            try:
                Image.open(io.BytesIO(book.files[path])).verify()
            except Exception:
                return f"{path} would no longer open"
    return None


class Checkpoint:
    """A book's state, to go back to when a step breaks something."""

    def __init__(self, book: Book):
        self.state = (dict(book.files), dict(book.infos), copy.deepcopy(book.opf), set(book.encrypted), book.changed)

    def restore(self, book: Book) -> None:
        book.files, book.infos, book.opf, book.encrypted, book.changed = (
            dict(self.state[0]), dict(self.state[1]), copy.deepcopy(self.state[2]), set(self.state[3]), self.state[4])
