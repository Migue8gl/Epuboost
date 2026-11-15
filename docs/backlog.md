# Backlog

## High priority

- [ ] **Publish to PyPI**, so `uvx epuboost` / `pipx install epuboost` work without git or a clone.
- [ ] **Confirm on a Kobo** that the block `<br>` fix stops the repeated pages in *No tengo boca
      y debo gritar* and The Nature of Code. If not, try the other suspects in
      `kobo-pagination.md`.
- [ ] **Unit tests per step** (`--keep-fonts` subsetting with a real font, CMYK/progressive JPEGs,
      PNG with alpha, `--grayscale`, nested wrapper `<div>`s when splitting, DRM detection). The
      clean step's line break fixes and the marker have them (`tests/test_clean.py`); the rest
      only end-to-end.

- [ ] **A Kobo to time it on**: every number in `reliability.md` is about the file. Time a
      chapter of *Pro Git* opening before and after.
- [ ] **Speed of the images step**: PNG encoding is most of the time on picture-heavy books
      (66 s for a 67 MB book, 44 s of it in Pillow's encoder). Process pictures in parallel.
- [ ] **EXIF orientation** is dropped when a JPEG is recompressed. E-readers ignore it, browsers
      apply it: keep the tag so the picture looks the same everywhere.
- [ ] **Documents that aren't valid XML** are left as they are by every step; if a picture they
      use is renamed (WebP to JPEG), the safety net undoes the whole images step. Rewrite the
      reference as text instead.

## Medium priority

- [ ] **Standalone binaries** (PyInstaller or similar) for Windows, macOS and Linux, built in CI and
      attached to GitHub Releases, for users who don't want to install Python or uv.
- [ ] **README for Windows users**: PowerShell examples, how to install uv on each OS, and the
      `~` quoting note only applies to POSIX shells.

## Low priority

- [ ] Optional `Dockerfile` for running on a NAS or server. Not a good main distribution channel
      for a desktop CLI (needs Docker Desktop on Windows/macOS, bind mounts, root-owned output on
      Linux), so only as an extra.

## Done

- [x] **Reliability pass (2026-11-15)**, on 81 real books with `scripts/corpus_check.py`: the
      safety net, fifteen fixes and the palette for PNGs. See `reliability.md`.
- [x] Used from paper2epub's web as its EPUB optimizer, and compared with Calibre for its blog
      (`scripts/compare_tools.py`). Python 3.11 and Pillow 10.4 are supported for that.
- [x] Pages still repeated or lost lines in some books: `<br>` styled `display: block` outside
      code blocks (Calibre's blank-line paragraphs `<p><br class="calibre5"/></p>`) now get
      `display: inline`. `--analyze` reports them under `pagination`. See `kobo-pagination.md`.
- [x] The `epuboost` marker is versioned (now `2`), so books processed in place by an older
      version are processed again and get the new fixes without `-f`.
- [x] The clean step lives in its own module (`clean.py`) instead of `split.py`.
- [x] End-to-end tests (`tests/`) on a synthetic EPUB with every problem the tool fixes, run in
      GitHub Actions on Linux, macOS and Windows with Python 3.12 and 3.15. First run all green.
- [x] Windows: books within two folders of a drive root (`D:\Books\book.epub`) were written to a
      drive-relative path instead of `--output`, which could overwrite the original.
- [x] Windows: redirecting output to a file or pipe crashed with `UnicodeEncodeError` (✔, → and
      non-Latin titles). stdout is now UTF-8 with `errors="replace"`.
- [x] Windows: default `--jobs` crashed on machines with more than 61 logical CPUs.
