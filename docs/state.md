# Project state

## What works

- CLI with the `clean`, `fonts`, `images`, `split` and `kepub` steps, `--analyze` and `--dry-run`
  (see the README).
- `split` also splits chapters with more than 60 pictures (`--split-images`), even small ones
  (2026-12-11): Kobo loads every picture of a chapter before showing it, and paper2epub's books of
  scanned papers have chapters with 100–440 formula images. Not yet timed on a Kobo.
- `clean` fixes the two line break patterns known to make Kobo repeat or skip pages (`<br>` in
  `<pre>`, and `<br>` styled `display: block`). Findings and discarded approaches are in
  `kobo-pagination.md`.
- Installed with `uv tool install` or run from a clone with `uv sync`.

- **A safety net** (`verify.py`): after every step the book's words, links and pictures are
  compared with the original's, and a step that would change them is undone. 81 of 81 real books
  pass an independent check in the three variants (2026-11-15): `reliability.md`.
- Used by paper2epub's web site as its EPUB optimizer (`paper2epub/web/boost.py` there calls
  `epuboost.optimize.optimize`). It pins a commit of this repository: after a change here that
  the site should get, push and move its pin.

## Platforms

- Pure Python (3.11+; Pillow 10.4+, for paper2epub's environment). Every compiled dependency (lxml, Pillow, fonttools) ships wheels for
  Windows (x64, arm64), macOS (Intel, Apple Silicon) and Linux (glibc and musl, x64 and arm64),
  and uv downloads Python itself if needed, so nothing needs to be compiled on install.
- Not dockerized, on purpose: see `backlog.md`.
- CI (`.github/workflows/tests.yml`) runs the tests on Ubuntu, macOS (Apple Silicon) and Windows
  with Python 3.12 and 3.15, and all of them pass.

## Tests

```sh
uv run pytest
```

`tests/conftest.py` builds a synthetic EPUB with every problem the tool fixes (embedded font,
oversized WebP, a 200 KB chapter, a missing manifest entry, an Adobe page template link, `<br>`
in code blocks, a `display: block` `<br>` whose class a `<div>` shares, a non-Latin title). `tests/test_cli.py` runs the installed `epuboost` command on
it and checks the result: originals untouched, valid zip, every TOC and chapter link still
resolving, `--kepub`, `--dry-run` and `--in-place`. Output is forced to cp1252, Windows' legacy
code page, so every platform checks that printing ✔, → and non-Latin titles doesn't crash.

`tests/test_clean.py` unit-tests the block `<br>` fix (selector cases, `<style>`, `@media`, inline
styles, idempotence) and the versioned marker.

## Known limitations

- The clean step and the safety behaviours have unit tests (`test_clean.py`, `test_safety.py`); font subsetting
  with a real font and the kepub spans are tested end-to-end and by the corpus check only.
- The pagination fixes can't be checked automatically: they need a Kobo reading the book with
  RMSDK.
- Not published on PyPI; installing needs `git` and uv.
