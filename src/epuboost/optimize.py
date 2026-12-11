"""Optimize a single EPUB."""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass, field

from .clean import fix_block_breaks, fix_pre_breaks, remove_broken_links
from .epub import Book, Unsupported
from .fonts import clean_font_faces, needs_own_fonts, strip_fonts, subset_fonts
from .images import optimize_images
from .kepub import convert_to_kepub
from .split import split_large_files
from .verify import Checkpoint, difference, view

STEPS = ("clean", "fonts", "images", "split", "kepub")
DEFAULT_STEPS = frozenset(STEPS) - {"kepub"}  # kepub changes the file format: opt-in


@dataclass
class Settings:
    steps: frozenset[str] = DEFAULT_STEPS
    keep_fonts: bool = False  # subset embedded fonts instead of removing them
    split_kb: int = 80
    split_images: int = 60  # also split chapters with more pictures than this
    subset_font_kb: int = 150
    image_size: tuple[int, int] = (1264, 1680)
    grayscale: bool = False
    jpeg_quality: int = 85
    dry_run: bool = False
    force: bool = False
    max_bytes: int | None = Book.MAX_BYTES  # refuse archives that unpack to more (None: no limit)


@dataclass
class Result:
    path: str
    status: str  # "optimized", "unchanged", "skipped", "error"
    size_before: int = 0
    size_after: int = 0
    log: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)  # steps undone because they'd have changed the book


def _copy_atomic(src: str, dest: str) -> None:
    directory = os.path.dirname(os.path.abspath(dest))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".epuboost-", suffix=".tmp", dir=directory)
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def optimize(path: str, dest: str | None, settings: Settings) -> Result:
    """Optimize `path`, writing to `dest` (None = in place).

    With a separate `dest`, books that need no changes are copied as-is so the
    output folder always holds every book.
    """
    result = Result(path, "unchanged", size_before=os.path.getsize(path))
    result.size_after = result.size_before
    try:
        book = Book(path, settings.max_bytes)
        if book.has_drm():
            raise Unsupported("DRM-protected: the text is encrypted and can't be optimized")
        steps = settings.steps
        log = result.log
        fixed = book.fixed_layout()
        seen_before = book._marker() is not None  # optimized by some version: don't recompress again
        keep_fonts = settings.keep_fonts

        def clean() -> None:
            remove_broken_links(book, log)
            fix_pre_breaks(book, log)
            fix_block_breaks(book, log)

        def fonts() -> None:
            if keep_fonts:
                clean_font_faces(book, log)
                subset_fonts(book, settings.subset_font_kb * 1024, log)
            else:
                strip_fonts(book, log)

        def images() -> None:
            box = (1 << 30, 1 << 30) if fixed else settings.image_size  # fixed pages: recompress, never resize
            optimize_images(book, box, settings.grayscale, settings.jpeg_quality, log, needed_only=seen_before)

        plan = [("clean", clean), ("fonts", fonts), ("images", images),
                ("split", lambda: split_large_files(book, settings.split_kb * 1024, log, settings.split_images))]
        if book.has_marker() and not settings.force:
            result.status = "skipped"
            plan = []
        if fixed and steps & {"fonts", "split"}:
            log.append("fixed-layout book: fonts and files left as they are")
            plan = [(name, run) for name, run in plan if name not in ("fonts", "split")]
        elif "fonts" in steps and not keep_fonts and needs_own_fonts(book):
            log.append("the text uses symbols only the book's fonts can draw: fonts kept, the big ones shrunk")
            keep_fonts = True
        if "kepub" in steps and dest is not None:
            plan.append(("kepub", lambda: convert_to_kepub(book, log)))
        before = view(book) if plan else None
        for name, run in plan:
            if name not in steps:
                continue
            checkpoint, mark = Checkpoint(book), len(log)
            try:
                run()
                problem = difference(before, view(book), book) if book.changed else None
            except Unsupported:
                raise
            except Exception as exc:  # a step that crashes is a step that doesn't run
                problem = f"{type(exc).__name__}: {exc}"
            if problem:
                checkpoint.restore(book)
                del log[mark:]
                log.append(f"skipped the {name} step: {problem}")
                result.warnings.append(name)
        if book.changed:
            result.status = "optimized"
        if settings.dry_run:
            return result
        if result.status == "optimized":
            if not book.has_marker():
                book.add_marker()
            result.size_after = book.save(dest)
        elif dest is not None:
            _copy_atomic(path, dest)
    except Exception as exc:  # never leave a half-written book behind
        result.status = "error"
        result.log.append(f"{type(exc).__name__}: {exc}")
    return result
