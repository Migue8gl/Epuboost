# Reliability

What "reliable" means here: after optimizing, the book says the same, links to the same places
and shows the same pictures, or it is left as it was. This file records how that is checked and
what the checks found.

## The safety net (`verify.py`)

`optimize` takes a view of the book before it starts: every word in reading order (whitespace
aside), whether each link lands on an existing file and id, and whether each picture is there.
After every step it takes the view again. If the text differs, a link that worked is broken, a
picture is gone or no longer opens, or a document that isn't valid XML was rewritten, the step is
undone (`Checkpoint`), `skipped the <step> step: <why>` goes to the log and the next step runs.
A step that raises is undone the same way. The CLI prints those lines even without `--verbose`.

Books it refuses outright, with an error and nothing written: DRM (encrypted text or pictures;
obfuscated fonts alone don't count), password-protected zips, archives without a
`container.xml`, with more than 20 000 files or unpacking to more than 2 GB
(`Settings.max_bytes`).

## The corpus check (`scripts/corpus_check.py`)

An independent checker: it shares no code with epuboost's own verification. For each book and
each variant (default steps, `--kepub`, `--keep-fonts`) it checks the text, the links, the
pictures, the zip container, epubcheck's errors against the original's (none new, by message
id) and that optimizing the result again changes nothing.

```sh
uv run python scripts/corpus_check.py --list books.txt --out /tmp/out \
    --epubcheck ~/.local/opt/epubcheck-5.1.0/epubcheck.jar -j 14
```

### Run of 2026-11-15

81 EPUBs found on the author's machine (novels in Spanish and English, technical books with
code, Calibre conversions, paper2epub's own output; 635 MB), epubcheck 5.1.0, a 16-thread
laptop. The books aren't in the repository.

| | default | `--kepub` | `--keep-fonts` |
|---|---|---|---|
| Books passing every check | 81 / 81 | 81 / 81 | 81 / 81 |
| Optimized / unchanged / already done | 78 / 2 / 1 | 81 / 0 / 0 | 75 / 5 / 1 |
| Steps undone by the safety net | 0 | 0 | 0 |
| Size, 635 MB before | 382 MB | 388 MB | 386 MB |
| epubcheck errors, 4615 before | 4549 | 4531 | 4549 |

Books with a chapter file over 80 KB: 31 before, 3 after (a file that is one block can't be cut).

The first run, before any fix, could not be completed in the same form (it was stopped and its
results file never written), so there is no table for it; its log showed the failures below.

### What the runs found, and the fix

| Found | Fix |
|---|---|
| A stylesheet with a syntax error stopped the whole book (`TypeError: Can not serialize <ParseError>`; *Programming Rust*). | Parse errors are dropped when a stylesheet is rewritten. |
| Fonts were deleted but `src: url(font)` written outside `@font-face` still pointed to them (epubcheck RSC-007). | `src` is removed from ordinary rules too. |
| A stylesheet that isn't UTF-8 was skipped, with its fonts deleted anyway. | CSS falls back to cp1252. |
| libxml2 added `<meta http-equiv="Content-Type">` to rewritten documents, which epubcheck rejects next to `<meta charset>` (RSC-005). | Removed after serializing, unless the document had one. |
| The kepub style element carried `class`, then `id`: neither is valid on `<style>` in EPUB 2 (RSC-005 in 54 books). | It carries neither. |
| A chunk could stay over the limit when it was one element holding everything; a second run split it. | Splitting repeats (up to 4 passes) until nothing changes. |
| The navigation document could be split, leaving landmarks and page lists in a file readers don't look at. | Documents with `properties="nav"` or a media overlay are never split; chunks keep only the manifest properties that are true of them. |
| A novel was taken for fixed-layout because Apple's options file said `specified-fonts: true`. | Fixed layout is read from `rendition:layout` and the `fixed-layout` option only. |
| With `--force`, pictures were recompressed again, losing a little more each time. | A book that carries the marker only gets the picture changes it must have. |
| 16-bit grayscale PNGs came out white (Pillow clips instead of scaling). | Scaled to 8 bits first. |
| UTF-8 file names in zips without the UTF-8 flag were read as cp437: the manifest pointed to "missing" files, and those chapters would have been dropped from the spine. | Names are decoded as UTF-8 when they are. |
| Manifest entries for remote resources (`http://…`) counted as missing files and were removed. | Left alone. |
| `font-family: "Courier New"` without `monospace` was removed, so code lost its fixed width. | Families that are monospaced by name are kept as `monospace`. |
| Removing fonts from a book that draws icons or symbols with private-use characters would leave boxes. | Those books keep their fonts, subset, and say so. |
| Fonts and files of fixed-layout books (comics) were changed. | Only their pictures are recompressed, without resizing. |

Tests for each of these: `tests/test_safety.py`.

## PNGs with a palette (2026-11-15)

Found while comparing with Calibre (`scripts/compare_tools.py`): on *Pro Git* (188 PNG
screenshots and diagrams, 15.5 MB of pictures) Calibre's lossless `ebook-polish
--compress-images` left 10.8 MB and epuboost 12.9 MB, although epuboost had made 96 of them
smaller in pixels. Resampling a flat-colour picture creates thousands of new colours, and
Pillow's PNG encoder is weaker than Calibre's optimizer.

Measured on the first 24 of those pictures (2.17 MB): Calibre lossless 1.31 MB; Pillow at full
size 1.55 MB; Pillow after fitting to 1264x1680, 1.94 MB (bigger than at full size); the same
with a 256-colour palette, 0.44 MB; as JPEG at quality 85, 1.06 MB.

Adopted: after a PNG is prepared, a 256-colour version is tried (`_as_palette`: median cut and
fast octree for RGB, fast octree for RGBA, no dithering) and used when the worst channel's RMS
error is at most 2.55 of 255 (about 40 dB) and it saves 10%. On the PNGs of *Pro Git* and
*Eloquent JavaScript* the median was 46-48 dB; the ones under 40 dB were the photographic ones
(a cover at 31-37 dB, a portrait at 36 dB), which keep their colours. *Pro Git* now comes out at
4.7 MB (pictures 4.5 MB).

Discarded: JPEG for those pictures (bigger than the palette, and it smears text in
screenshots); a palette without the error check (banding in photographs and gradients).

## Comparison with Calibre (2026-11-15)

`scripts/compare_tools.py`, Calibre 9.18.0, epubcheck 5.1.0, same laptop. Books: *Pro Git*
2.1.450 (CC BY-NC-SA 3.0), *Eloquent JavaScript* (CC BY-NC 3.0), Project Gutenberg's *On the
Origin of Species* (#2009) and *Alice's Adventures in Wonderland* (#11), EPUB3 with images.

| *Pro Git* | original | epuboost | `ebook-polish --subset-fonts --compress-images` | `ebook-convert` |
|---|---|---|---|---|
| Size (MB) | 13.99 | 4.65 | 10.22 | 14.00 |
| Largest chapter file (KB) | 273 | 77 | 273 | 218 |
| Chapter files over 80 KB | 8 | 0 | 8 | 10 |
| Embedded fonts (MB) | 13 (0.67) | 0 | 7 (0.08) | 13 (0.67) |
| Pictures (MB) | 188 (15.45) | 188 (4.49) | 188 (10.81) | 188 (15.45) |
| Pictures larger than 1264x1680 | 96 | 0 | 96 | 96 |
| epubcheck errors | 0 | 0 | 0 | 7 |
| Time (s) | | 23.4 | 199.8 | 7.9 |

| | original | epuboost | polish | convert |
|---|---|---|---|---|
| *Eloquent JavaScript*: size (MB) | 1.38 | 1.15 | 1.23 | 1.41 |
| chapter files over 80 KB | 1 | 0 | 1 | 2 |
| CMYK or progressive pictures | 22 | 0 | 23 | 22 |
| epubcheck errors | 4 | 4 | 4 | 27 |
| *Origin of Species*: size (MB) | 1.02 | 0.85 | 0.93 | 0.99 |
| chapter files over 80 KB | 6 | 1 | 6 | 7 |
| epubcheck errors | 0 | 0 | 0 | 3 |
| *Alice*: size (MB) | 0.19 | 0.19 | 0.18 | 0.19 |
| epubcheck errors | 0 | 0 | 0 | 3 |

epuboost and polish leave the words and links as they were (the corpus checker's comparison).
`ebook-convert` rebuilds the book (files renamed, a navigation page dropped, zero-width spaces
removed), so the same comparison says nothing about it: not counted as a fault.

Not measured: page-turn times on a Kobo. Every number here is about the file.

## What it can't check

- How a page looks: fonts are removed on purpose, and pictures are resized and may get a
  palette. The checks cover words, links and the presence of pictures, not pixels.
- Pagination on RMSDK (see `kobo-pagination.md`): that needs a device.
