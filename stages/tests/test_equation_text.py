"""
An equation's text, read by every side of the integrity gate: `ast_text` (the
AST), `extract_text_from_html` over `extract`'s HTML (ast-assemble), and the
EPUB's spine text (the epub stage). They agree only through
`publisher_structure.mathml`; a fourth reading would be a drift.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from publisher_stages import StageCtx
from publisher_structure.mathml import MathMLError
from publisher_structure.rules import extract_text_from_html, normalize_text
from stages.rendering import ast_to_html
from stages.text_stream import ast_text

NS = 'xmlns="http://www.w3.org/1998/Math/MathML"'
WAVE = (f'<math {NS}><mi>E</mi><mo>=</mo><mfrac><mn>1</mn><mn>8</mn></mfrac>'
        '<mi>ρ</mi><mi>g</mi><msup><mi>H</mi><mn>2</mn></msup></math>')
SUM = (f'<math {NS}><munderover><mo>∑</mo><mrow><mi>i</mi><mo>=</mo><mn>1</mn></mrow>'
       '<mi>n</mi></munderover><msub><mi>x</mi><mi>i</mi></msub></math>')


def _book() -> dict:
    return {"schema": "doc-effective/1", "metadata": {"title": "T", "language": "en"},
            "frontMatter": [], "backMatter": [], "body": [
        {"type": "chapter", "attrs": {"number": 1, "id": "c1", "title": "Waves"}, "content": [
            {"type": "paragraph", "content": [
                {"type": "text", "text": "The energy grows as "},
                {"type": "math", "content": WAVE},
                {"type": "text", "text": ", and the sum"}]},
            {"type": "equation", "content": SUM},
            {"type": "paragraph", "content": [{"type": "text", "text": "closes the proof."}]}]}]}


def _ctx(tmp_path) -> StageCtx:
    return StageCtx(build_id="t", deterministic_seed="t", deadline=datetime.now(timezone.utc),
                    memory_budget_mb=128, work_dir=str(tmp_path / "work"),
                    cas_root=str(tmp_path / "cas"))


def _doc(tmp_path, book: dict) -> str:
    path = tmp_path / "doc.json"
    path.write_text(json.dumps(book), encoding="utf-8")
    return str(path)


def test_the_print_gate_reads_an_equation_as_the_ast_does():
    book = _book()
    source = normalize_text(ast_text(book))
    assert "grows as E=18ρgH2, and the sum ∑i=1nxi closes" in source
    assert normalize_text(extract_text_from_html(ast_to_html(book))) == source


def test_a_word_equation_passes_ingest_and_the_print_gate():
    from pathlib import Path
    from publisher_ingest import docx_to_ast
    word = Path(__file__).resolve().parents[2] / "corpus" / "word" / "word-equation.docx"
    book = docx_to_ast(word, store_media=lambda b, t, n: "0" * 64)
    source = normalize_text(ast_text(book))
    assert "square of its height: E=18ρgH2." in source
    assert normalize_text(extract_text_from_html(ast_to_html(book))) == source


def test_the_epub_stage_passes_its_own_text_check(tmp_path):
    from stages.secondary_output_stages import epub
    # The stage fails unless the stored package's text equals ast_text.
    epub(_ctx(tmp_path), doc_path=_doc(tmp_path, _book()))


def test_a_displayed_equation_is_a_block_and_an_inline_one_is_not():
    html = ast_to_html(_book())
    assert f'<div class="equation"><math {NS} display="block"><munderover>' in html
    assert f'grows as <math {NS}><mi>E</mi>' in html


def test_the_page_carries_parsed_mathml_not_the_stored_string():
    book = _book()
    book["body"][0]["content"][1]["content"] = SUM.replace("<mi>n</mi>", '<mi onclick="x()">n</mi>')
    with pytest.raises(MathMLError):
        ast_to_html(book)


TOOLS = bool(shutil.which("pandoc") and shutil.which("typst"))


@pytest.mark.skipif(not TOOLS, reason="pandoc or typst is not installed")
def test_the_css_path_draws_each_equation_in_black_ink_alone(tmp_path):
    """weasyprint has no MathML; Typst draws each equation, and its RGB black is
    rewritten to K, so the page holds no four-colour black anywhere."""
    pytest.importorskip("weasyprint")
    from publisher_prepress import ghostscript
    if ghostscript.find_binary() is None:
        pytest.skip("Ghostscript is not installed")
    from stages.paginate_stage import paginate

    ctx = _ctx(tmp_path)
    result = paginate(ctx, doc_path=_doc(tmp_path, _book()))
    svgs = sorted((tmp_path / "work" / "math").glob("*.svg"))
    assert len([s for s in svgs if not s.name.startswith("eq-")]) == 2
    assert all("device-cmyk(0 0 0 1)" in s.read_text(encoding="utf-8") and 'fill="#' not in s.read_text(encoding="utf-8")
               for s in svgs if not s.name.startswith("eq-"))

    pdf = next(a for a in result.artifacts if a.kind == "pdf")
    path = Path(ctx.cas_root) / pdf.hash[:2] / pdf.hash[2:4] / pdf.hash
    inks = set().union(*ghostscript.page_colours(path))
    assert (0, 0, 0, 100) in inks
    assert not [c for c in inks if c[3] > 50 and (c[0] or c[1] or c[2])], "rich black on the page"

    # The pictures have no text; the hidden run after each is the PDF's text layer.
    if shutil.which("pdftotext"):
        text = subprocess.run(["pdftotext", "-enc", "UTF-8", str(path), "-"], capture_output=True, encoding="utf-8").stdout
        assert "E=18ρgH2" in text and "∑i=1nxi" in text


def test_math_render_lowers_an_inline_equation_by_its_depth(tmp_path):
    from stages.math_render import typeset_equations
    if not (shutil.which("pandoc") and shutil.which("typst")):
        pytest.skip("pandoc or typst is not installed")
    from stages.typst_stages import _run
    html = typeset_equations(ast_to_html(_book()), tmp_path, pandoc=shutil.which("pandoc"),
                             typst=shutil.which("typst"), run=_run)
    assert "<math" not in html
    inline = re.search(r'<img class="math" src="math/[0-9a-f]{64}\.svg" style="height: ([\d.]+)em; '
                       r'vertical-align: -([\d.]+)em" alt=""/>', html)
    assert inline and 0 < float(inline.group(2)) < float(inline.group(1))
    assert re.search(r'<div class="equation"><img class="math-display" src="math/[0-9a-f]{64}\.svg" '
                     r'style="height: [\d.]+em" alt=""/><span class="math-text"', html)


@pytest.mark.skipif(not shutil.which("pandoc"), reason="pandoc is not installed")
def test_the_idml_deliverable_refuses_equations_rather_than_flatten_them(tmp_path):
    from publisher_stages import StageError
    from stages.idml_stage import idml
    with pytest.raises(StageError) as refused:
        idml(_ctx(tmp_path), doc_path=_doc(tmp_path, _book()))
    assert "cannot carry equations" in refused.value.message


@pytest.mark.skipif(not TOOLS, reason="pandoc or typst is not installed")
def test_every_equation_word_writes_is_drawn(tmp_path):
    """The Word fixture's matrix, roots, n-ary sum and functions go through
    pandoc and Typst as the CSS path sends them; none is left as MathML."""
    from publisher_ingest import docx_to_ast
    from stages.math_render import typeset_equations
    from stages.typst_stages import _run
    word = Path(__file__).resolve().parents[2] / "corpus" / "word" / "word-equation.docx"
    html = ast_to_html(docx_to_ast(word, store_media=lambda b, t, n: "0" * 64))
    drawn = typeset_equations(html, tmp_path, pandoc=shutil.which("pandoc"),
                              typst=shutil.which("typst"), run=_run)
    assert "<math" not in drawn
    assert drawn.count('<img class="math-display"') == 5 and drawn.count('<img class="math"') == 2


@pytest.mark.skipif(not TOOLS, reason="pandoc or typst is not installed")
def test_the_word_equations_run_the_real_stage_chain_on_both_engines(tmp_path):
    """ingest -> extract -> ast-assemble (the gate) -> resolve (with an override
    on an equation) -> paginate and paginate-typst, as a build runs them."""
    pytest.importorskip("weasyprint")
    from publisher_prepress.fontvault import locate_font
    from stages.extract_stage import extract
    from stages.ingest_stage import ingest
    from stages.paginate_stage import paginate
    from stages.resolve_stage import resolve
    from stages.structure_stage import ast_assemble
    from stages.typst_stages import _emit_typst, paginate_typst
    from templates import house_designspec

    def out(result, kind):
        digest = next(a.hash for a in result.artifacts if a.kind == kind)
        return str(next(Path(ctx.cas_root).rglob(digest)))

    ctx = _ctx(tmp_path)
    word = Path(__file__).resolve().parents[2] / "corpus" / "word" / "word-equation.docx"
    source = out(ingest(ctx, docx_path=str(word)), "source")
    ast_path = out(ast_assemble(ctx, html=out(extract(ctx, source=source), "html"), source=source), "ast")
    ast = json.loads(Path(ast_path).read_text(encoding="utf-8"))
    equations = [n for c in ast["body"] for n in c["content"] if n["type"] == "equation"]
    assert len(equations) == 5
    gone = equations[3]["sourceRef"]["docxId"]                         # the matrix
    overrides = tmp_path / "overrides.json"
    overrides.write_text(json.dumps({"schema": "overrides/1", "ops": [
        {"id": "ov-1", "sourceRef": {"docxId": gone}, "op": "delete", "actor": "user:r", "at": "2026-10-17T00:00:00Z"}]}),
        encoding="utf-8")
    doc_path = out(resolve(ctx, ast=ast_path, overrides_path=str(overrides)), "doc")
    doc = json.loads(Path(doc_path).read_text(encoding="utf-8"))
    assert sum(n["type"] == "equation" for c in doc["body"] for n in c["content"]) == 4

    assert paginate(ctx, doc_path=doc_path).metrics["page_count"] >= 1
    if locate_font("GFS Didot", "regular") is None:
        pytest.skip("the house face is not installed for the Typst half")
    styles = tmp_path / "styles.typ"
    styles.write_text(_emit_typst({**house_designspec(), "preferredEngine": "typst"}), encoding="utf-8")
    typst = paginate_typst(ctx, doc_path=doc_path, typ_path=str(styles))
    assert typst.metrics["page_count"] >= 1
    if shutil.which("pdftotext"):
        pdf = out(typst, "pdf")
        text = subprocess.run(["pdftotext", "-enc", "UTF-8", pdf, "-"], capture_output=True, encoding="utf-8").stdout
        assert "E=18ρgH2" in text or "=18ρgH2" in text     # the hidden run after an equation


def test_paint_another_typst_writes_is_refused_not_passed_as_rgb():
    from stages.math_render import _k_only
    assert _k_only('<g fill="#000000"/><path fill="none"/>') == '<g fill="device-cmyk(0 0 0 1)"/><path fill="none"/>'
    for paint in ('fill="#000"', 'stroke="rgb(0,0,0)"', 'fill="black"', 'fill="#FF0000"'):
        with pytest.raises(ValueError):
            _k_only(f"<g {paint}/>")


def _numbered_book() -> dict:
    book = _book()
    chapter = book["body"][0]["content"]
    chapter[1]["attrs"] = {"numbered": True, "label": "sum 1"}
    chapter.insert(2, {"type": "equation", "attrs": {"numbered": True}, "content": WAVE})
    return book


def test_numbered_equations_count_through_the_book_and_add_no_text():
    book = _numbered_book()
    html = ast_to_html(book)
    assert 'id="eq-sum-1" data-n="1"' in html
    assert html.count('<span class="eq-number" data-n=') == 2 and 'data-n="2"' in html
    assert normalize_text(extract_text_from_html(html)) == normalize_text(ast_text(book))


def test_the_epub_of_a_numbered_equation_passes_its_own_text_check(tmp_path):
    from stages.secondary_output_stages import epub
    epub(_ctx(tmp_path), doc_path=_doc(tmp_path, _numbered_book()))


def test_a_word_numbered_equation_is_numbered_by_the_renderer_and_passes_the_gate(tmp_path):
    import docx
    from lxml import etree
    from publisher_ingest import docx_to_ast
    ns = ('xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math" '
          'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"')
    document = docx.Document()
    body = document.element.body
    for inner in ('<w:r><w:t>Energy is</w:t></w:r>',
                  '<w:r><w:tab/></w:r><m:oMath><m:r><m:t>E=mc</m:t></m:r></m:oMath><w:r><w:tab/></w:r>'
                  '<w:r><w:t>(1)</w:t></w:r>',
                  '<w:r><w:t>as shown.</w:t></w:r>'):
        body.insert(len(body) - 1, etree.fromstring(f"<w:p {ns}>{inner}</w:p>"))
    path = tmp_path / "n.docx"
    document.save(str(path))
    book = docx_to_ast(path, store_media=lambda b, t, n: "0" * 64)
    html = ast_to_html(book)
    assert 'class="equation numbered"' in html and "(1)" not in html
    assert normalize_text(extract_text_from_html(html)) == normalize_text(ast_text(book))


def _soffice() -> str | None:
    import os
    return os.environ.get("PUBLISHER_SOFFICE_BIN") or shutil.which("soffice") or shutil.which("libreoffice")


@pytest.mark.skipif(not _soffice(), reason="LibreOffice is not installed")
def test_an_ole_equation_is_read_by_libreoffice_and_passes_the_print_gate(tmp_path, monkeypatch):
    from publisher_ingest import docx_to_ast
    from stages.ingest_stage import _ole_equations
    monkeypatch.setenv("PUBLISHER_SOFFICE_BIN", _soffice())
    word = Path(__file__).resolve().parents[2] / "corpus" / "word" / "word-ole-equation.docx"
    found = _ole_equations(word, tmp_path)
    assert found and "<mfrac>" in found[0]
    book = docx_to_ast(word, store_media=lambda b, t, n: "0" * 64, ole_mathml=found)
    assert "The energy is E=12mv2 here." in normalize_text(ast_text(book))
    html = ast_to_html(book)
    assert normalize_text(extract_text_from_html(html)) == normalize_text(ast_text(book))


def test_a_book_without_ole_equations_never_starts_libreoffice(tmp_path, monkeypatch):
    from stages.ingest_stage import _ole_equations
    monkeypatch.setenv("PUBLISHER_SOFFICE_BIN", str(tmp_path / "no-such-soffice"))
    plain = Path(__file__).resolve().parents[2] / "corpus" / "word" / "word-equation.docx"
    assert _ole_equations(plain, tmp_path) is None


def test_the_typst_path_numbers_an_equation_and_adds_its_text_layer(tmp_path):
    if not TOOLS or not shutil.which("pdftotext"):
        pytest.skip("pandoc, typst or pdftotext is not installed")
    from publisher_prepress.fontvault import locate_font
    from stages.typst_stages import _emit_typst, paginate_typst
    from templates import house_designspec
    if locate_font("GFS Didot", "regular") is None:
        pytest.skip("the house face is not installed")
    ctx = _ctx(tmp_path)
    styles = tmp_path / "styles.typ"
    styles.write_text(_emit_typst({**house_designspec(), "preferredEngine": "typst"}), encoding="utf-8")
    result = paginate_typst(ctx, doc_path=_doc(tmp_path, _numbered_book()), typ_path=str(styles))
    digest = next(a.hash for a in result.artifacts if a.kind == "pdf")
    pdf = str(next(Path(ctx.cas_root).rglob(digest)))
    text = subprocess.run(["pdftotext", "-enc", "UTF-8", pdf, "-"], capture_output=True, encoding="utf-8").stdout
    assert "(1)" in text and "(2)" in text and "∑i=1nxi" in text
