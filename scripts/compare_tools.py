"""Measure what epuboost and Calibre's tools do to the same books.

    uv run python scripts/compare_tools.py BOOKS... --out DIR [--epubcheck JAR]

For each book: the original, `epuboost` (default steps), `ebook-polish --subset-fonts
--compress-images` and `ebook-convert book.epub out.epub` (both from Calibre, if installed).
What is measured is what a slow reader pays for: the size, the largest chapter file, the embedded
fonts, the pictures (bytes, how many exceed a 1264x1680 screen, how many it can't show or decodes
slowly), plus whether the words and links survived (corpus_check's Snapshot) and epubcheck's
errors. Prints a Markdown table per book and writes DIR/compare.json.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import posixpath
import shutil
import subprocess
import time

from PIL import Image

from corpus_check import Snapshot, _compare, _epubcheck
from epuboost.optimize import Settings, optimize

FONTS = (".ttf", ".otf", ".woff", ".woff2")
PICTURES = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp", ".tif", ".tiff")
SCREEN = (1264, 1680)


def measure(path: str, jar: str | None) -> tuple[dict, Snapshot]:
    snap = Snapshot(path)
    fonts = [d for n, d in snap.files.items() if n.lower().endswith(FONTS)]
    pictures = [d for n, d in snap.files.items() if n.lower().endswith(PICTURES)]
    over = odd = 0
    for data in pictures:
        try:
            img = Image.open(io.BytesIO(data))
        except Exception:
            continue
        over += img.width > SCREEN[0] or img.height > SCREEN[1]
        odd += img.format not in ("JPEG", "PNG", "GIF") or img.mode == "CMYK" or bool(img.info.get("progressive"))
    out = {
        "size": os.path.getsize(path), "files": len(snap.spine), "largest_kb": snap.big[0] if snap.big else 0,
        "over_80_kb": sum(kb > 80 for kb in snap.big), "fonts": len(fonts), "font_bytes": sum(map(len, fonts)),
        "pictures": len(pictures), "picture_bytes": sum(map(len, pictures)), "over_screen": over, "slow_pictures": odd,
    }
    if jar:
        out["epubcheck"] = sum(_epubcheck(jar, path).values())
    return out, snap


def run(book: str, out_dir: str, jar: str | None) -> dict:
    name = posixpath.splitext(os.path.basename(book))[0]
    row, before = measure(book, jar)
    results = {"original": row}
    tools = {"epuboost": lambda dest: optimize(book, dest, Settings())}
    if shutil.which("ebook-polish"):
        tools["calibre polish"] = lambda dest: subprocess.run(
            ["ebook-polish", "--subset-fonts", "--compress-images", book, dest], capture_output=True, check=True)
    if shutil.which("ebook-convert"):
        tools["calibre convert"] = lambda dest: subprocess.run(
            ["ebook-convert", book, dest], capture_output=True, check=True)
    for tool, call in tools.items():
        dest = os.path.join(out_dir, f"{name}-{tool.replace(' ', '-')}.epub")
        start = time.perf_counter()
        call(dest)
        row, after = measure(dest, jar)
        row["seconds"] = round(time.perf_counter() - start, 1)
        row["changed"] = _compare(before, after)
        results[tool] = row
    return results


def table(name: str, results: dict) -> str:
    rows = [
        ("Size (MB)", lambda r: f"{r['size'] / 1e6:.2f}"),
        ("Largest chapter file (KB)", lambda r: str(r["largest_kb"])),
        ("Chapter files over 80 KB", lambda r: str(r["over_80_kb"])),
        ("Embedded fonts (MB)", lambda r: f"{r['fonts']} ({r['font_bytes'] / 1e6:.2f})"),
        ("Pictures (MB)", lambda r: f"{r['pictures']} ({r['picture_bytes'] / 1e6:.2f})"),
        ("Pictures larger than the screen", lambda r: str(r["over_screen"])),
        ("CMYK, progressive or unsupported pictures", lambda r: str(r["slow_pictures"])),
        ("epubcheck errors", lambda r: str(r.get("epubcheck", "-"))),
        ("Words and links unchanged", lambda r: "-" if "changed" not in r else ("yes" if not {"text", "links", "images"} & set(r["changed"]) else "NO: " + ", ".join(r["changed"]))),
        ("Time (s)", lambda r: str(r.get("seconds", "-"))),
    ]
    tools = list(results)
    lines = [f"### {name}", "", "| | " + " | ".join(tools) + " |", "|---|" + "---|" * len(tools)]
    lines += [f"| {label} | " + " | ".join(cell(results[t]) for t in tools) + " |" for label, cell in rows]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("books", nargs="+")
    parser.add_argument("--out", required=True)
    parser.add_argument("--epubcheck", metavar="JAR")
    args = parser.parse_args()
    os.makedirs(args.out, exist_ok=True)
    everything = {}
    for book in args.books:
        everything[os.path.basename(book)] = results = run(book, args.out, args.epubcheck)
        print(table(os.path.basename(book), results), flush=True)
    with open(os.path.join(args.out, "compare.json"), "w", encoding="utf-8") as fh:
        json.dump(everything, fh, indent=1)


if __name__ == "__main__":
    main()
