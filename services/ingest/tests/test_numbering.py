"""Word's automatic numbers and bullets reach the book as lists (DH31)."""

import docx
import pytest
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from publisher_ingest.docx_to_ast import docx_to_ast

PROSE = "The rain came over the hills before noon and nobody spoke of it. " * 8

# One `w:lvl` per (numFmt, lvlText); the list definitions the manuscripts below use.
DEFINITIONS = {
    1: [("decimal", "%1."), ("lowerLetter", "%2)"), ("lowerRoman", "%3.")],
    2: [("bullet", "•"), ("bullet", "o")],
    3: [("decimal", "%1."), ("decimal", "%1.%2")],
    4: [("none", "")],
    5: [("ordinal", "%1")],
}


def _manuscript(tmp_path, *paragraphs, start=1, extra=""):
    """A .docx from (text, style or None or (numId, level)) pairs."""
    document = docx.Document()
    numbering = document.part.numbering_part.element
    for child in list(numbering):
        numbering.remove(child)
    for key, levels in DEFINITIONS.items():
        numbering.append(parse_xml(f'<w:abstractNum {nsdecls("w")} w:abstractNumId="{key}">' + "".join(
            f'<w:lvl w:ilvl="{i}"><w:start w:val="{start}"/><w:numFmt w:val="{fmt}"/><w:lvlText w:val="{text}"/></w:lvl>'
            for i, (fmt, text) in enumerate(levels)) + "</w:abstractNum>"))
    for key in DEFINITIONS:
        numbering.append(parse_xml(f'<w:num {nsdecls("w")} w:numId="{key}"><w:abstractNumId w:val="{key}"/></w:num>'))
    # The same definition as list 1, told to start again at 1.
    numbering.append(parse_xml(f'<w:num {nsdecls("w")} w:numId="9"><w:abstractNumId w:val="1"/>'
                               '<w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride></w:num>'))
    for text, style in paragraphs:
        listed = isinstance(style, tuple)
        _number(document.add_paragraph(text, style=None if listed else style), *(style if listed else ()))
    path = tmp_path / "m.docx"
    document.save(str(path))
    return path


def _number(paragraph, num_id=None, level=0):
    if num_id is not None:
        paragraph._p.get_or_add_pPr().append(parse_xml(
            f'<w:numPr {nsdecls("w")}><w:ilvl w:val="{level}"/><w:numId w:val="{num_id}"/></w:numPr>'))
    return paragraph


def _shape(nodes):
    """Lists as (marker kind, start, items); paragraphs as their text."""
    out = []
    for node in nodes:
        if node["type"] == "list":
            attrs = node["attrs"]
            kind = attrs.get("numberFormat", "decimal") if attrs["listType"] == "ordered" else "bullet"
            out.append((kind, attrs.get("start", 1), [_shape(item["content"]) for item in node["content"]]))
        elif node["type"] in ("paragraph", "heading"):
            out.append("".join(t.get("text", "") for t in node["content"]))
        else:
            out.append(node["type"])
    return out


def _chapter(tmp_path, *paragraphs, **kwargs):
    ast = docx_to_ast(_manuscript(tmp_path, ("ONE", "Heading 1"), (PROSE, None), *paragraphs), **kwargs)
    return _shape(ast["body"][0]["content"])[1:]


def test_numbers_and_bullets_become_lists(tmp_path):
    assert _chapter(tmp_path, ("a", (1, 0)), ("b", (1, 0)), ("between", None), ("x", (2, 0))) == [
        ("decimal", 1, [["a"], ["b"]]), "between", ("bullet", 1, [["x"]])]


def test_deeper_items_nest_in_the_item_before(tmp_path):
    assert _chapter(tmp_path, ("a", (1, 0)), ("a1", (1, 1)), ("a2", (1, 1)), ("deep", (1, 2)), ("b", (1, 0)),
                    ("b1", (1, 1)), ("dot", (2, 1))) == [
        ("decimal", 1, [
            ["a", ("lower-alpha", 1, [["a1"], ["a2", ("lower-roman", 1, [["deep"]])]])],
            ["b", ("lower-alpha", 1, [["b1"]]), ("bullet", 1, [["dot"]])]])]


def test_a_list_goes_on_counting_after_an_interruption(tmp_path):
    assert _chapter(tmp_path, ("a", (1, 0)), ("between", None), ("b", (1, 0)), ("c", (1, 0))) == [
        ("decimal", 1, [["a"]]), "between", ("decimal", 2, [["b"], ["c"]])]


def test_a_restarted_list_is_a_list_of_its_own(tmp_path):
    assert _chapter(tmp_path, ("a", (1, 0)), ("b", (1, 0)), ("again", (9, 0)), ("more", (9, 0))) == [
        ("decimal", 1, [["a"], ["b"]]), ("decimal", 1, [["again"], ["more"]])]


def test_an_empty_numbered_line_keeps_its_number_to_itself(tmp_path):
    """Word prints 1, 2 (empty), 3: "see item 3" has to stay right."""
    assert _chapter(tmp_path, ("a", (1, 0)), ("", (1, 0)), ("c", (1, 0))) == [
        ("decimal", 1, [["a"]]), ("decimal", 3, [["c"]])]


def test_a_list_that_starts_at_zero(tmp_path):
    path = _manuscript(tmp_path, ("ONE", "Heading 1"), (PROSE, None), ("a", (1, 0)), ("b", (1, 0)), start=0)
    assert _shape(docx_to_ast(path)["body"][0]["content"])[1:] == [("decimal", 0, [["a"], ["b"]])]


def test_a_marker_that_prints_nothing_makes_no_list(tmp_path):
    assert _chapter(tmp_path, ("plain", (4, 0))) == ["plain"]


def test_numbering_can_come_from_the_style_and_be_taken_off(tmp_path):
    """python-docx's template has Word's own `List Number`/`List Bullet` styles."""
    document = docx.Document()
    document.add_paragraph("ONE", style="Heading 1")
    document.add_paragraph(PROSE)
    for text, style in (("a", "List Number"), ("b", "List Number"), ("x", "List Bullet")):
        document.add_paragraph(text, style=style)
    _number(document.add_paragraph("taken off", style="List Number"), 0)
    document.save(str(tmp_path / "m.docx"))
    assert _shape(docx_to_ast(tmp_path / "m.docx")["body"][0]["content"])[1:] == [
        ("decimal", 1, [["a"], ["b"]]), ("bullet", 1, [["x"]]), "taken off"]


def test_capitals_in_a_list_are_items_and_a_lone_numbered_title_is_a_chapter(tmp_path):
    ast = docx_to_ast(_manuscript(
        tmp_path, ("ORIGINS", (1, 0)), (PROSE, None), ("NATO", (2, 0)), ("UNESCO", (2, 0)),
        ("RETURN", (1, 0)), (PROSE, None)))
    assert [(c["attrs"]["title"], _shape(c["content"])[1:]) for c in ast["body"]] == [
        ("ORIGINS", [("bullet", 1, [["NATO"], ["UNESCO"]])]), ("RETURN", [])]


def test_numbered_word_headings_stay_headings_and_their_numbers_are_counted(tmp_path):
    path = _manuscript(tmp_path, ("One", "Heading 1"), (PROSE, None), ("Part", "Heading 2"), ("x", (3, 1)),
                       ("first", (5, 0)), ("Two", "Heading 1"), (PROSE, None))
    document = docx.Document(str(path))
    for paragraph in document.paragraphs:
        if paragraph.style.name.startswith("Heading"):
            _number(paragraph, 3, 0 if paragraph.style.name.endswith("1") else 1)
    document.save(str(path))
    lost = {}
    ast = docx_to_ast(path, lost_numbers=lost)
    assert [c["attrs"]["title"] for c in ast["body"]] == ["One", "Two"]
    assert ast["body"][0]["content"][1]["type"] == "heading"
    assert lost == {"headings": 3, "items": 2}


def test_plain_lists_lose_no_numbers(tmp_path):
    lost = {}
    _chapter(tmp_path, ("a", (1, 0)), ("b", (1, 1)), ("x", (2, 0)), lost_numbers=lost)
    assert lost == {"headings": 0, "items": 0}


def test_a_list_in_a_table_cell(tmp_path):
    path = _manuscript(tmp_path, ("ONE", "Heading 1"), (PROSE, None))
    document = docx.Document(str(path))
    cell = document.add_table(1, 1).cell(0, 0)
    _number(cell.paragraphs[0], 1).add_run("a")
    _number(cell.add_paragraph("b"), 1)
    document.save(str(path))
    table = docx_to_ast(path)["body"][0]["content"][-1]
    assert _shape(table["content"][0]["content"][0]["content"]) == [("decimal", 1, [["a"], ["b"]])]


def test_a_contents_page_set_as_a_list_is_not_the_body(tmp_path):
    entries = [(f"A chapter with quite a long name, number {i}", (1, 0)) for i in range(30)]
    ast = docx_to_ast(_manuscript(tmp_path, ("CONTENTS", None), *entries, ("ONE", "Heading 1"), (PROSE, None),
                                  ("TWO", "Heading 1"), (PROSE, None)))
    assert [s["type"] for s in ast["frontMatter"]] == ["toc"]
    assert [c["attrs"]["title"] for c in ast["body"]] == ["ONE", "TWO"]


@pytest.mark.parametrize("attribute, value", [("ilvl", "99"), ("ilvl", "x"), ("numId", "77"), ("numId", "x")])
def test_broken_numbering_is_read_as_plain_text_or_a_list_never_a_crash(tmp_path, attribute, value):
    path = _manuscript(tmp_path, ("ONE", "Heading 1"), (PROSE, None), ("a", (1, 0)))
    document = docx.Document(str(path))
    document.paragraphs[-1]._p.pPr.find(qn("w:numPr")).find(qn(f"w:{attribute}")).set(qn("w:val"), value)
    document.save(str(path))
    assert "a" in str(docx_to_ast(path)["body"][0]["content"][1])


def test_the_ast_with_lists_is_schema_valid(tmp_path):
    import json
    from pathlib import Path

    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((Path(__file__).resolve().parents[3] / "schemas/ast/ast.schema.json").read_text("utf-8"))
    path = _manuscript(tmp_path, ("ONE", "Heading 1"), (PROSE, None), ("a", (1, 0)), ("b", (1, 1)), ("c", (2, 1)),
                       ("between", None), ("d", (1, 0)), start=0)
    jsonschema.validate(docx_to_ast(path), schema)
