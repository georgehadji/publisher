"""
The Typst render path -- geometry, DAG selection, and (when the toolchain is
installed) a real pandoc + Typst render.

The first two tests run everywhere. The third is the one that matters and is
skipped without pandoc/typst on PATH; that is deliberate -- the stage itself
refuses to stub, so a machine without the binaries has nothing to assert about
a render that cannot happen.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from publisher_stages import StageCtx
import stages  # noqa: F401 -- registers every stage
from publisher_prepress.fontvault import locate_font
from stages.typst_stages import _emit_typst, paginate_typst

HAVE_TOOLCHAIN = bool(shutil.which("pandoc") and shutil.which("typst"))
# paginate-typst refuses a design face it cannot find on the machine (W8).
HAVE_FACE = locate_font("GFS Didot") is not None

DOC = {
    "schema": "doc-effective/1",
    "metadata": {"title": "Test Book"},
    "frontMatter": [],
    "body": [
        {
            "type": "chapter",
            "attrs": {"id": "ch1", "number": 1, "title": "The First"},
            "content": [{"type": "paragraph",
                         "content": [{"type": "text", "text": "Alpha. " * 400}]}],
        },
        {
            "type": "chapter",
            "attrs": {"id": "ch2", "number": 2, "title": "The Second"},
            "content": [{"type": "paragraph",
                         "content": [{"type": "text", "text": "Beta. " * 400}]}],
        },
    ],
    "backMatter": [],
}

SPEC = {
    "preferredEngine": "typst",
    "trimSize": {"width": 152.4, "height": 228.6, "unit": "mm"},
    "typography": {"bodyFont": {"family": "GFS Didot"}, "bodySize": 10.5,
                   "leading": 14.0, "paragraphIndent": 1.5,
                   "bodyAlignment": "justified"},
    "margins": {"top": 18, "bottom": 20, "inside": 15, "outside": 20},
    "folio": {"position": "bottom-center", "style": "arabic"},
    "runningHeads": {"versoSource": "book-title"},
    "chapterOpenings": {"startsOn": "recto", "titleTreatment": "centered"},
    "colors": {"text": "#000000", "paper": "#FFFFFF"},
}


def test_bleed_grows_page_box_and_margins():
    """Typst writes no TrimBox, so `finish-gs` insets one from the MediaBox --
    which only works if the renderer laid out at trim + 2*bleed with margins
    grown to match. A page emitted at exactly trim cannot carry bleed at all,
    and preflight is right to fail it."""
    styles = _emit_typst(SPEC, bleed_mm=3.0)

    assert "width: 158.4mm" in styles      # 152.4 + 2*3
    assert "height: 234.6mm" in styles     # 228.6 + 2*3
    assert "top: 21mm" in styles           # 18 + 3
    assert "outside: 23mm" in styles       # 20 + 3
    # Type size 10.5 with 14.0 baseline-to-baseline is a 3.5pt Typst leading.
    assert "leading: 3.5pt" in styles
    assert 'pagebreak(to: "odd"' in styles

    at_trim = _emit_typst(SPEC, bleed_mm=0.0)
    assert "width: 152.4mm" in at_trim
    assert "top: 18mm" in at_trim


def test_typst_selection_keeps_the_dag_clean():
    """Selecting the Typst path must bind exactly one producer of raw-pdf/1 and
    leave no unsatisfiable input -- the CSS emitter and weasyprint renderer go
    inactive, they do not co-exist.

    E1.2: builds its OWN registry via build_registry() rather than mutating
    the shared global -- no try/finally restore needed, and a concurrent test
    building a CSS registry can no longer observe this one's selection.
    """
    from publisher_stages import RegistryConfig, RenderEngine, build_registry

    registry = build_registry(RegistryConfig(render_engine=RenderEngine.TYPST))

    errors = [v for v in registry.check_integrity() if v["severity"] == "error"]
    assert errors == [], errors

    dag = registry.derive_dag()
    assert "paginate-typst" in dag["finish-gs"]
    assert "paginate" not in dag["finish-gs"]
    assert "design-compile-typst" in dag["paginate-typst"]


@pytest.mark.skipif(not (HAVE_TOOLCHAIN and HAVE_FACE),
                    reason="pandoc, typst or the GFS Didot face is not installed")
def test_renders_a_real_pdf_with_measured_chapter_pages():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        doc_path = tmp_path / "doc.json"
        doc_path.write_text(json.dumps(DOC), encoding="utf-8")
        typ_path = tmp_path / "styles.typ"
        typ_path.write_text(_emit_typst(SPEC, bleed_mm=3.0), encoding="utf-8")

        ctx = StageCtx(
            build_id="test-typst",
            deterministic_seed="test-typst",
            deadline=datetime.now(timezone.utc),
            memory_budget_mb=512,
            work_dir=str(tmp_path),
            cas_root=str(tmp_path / "cas"),
        )
        result = paginate_typst(ctx, doc_path=str(doc_path), typ_path=str(typ_path))

        pdf = next(a for a in result.artifacts if a.kind == "pdf")
        assert (Path(ctx.cas_root) / pdf.hash[:2] / pdf.hash[2:4] / pdf.hash
                ).read_bytes()[:4] == b"%PDF"

        assert result.metrics["page_count_measured"] == 1.0
        assert result.metrics["page_count"] >= 2
        # Both chapters must be LOCATED, not apportioned: the pagemap is what a
        # spine width is ultimately priced off.
        assert result.metrics["chapters_located"] == 2.0

        pm = next(a for a in result.artifacts if a.kind == "pagemap")
        pagemap = json.loads(
            (Path(ctx.cas_root) / pm.hash[:2] / pm.hash[2:4] / pm.hash).read_bytes())
        ch2 = next(c for c in pagemap["chapters"] if c["chapterId"] == "ch2")
        assert ch2["startPage"] > 1
        assert ch2["startPage"] % 2 == 1, "chapters open recto per the DesignSpec"


@pytest.mark.skipif(not (HAVE_TOOLCHAIN and HAVE_FACE),
                    reason="pandoc, typst or the GFS Didot face is not installed")
def test_equations_are_typst_math_in_the_pinned_math_face(tmp_path):
    """pandoc reads the HTML's MathML as Typst math -- an inline equation in its
    line, a displayed one as a block -- and the preamble names the math face."""
    from stages.rendering import MATH_FONT
    from stages.tests.test_equation_text import _book

    styles = _emit_typst(SPEC)
    assert f'#show math.equation: set text(font: "{MATH_FONT}")' in styles
    (tmp_path / "doc.json").write_text(json.dumps(_book()), encoding="utf-8")
    (tmp_path / "styles.typ").write_text(styles, encoding="utf-8")
    ctx = StageCtx(build_id="t", deterministic_seed="t", deadline=datetime.now(timezone.utc),
                   memory_budget_mb=512, work_dir=str(tmp_path / "work"), cas_root=str(tmp_path / "cas"))
    result = paginate_typst(ctx, doc_path=str(tmp_path / "doc.json"), typ_path=str(tmp_path / "styles.typ"))

    pdf = next(a for a in result.artifacts if a.kind == "pdf")
    data = (Path(ctx.cas_root) / pdf.hash[:2] / pdf.hash[2:4] / pdf.hash).read_bytes()
    assert b"NewCMMath" in data
    main = next((tmp_path / "work").rglob("main.typ")).read_text(encoding="utf-8")
    # The shape, not one pandoc version's spelling (CI pins 3.5, as the worker):
    # inline math hugs its `$`, displayed math has spaces inside them.
    import re
    assert re.search(r"grows as \$E[^$]*rho[^$]*\S\$(?:#box\(width: 0pt[^\n]*?\)\])?, and", main)
    assert 'fill: white, "E=18' in main          # the equation's text, hidden after it
    assert re.search(r"\$ sum_[^$]+ \$", main)


@pytest.mark.skipif(not (HAVE_TOOLCHAIN and HAVE_FACE),
                    reason="pandoc, typst or the GFS Didot face is not installed")
def test_a_chapter_title_is_text_not_markup(tmp_path):
    """Set as `["..."]` a title is markup: it printed in quotation marks, lost
    its `#`, and one with a `$` failed the build."""
    title = "C# and *stars* cost $5"
    chapter = {**DOC["body"][0], "attrs": {"id": "ch1", "number": 1, "title": title}}
    doc_path, typ_path = tmp_path / "doc.json", tmp_path / "styles.typ"
    doc_path.write_text(json.dumps({**DOC, "body": [chapter]}), encoding="utf-8")
    typ_path.write_text(_emit_typst(SPEC), encoding="utf-8")
    ctx = StageCtx(build_id="t", deterministic_seed="t", deadline=datetime.now(timezone.utc),
                   memory_budget_mb=512, work_dir=str(tmp_path), cas_root=str(tmp_path / "cas"))
    paginate_typst(ctx, doc_path=str(doc_path), typ_path=str(typ_path))
    assert f'#heading(level: 1, "{title}")' in (tmp_path / "typst" / "main.typ").read_text(encoding="utf-8")


@pytest.mark.skipif(not (HAVE_TOOLCHAIN and HAVE_FACE and shutil.which("pdftotext")),
                    reason="pandoc, typst, pdftotext or the GFS Didot face is not installed")
def test_a_blank_page_is_empty_and_back_matter_is_headed_by_its_own_title(tmp_path):
    def para(text):
        return {"type": "paragraph", "content": [{"type": "text", "text": text}]}
    doc = {"schema": "doc-effective/1", "metadata": {"title": "My Book", "language": "en-GB"},
           "frontMatter": [{"type": "titlePage", "content": [para("Front")]}],
           "body": [{"type": "chapter", "attrs": {"id": "c1", "number": 1, "title": "Chapter One"},
                     "content": [para("Short.")]}],
           "backMatter": [{"type": "colophon", "content": [para("Sources"), para("Set in Didot.")]}]}
    (tmp_path / "doc.json").write_text(json.dumps(doc), encoding="utf-8")
    (tmp_path / "styles.typ").write_text(_emit_typst(SPEC), encoding="utf-8")
    ctx = StageCtx(build_id="t", deterministic_seed="t", deadline=datetime.now(timezone.utc),
                   memory_budget_mb=256, work_dir=str(tmp_path), cas_root=str(tmp_path / "cas"))
    paginate_typst(ctx, doc_path=str(tmp_path / "doc.json"), typ_path=str(tmp_path / "styles.typ"))
    pdf = next((tmp_path / "typst").glob("*.pdf"))
    text = subprocess.run(["pdftotext", "-layout", str(pdf), "-"], capture_output=True, check=True)
    pages = [p.split() for p in text.stdout.decode("utf-8").split("\f")]
    assert pages[1] == [] and pages[3] == []        # the blank versos
    assert "SOURCES" in pages[4] and "CHAPTER" not in pages[4]
