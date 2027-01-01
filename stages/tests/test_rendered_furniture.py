"""
Page furniture as weasyprint lays it out, not as the stylesheet spells it.

The CSS strings were tested and correct-looking while every rendered book had no
running heads, no mirrored margins (`@page :recto` is not CSS: weasyprint drops
the rule with a log line) and no folio inside a chapter (`page: chapter-opening`
names every page of the chapter, not its first).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from stages.rendering import ast_to_html, emit_css
from templates import house_designspec

weasyprint = pytest.importorskip("weasyprint")

TEXT = "Lorem ipsum dolor sit amet consectetur adipiscing elit. " * 12


def _para(text: str, *marks: str) -> dict:
    return {"type": "paragraph", "content": [
        {"type": "text", "text": text, "marks": [{"type": m} for m in marks]}]}


def _doc(*chapters: list) -> dict:
    return {"schema": "doc-effective/1", "metadata": {"title": "My Book", "language": "en-GB"},
            "frontMatter": [], "backMatter": [],
            "body": [{"type": "chapter", "attrs": {"id": f"c{i}", "number": i, "title": f"Chapter {i}"},
                      "content": content} for i, content in enumerate(chapters, 1)]}


def _pages(doc: dict):
    css = weasyprint.CSS(string=emit_css(house_designspec()))
    return weasyprint.HTML(string=ast_to_html(doc)).render(stylesheets=[css]).pages


def _boxes(page) -> set[str]:
    return {b.at_keyword for b in page._page_box.children if getattr(b, "at_keyword", None)}


def test_only_the_first_page_of_each_chapter_drops_its_head_and_folio():
    pages = _pages(_doc([_para(TEXT)] * 25, [_para(TEXT)] * 25))
    bare = [i for i, page in enumerate(pages, 1) if page._page_box.children and not _boxes(page)]
    furnished = [i for i, page in enumerate(pages, 1) if {"@top-center", "@bottom-center"} <= _boxes(page)]
    assert len(bare) == 2 and bare[0] == 1
    assert len(furnished) >= len(pages) - 3      # the openings, and at most one blank verso


def _text(box) -> str:
    return getattr(box, "text", "") + "".join(map(_text, getattr(box, "children", ())))


def _matter(title: str, paragraphs: int) -> dict:
    return {"type": "bibliography", "content": [_para(title)] + [_para(TEXT)] * paragraphs}


def test_a_blank_page_is_empty_and_back_matter_is_headed_by_its_own_title():
    doc = _doc([_para("Short.")])
    doc["backMatter"] = [_matter("Colophon", 0), _matter("Sources", 25), _matter(TEXT, 25)]
    pages = _pages(doc)
    assert _boxes(pages[1]) == set() and _boxes(pages[3]) == set()      # blank versos
    heads = [_text(b) for page in pages for b in page._page_box.children
             if getattr(b, "at_keyword", None) == "@top-center"]
    assert "COLOPHON" in heads and "SOURCES" in heads
    assert not any("CHAPTER" in h or "LOREM" in h for h in heads)


def test_the_inside_margin_changes_sides():
    first, second = _pages(_doc([_para(TEXT)] * 25))[:2]
    assert first._page_box.margin_left != first._page_box.margin_right
    assert first._page_box.margin_left == second._page_box.margin_right
    assert first._page_box.margin_right == second._page_box.margin_left


def test_a_reviewer_page_break_starts_a_new_page():
    assert len(_pages(_doc([_para("Before."), _para("After.")]))) == 1
    assert len(_pages(_doc([_para("Before."), {"type": "pageBreak"}, _para("After.")]))) == 2


def test_struck_and_underlined_text_keep_their_marks():
    html = ast_to_html(_doc([_para("one hundred", "strikethrough"), _para("stressed", "underline")]))
    assert "<s>" in html and "<u>" in html


def test_a_page_rule_weasyprint_drops_fails_the_build(tmp_path):
    from publisher_stages import ErrorKind, StageCtx, StageError
    from stages.paginate_stage import paginate
    doc, css = tmp_path / "doc.json", tmp_path / "book.css"
    doc.write_text(json.dumps(_doc([_para("Text.")])), encoding="utf-8")
    css.write_text(emit_css(house_designspec()) + "\n@page :recto { margin-left: 1mm; }", encoding="utf-8")
    ctx = StageCtx(build_id="b", deterministic_seed="s", deadline=datetime.now(timezone.utc),
                   memory_budget_mb=64, work_dir=str(tmp_path / "work"), cas_root=str(tmp_path / "cas"))
    with pytest.raises(StageError) as failed:
        paginate(ctx, doc_path=str(doc), css_path=str(css))
    assert failed.value.kind is ErrorKind.ENGINE_BUG
    assert ":recto" in failed.value.message
