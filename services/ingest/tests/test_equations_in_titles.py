"""An equation in a title or caption is never lost unseen (DH33).

Both are plain strings in the schema. The equation became U+FFFC in them, and
the no-loss check, which writes an equation as that same character, agreed.
"""

import docx
import pytest
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

from publisher_ingest.docx_to_ast import TITLE_LIKE_PARAGRAPH, IngestError, docx_to_ast
from publisher_ingest.docx_rich import EQUATION

PROSE = "The rain came over the hills before noon and nobody spoke of it. " * 8
OMATH = (f'<m:oMath {nsdecls("m")}><m:r><m:t>x=1</m:t></m:r></m:oMath>')


def _with_equation(document, text: str, style=None, after: str = ""):
    paragraph = document.add_paragraph(text, style=style)
    paragraph._p.append(parse_xml(OMATH))
    if after:
        paragraph.add_run(after)
    return paragraph


@pytest.fixture
def book(tmp_path):
    """A chapter to add to, and a function that ingests the result."""
    document = docx.Document()
    document.add_paragraph("One", style="Heading 1")
    document.add_paragraph(PROSE)

    def ingest():
        document.save(str(tmp_path / "m.docx"))
        return docx_to_ast(tmp_path / "m.docx", store_media=lambda *_: "0" * 64)

    return document, ingest


def _maths(node) -> int:
    if isinstance(node, list):
        return sum(map(_maths, node))
    return (node.get("type") == "math") + (_maths(node["content"]) if isinstance(node.get("content"), list) else 0)


def test_an_equation_in_a_chapter_title_is_refused_by_name(book):
    document, ingest = book
    _with_equation(document, "When ", "Heading 1", after=" holds")
    document.add_paragraph(PROSE)
    with pytest.raises(IngestError, match=r"chapter title 'When \[equation\] holds'.*as text, or move it"):
        ingest()


def test_an_equation_on_one_line_of_a_longer_title_is_refused(book):
    document, ingest = book
    document.add_paragraph("Two", style="Heading 1")
    _with_equation(document, "When ", "Heading 1")
    document.add_paragraph(PROSE)
    with pytest.raises(IngestError, match=r"'Two When \[equation\]'"):
        ingest()


def test_an_equation_in_a_caption_is_refused_by_name(book, tmp_path):
    from PIL import Image

    document, ingest = book
    Image.new("RGB", (4, 4)).save(tmp_path / "p.png")
    document.add_picture(str(tmp_path / "p.png"))
    _with_equation(document, "Figure 1. The curve ")
    with pytest.raises(IngestError, match=r"caption 'Figure 1\. The curve \[equation\]'"):
        ingest()


def test_a_heading_inside_a_chapter_keeps_its_equation(book):
    document, ingest = book
    _with_equation(document, "When ", "Heading 2")
    document.add_paragraph(PROSE)
    (chapter,) = ingest()["body"]
    (heading,) = [n for n in chapter["content"] if n["type"] == "heading"]
    assert _maths(heading) == 1


def test_a_back_matter_title_keeps_its_equation(book):
    document, ingest = book
    _with_equation(document, "Appendix: ", "Heading 1")
    document.add_paragraph("Short.")
    assert _maths(ingest()["backMatter"]) == 1


def test_capitals_around_an_equation_are_a_paragraph_to_review_not_a_chapter(book):
    document, ingest = book
    _with_equation(document, "HENCE ")
    document.add_paragraph(PROSE)
    (chapter,) = ingest()["body"]
    line = chapter["content"][1]
    assert (line["type"], _maths(line), line["confidence"]) == ("paragraph", 1, TITLE_LIKE_PARAGRAPH)
    assert EQUATION not in chapter["attrs"]["title"]
