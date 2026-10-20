"""Legacy OLE equations (Equation 3.0, MathType): found and counted here, read by
LibreOffice in the ingest stage (`publisher_ingest.ole_math`)."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from publisher_ingest import IngestError, docx_to_ast
from publisher_ingest.ole_math import (UnsupportedOle, formula_mathml, ole_equation_count,
                                       strip_math_copy)

FIXTURE = Path(__file__).resolve().parents[3] / "corpus" / "word" / "word-ole-equation.docx"
MATH = "http://www.w3.org/1998/Math/MathML"


def _sink(b, t, n):
    return "0" * 64


def _count(path: Path) -> int:
    with zipfile.ZipFile(path) as z:
        return ole_equation_count(z.read("word/document.xml"))


def test_the_fixture_holds_one_ole_equation():
    assert _count(FIXTURE) == 1


def test_without_a_conversion_the_object_is_reported_and_the_text_kept():
    ast = docx_to_ast(FIXTURE, store_media=_sink)
    assert "The energy is" in str(ast) and "math" not in str(ast["body"])


def test_a_converted_equation_takes_its_place_in_the_paragraph():
    mathml = f'<math xmlns="{MATH}"><mi>E</mi><mo>=</mo><mi>m</mi></math>'
    ast = docx_to_ast(FIXTURE, store_media=_sink, ole_mathml=[mathml])
    found = []

    def walk(n):
        if isinstance(n, dict):
            if n.get("type") == "math":
                found.append(n["content"])
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
    walk(ast)
    assert found == [mathml]


@pytest.mark.parametrize("given", [[], ["<math xmlns=\"%s\"><mi>a</mi></math>" % MATH] * 2])
def test_a_wrong_number_of_converted_equations_is_refused(given):
    with pytest.raises(IngestError):
        docx_to_ast(FIXTURE, store_media=_sink, ole_mathml=given)


def test_strip_math_copy_writes_a_copy_only_when_there_is_an_ole_equation(tmp_path):
    assert strip_math_copy(FIXTURE, tmp_path / "c.docx") == 1 and (tmp_path / "c.docx").exists()
    plain = Path(__file__).resolve().parents[3] / "corpus" / "word" / "word-equation.docx"
    assert strip_math_copy(plain, tmp_path / "p.docx") == 0 and not (tmp_path / "p.docx").exists()


LIBRE = (f'<?xml version="1.0"?><math xmlns="{MATH}" display="block"><semantics><mrow>'
         '<mstyle mathsize="12pt"><mtext>E=</mtext><mfrac><mn>1</mn><mn>2</mn></mfrac></mstyle><mrow/>'
         '</mrow><annotation encoding="StarMath 5.0">E= {1} over {2}</annotation></semantics></math>')


def test_libreoffices_formula_becomes_compact_allowlisted_mathml():
    assert formula_mathml(LIBRE.encode()) == (
        f'<math xmlns="{MATH}"><mrow><mstyle><mtext>E=</mtext><mfrac><mn>1</mn><mn>2</mn></mfrac>'
        '</mstyle><mrow/></mrow></math>')


@pytest.mark.parametrize("bad", [
    f'<math xmlns="{MATH}"><mfenced><mi>a</mi></mfenced></math>',      # not an allowed element
    f'<math xmlns="{MATH}"><mrow>x<mi>a</mi></mrow></math>',           # text beside elements
    f'<math xmlns="{MATH}"><mrow/></math>',                            # no text at all
    '<root/>',
])
def test_a_formula_the_ast_would_refuse_is_refused_here(bad):
    with pytest.raises(UnsupportedOle):
        formula_mathml(bad.encode())
