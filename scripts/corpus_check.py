"""Run epuboost over real books and check, with code that shares nothing with it, that every
book still says the same, links to the same places and shows the same pictures.

    uv run python scripts/corpus_check.py BOOKS... [--list FILE] [--out DIR] [--epubcheck JAR]

For each book and each variant (default steps, --kepub, --keep-fonts) it reports:

- the status and the sizes;
- `text`: the words of the book, in reading order, are the same (whitespace aside);
- `links`: no link that landed on an existing file and id before is broken now;
- `images`: no picture that was there before is missing or undecodable now;
- `zip`: the container is sound (mimetype first and stored, no corrupt entry);
- `epubcheck`: no error or fatal message that the original didn't already have (needs --epubcheck);
- `again`: optimizing the result again changes nothing.

Results go to DIR/results.json (one record per book and variant) and a summary to stdout. See
docs/reliability.md for how the numbers are read.
"""

from __future__ import annotations

import argparse
import hashlib
import html.entities
import io
import json
import os
import posixpath
import re
import subprocess
import sys
import time
import zipfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from urllib.parse import unquote, urlsplit

from lxml import etree
from PIL import Image

from epuboost.optimize import Settings, optimize

VARIANTS = {
    "default": Settings(),
    "kepub": Settings(steps=frozenset({"clean", "fonts", "images", "split", "kepub"})),
    "keep-fonts": Settings(keep_fonts=True),
}
_ENTITY = re.compile(r"&([A-Za-z][A-Za-z0-9]*);")
_KEEP = {"amp", "lt", "gt", "quot", "apos"}
_SPACE = re.compile(r"\s+")
_NO_TEXT = {"script", "style", "head", "title"}


def _entity(m: re.Match) -> str:
    chars = html.entities.html5.get(m.group(1) + ";")
    return m.group(0) if m.group(1) in _KEEP or chars is None else "".join(f"&#{ord(c)};" for c in chars)


def _parse(data: bytes):
    """A forgiving parse: the same for the book before and after, so both read alike."""
    try:
        text = _ENTITY.sub(_entity, data.decode("utf-8").lstrip("﻿"))
        text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text, count=1)
        data = text.encode("utf-8")
    except UnicodeDecodeError:
        pass
    parser = etree.XMLParser(recover=True, resolve_entities=False, huge_tree=True)
    try:
        return etree.fromstring(data, parser)
    except etree.XMLSyntaxError:
        return None


def _name(el) -> str:
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def _resolve(base: str, href: str) -> tuple[str, str] | None:
    parts = urlsplit(href)
    if parts.scheme or parts.netloc:
        return None
    path = posixpath.normpath(posixpath.join(posixpath.dirname(base), unquote(parts.path))) if parts.path else base
    return path, unquote(parts.fragment)


class Snapshot:
    """What a reader would see of a book: its words, where its links land, its pictures."""

    def __init__(self, path: str):
        self.problems: list[str] = []
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if zf.testzip() is not None:
                self.problems.append("corrupt zip entry")
            if not infos or infos[0].filename != "mimetype" or infos[0].compress_type != zipfile.ZIP_STORED:
                self.problems.append("mimetype is not the first, stored entry")
            self.files = {i.filename: zf.read(i) for i in infos if not i.is_dir()}
        container = _parse(self.files["META-INF/container.xml"])
        self.opf_path = unquote(next(e for e in container.iter() if _name(e) == "rootfile").get("full-path"))
        opf = _parse(self.files[self.opf_path])
        items = {e.get("id"): e for e in opf.iter() if _name(e) == "item"}
        self.manifest = {i: _resolve(self.opf_path, e.get("href", ""))  for i, e in items.items()}
        self.missing = sorted(
            e.get("href") for i, e in items.items()
            if self.manifest[i] is not None and self.manifest[i][0] not in self.files
        )
        self.spine = [
            self.manifest[e.get("idref")][0] for e in opf.iter()
            if _name(e) == "itemref" and self.manifest.get(e.get("idref"))
        ]
        docs = [
            target[0] for i, target in self.manifest.items()
            if target and items[i].get("media-type") in ("application/xhtml+xml", "text/html")
        ]
        ordered = [p for p in self.spine if p in self.files] + sorted(set(docs) - set(self.spine))
        trees = {p: _parse(self.files[p]) for p in dict.fromkeys(ordered) if p in self.files}
        self.ids = {
            p: {v for e in t.iter() if isinstance(e.tag, str) for v in (e.get("id"), e.get("name")) if v}
            for p, t in trees.items() if t is not None
        }
        words, self.links, self.images = [], [], []
        for p, tree in trees.items():
            if tree is None:
                continue
            # Document order: an element's text when it opens, its tail when it closes.
            for event, el in etree.iterwalk(tree, events=("start", "end")):
                if event == "start":
                    if _name(el) and el.text and not self._hidden(el):
                        words.append(el.text)
                elif el.tail and el.getparent() is not None and not self._hidden(el.getparent()):
                    words.append(el.tail)
            for el in tree.iter():
                name = _name(el)
                if not name:
                    continue
                if name == "a" and el.get("href"):
                    self.links.append((p, el.get("href"), self._lands(p, el.get("href"))))
                src = el.get("src") if name == "img" else (
                    el.get("{http://www.w3.org/1999/xlink}href") or el.get("href") if name == "image" else None)
                if src:
                    self.images.append((p, src, self._shows(p, src)))
        ncx = next((t[0] for i, t in self.manifest.items()
                    if t and items[i].get("media-type") == "application/x-dtbncx+xml"), None)
        if ncx in self.files and (tree := _parse(self.files[ncx])) is not None:
            for el in tree.iter():
                if _name(el) == "content" and el.get("src"):
                    self.links.append((ncx, el.get("src"), self._lands(ncx, el.get("src"))))
        self.text = _SPACE.sub("", "".join(words))
        self.big = sorted((len(self.files[p]) // 1024 for p in self.spine if p in self.files), reverse=True)

    @staticmethod
    def _hidden(el) -> bool:
        while el is not None:
            if _name(el) in _NO_TEXT:
                return True
            el = el.getparent()
        return False

    def _lands(self, doc: str, href: str) -> bool | None:
        target = _resolve(doc, href)
        if target is None:
            return None  # external
        path, frag = target
        if path not in self.files:
            return False
        return not frag or path not in self.ids or frag in self.ids[path]

    def _shows(self, doc: str, src: str) -> bool | None:
        target = _resolve(doc, src)
        if target is None:
            return None
        data = self.files.get(target[0])
        if data is None:
            return False
        if target[0].lower().endswith(".svg"):
            return True
        try:
            Image.open(io.BytesIO(data)).verify()
        except Exception:
            return False
        return True


def _compare(before: Snapshot, after: Snapshot) -> dict[str, str]:
    """The failed checks, each with a short reason."""
    bad = {}
    if before.text != after.text:
        n = next((i for i, (a, b) in enumerate(zip(before.text, after.text)) if a != b), min(len(before.text), len(after.text)))
        bad["text"] = (f"{len(before.text)} -> {len(after.text)} chars, first difference at {n}: "
                       f"{before.text[max(0, n - 30):n + 30]!r} / {after.text[max(0, n - 30):n + 30]!r}")
    for what, old, new in (("links", before.links, after.links), ("images", before.images, after.images)):
        if len(old) != len(new):
            bad[what] = f"{len(old)} -> {len(new)}"
            continue
        broken = [f"{d}: {h} (now {nd}: {nh})" for (d, h, ok), (nd, nh, nok) in zip(old, new) if ok and nok is False]
        if broken:
            bad[what] = f"{len(broken)} broken, e.g. {broken[0]}"
    if set(after.problems) - set(before.problems):
        bad["zip"] = "; ".join(after.problems)
    if after.missing:
        bad["manifest"] = f"{len(after.missing)} entries without a file, e.g. {after.missing[0]}"
    lost = [p for p in before.spine if p in before.files and p not in after.files]
    if lost:
        bad["spine"] = f"{len(lost)} documents gone, e.g. {lost[0]}"
    return bad


def _epubcheck(jar: str, path: str) -> Counter:
    """Counter of 'SEVERITY ID' for the errors and fatal errors of a book."""
    out = path + ".epubcheck.json"
    if not os.path.exists(out) or not os.path.getsize(out):
        subprocess.run(["java", "-jar", jar, path, "-q", "-j", out], capture_output=True, timeout=900)
    try:
        with open(out, encoding="utf-8") as fh:
            messages = json.load(fh)["messages"]
    except (OSError, ValueError, KeyError):
        return Counter({"FATAL no-report": 1})
    return Counter(f"{m['severity']} {m['ID']}" for m in messages if m["severity"] in ("ERROR", "FATAL"))


def check(args: tuple[str, str, str | None, tuple[str, ...]]) -> list[dict]:
    path, out_dir, jar, variants = args
    key = hashlib.sha256(path.encode()).hexdigest()[:12]
    records = []
    try:
        before = Snapshot(path)
    except Exception as exc:
        return [{"book": path, "variant": "-", "status": "unreadable", "bad": {"read": f"{type(exc).__name__}: {exc}"}}]
    errors_before = None
    if jar:
        link = os.path.join(out_dir, f"{key}-original.epub")
        if not os.path.exists(link):
            os.symlink(os.path.abspath(path), link)
        errors_before = _epubcheck(jar, link)
    for variant in variants:
        settings = VARIANTS[variant]
        dest = os.path.join(out_dir, f"{key}-{variant}" + (".kepub.epub" if "kepub" in settings.steps else ".epub"))
        start = time.perf_counter()
        result = optimize(path, dest, settings)
        record = {
            "book": path, "variant": variant, "status": result.status, "seconds": round(time.perf_counter() - start, 2),
            "before": result.size_before, "after": result.size_after, "log": result.log, "bad": {},
        }
        records.append(record)
        if result.status == "error":
            record["bad"]["error"] = result.log[-1] if result.log else "?"
            continue
        try:
            after = Snapshot(dest)
        except Exception as exc:
            record["bad"]["read"] = f"{type(exc).__name__}: {exc}"
            continue
        record["bad"] = _compare(before, after)
        record["largest_kb"] = [before.big[:1], after.big[:1]]
        if jar:
            errors_after = _epubcheck(jar, dest)
            new = errors_after - errors_before
            record["epubcheck"] = [sum(errors_before.values()), sum(errors_after.values())]
            if new:
                record["bad"]["epubcheck"] = ", ".join(f"{k} +{v}" for k, v in sorted(new.items()))
        again = optimize(dest, dest + ".again", replace(settings, force=True))
        if again.status == "error":
            record["bad"]["again"] = again.log[-1] if again.log else "error"
        elif again.status == "optimized" and "kepub" not in settings.steps:
            record["bad"]["again"] = "; ".join(again.log)[:300]
        if os.path.exists(dest + ".again"):
            os.unlink(dest + ".again")
    return records


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("books", nargs="*")
    parser.add_argument("--list", help="a file with one book path per line")
    parser.add_argument("--out", default="corpus-out")
    parser.add_argument("--epubcheck", metavar="JAR", help="path to epubcheck.jar")
    parser.add_argument("--variants", default=",".join(VARIANTS))
    parser.add_argument("-j", "--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    args = parser.parse_args()
    books = list(args.books)
    if args.list:
        with open(args.list, encoding="utf-8") as fh:
            books += [line.strip() for line in fh if line.strip()]
    os.makedirs(args.out, exist_ok=True)
    variants = tuple(args.variants.split(","))
    records = []
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        for batch in pool.map(check, [(b, args.out, args.epubcheck, variants) for b in books]):
            records += batch
            for r in batch:
                if r["bad"]:
                    print(f"✘ {os.path.basename(r['book'])[:60]} [{r['variant']}]")
                    for what, why in r["bad"].items():
                        print(f"    {what}: {why[:400]}")
                    sys.stdout.flush()
    with open(os.path.join(args.out, "results.json"), "w", encoding="utf-8") as fh:
        json.dump(records, fh, ensure_ascii=False, indent=1)
    print()
    for variant in variants:
        mine = [r for r in records if r["variant"] == variant]
        failed = Counter(what for r in mine for what in r["bad"])
        clean = sum(not r["bad"] for r in mine)
        print(f"{variant}: {clean}/{len(mine)} books pass every check"
              + (f"; failed checks: {dict(failed)}" if failed else ""))
    unreadable = [r for r in records if r["status"] == "unreadable"]
    if unreadable:
        print(f"{len(unreadable)} books could not be read by the checker itself")


if __name__ == "__main__":
    main()
