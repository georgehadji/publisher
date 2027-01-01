"""
Tracer Bullet -- paginate stage.

Renders the resolved document into a paginated PDF via whichever engine is
available (weasyprint, playwright, etc.).

WHY THIS TAKES `doc` (doc-effective/1), NOT `html` (typescript-html/1)
ARCHITECTURE.md §1.2 stage 11: paginate's input is "doc + styles + profile", where
`doc` is `doc.effective.json` -- the AST AFTER the integrity gate (ast-assemble) and
the override layer (resolve) have both run. The previous version took `extract`'s
raw typescript-html directly, which meant a book could be paginated without its
integrity gate (or its overrides) ever having run: the DAG had an edge that
bypassed the one thing it exists to guarantee. Consuming `doc-effective/1` makes
that structurally impossible -- there is no path to a `raw-pdf/1` artifact that
does not pass through `ast-assemble` first (BUILD_PLAN.md §3.9, §5.1 P0).

Rendering reuses `stages.rendering.ast_to_html` -- the SAME function object
`extract` calls, whose output was proven text-complete by ast-assemble --
rather than inventing a second AST-to-HTML renderer that could drift from
what the integrity gate actually verified (E1.3).
"""

from __future__ import annotations
import json
import logging
import re
from pathlib import Path

from publisher_stages import stage, StageCtx, StageResult, StageError, ErrorKind, ArtifactRef as StageArtifactRef
from publisher_cas import ContentAddressedStore, CasConfig, MediaType


# No `lang` on this root: the document nested in {html} is ast_to_html's, whose
# <html lang> (the book's language) the HTML parser carries onto this root.
PAGE_TEMPLATE = """<!DOCTYPE html>
<html>
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<style>
{css}
</style>
</head>
<body>
{html}
</body>
</html>"""


def _check_available() -> str | None:
    """
    Check which PDF renderer is available AND actually used below.

    The previous playwright branch checked only that the subprocess could be
    spawned, never its exit code (`subprocess.run(...)` without `check=True`
    doesn't raise on a nonzero return) -- so it reported "playwright" as
    available on any machine with a Python interpreter, whether or not the
    `playwright` package was installed. Nothing below this function ever
    actually rendered via playwright either; the metrics just claimed a real
    engine ran (`renderer_type=1.0`) on the same call that printed "STUB MODE".
    Only detect an engine this function's caller can actually use.
    """
    try:
        import weasyprint
        return "weasyprint"
    except ImportError:
        pass
    return None


# Characters of body text that fit on one typeset page. Only ever used to
# estimate extent when no renderer paginated the document; a real render
# reports its own page count and this constant is not consulted.
CHARS_PER_PAGE = 1800

_CHAPTER_DIV = re.compile(
    r'<div class="chapter" id="(?P<id>[^"]*)" data-number="(?P<number>[^"]*)">'
)
_TAG = re.compile(r"<[^>]+>")


def _chapters_in_order(html_body: str) -> list[dict]:
    """Chapter id/number/text-length triples, in document order.

    Read back out of the rendered HTML rather than the AST because the HTML is
    what the renderer actually paginates -- if `extract` ever stops emitting a
    chapter, the pagemap should lose it too instead of describing a chapter
    that is not in the PDF.
    """
    matches = list(_CHAPTER_DIV.finditer(html_body))
    chapters: list[dict] = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(html_body)
        text = _TAG.sub(" ", html_body[m.start():end])
        try:
            number = int(m.group("number"))
        except ValueError:
            number = i + 1
        chapters.append(
            {
                "chapterId": m.group("id") or f"ch{i + 1}",
                "number": number,
                "textLength": len(" ".join(text.split())),
            }
        )
    return chapters


def _estimate_page_count(html_body: str) -> int:
    """Approximate extent from text volume, for stub mode only."""
    text = " ".join(_TAG.sub(" ", html_body).split())
    return max(1, -(-len(text) // CHARS_PER_PAGE))


def _chapter_start_pages(chapters: list[dict], rendered_pages) -> dict[str, int]:
    """First page of each chapter, from the renderer's own anchor positions.

    `extract` emits every chapter as `<div class="chapter" id="...">`, so each
    chapter id becomes a named anchor that weasyprint records on whichever page
    it laid the element out.
    """
    wanted = {c["chapterId"] for c in chapters}
    starts: dict[str, int] = {}
    for page_number, page in enumerate(rendered_pages, start=1):
        for anchor in getattr(page, "anchors", {}) or {}:
            if anchor in wanted and anchor not in starts:
                starts[anchor] = page_number
    return starts


# Words on a paragraph's final line at or below which the line reads as a runt.
# One word is the uncontroversial case; two is already a judgement call, so the
# threshold stays where nobody has to argue about it.
RUNT_MAX_WORDS = 1
# ...and only when that line is short: under this share of the page's measure.
# A runt is a short last line. A URL breaks at its slashes, so its last line can
# be one "word" filling most of the measure -- 11 of the first real book's 24
# remaining runts, none of them short.
RUNT_MAX_FILL = 0.25

# schemas/pagemap/pagemap.schema.json's cap on paraRanges entries per page.
_PAGEMAP_SCHEMA = Path(__file__).resolve().parent.parent / "schemas" / "pagemap" / "pagemap.schema.json"
MAX_PARA_RANGES = (json.loads(_PAGEMAP_SCHEMA.read_text(encoding="utf-8"))
                   ["$defs"]["pageEntry"]["properties"]["paraRanges"]["maxItems"])


def _line_boxes(box, measure: float, boxes):
    """Every line box under `box`, in document order (as `descendants()` walks
    them), each with the content width of the block that holds it."""
    for child in getattr(box, "children", None) or []:
        if isinstance(child, boxes.LineBox):
            yield child, measure
        yield from _line_boxes(child, child.width if isinstance(child, boxes.BlockContainerBox)
                               else measure, boxes)


def _measure_pages(rendered_pages) -> dict[int, dict]:
    """Per-page composition measurements, walked out of the renderer's box tree.

    Returns `{pageNumber: {...pagemap/1 page fields...}}`, or `{}` when nothing
    could be measured.

    That distinction is the whole point, and it is why this never falls back to
    emitting the flags as False. In `pagemap/1` these fields are optional, so
    ABSENT means "not measured" and `false` means "measured, none found". A
    consumer that cannot tell those apart certifies unmeasured books as clean --
    which is precisely what the pagescan path did before this function existed:
    `platform/pagescan`'s detectors read these hints, nothing ever set them, so
    every book scanned clean.

    The definitions here are the typographic ones. `platform/pagescan/src/lib.rs`
    inverts them in its own comments -- its `detect_orphans` describes a widow --
    so do not "fix" these to agree with it:
      - orphan: a paragraph's FIRST line, alone at the BOTTOM of a page.
      - widow:  a paragraph's LAST line, alone at the TOP of a page.
      - runt:   a multi-line paragraph whose last line holds a single word and
                fills under RUNT_MAX_FILL of the measure (a short last line).

    ponytail: reads weasyprint's private `_page_box`; 70.0 still exposes no public box
    tree. If that attribute goes away this degrades to unmeasured (fields
    absent), never to wrong -- the blanket except below is what guarantees that,
    so keep it blanket.
    """
    if not rendered_pages:
        return {}
    # The Typst path calls `_build_pagemap` with `_MeasuredPage` shims that carry
    # anchors/width/height and no box tree (stages/typst_stages.py). Those pages
    # are legitimately unmeasurable, not an error, so leave without the warning.
    if not hasattr(rendered_pages[0], "_page_box"):
        return {}
    try:
        from weasyprint.formatting_structure import boxes
    except ImportError:
        return {}

    para_index: dict = {}                     # element -> index, document order
    para_ref: dict[int, str] = {}             # para index -> its AST docxId (K1), when it has one
    lines: dict[int, dict[int, int]] = {}     # page -> para index -> lines here
    words: dict[int, int] = {}                # page -> word count
    total_lines: dict[int, int] = {}          # para index -> lines everywhere
    last_line_words: dict[int, int] = {}      # para index -> words on final line
    last_line_short: dict[int, bool] = {}     # para index -> final line under RUNT_MAX_FILL

    try:
        for page_number, page in enumerate(rendered_pages, start=1):
            page_lines: dict[int, int] = {}
            page_words = 0
            # Each line against its own block's width (a cell, a note, a
            # quotation): against the page's, a full line in a narrow table
            # cell read as a short one -- a runt it was not.
            for box, measure in _line_boxes(page._page_box, page._page_box.width, boxes):
                element = getattr(box, "element", None)
                if element is None:
                    continue   # anonymous box: no source paragraph to attribute
                if element not in para_index:
                    para_index[element] = len(para_index)
                    ref = element.get("data-ref") if hasattr(element, "get") else None
                    if ref:
                        para_ref[para_index[element]] = ref
                index = para_index[element]
                page_lines[index] = page_lines.get(index, 0) + 1
                total_lines[index] = total_lines.get(index, 0) + 1
                texts = [child for child in box.descendants() if isinstance(child, boxes.TextBox)]
                line_words = sum(len(child.text.split()) for child in texts)
                page_words += line_words
                # Overwritten per line; pages and the boxes within them both walk
                # in document order, so the value left standing when the walk ends
                # is that paragraph's genuinely final line.
                last_line_words[index] = line_words
                last_line_short[index] = sum(child.width for child in texts) < RUNT_MAX_FILL * measure
            lines[page_number] = page_lines
            words[page_number] = page_words
    except Exception as exc:
        print(f"  [paginate] composition not measured ({type(exc).__name__}: {exc})")
        return {}

    spans: dict[int, list[int]] = {}
    for page_number, page_lines in lines.items():
        for index in page_lines:
            spans.setdefault(index, []).append(page_number)

    measured: dict[int, dict] = {}
    for page_number, page_lines in lines.items():
        orphan = widow = runt = False
        widow_refs: list[str] = []
        runt_refs: list[str] = []
        for index, count in page_lines.items():
            where = spans[index]
            if count == 1 and len(where) > 1:
                if page_number == where[0]:
                    orphan = True    # first line stranded, paragraph continues
                elif page_number == where[-1]:
                    widow = True     # last line stranded, paragraph began earlier
                    widow_refs += [para_ref[index]] if index in para_ref else []
            if (
                page_number == where[-1]
                and total_lines.get(index, 0) > 1
                and last_line_words.get(index, 0) <= RUNT_MAX_WORDS
                and last_line_short.get(index, True)
            ):
                runt = True
                runt_refs += [para_ref[index]] if index in para_ref else []
        entry: dict = {
            "hasOrphans": orphan,
            "hasWidows": widow,
            "hasRunts": runt,
            "wordCount": words[page_number],
        }
        # K1 (docs/COMPOSITOR_PATCH_PLAN.md): which paragraph each flag is about.
        # Absent when the paragraph has no docxId (the synthetic corpus), never guessed.
        if widow_refs:
            entry["widowRefs"] = widow_refs
        if runt_refs:
            entry["runtRefs"] = runt_refs
        if page_lines:
            entry["paraRanges"] = [
                {"paraIndex": i, "linesOnPage": c, **({"ref": para_ref[i]} if i in para_ref else {})}
                for i, c in sorted(page_lines.items())
            ][:MAX_PARA_RANGES]
        measured[page_number] = entry
    return measured


def _build_pagemap(chapters: list[dict], page_count: int, rendered_pages) -> dict:
    """Assemble a `pagemap/1` describing which chapter occupies which page.

    With a real render this is measured. Without one it is apportioned by text
    volume -- still an estimate, but one that at least tracks the manuscript
    instead of claiming, as this stage used to, that a single chapter `ch1`
    spans every page of every book.
    """
    if not chapters:
        chapters = [{"chapterId": "ch1", "number": 1, "textLength": 1}]

    if rendered_pages is not None:
        starts_by_id = _chapter_start_pages(chapters, rendered_pages)
    else:
        total = sum(c["textLength"] for c in chapters) or 1
        starts_by_id = {}
        cursor = 0
        for c in chapters:
            starts_by_id[c["chapterId"]] = min(page_count, 1 + cursor * page_count // total)
            cursor += c["textLength"]

    # A chapter the renderer never placed (empty, or dropped in layout) inherits
    # its predecessor's page rather than defaulting to page 1 out of order.
    starts: list[int] = []
    previous = 1
    for c in chapters:
        previous = max(previous, starts_by_id.get(c["chapterId"], previous))
        starts.append(previous)

    entries = []
    for i, c in enumerate(chapters):
        start = starts[i]
        end = (starts[i + 1] - 1) if i + 1 < len(chapters) else page_count
        end = max(start, min(end, page_count))
        entries.append(
            {
                "chapterId": c["chapterId"],
                "number": c["number"],
                "startPage": start,
                "endPage": end,
                "pageCount": end - start + 1,
            }
        )

    owner_of_page = {}
    for e in entries:
        for p in range(e["startPage"], e["endPage"] + 1):
            owner_of_page.setdefault(p, e["chapterId"])
    first_chapter = entries[0]["chapterId"]

    width_pt, height_pt = 432.0, 648.0
    if rendered_pages:
        width_pt = float(getattr(rendered_pages[0], "width", width_pt))
        height_pt = float(getattr(rendered_pages[0], "height", height_pt))

    # Composition measurements, where the renderer laid out a box tree to walk.
    # Pages missing from this map keep only the structural fields below, which
    # reads downstream as "not measured" rather than "measured and clean".
    measured = _measure_pages(rendered_pages)

    pages = []
    for p in range(1, page_count + 1):
        entry = {
            "pageNumber": p,
            "folio": p,
            "side": "recto" if p % 2 == 1 else "verso",
            "widthPt": width_pt,
            "heightPt": height_pt,
            # Pages before the first chapter are front matter; the schema still
            # requires a chapterId, so they are attributed to chapter one.
            "chapterId": owner_of_page.get(p, first_chapter),
        }
        entry.update(measured.get(p, {}))
        pages.append(entry)

    return {"schema": "pagemap/1", "pages": pages, "chapters": entries}



def requested_font_families(css: str) -> list[str]:
    """The single-family `font-family` values a stylesheet asks for, in order.

    Stacks ("'Consolas', 'Monaco', monospace") are skipped: they name their own
    fallbacks, and the vault resolves design faces, not system code fonts.
    """
    values = re.findall(r"font-family\s*:\s*([^;{}]+);", css)
    singles = [v.strip().strip("'\"") for v in values if "," not in v]
    return list(dict.fromkeys(v for v in singles if v and v != "inherit"))


def _in_seq_order(notes: list) -> None:
    """Sort weasyprint footnote boxes in place by `data-seq`, when all have one."""
    seqs = [getattr(note, "element", None) is not None and note.element.get("data-seq")
            for note in notes]
    if len(notes) > 1 and all(seqs):
        order = sorted(range(len(notes)), key=lambda i: int(seqs[i]))
        notes[:] = [notes[i] for i in order]


def notes_in_document_order() -> None:
    """Keep the book's footnotes in order across pages. Idempotent.

    weasyprint 70 can carry notes over out of order ("10. 9.") when it moves
    them to protect a paragraph's orphans or widows: its queue of notes waiting
    for the next page gets reversed, and a later note then fits where an
    earlier one did not. Two hooks, both sorting by each note's `data-seq`
    (rendering.PrintNotes), only when every note carries one -- any other
    document renders exactly as weasyprint lays it out:
      - `make_page`: the waiting queue, before a page lays it out;
      - `LayoutContext._update_footnote_area`: the page's own notes, whenever
        its footnote area is rebuilt.

    ponytail: patches weasyprint internals. If either name goes away the hook
    is skipped, and test_long_footnotes' order check fails on the Windows fonts.
    """
    from weasyprint.layout import LayoutContext, page as page_module

    update = getattr(LayoutContext, "_update_footnote_area", None)
    if update is not None and not getattr(update, "_in_document_order", False):
        def _update_footnote_area(self):
            _in_seq_order(self.current_page_footnotes)
            return update(self)

        _update_footnote_area._in_document_order = True
        LayoutContext._update_footnote_area = _update_footnote_area

    make_page = getattr(page_module, "make_page", None)
    if make_page is not None and not getattr(make_page, "_in_document_order", False):
        def _make_page(context, *args, **kwargs):
            _in_seq_order(context.reported_footnotes)
            return make_page(context, *args, **kwargs)

        _make_page._in_document_order = True
        page_module.make_page = _make_page


_FONT_FACE_URL = re.compile(r"url\((['\"]?)(file:[^'\")]+)\1\)")


def local_only_fetcher(work: Path, font_face_css: str):
    """A weasyprint `url_fetcher` that loads the render's own files and nothing else:
    anything under `work` (the figures `materialize_media` wrote) and exactly the
    font files `@font-face` pinned. `data:` URIs pass; every other URL -- http(s),
    a file elsewhere on the worker -- is refused.

    The HTML is ours (every tenant string is escaped), so no tenant URL reaches
    the renderer today. This makes that a property of the render rather than of
    every future edit to the renderer: nothing a book contains can make the
    worker open a socket or read a file that is not the book's own.

    weasyprint 70 takes a `URLFetcher` instance, not a function (it reads the
    fetcher's own `_fail_on_errors`), so the check lives in a `fetch` override.
    """
    from urllib.parse import urlparse
    from urllib.request import url2pathname

    from weasyprint.urls import URLFetcher

    root = work.resolve()
    fonts = {Path(url2pathname(urlparse(url).path)).resolve()
             for _, url in _FONT_FACE_URL.findall(font_face_css)}

    class LocalOnlyFetcher(URLFetcher):
        def fetch(self, url, headers=None):
            if url.startswith("file:"):
                path = Path(url2pathname(urlparse(url).path)).resolve()
                allowed = path in fonts or path.is_relative_to(root)
            else:
                allowed = url.startswith("data:")
            if not allowed:
                raise ValueError(f"paginate loads only its own media and fonts; refused {url[:120]!r}")
            return super().fetch(url, headers)

    return LocalOnlyFetcher()


def _family_name(font) -> str:
    family = getattr(font, "family", "") or ""
    return family.decode("utf-8", "replace") if isinstance(family, bytes) else str(family)

def _stylesheet(css_path: str | None) -> str:
    """The CSS a render uses: design-compile's, or the house design's."""
    if css_path and Path(css_path).exists():
        return Path(css_path).read_text()
    from templates import house_designspec
    from stages.rendering import emit_css
    return emit_css(house_designspec())


def _draw_equations(html_body: str, work: Path) -> str:
    """The book's equations as Typst-drawn images; the HTML unchanged without any.
    pandoc and typst are required then, as on the Typst path: an equation the
    renderer cannot draw fails the build, never prints as loose characters."""
    from stages.math_render import typeset_equations
    if "<math" not in html_body:
        return html_body
    from stages.typst_stages import _require_binary, _run
    try:
        drawn = typeset_equations(html_body, work, pandoc=_require_binary("pandoc", "PUBLISHER_PANDOC_BIN"),
                                  typst=_require_binary("typst", "PUBLISHER_TYPST_BIN"), run=_run)
    except ValueError as exc:
        raise StageError(kind=ErrorKind.ENGINE_BUG, message=f"equations: {exc}") from exc
    if "<math" in drawn:                        # a form MATH does not match
        raise StageError(kind=ErrorKind.ENGINE_BUG, message="an equation was left undrawn")
    return drawn


class _DroppedPageRules(logging.Handler):
    """weasyprint ignores a whole `@page` rule it cannot read, with only a log
    line: `:recto` cost every book its mirrored margins and running heads."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage().startswith("Unsupported @page selector"):
            self.messages.append(record.getMessage())


def _font_files_salt(inputs: dict) -> str:
    """Cache-key salt (W7): the bytes of every font file this render would
    embed. The CSS only names families; which files those resolve to is the
    worker's disk, so without this a changed or newly installed font was
    served the PDF rendered with the old one."""
    from publisher_prepress.fontvault import fontset_hash
    fonts = fontset_hash(requested_font_families(_stylesheet(inputs.get("css_path"))))
    from stages.typst_stages import toolchain_versions
    return f"{fonts}|{toolchain_versions()}"


@stage(
    name="paginate",
    version=29,  # v29: a list keeps its start number and its letters or Roman numerals. v28: a page rule weasyprint drops fails the build; fallback CSS as design-compile v18; struck and underlined text kept. v27: each drawn equation is followed by its text as a hidden run, the PDF text layer (stages/math_render.py). v26: numbered equations carry their number (rendering.py). v25: the cache key includes the pandoc and typst versions (typst_stages.toolchain_versions). v24: equations drawn by Typst as K-only SVG (stages/math_render.py). v23: the HTML carries MathML. v22: the drop cap is a floated span, not ::first-letter, which crashed weasyprint 70 when a chapter-opening paragraph was pushed to the next page (rendering.DROP_CAP). v21: a paragraph's `fit` sets its tracking (rendering.FIT_TRACKING, K2). v20: the pagemap names each paragraph (paraRanges[].ref) and the paragraphs behind a widow or runt (widowRefs, runtRefs) -- K1. v19: the cache key includes the font files' bytes (cache_salt). v18: fallback CSS from house_designspec (see design-compile v11); <html> takes the book's lang; paraRanges cap read from the pagemap schema. v17: fallback CSS: black and grey text print on K alone (rendering.black_plate), not as RGB the press conversion makes rich black. v16: notes carry over in document order (data-seq, paginate_stage.notes_in_document_order); no footnote-policy: line (it stranded lines: 27 widows, 23 one-line pages).
                 # v15: keep span: a paragraph's last two words (and its note calls) never split in print; a runt is a one-word last line under RUNT_MAX_FILL of the measure.
                 # v14: weasyprint 70 (URLFetcher subclass; footnote-policy keeps notes on their call page; 2400 s deadline).
                 # v9: footnotes render inside the paragraph that cites them (a lone call number no longer gets a line).
                 # v13: weasyprint loads only the render's own media and fonts (local_only_fetcher).
                 # v12: long footnotes set in pieces, own note numbers (rendering.PrintNotes), footnote area capped.
                 # v10: link hrefs are percent-encoded (rendering._safe_href).
                 # v11: memory budget 256 -> 1024 MB (see memory_budget_mb below); figures
                 # reach the renderer without alpha (stages/media.py opaque).
                 # v8: fonts are resolved through the vault, pinned with @font-face,
                 # embedded in full, and a family that is not installed fails the
                 # render (INFRA) instead of being silently substituted.
                 # v7: deadline raised to 1200 s (output unchanged; the version
                 # lint requires a bump for any change to a stage module).
                 # v6: pagemap/1 is consumed by `preflight`, so it is no longer a
                 # terminal output. v5: pagemap/1 carries measured composition data (paraRanges,
                 # wordCount, widow/orphan/runt flags) walked out of the
                 # renderer's box tree -- see _measure_pages. v4: pagemap/1
                 # declared terminal (U6).
    inputs={"doc_path": "doc-effective/1", "css_path": "text/css"},
    # NEITHER is a root input: `css_path`'s schema (text/css) is produced by
    # `design-compile`; `doc_path`'s (doc-effective/1) by `resolve`, which itself
    # requires `ast` from `ast-assemble`. Marking either as root would let a build
    # reach `paginate` without the chain that includes the text-integrity gate ever
    # having run -- the exact DAG bypass this rewire exists to close (BUILD_PLAN.md
    # F2.1, §5.1 P0). Do not "fix" a broken reachability chain by promoting an input
    # to root; fix the chain instead.
    outputs={"pdf": "raw-pdf/1", "pagemap": "pagemap/1"},
    # No longer terminal: `preflight` declares `pagemap_path: "pagemap/1"` as a
    # required input and gates on the composition measured into it. Leaving it
    # listed here would suppress the orphan-output check on an output that now
    # has a real consumer -- and the declaration would simply be false.
    # Alternative impl of one step: `paginate-typst` renders the same
    # doc-effective/1 through pandoc + Typst. stages/__init__.py selects one.
    implements="paginate",
    cache_salt=_font_files_salt,
    toolchain=["render-engine"],
    fixtures="fixtures/paginate/v1",
    # weasyprint's layout grows with the page count: the first real book
    # (805 pages) grew the worker's address space by 328 MB here, over the old
    # 256 MB budget -- which Windows never enforced, so it only failed in the
    # worker image. 1024 covers a book about twice that long.
    memory_budget_mb=1024,
    # The first real book (880 pages, 477 footnotes) took 235 s to render on a
    # quiet dev machine -- against the 300 s default, so any load tipped it over.
    # ~5x headroom for slower workers. Note a timed-out stage is not killed: its
    # thread runs on (the executor cannot stop it), so this is also the budget
    # for wasted work. weasyprint 70 with `footnote-policy: line` takes 720 s on
    # the same book, idle (62.3: 480 s), and 940 s beside the test suite -- so
    # 1200 no longer had the headroom this comment promises.
    timeout_s=2400,
    queue="q.composition",
    description="Render the resolved document + CSS into a paginated PDF",
)
def paginate(ctx: StageCtx, doc_path: str | None = None, css_path: str | None = None) -> StageResult:
    """Paginate stage -- render the resolved AST + CSS into a PDF."""
    if doc_path is None:
        raise StageError(kind=ErrorKind.BAD_INPUT, message="paginate requires 'doc_path' (from resolve)")

    doc_path_p = Path(doc_path)
    if not doc_path_p.exists():
        raise StageError(kind=ErrorKind.BAD_INPUT, message=f"Document input not found: {doc_path}")

    doc = json.loads(doc_path_p.read_bytes())
    from stages.rendering import ast_to_html
    html_body = ast_to_html(doc)
    work = Path(ctx.work_dir)
    # weasyprint has no MathML: it would print an equation's characters in a
    # row ("a2" for a/2). Typst draws them (stages/math_render.py).
    html_body = _draw_equations(html_body, work)

    css = _stylesheet(css_path)

    full_html = PAGE_TEMPLATE.format(css=css, html=html_body)
    families = requested_font_families(css)

    # Figures are referenced as `media/<sha256>.<ext>`; the bytes live in CAS and
    # have to be on disk beside the HTML before the renderer resolves them.
    from stages.media import materialize_media
    images = materialize_media(html_body, ctx.cas_root, work)
    if images:
        print(f"  [paginate] materialized {len(images)} figure(s)")

    chapters = _chapters_in_order(html_body)

    renderer = _check_available()
    pdf_bytes = None
    rendered_pages = None
    fallback_fonts: list[str] = []

    if renderer == "weasyprint":
        # Outside the try below on purpose: a render exception there falls back
        # to stub mode, and a missing font must never quietly become that.
        from publisher_prepress.fontvault import font_faces
        faces, missing = font_faces(families)
        if missing:
            raise StageError(
                kind=ErrorKind.INFRA,
                message=f"Font(s) {missing} are not installed on this worker, so the book "
                        "would be set in a substitute face. Install them, or point "
                        "PUBLISHER_FONT_DIRS at a folder that holds them.",
            )
        full_html = PAGE_TEMPLATE.format(css=faces + "\n" + css, html=html_body)
        dropped = _DroppedPageRules()
        logging.getLogger("weasyprint").addHandler(dropped)
        try:
            import weasyprint
            # `.render()` before `.write_pdf()` so the laid-out document itself is
            # available. It is the only authority on how many pages there are and
            # where each chapter landed; counting tags in the *input* HTML cannot
            # know either, because pagination is what the renderer decides.
            # base_url is what makes the relative `media/...` srcs resolve; a
            # string-only HTML() has no base and every figure silently renders
            # as an empty box.
            notes_in_document_order()
            document = weasyprint.HTML(string=full_html, base_url=str(work),
                                       url_fetcher=local_only_fetcher(work, faces)).render()
            # full_fonts: PN Katsoulidis forbids subsetting (fsType 0x0100), and a
            # whole face costs a few hundred KB in an 800-page book.
            pdf_bytes = document.write_pdf(full_fonts=True)
            rendered_pages = document.pages
            fallback_fonts = sorted(
                _family_name(f) for f in document.fonts.values()
                if _family_name(f) not in families
            )
            if fallback_fonts:
                # Glyphs the chosen face lacks (the first real book: ʼ ― ∙ and a
                # few combining accents) come from another font. Reported, not
                # fatal: the face itself is set; a handful of symbols are not.
                print(f"  [paginate] fallback font(s) for missing glyphs: {fallback_fonts}")
            print(f"  [paginate] Rendered PDF via weasyprint "
                  f"({len(pdf_bytes)} bytes, {len(rendered_pages)} pages)")
        except Exception as e:
            print(f"  [paginate] weasyprint failed: {e}")
        finally:
            logging.getLogger("weasyprint").removeHandler(dropped)
        if dropped.messages:
            raise StageError(kind=ErrorKind.ENGINE_BUG,
                             message=f"weasyprint dropped page rules: {dropped.messages}")

    if pdf_bytes is None:
        # No real renderer produced a PDF. A stub HTML report may stand in for one
        # ONLY when the caller has explicitly opted into stub engines (the local
        # tracer bullet). Any other caller -- in particular, anything the API can
        # trigger -- gets a hard failure rather than a "page_count" and "PDF" that
        # were never actually paginated (BUILD_PLAN.md D8: no silent fallback that
        # downgrades quality without telling the user).
        if not ctx.allow_stub_engines:
            raise StageError(
                kind=ErrorKind.INFRA,
                message="No PDF render engine available (weasyprint, playwright) "
                        "and allow_stub_engines is not set. A build cannot silently "
                        "substitute an unpaginated HTML dump for a PDF.",
            )
        pdf_bytes = full_html.encode("utf-8")
        page_count = _estimate_page_count(html_body)
        print(f"  [paginate] STUB MODE (allow_stub_engines=True): no renderer available, "
              f"producing an HTML report instead of a real PDF")
        print(f"  [paginate] page_count is a text-volume ESTIMATE ({page_count}), not a "
              f"layout result -- no renderer paginated this document")

    if rendered_pages is not None:
        page_count = len(rendered_pages)

    cas_root = Path(ctx.cas_root)
    cas = ContentAddressedStore(CasConfig(local_cache_root=cas_root))

    media_type = MediaType.APPLICATION_PDF if renderer and pdf_bytes[:4] == b"%PDF" else MediaType.TEXT_HTML
    ref = cas.put(pdf_bytes, media_type=media_type)

    pagemap = _build_pagemap(chapters, page_count, rendered_pages)
    pagemap_bytes = json.dumps(pagemap, indent=2).encode("utf-8")
    pm_ref = cas.put(pagemap_bytes, media_type=MediaType("application/json"))

    print(f"  [paginate] Produced {page_count} page(s): PDF={ref.hash}, pagemap={pm_ref.hash}")

    return StageResult(
        artifacts=[
            StageArtifactRef(
                kind="pdf",
                hash=str(ref.hash),
                media_type=str(media_type),
                size=len(pdf_bytes),
            ),
            StageArtifactRef(
                kind="pagemap",
                hash=str(pm_ref.hash),
                media_type="application/json",
                size=len(pagemap_bytes),
            ),
        ],
        metrics={
            "page_count": page_count,
            # Whether `page_count` was measured from a laid-out document or
            # merely estimated from text volume. Anything that prices a spine
            # or a print run off page_count must refuse the estimated variety.
            "page_count_measured": 1.0 if rendered_pages is not None else 0.0,
            "chapter_count": float(len(chapters)),
            "output_size_bytes": len(pdf_bytes),
            "renderer_type": 1.0 if renderer else 0.0,
            "stub_engine": 0.0 if renderer else 1.0,
            # Faces that filled glyphs the design face lacks (see the render).
            "fallback_font_count": float(len(fallback_fonts)),
        },
    )
