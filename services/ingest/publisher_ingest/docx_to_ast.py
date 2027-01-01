"""DOCX -> `ast/1` conversion.

Why this module has an integrity check of its own
-------------------------------------------------
The pipeline's text-integrity gate (`ast-assemble`) proves that
`normalize(text(html)) == normalize(text(source_ast))` -- i.e. that
*extract* is lossless. It says nothing about whether the AST faithfully
represents the DOCX, because by the time `ast-assemble` runs the DOCX is
long gone. Ingestion is precisely the step that *can* drop text, so it
carries its own post-condition: every non-empty block of the DOCX must
appear in the emitted AST (`_assert_no_text_lost`).

Constraints imposed by `stages.rendering.ast_to_html` (stages/rendering.py)
----------------------------------------------------------------------------
These are not stylistic preferences; violating them fails the build:

* A `chapter` MUST carry `attrs.title`. `ast_to_html` falls back to
  `f"Chapter {number}"` when it is missing, injecting text into the HTML
  side that no source-side text can match.
* frontMatter/backMatter items MUST NOT carry `attrs.title`.
  `ast_to_html` does not render titles for them, but the source-side
  extractor picks up `attrs.title` anywhere it appears -- so a title here
  is counted on one side only.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
from typing import Iterator, Sequence

import docx
from docx.enum.style import WD_STYLE_TYPE
from docx.table import Table
from docx.text.paragraph import Paragraph
from lxml import etree

from .language import book_language, word_language
from .numbering import ListLevel, fold_lists, list_levels
from .docx_rich import (
    LIST_LEVELS,
    _hidden,
    EQUATION,
    W,
    _toggle_on,
    MediaNotStorable,
    MediaSink,
    OLE_QUEUE,
    OleQueue,
    UnsupportedContent,
    block_children,
    dropped_drawings,
    paragraph_blocks,
    read_footnotes,
    source_texts,
    table_block,
)


class IngestError(RuntimeError):
    """Raised when a DOCX cannot be faithfully represented as an AST."""


# A heading candidate is a short, fully upper-case line. In unstyled
# manuscripts -- the common case, and the one the pipeline's P0 gate targets --
# capitalisation is the only structural signal left; Word styles are absent or,
# worse, actively wrong (a 419-character body paragraph tagged `Heading 1`).
MAX_HEADING_CHARS = 70

# Front matter that appears before the first heading, in document order. A real
# manuscript opens with half title, title page, dedication and epigraphs; we do
# not try to tell them apart, because `extract` renders every front-matter type
# through the same path and the distinction buys nothing downstream.
FRONT_MATTER_TYPE = "titlePage"

# A table of contents is indistinguishable from a run of chapters by heading
# shape alone -- it is *made of* chapter titles, and in an unstyled manuscript
# they are upper-case there too. What separates them is prose: a TOC entry is a
# line, a chapter contains paragraphs. Measured on this corpus, TOC sections cap
# out at ~144 characters in their longest paragraph while the thinnest real
# section runs 540, so the boundary is wide and this threshold sits in the gap.
SUBSTANTIVE_PARAGRAPH_CHARS = 300

# A chapter of short paragraphs -- dialogue -- has none that long, and chapter
# one was filed as front matter. Its sentences together tell it apart: entries of
# a contents page do not end like sentences, and a copyright page is shorter.
# shortcut: about a printed page, set above what a copyright page usually holds;
# no corpus manuscript has one. Retune when a real book is split in the wrong place.
SUBSTANTIVE_SECTION_CHARS = 1500
SENTENCE_END = re.compile(r"[.!?;…·—][\"'»”’)\]]*\s*$")

# Marks the start of the TOC region. Front matter before it (title page,
# dedication, epigraphs) can legitimately contain long paragraphs -- a block
# epigraph easily clears the prose threshold -- so length alone cannot find the
# body; the search for the first substantive section starts here instead.
#
# Every title pattern here is matched against `_fold(title)`: upper-case with
# accents stripped. Case-insensitive matching alone is not enough for Greek --
# "Περιεχόμενα" carries a tonos, and ό does not fold to Ο -- so a real
# manuscript's contents page, typed in ordinary case, was never found.
TOC_PATTERNS = (
    re.compile(r"ΠΕΡΙΕΧΟΜΕΝΑ"),
    re.compile(r"^(TABLE\s+OF\s+)?CONTENTS$"),
)

# Trailing material that is not part of the book's argument, by the back-matter
# type it becomes.
BACK_MATTER_PATTERNS = (
    (re.compile(r"ΟΠΙΣΘΟΦΥΛΛΟ|ΕΞΩ\s+ΜΕΡΟΣ|^(BACK\s+COVER|COLOPHON)$"), "colophon"),
    (re.compile(r"^(ΒΙΒΛΙΟΓΡΑΦΙΑ|BIBLIOGRAPHY|REFERENCES)$"), "bibliography"),
    (re.compile(r"^(ΕΥΡΕΤΗΡΙΟ|INDEX)$"), "index"),
    (re.compile(r"^(ΠΑΡΑΡΤΗΜΑ|APPENDIX)\b"), "appendix"),
)

# Section names a manuscript sets as a heading with no number and no heading
# style -- in the first real book ingested, bold Normal-style lines. Bold alone
# is far too common to mean "heading" (diagram labels, lead-ins); bold plus one
# of these names is not.
NAMED_SECTION = re.compile(
    r"^(ΠΕΡΙΕΧΟΜΕΝΑ|(TABLE OF )?CONTENTS|ΠΡΟΛΟΓΟΣ|PROLOGUE|PREFACE|FOREWORD|ΕΙΣΑΓΩΓΗ"
    r"|INTRODUCTION|ΕΠΙΛΟΓΟΣ|ΕΠΙΛΟΓΙΚΑ \w+|EPILOGUE|CONCLUSIONS?|ΣΥΜΠΕΡΑΣΜΑΤΑ|ΕΥΧΑΡΙΣΤΙΕΣ"
    r"|ACKNOWLEDG?EMENTS|ΒΙΒΛΙΟΓΡΑΦΙΑ|BIBLIOGRAPHY|REFERENCES|ΕΥΡΕΤΗΡΙΟ|INDEX"
    r"|(ΠΑΡΑΡΤΗΜΑ|APPENDIX)( \S+)?)$"
)

# A heading that names a part of the book ("PART TWO", "ΜΕΡΟΣ Β΄"): it holds
# chapters, so its level is not the chapters' level. Matched on `_fold` text.
PART_TITLE = re.compile(
    r"^(PART|BOOK|ΜΕΡΟΣ)\s+(\d+|[IVXLC]+|[Α-Ω][΄'ʹ’]?|ONE|TWO|THREE|FOUR|FIVE|SIX|SEVEN|EIGHT|NINE|TEN"
    r"|ΠΡΩΤΟ|ΔΕΥΤΕΡΟ|ΤΡΙΤΟ|ΤΕΤΑΡΤΟ|ΠΕΜΠΤΟ|ΕΚΤΟ)(\W|$)|^\S+ ΜΕΡΟΣ$"
)

# A section number the author typed: "4." or "4.3.1". Academic manuscripts
# number their headings by hand and set them in bold Normal style -- no heading
# style, not upper-case, so neither older signal fires. Depth 1 is a chapter;
# deeper is a heading inside it. Such titles run long ("4.1 Συσχετίζοντας ...",
# 142 characters), hence a cap of their own.
SECTION_NUMBER = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){0,4})\.?\s+\S")
MAX_NUMBERED_HEADING_CHARS = 160

HEADING_STYLE = re.compile(r"^Heading ([1-9])$")

# Confidence that a section is the structural type ingest gave it, on the rules
# engine's scale: below 0.8 escalates for review (publisher_structure.rules,
# LLM_STRATEGY.md §5). Scored where the decision is made, from the evidence that
# made it -- nothing downstream can recover which signal a heading rested on.
#
# ponytail: one number per signal combination. Corroborating evidence (numbering,
# the prose that follows, position in the book) would lift the upper-case-only
# case; add it when review shows unstyled chapters flagged that were never wrong.
STYLED_UPPER_HEADING = 0.95   # a `Heading N` style AND capitalisation agree
STYLED_HEADING = 0.85         # the style alone, on a short line
UPPER_ONLY_HEADING = 0.7      # capitalisation alone -- also true of a shouted "NO!"
UNTITLED_SECTION = 0.5        # prose that no heading introduced, made a chapter anyway
BODY_SPLIT_BY_PROSE = 0.85    # front/body boundary found by the prose threshold
BODY_SPLIT_FALLBACK = 0.5     # nothing cleared that bar; the first heading was taken
BACK_MATTER_BY_PATTERN = 0.9  # the title matched an explicit back-matter string
BACK_MATTER_ABSORBED = 0.5    # ...and then swallowed a later heading with real prose under it:
                              # the match was sure, what it folded in may be chapters
NUMBERED_BOLD_HEADING = 0.85  # a typed section number AND the whole line bold
NAMED_BOLD_HEADING = 0.85     # a known section name ("Πρόλογος") AND the whole line bold
# Blocks (B6, docs/STRUCTURE_REPAIR_PLAN.md) are scored only where ingest doubts
# its reading; an unscored heading or paragraph raised no doubt.
FOLDED_HEADING = 0.5          # a heading back matter absorbed, real prose under it (B1)
TITLE_LIKE_PARAGRAPH = 0.5    # reads like a chapter title, but neither styled nor upper-case

# Chapter-title shapes: publisher_structure.rules.CHAPTER_PATTERNS, restated
# because .importlinter keeps the services independent, and pinned equal to it
# by tests/test_single_source.py.
CHAPTER_TITLE_PATTERNS = [
    re.compile(r'^chapter\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten)$', re.IGNORECASE),
    re.compile(r'^chapter\s+(\d+)$', re.IGNORECASE),
    re.compile(r'^(\d+)\s*\.\s*$'),  # "7."
    re.compile(r'^(part|book)\s+(\d+|one|two|three|four|five|six)$', re.IGNORECASE),
    re.compile(r'^prologue$', re.IGNORECASE),
    re.compile(r'^epilogue$', re.IGNORECASE),
    re.compile(r'^preface$', re.IGNORECASE),
    re.compile(r'^introduction$', re.IGNORECASE),
    re.compile(r'^foreword$', re.IGNORECASE),
]

# A caption the author typed as the paragraph under a picture (W9), matched on
# `_fold` text: "Εικόνα 6: ...", "Figure 3.", "Πίνακας 2". Only directly after
# a figure: the same words opening any other paragraph are prose about it.
CAPTION = re.compile(r"^(ΕΙΚΟΝΑ|ΕΙΚ\.|ΣΧΗΜΑ|ΣΧ\.|ΠΙΝΑΚΑΣ|FIGURE|FIG\.|TABLE|PLATE)\s*\d+")
MAX_CAPTION_CHARS = 1024   # figure.attrs.caption's maxLength in ast.schema.json


@dataclass(frozen=True)
class Block:
    """One block-level run of the DOCX, in document order.

    `text` is the plain prose used for heading detection and the no-loss check;
    `nodes` is what actually reaches the AST -- a paragraph with its marks
    intact, plus any figure or footnote the same `w:p` carried.
    """

    text: str
    style: str
    is_heading_candidate: bool
    nodes: tuple[dict, ...] = ()
    heading_confidence: float | None = None
    level: int | None = None        # N of a `Heading N` style, on a heading candidate
    item: ListLevel | None = None   # its list marker; on a heading, the one that is lost


def _fold(text: str) -> str:
    """Upper-case, accents stripped, trailing colon and space dropped."""
    decomposed = unicodedata.normalize("NFD", text)
    bare = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(bare.upper().split()).rstrip(":").strip()


def _style_bold(document) -> dict[str, bool | None]:
    """style id -> whether the style sets bold, through its `basedOn` chain;
    None where no style in the chain says. Resolved once per document (W9).

    ponytail: bold is a toggle property, and OOXML XORs a character style's
    bold against its paragraph style's; here the nearer one simply wins. Model
    the toggle if a book sets bold in both and means plain.
    """
    styles = {s.get(f"{W}styleId"): s for s in document.styles.element.findall(f"{W}style")}
    resolved: dict[str, bool | None] = {}

    def bold(style_id: str | None, seen: frozenset = frozenset()) -> bool | None:
        if style_id in resolved:
            return resolved[style_id]
        el = styles.get(style_id)
        if el is None or style_id in seen:   # unknown, or a basedOn cycle
            return None
        flag = el.find(f"{W}rPr/{W}b")
        base = el.find(f"{W}basedOn")
        value = (_toggle_on(flag) if flag is not None
                 else bold(base.get(f"{W}val"), seen | {style_id}) if base is not None
                 else None)
        resolved[style_id] = value
        return value

    return {style_id: bold(style_id) for style_id in styles}


def _all_bold(p, style_bold: dict[str, bool | None], default_style: str | None) -> bool:
    """Every run that carries text is bold: set on the run directly, or by its
    character style, or by its paragraph's style -- nearest first. Manuscripts
    usually set it directly; a book whose headings are bold only through a
    style used to have none found (W9).
    """
    style_ref = p.find(f"{W}pPr/{W}pStyle")
    para_bold = style_bold.get(style_ref.get(f"{W}val") if style_ref is not None else default_style)

    def run_bold(r) -> bool:
        direct = r.find(f"{W}rPr/{W}b")
        if direct is not None:
            return _toggle_on(direct)
        char_style = r.find(f"{W}rPr/{W}rStyle")
        char_bold = style_bold.get(char_style.get(f"{W}val")) if char_style is not None else None
        return bool(char_bold if char_bold is not None else para_bold)

    runs = [r for r in p.iter(f"{W}r") if any((t.text or "").strip() for t in r.iter(f"{W}t"))]
    return bool(runs) and all(run_bold(r) for r in runs)


def _heading_depth(p, text: str, style_bold: dict[str, bool | None],
                   default_style: str | None) -> tuple[int | None, float | None]:
    """(depth, confidence) of a bold heading, or (None, None).

    Depth 1 opens a chapter; deeper is a heading inside one.
    """
    if not text or not _all_bold(p, style_bold, default_style):
        return None, None
    number = SECTION_NUMBER.match(text)
    if number and len(text) <= MAX_NUMBERED_HEADING_CHARS:
        return number.group(1).count(".") + 1, NUMBERED_BOLD_HEADING
    if len(text) > MAX_HEADING_CHARS:
        return None, None
    if NAMED_SECTION.match(_fold(text)):
        return 1, NAMED_BOLD_HEADING
    # Not Word list numbering: a bold list item is a list item. The real book's
    # list-numbered "Πρόλογος" is found by name above.
    return None, None


def _is_upper(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return bool(letters) and all(c.isupper() for c in letters)


def _iter_body(document: docx.document.Document) -> Iterator[Paragraph | Table]:
    """Yield paragraphs and tables in true document order.

    `document.paragraphs` skips tables entirely and `document.tables` loses
    position, so neither alone preserves reading order. Neither sees inside a
    block-level content control; `block_children` does.
    """
    for child in block_children(document.element.body):
        if child.tag == f"{W}p":
            yield Paragraph(child, document)
        else:
            yield Table(child, document)


def _is_page_boundary(p) -> bool:
    """A paragraph that ends a page on purpose: a page or section break.

    Kept as a (textless) block because it separates headings. A title page's
    upper-case title and the chapter heading on the next page are otherwise
    adjacent heading candidates, and `_group_headings` joins adjacent headings
    into one display title -- which, in a Word file, made the book's title part
    of chapter one's.
    """
    return (p.find(f"{W}pPr/{W}sectPr") is not None
            or any(br.get(f"{W}type") == "page" for br in p.iter(f"{W}br")))


def read_blocks(
    path: str | Path, *, store_media: MediaSink | None = None,
    ole_mathml: Sequence[str] | None = None, lost_numbers: dict[str, int] | None = None,
) -> tuple[list[Block], list[str]]:
    """Read a DOCX into ordered blocks, plus every source string it contained.

    Returns `(blocks, source_texts)`. The second list is what
    `_assert_no_text_lost` checks against. It comes from `docx_rich.source_texts`,
    a raw scan of the XML, NOT from the walk that builds `blocks`: fed by the
    walk, the check could only ever confirm the walk agreed with itself.

    `ole_mathml`, when given, is the MathML of the manuscript's OLE equations in
    document order (`ole_math`); without it they are reported, not converted.

    `lost_numbers`, when given, receives how many of Word's automatic numbers the
    book will not print: on `headings`, and on `items` whose marker is not a plain
    number ("1.1").
    """
    queue = OleQueue(ole_mathml) if ole_mathml is not None else None
    token = OLE_QUEUE.set(queue)
    try:
        document = docx.Document(str(path))
        levels = _list_levels(document)
        levels_token = LIST_LEVELS.set(levels)
        try:
            blocks, sources = _read_blocks(document, store_media, queue)
        finally:
            LIST_LEVELS.reset(levels_token)
    finally:
        OLE_QUEUE.reset(token)
    blocks = _lists(blocks)
    if lost_numbers is not None:
        headings = [b.item for b in blocks if b.item]
        lost_numbers["headings"] = sum(level.ordered for level in headings)
        lost_numbers["items"] = (sum(not level.exact for p, level in levels.items() if _has_text(p))
                                 - sum(not level.exact for level in headings))
    return blocks, sources


def _has_text(p) -> bool:
    return any((t.text or "").strip() for t in p.iter(f"{W}t"))


def _list_levels(document) -> dict:
    """`numbering.list_levels` for a whole manuscript, leaving out paragraphs a
    tracked change deleted: Word's final view does not number those."""
    part = next((rel.target_part for rel in document.part.rels.values()
                 if not rel.is_external and rel.reltype.endswith("/numbering")), None)
    default = document.styles.default(WD_STYLE_TYPE.PARAGRAPH)
    return list_levels(
        (p for p in document.element.body.iter(f"{W}p") if not _hidden(p)
         and (_has_text(p) or p.find(f"{W}pPr/{W}rPr/{W}del") is None)),
        etree.fromstring(part.blob) if part is not None else None,
        document.styles.element, default.style_id if default is not None else None)


def _lists(blocks: list[Block]) -> list[Block]:
    """Runs of adjacent list items as one block each, holding their `list` nodes.

    A list item is not a heading, however it is written ("NATO" in capitals).
    Two exceptions keep their reading: a `Heading N` style, and a heading that
    stands alone at its level of its list, which is how a book with numbered chapter titles
    and no styles looks.
    """
    def alone(i: int) -> bool:
        return not any(0 <= j < len(blocks) and blocks[j].item
                       and (blocks[j].item.list_id, blocks[j].item.depth)
                       == (blocks[i].item.list_id, blocks[i].item.depth) for j in (i - 1, i + 1))

    def is_item(i: int) -> bool:
        block = blocks[i]
        if block.item is None or block.nodes[0].get("type") == "heading":
            return False
        return not block.is_heading_candidate or not (block.style.startswith("Heading") or alone(i))

    result: list[Block] = []
    for listed, run in groupby(range(len(blocks)), key=is_item):
        members = [blocks[i] for i in run]
        if listed:
            members = [Block(" ".join(b.text for b in members if b.text), members[0].style, False,
                             tuple(fold_lists([(b.item, b.nodes) for b in members])))]
        result.extend(members)
    return result


def _read_blocks(document, store_media, queue):
    part = document.part
    # Style names resolved once. `Paragraph.style` re-derives the default style
    # by scanning every style for each unstyled paragraph: 43 s of a 45 s ingest
    # on a 3,900-paragraph book.
    style_names = {s.style_id: s.name for s in document.styles}
    default_style = document.styles.default(WD_STYLE_TYPE.PARAGRAPH)
    default_name = default_style.name if default_style is not None else "Normal"
    default_id = default_style.style_id if default_style is not None else None
    style_bold = _style_bold(document)
    footnotes = read_footnotes(document, store_media)
    # Numbering runs across the whole document, so the counter is threaded
    # through every paragraph and cell rather than restarting per block.
    footnote_refs: list = []
    blocks: list[Block] = []
    sources = source_texts(document)

    for item in _iter_body(document):
        if isinstance(item, Table):
            node, texts = table_block(
                item._element, part, footnotes=footnotes,
                footnote_refs=footnote_refs, sink=store_media,
            )
            if node is not None:
                blocks.append(Block(" ".join(texts), "Table", False, (node,)))
            continue

        nodes, texts = paragraph_blocks(
            item._p, part, footnotes=footnotes,
            footnote_refs=footnote_refs, sink=store_media,
        )
        style_ref = item._p.find(f"{W}pPr/{W}pStyle")
        style = style_names.get(style_ref.get(f"{W}val") if style_ref is not None else None,
                                default_name)
        if not nodes:
            if _is_page_boundary(item._p):
                blocks.append(Block("", style, False))
            continue

        text = texts[0] if texts else ""
        # `Heading N` is trusted only when it is also short -- see the
        # 419-character `Heading 1` paragraph noted in the module docstring.
        # A Word TOC entry (`toc 1`...) is a chapter title, upper-case in an
        # unstyled book, and is never itself a heading.
        short = len(text) <= MAX_HEADING_CHARS
        upper = short and _is_upper(text)
        styled = style.startswith("Heading")
        toc_entry = style.lower().startswith("toc ")
        # Capitals around an equation ("ΑΝ x = 1") are as likely a line of
        # mathematics as a title: a paragraph, scored for review below (DH33).
        guessed = upper and not styled and _has_equation(nodes[:1])
        is_heading = bool(text) and short and (upper or styled) and not toc_entry and not guessed
        confidence = None
        if is_heading:
            confidence = (STYLED_UPPER_HEADING if upper and styled
                          else STYLED_HEADING if styled else UPPER_ONLY_HEADING)
        elif not toc_entry:
            depth, bold_confidence = _heading_depth(item._p, text, style_bold, default_id)
            if depth == 1:
                is_heading, confidence = True, bold_confidence
            elif depth and nodes[0].get("type") == "paragraph":
                # A section inside a chapter: kept in place, as a heading node.
                nodes = [{"type": "heading", "attrs": {"level": min(depth, 6)},
                          "content": nodes[0]["content"], "confidence": bold_confidence}, *nodes[1:]]
        if (not is_heading and not toc_entry and short and len(nodes) == 1
                and nodes[0].get("type") == "paragraph"
                and (guessed or any(p.match(text.strip()) for p in CHAPTER_TITLE_PATTERNS))):
            # A chapter title nobody styled ("Chapter 3" in body text). Scored
            # wherever it stands, front and back matter included (B6).
            nodes = [{**nodes[0], "confidence": TITLE_LIKE_PARAGRAPH}]
        level = HEADING_STYLE.match(style) if is_heading else None
        blocks.append(Block(text, style, is_heading, tuple(nodes), confidence,
                            int(level.group(1)) if level else None,
                            None if toc_entry else LIST_LEVELS.get().get(item._p)))

    if queue is not None and queue.taken != len(queue.items):
        raise UnsupportedContent(f"{len(queue.items)} OLE equations were converted but the manuscript "
                                 f"holds {queue.taken}")
    return blocks, sources


def _paragraph(text: str) -> dict:
    return {"type": "paragraph", "content": [{"type": "text", "text": text}]}


def _node_text(node) -> str:
    """All prose under an AST node, for length-based structural heuristics."""
    if isinstance(node, list):
        return "".join(_node_text(n) for n in node)
    if not isinstance(node, dict):
        return ""
    if node.get("type") == "text":
        return node.get("text", "")
    if node.get("type") == "hardBreak":
        return " "                              # docx_rich: a line break is a space
    if node.get("type") in ("math", "equation"):
        return EQUATION                         # docx_rich: its MathML is checked on its own
    return _node_text(node.get("content") or [])


def chapter_level(blocks: Sequence[Block]) -> int | None:
    """The `Heading N` level that opens chapters: the shallowest used at least
    twice (one used once is usually the book's title), else the shallowest used.

    Not counted: a part, the contents page, a back-matter title, and anything
    after the last bibliography title, where authors style citations as headings.
    Adjacent headings of one level are one title, so they count once.
    """
    end = max((i for i, b in enumerate(blocks) if b.is_heading_candidate
               and _back_matter_type(b.text) == "bibliography"), default=len(blocks))
    levels = [b.level if b.level and not (PART_TITLE.match(_fold(b.text)) or _is_toc_marker(b.text)
                                          or _back_matter_type(b.text)) else None
              for b in blocks[:end]]
    titles = Counter(level for level, before in zip(levels, [None, *levels]) if level and level != before)
    return min((level for level, n in titles.items() if n > 1), default=min(titles, default=None))


def _sections_within_chapters(blocks: list[Block]) -> list[Block]:
    """Headings deeper than the chapters' own, turned into `heading` nodes that
    stay where they are (DH32). `Heading 2` and `Heading 3` used to open chapters.

    The level is counted from the chapter's, as `_heading_depth` counts: the
    first one below it is 2. A bibliography keeps its styled citations.
    """
    top = chapter_level(blocks)
    if top is None:
        return blocks
    result, kind = [], None
    for block in blocks:
        if block.is_heading_candidate:
            deeper = (block.level or 0) > top and not _is_toc_marker(block.text)
            if deeper and kind != "bibliography":
                level = min(block.level - top + 1, 6)
                block = replace(block, is_heading_candidate=False, nodes=tuple(
                    {"type": "heading", "attrs": {"level": level}, "content": n["content"],
                     "confidence": block.heading_confidence} if n.get("type") == "paragraph" else n
                    for n in block.nodes))
            else:
                kind = _back_matter_type(block.text) or kind
        result.append(block)
    return result


def _one_title(before: Block, block: Block) -> bool:
    """Adjacent headings are lines of one title, unless their styles give them
    different levels. A part's name still joins its first chapter's."""
    return (None in (before.level, block.level) or before.level == block.level
            or bool(PART_TITLE.match(_fold(before.text))))


def _group_headings(
    blocks: list[Block],
) -> list[tuple[str, list[dict], float | None, list[dict]]]:
    """Split blocks into (title, body_paragraphs, title_confidence, title_lines) sections.

    `title_lines` are the title's own paragraph nodes, one per source line, with
    their marks. A section that is NOT a chapter -- front matter, or anything in
    back matter -- has no title field, so its title goes back into its content;
    it goes back as these lines, not as the joined title string. Joined, a title
    page's three display lines became one paragraph, and two adjacent
    bibliography entries an author had styled `Heading 1` became one citation.

    Consecutive heading candidates collapse into a single title: a display
    title set over three lines ("Β΄ ΕΝΟΤΗΤΑ" / "ΜΗΧΑΝΙΚΗ ΨΥΧΗ" / "ΚΑΙ" /
    "ΕΥΧΑΡΙΣΤΙΑΚΟ ΠΟΤΗΡΙΟ") is one heading, not four empty chapters -- and is
    only as certain as its least certain line (`_one_title`).

    The leading run before the first heading is returned with an empty title
    and no confidence: no heading decision was made for it.
    """
    sections: list[tuple[str, list[dict], float | None, list[dict]]] = []
    title_parts: list[Block] = []
    body: list[dict] = []
    current_title = ""
    current_confidence: float | None = None
    current_lines: list[dict] = []
    seen_heading = False

    def lines_of(parts: list[Block]) -> list[dict]:
        return [n for b in parts for n in b.nodes if n.get("type") == "paragraph"]

    def take_title() -> None:
        nonlocal current_title, current_confidence, current_lines
        current_title = " ".join(b.text for b in title_parts)
        scores = [b.heading_confidence for b in title_parts if b.heading_confidence is not None]
        current_confidence = min(scores) if scores else None
        current_lines = lines_of(title_parts)
        title_parts.clear()

    def close() -> None:
        nonlocal current_title, current_confidence, current_lines, body
        if current_title or body:
            sections.append((current_title, body, current_confidence, current_lines))
        current_title = ""
        current_confidence = None
        current_lines = []
        body = []

    for block in blocks:
        if block.is_heading_candidate:
            if _is_toc_marker(block.text):
                # The contents page is a hard section break. Without it the
                # marker joins the run of chapter titles printed beneath it --
                # upper-case in an unstyled manuscript, so heading candidates
                # too -- and the whole table of contents collapses into chapter
                # one's heading.
                if title_parts:
                    take_title()
                close()
                current_title = block.text
                current_confidence = block.heading_confidence
                current_lines = lines_of([block])
                seen_heading = True
                continue
            if title_parts and not _one_title(title_parts[-1], block):
                take_title()
            if not title_parts:
                # Starting a new heading: close out the previous section.
                close()
            title_parts.append(block)
            # A heading contributes its text as the section title, so its
            # paragraph node is redundant -- but a footnote or figure hanging
            # off that same `w:p` is not, and dropping it is exactly the silent
            # loss this extractor exists to end. Those open the new section.
            body.extend(n for n in block.nodes if n.get("type") != "paragraph")
            seen_heading = True
            continue

        if title_parts:
            take_title()
        elif not seen_heading:
            current_title = ""
        body.extend(block.nodes)

    if title_parts:
        take_title()
    close()

    return sections


def _back_matter_type(title: str) -> str | None:
    folded = _fold(title)
    return next((kind for pattern, kind in BACK_MATTER_PATTERNS if pattern.search(folded)), None)


def _is_toc_marker(title: str) -> bool:
    folded = _fold(title)
    return any(p.search(folded) for p in TOC_PATTERNS)


def _unlisted(nodes: list[dict]) -> Iterator[dict]:
    """`nodes` with each list as its items' own blocks: a contents page set as a
    list is many short lines, not one long paragraph."""
    for node in nodes:
        if node.get("type") == "list":
            for item in node["content"]:
                yield from _unlisted(item["content"])
        else:
            yield node


def _is_substantive(nodes: list[dict]) -> bool:
    return any(len(_node_text(n)) >= SUBSTANTIVE_PARAGRAPH_CHARS for n in _unlisted(nodes))


def _is_body(title: str, nodes: list[dict]) -> bool:
    """Real prose: one long paragraph, or sentences that add up (DH36)."""
    if _is_substantive(nodes):
        return True
    texts = [_node_text(n) for n in _unlisted(nodes)]
    return (not _is_toc_marker(title)
            and sum(len(t) for t in texts if SENTENCE_END.search(t)) >= SUBSTANTIVE_SECTION_CHARS)


def _find_body_start(sections: list[tuple]) -> int:
    """Index of the first section that belongs to the book's body.

    Everything before it -- title page, dedication, epigraphs, table of
    contents -- is front matter. The scan for real prose begins at the TOC
    marker when there is one, so that a long epigraph printed ahead of the
    contents page is not mistaken for chapter one.
    """
    start = 0
    for i, (title, *_) in enumerate(sections):
        if _is_toc_marker(title):
            start = i
            break

    for i in range(start, len(sections)):
        if _is_body(*sections[i][:2]):
            return i

    # No section anywhere clears the prose bar. Treat the first heading as the
    # body rather than emitting a book with no chapters at all.
    return start


# Node types ast.schema.json lets carry a `sourceRef`: chapters and block nodes.
# Not the front/back-matter section wrappers (the schema has no field for it),
# table rows/cells, or inline runs.
SOURCE_REF_TYPES = frozenset({
    "part", "chapter", "paragraph", "heading", "blockquote", "verse", "list", "table",
    "figure", "footnote", "endnote", "epigraph", "sceneBreak", "dialogue", "sidebar", "code",
    "equation", "pageBreak",
    # Front/back-matter sections: a verdict about one needs an id an op can target.
    "halfTitle", "titlePage", "copyrightPage", "dedication", "toc", "foreword", "preface",
    "acknowledgments", "prologue",
    "epilogue", "afterword", "appendix", "notes", "bibliography", "index", "aboutTheAuthor",
    "alsoBy", "colophon",
})


def _assign_source_refs(ast: dict) -> None:
    """Give every addressable node a `sourceRef.docxId` an override can target.

    Overrides find their node by this id (publisher_structure.overrides), and
    ingest used to emit none: every override matched nothing and was skipped.

    The id is derived from CONTENT, not position. A positional id ("p412") shifts
    for every node after an insertion, so a stored op would silently retarget a
    DIFFERENT paragraph -- worse than not matching at all. A content id survives
    any edit that does not touch its own node, and when it does, the op orphans
    rather than landing somewhere wrong. Chapters are keyed by title, not body,
    so editing a paragraph does not orphan a retitle of its chapter. Identical
    content (scene breaks, a repeated line) is told apart by occurrence order.

    `docxId` is the schema's field name; the value is not an id Word assigned.
    ponytail: `w14:paraId` is Word's own paragraph id, but Word regenerates it on
    some edits and other writers omit it, so content is the more stable key. Use
    paraId to break ties if occurrence-order ids prove fragile in practice.
    """
    seen: dict[str, int] = {}

    def identity(node: dict) -> str:
        if node["type"] in ("chapter", "part"):
            basis = (node.get("attrs") or {}).get("title") or ""
        elif node["type"] == "equation":
            basis = node["content"]             # its MathML; its prose is one EQUATION
        else:
            # A node with no prose (figure, scene break) is identified by what it
            # IS: a figure's attrs carry its media hash.
            basis = _node_text(node) or json.dumps(node, sort_keys=True, ensure_ascii=False)
        return f"{node['type']}:{hashlib.sha256(basis.encode('utf-8')).hexdigest()[:16]}"

    def walk(nodes) -> None:
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            if node.get("type") in SOURCE_REF_TYPES:
                base = identity(node)
                seen[base] = seen.get(base, 0) + 1
                node["sourceRef"] = {"docxId": base if seen[base] == 1 else f"{base}~{seen[base]}"}
            walk(node.get("content"))

    for root in ("frontMatter", "body", "backMatter"):
        walk(ast.get(root))


def _has_equation(nodes: Sequence[dict]) -> bool:
    return any(child.get("type") == "math" for node in nodes if node.get("type") == "paragraph"
               for child in node["content"])


def _refuse_equation(what: str, text: str) -> None:
    """Titles and captions are plain strings in the schema, so an equation in one
    became an unreadable character and was lost (DH33)."""
    raise IngestError(f"The {what} {text.replace(EQUATION, '[equation]')[:120]!r} holds an equation, which a "
                      f"{what} cannot carry. Type the equation as text, or move it to the paragraph below.")


def _attach_captions(nodes) -> None:
    """Move a caption the author typed as prose under a figure into that
    figure's `caption` (W9). The paragraph is REMOVED, so the text moves rather
    than being printed twice; the no-loss check below counts captions, and
    ast-assemble's integrity gate reads them in the same place.

    The caption is a plain string in the schema, so the paragraph's marks
    (an italic word in it) do not come along.
    """
    if not isinstance(nodes, list):
        return
    i = 0
    while i < len(nodes):
        node = nodes[i]
        if isinstance(node, dict):
            _attach_captions(node.get("content"))
            following = nodes[i + 1] if i + 1 < len(nodes) else None
            if (node.get("type") == "figure" and "caption" not in node["attrs"]
                    and isinstance(following, dict) and following.get("type") == "paragraph"):
                text = _node_text(following).strip()
                if CAPTION.match(_fold(text)) and len(text) <= MAX_CAPTION_CHARS:
                    if _has_equation([following]):
                        _refuse_equation("caption", text)
                    node["attrs"]["caption"] = text
                    del nodes[i + 1]
        i += 1


def drawings_dropped(path: str | Path) -> dict[str, int]:
    """`docx_rich.dropped_drawings` for a DOCX on disk: what ingest saw and could
    not keep (shapes, VML pictures, OLE objects). For the ingest stage's report."""
    return dropped_drawings(docx.Document(str(path)))


def _assert_no_text_lost(sources: list[str], ast: dict) -> None:
    """Post-condition: no DOCX text was dropped on the way into the AST.

    Compared on whitespace-stripped text, since the AST stores block text
    verbatim and only the pipeline's own normalizer may collapse runs.
    """
    emitted: list[str] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            for key in ("title", "caption"):
                value = (node.get("attrs") or {}).get(key)
                if value:
                    emitted.append(value)
            if isinstance(node.get("content"), list):
                # One chunk per block, with its text nodes concatenated and NOT
                # separated: marks split a single sentence into several text
                # nodes ("Plain and ", "italic", " and "), and a separator
                # between them destroys the contiguity this check needs. Nesting
                # means a block's text is also counted inside its parent's
                # chunk; harmless, since this is a substring test.
                emitted.append(_node_text(node["content"]))
            elif node.get("type") == "equation":
                emitted.append(EQUATION)
            for key in ("frontMatter", "body", "backMatter", "content"):
                walk(node.get(key))
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(ast)
    haystack = "\n".join(emitted)
    # Most sources are exactly one emitted block: a set lookup first, and the
    # substring scan (quadratic over a whole book) only for the rest.
    whole = {e.strip() for e in emitted}

    missing = [s for s in sources if s not in whole and s not in haystack]
    if missing:
        raise IngestError(
            f"{len(missing)} of {len(sources)} DOCX text blocks did not reach the "
            f"AST. First dropped block: {missing[0][:120]!r}"
        )


def docx_to_ast(
    path: str | Path,
    *,
    title: str | None = None,
    author: str | None = None,
    language: str | None = None,
    manuscript_id: str | None = None,
    store_media: MediaSink | None = None,
    ole_mathml: Sequence[str] | None = None,
    lost_numbers: dict[str, int] | None = None,
) -> dict:
    """Convert a DOCX manuscript into an `ast/1` document.

    `language` is the declared one; without it the manuscript decides
    (`language.book_language`), and the AST has none if that is not known.

    `ole_mathml`, `lost_numbers`: see `read_blocks`.

    `store_media` receives `(bytes, media_type, original_name)` for each
    embedded image and returns its sha256; the AST then references the image by
    that hash. Omit it only for manuscripts known to have no images -- a
    picture met with no sink raises rather than being silently dropped.

    Raises `IngestError` if any DOCX text would be lost, an equation in a
    chapter title or a caption included.
    """
    source = Path(path)
    if not source.exists():
        raise IngestError(f"DOCX not found: {source}")

    try:
        blocks, sources = read_blocks(source, store_media=store_media, ole_mathml=ole_mathml,
                                      lost_numbers=lost_numbers)
    except (MediaNotStorable, UnsupportedContent) as e:
        raise IngestError(str(e)) from e
    except etree.XMLSyntaxError as e:
        # E3.4 audit: docx_rich.read_footnotes() parses word/footnotes.xml
        # directly (python-docx has no footnote API), via lxml's default
        # etree.fromstring() -- unlike document.xml, which python-docx's own
        # Document() constructor parses. A malformed or hostile footnotes.xml
        # (e.g. a billion-laughs payload; verified empirically that lxml's
        # built-in entity-amplification guard already refuses it, raising
        # exactly this exception) would otherwise leak past this function as
        # an unclassified lxml error instead of the BAD_INPUT this module
        # exists to produce for every other malformed-DOCX case.
        raise IngestError(f"malformed XML in a DOCX part: {e}") from e
    if not blocks:
        raise IngestError(f"DOCX contains no text: {source}")

    sections = _group_headings(_sections_within_chapters(blocks))
    body_start = _find_body_start(sections)
    # Front matter's confidence is in its PLACEMENT (before the body, not chapter
    # one), which is only as good as the boundary. Its subtype is deliberately
    # not scored: FRONT_MATTER_TYPE lumps title page, dedication and epigraphs
    # on purpose, and flagging that lump would bury every real question.
    split_found = body_start < len(sections) and _is_body(*sections[body_start][:2])
    front_confidence = BODY_SPLIT_BY_PROSE if split_found else BODY_SPLIT_FALLBACK

    front_matter: list[dict] = []
    body: list[dict] = []
    back_matter: list[dict] = []
    chapter_number = 0
    seen_toc = False

    for index, (section_title, section_nodes, title_confidence, title_lines) in enumerate(sections):
        content = list(section_nodes)
        # A non-chapter's title returns to its content line by line (see
        # `_group_headings`); the joined string only if no line node survived.
        title_paragraphs = title_lines or ([_paragraph(section_title)] if section_title else [])

        if index < body_start:
            # Front matter carries no `attrs.title` -- see module docstring --
            # so its heading survives as a leading paragraph instead.
            if _is_toc_marker(section_title):
                seen_toc = True
            content[0:0] = title_paragraphs
            front_matter.append(
                {
                    "type": "toc" if seen_toc else FRONT_MATTER_TYPE,
                    "content": content,
                    "confidence": front_confidence,
                }
            )
            continue

        kind = _back_matter_type(section_title)
        if kind:
            back_matter.append(
                {
                    "type": kind,
                    "content": [*title_paragraphs, *content],
                    "confidence": BACK_MATTER_BY_PATTERN,
                }
            )
            continue
        if back_matter:
            # Nothing after back matter is a chapter. A heading here is one the
            # back matter itself contains -- in the first real book, bibliography
            # entries its author had styled `Heading 1`/`Heading 3` -- so it stays
            # inside that section as the paragraph it is, rather than opening a
            # chapter titled with a citation.
            # A citation has no prose under it; a chapter does. A heading that
            # brings real prose in may be a chapter the pattern swallowed (a
            # mid-book "Appendix"), so the section goes to review, where
            # end_body can give the body its chapters back (B1,
            # docs/STRUCTURE_REPAIR_PLAN.md) -- and so does its folded title (B6).
            if section_title and _is_substantive(content):
                back_matter[-1]["confidence"] = BACK_MATTER_ABSORBED
                title_paragraphs = [{**p, "confidence": FOLDED_HEADING} for p in title_paragraphs]
            back_matter[-1]["content"].extend([*title_paragraphs, *content])
            continue

        if _has_equation(title_lines):
            _refuse_equation("chapter title", section_title)
        chapter_number += 1
        chapter = {
            "type": "chapter",
            "attrs": {
                "number": chapter_number,
                "title": section_title,
                "id": f"ch{chapter_number}",
                "startsOn": "recto",
            },
            "content": content,
        }
        # Absent, never defaulted: a heading block with no score was not measured.
        confidence = title_confidence if section_title else UNTITLED_SECTION
        if confidence is not None:
            chapter["confidence"] = confidence
        body.append(chapter)

    if not body:
        raise IngestError(
            f"No chapters detected in {source.name}. Every block landed in front "
            "matter, which means no heading was recognised."
        )

    # A document of nothing but headings yields chapters with no paragraphs --
    # a "book" whose every page is a title. That is a misread document, not a
    # thin one, and it must not travel three stages downstream to surface as an
    # empty render.
    if not any(chapter["content"] for chapter in body):
        raise IngestError(
            f"No prose found in {source.name}: every block was read as a heading. "
            "Check that the document actually contains body text."
        )

    ast = {
        "schema": "ast/1",
        "metadata": {
            "title": title or source.stem,
        },
        "frontMatter": front_matter,
        "body": body,
        "backMatter": back_matter,
        "integrityHash": "",
        "sourceRef": {
            "manuscriptId": manuscript_id or source.stem,
            "inferenceVersion": 1,
            "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        },
    }

    if author:
        ast["metadata"]["contributors"] = [{"role": "author", "displayName": author}]

    for root in (front_matter, body, back_matter):
        _attach_captions(root)
    _assign_source_refs(ast)
    _assert_no_text_lost(sources, ast)

    all_text = " ".join(b.text for b in blocks)
    if found := book_language(language, all_text, word_language(source)):
        ast["metadata"]["language"] = found
    ast["integrityHash"] = "sha256:" + hashlib.sha256(
        all_text.encode("utf-8")
    ).hexdigest()

    return ast
