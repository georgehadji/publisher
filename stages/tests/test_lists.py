"""A list keeps its numbers, letters and bullets in every output (DH31).

Ingest builds the `list` nodes (services/ingest/tests/test_numbering.py). The
markers are drawn by each renderer, never written into the text, so the
integrity gate reads the same stream with and without them.
"""

from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from publisher_idml import FALLBACK_PSTYLE, normalize_story_xml
from publisher_structure.overrides import OverrideOp, apply_overrides
from publisher_structure.rules import extract_text_from_html, normalize_text
from stages.rendering import ast_to_epub_sections, ast_to_html, emit_css
from stages.text_stream import ast_text
from templates import complete_designspec


def _para(text: str) -> dict:
    return {"type": "paragraph", "content": [{"type": "text", "text": text}],
            "sourceRef": {"docxId": f"paragraph:{text}"}}


def _list(items: list, **attrs) -> dict:
    return {"type": "list", "attrs": {"listType": "ordered", **attrs},
            "content": [{"type": "list-item", "content": item} for item in items]}


NOTE = {"type": "footnote", "attrs": {"number": 1}, "content": [{"type": "text", "text": "A note."}],
        "sourceRef": {"docxId": "footnote:1"}}


def _doc() -> dict:
    return {
        "schema": "doc-effective/1", "metadata": {"title": "Lists", "language": "en"},
        "frontMatter": [], "backMatter": [],
        "body": [{"type": "chapter", "attrs": {"id": "ch1", "number": 1, "title": "One"}, "content": [
            _para("Before."),
            _list([[_para("third")],
                   [_para("fourth"), NOTE, _list([[_para("bee")]], start=2, numberFormat="lower-alpha")],
                   [_para("fifth")]], start=3),
            _para("Between."),
            _list([[_para("roman")]], numberFormat="upper-roman"),
            _list([[_para("dot")]], listType="unordered")]}],
    }


def test_the_markers_are_not_text_so_both_integrity_checks_still_hold():
    source = normalize_text(ast_text(_doc()))
    assert normalize_text(extract_text_from_html(ast_to_html(_doc()))) == source
    assert "Before. third fourth" in source


def test_the_epub_says_where_a_list_starts_and_how_it_counts():
    (section,) = ast_to_epub_sections(_doc())
    assert re.findall(r"<[ou]l[^>]*>", section["body"]) == [
        '<ol start="3">', '<ol type="a" start="2">', '<ol type="I">', "<ul>"]


def test_the_printed_page_shows_words_own_numbers():
    """weasyprint ignores `start` and `type`, so the numbers are measured on the
    laid-out page: 3, 4, b, 5 came out as 1, 2, 1, 3."""
    weasyprint = pytest.importorskip("weasyprint")
    page = weasyprint.HTML(string=ast_to_html(_doc())).render(
        stylesheets=[weasyprint.CSS(string=emit_css(complete_designspec(None)))]).pages[0]
    texts: list[str] = []

    def walk(box):
        if type(box).__name__ == "TextBox":
            texts.append(box.text.strip())
        if getattr(box, "outside_list_marker", None) is not None:
            walk(box.outside_list_marker)
        for child in getattr(box, "children", None) or []:
            walk(child)

    walk(page._page_box)
    joined = " ".join(t for t in texts if t)
    for expected in ("3. third", "4. fourth", "b. bee", "5. fifth", "I. roman", "• dot"):
        assert expected in joined


needs_pandoc = pytest.mark.skipif(shutil.which("pandoc") is None, reason="needs pandoc")


def _pandoc(to: str) -> str:
    return subprocess.run(["pandoc", "--from=html", f"--to={to}"], input=ast_to_html(_doc()),
                          capture_output=True, text=True, encoding="utf-8", check=True).stdout


@needs_pandoc
def test_typst_numbers_a_list_as_word_did():
    source = _pandoc("typst")
    for setting in ('numbering: "1.", start: 3', 'numbering: "a.", start: 2', 'numbering: "I.", start: 1'):
        assert setting in source
    assert "- dot" in source


@needs_pandoc
def test_indesign_numbers_the_items_it_is_given():
    ranges = re.findall(r"<ParagraphStyleRange ([^>]*)>(?:<Properties>(.*?)</Properties>)?(.*?)</ParagraphStyleRange>",
                        normalize_story_xml(_pandoc("icml")), re.S)
    by_text = {re.sub(r"<[^>]+>|\s", "", body): (attrs, properties) for attrs, properties, body in ranges}
    third, bee, dot = by_text["third"], by_text["bee"], by_text["dot"]
    assert 'BulletsAndNumberingListType="NumberedList"' in third[0] and 'NumberingStartAt="3"' in third[0]
    assert 'NumberingLevel="2"' in bee[0] and "a, b, c, d..." in bee[1]
    assert 'BulletsAndNumberingListType="BulletList"' in dot[0]
    assert "BulletsAndNumberingListType" not in by_text["Before."][0]
    assert all(f'AppliedParagraphStyle="{FALLBACK_PSTYLE}"' in attrs for attrs, _ in (third, bee, dot))


# ── a reviewer's edits on what an item says ─────────────────────────────────


def _edit(op: str, text: str, **fields) -> tuple[dict, list]:
    orphaned: list = []
    edited = apply_overrides(_doc(), [OverrideOp(
        id="ov-1-1", sourceRef=f"paragraph:{text}", op=op, actor="user:test", **fields)], [], orphaned)
    return edited, orphaned


def test_deleting_what_an_item_says_deletes_the_item():
    edited, orphaned = _edit("delete", "third")
    first = edited["body"][0]["content"][1]
    assert not orphaned and len(first["content"]) == 2
    assert "third" not in ast_text(edited) and "fourth" in ast_text(edited)


def test_deleting_the_last_item_deletes_the_list():
    edited, orphaned = _edit("delete", "roman")
    assert not orphaned
    assert [n["type"] for n in edited["body"][0]["content"]] == ["paragraph", "list", "paragraph", "list"]


def test_deleting_an_items_first_paragraph_keeps_the_list_nested_in_it():
    edited, orphaned = _edit("delete", "fourth")
    assert not orphaned
    assert [n["type"] for n in edited["body"][0]["content"][1]["content"][1]["content"]] == ["list"]
    assert "A note." not in ast_text(edited)


@pytest.mark.parametrize("op, fields", [
    ("reclassify", {"to_value": "blockquote"}), ("split", {}), ("promote", {}), ("demote", {}), ("merge", {}),
    ("insert", {"value": "pageBreak"}), ("retitle", {"value": "x"}), ("flag_ambiguity", {}),
    ("set_attr", {"path": "/attrs/fit", "value": "tight"}),
])
def test_every_op_on_an_item_works_or_is_refused(op, fields):
    """Refused ops are reported; either way no word is lost and nothing raises."""
    edited, _ = _edit(op, "fifth", **fields)
    assert normalize_text(ast_text(edited)) == normalize_text(ast_text(_doc()))
