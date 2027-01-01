"""
Word's automatic numbers and bullets (DH31).

Word keeps a list item's marker out of its text: the paragraph, or its style,
names a list (`w:numPr`) and `word/numbering.xml` says what that list prints.
Read as text alone, every "1.", "a)" and bullet vanished from the book.

`list_levels` works out what each paragraph's marker is, and `fold_lists` turns
the blocks of adjacent items into the AST's `list` nodes. Both are pure.

shortcut: a list inside a footnote or endnote is not read, because those nodes
hold inline content only. Give them block content if a book needs it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

from lxml import etree

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

# Word's `w:numFmt` -> the schema's `numberFormat`. `decimal` is its default.
NUMBER_FORMATS = {
    "decimal": "decimal", "decimalZero": "decimal",
    "lowerLetter": "lower-alpha", "upperLetter": "upper-alpha",
    "lowerRoman": "lower-roman", "upperRoman": "upper-roman",
}
# A marker the book prints as the same number: "1.", "1)", "(1)". The house
# style owns the punctuation; "1.1" or "Article 1" would print as another number.
PLAIN_MARKER = re.compile(r"[(\[]?%\d[.)\]:-]?\s*")
MAX_DEPTH = 8   # Word has nine levels, 0 to 8


@dataclass(frozen=True)
class ListLevel:
    """One paragraph's place in a list."""
    depth: int
    ordered: bool
    number: int = 1            # the number Word prints; 1 for a bullet
    format: str = "decimal"
    exact: bool = True         # the book will print the marker Word shows
    list_id: str = ""          # the definition it counts in


@dataclass(frozen=True)
class _Level:
    format: str
    text: str
    start: int
    restarts: bool
    style: Optional[str]


def _val(parent, path: str) -> Optional[str]:
    found = parent.find("/".join(f"{W}{step}" for step in path.split("/")))
    return found.get(f"{W}val") if found is not None else None


def _int(value: Optional[str], default: int) -> int:
    """Word's integers; a malformed one is the default, not a crash."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _levels(container) -> dict[int, _Level]:
    return {
        _int(lvl.get(f"{W}ilvl"), 0): _Level(
            format=_val(lvl, "numFmt") or "decimal",
            text=_val(lvl, "lvlText") or "",
            start=_int(_val(lvl, "start"), 1),
            restarts=_val(lvl, "lvlRestart") != "0",
            style=_val(lvl, "pStyle"),
        )
        for lvl in container.findall(f"{W}lvl")
    }


class _Definitions:
    """`numbering.xml` and the styles that point into it."""

    def __init__(self, numbering, styles) -> None:
        abstracts = {a.get(f"{W}abstractNumId"): a for a in numbering.findall(f"{W}abstractNum")}
        by_style_link = {_val(a, "styleLink"): a for a in abstracts.values() if _val(a, "styleLink")}
        self.nums: dict[str, tuple[str, dict[int, _Level], dict[int, int]]] = {}
        for num in numbering.findall(f"{W}num"):
            abstract = abstracts.get(_val(num, "abstractNumId"))
            if abstract is None:
                continue
            # A list style is defined once and linked to by the lists that use it.
            abstract = by_style_link.get(_val(abstract, "numStyleLink"), abstract)
            levels, starts = _levels(abstract), {}
            for override in num.findall(f"{W}lvlOverride"):
                levels.update(_levels(override))
                start = _val(override, "startOverride")
                if start is not None:
                    starts[_int(override.get(f"{W}ilvl"), 0)] = _int(start, 1)
            self.nums[num.get(f"{W}numId")] = (abstract.get(f"{W}abstractNumId"), levels, starts)
        self.styles = {s.get(f"{W}styleId"): s for s in styles.findall(f"{W}style")}

    def _from_style(self, style: Optional[str]) -> tuple[Optional[str], int]:
        seen: set = set()
        while style in self.styles and style not in seen:
            seen.add(style)
            element = self.styles[style]
            num_id = _val(element, "pPr/numPr/numId")
            if num_id is not None:
                # The level that names the style wins over the style's own `ilvl`.
                levels = self.nums.get(num_id, ("", {}, {}))[1]
                linked = next((i for i, level in levels.items() if level.style in seen), None)
                return num_id, linked if linked is not None else _int(_val(element, "pPr/numPr/ilvl"), 0)
            style = _val(element, "basedOn")
        return None, 0

    def of(self, para, default_style: Optional[str]) -> tuple[Optional[str], int]:
        """(numId, level) of a paragraph: its own, or its style's."""
        style_num, style_depth = self._from_style(_val(para, "pPr/pStyle") or default_style)
        num_id = _val(para, "pPr/numPr/numId") or style_num
        return num_id, min(_int(_val(para, "pPr/numPr/ilvl"), style_depth), MAX_DEPTH)


def list_levels(paragraphs: Iterable, numbering, styles,
                default_style: Optional[str]) -> dict[etree._Element, ListLevel]:
    """The marker of every paragraph that prints one, `paragraphs` being all of
    the manuscript's in order: a list goes on counting across whatever interrupts it.
    """
    if numbering is None:
        return {}
    definitions = _Definitions(numbering, styles)
    found: dict[etree._Element, ListLevel] = {}
    counters: dict[str, dict[int, int]] = {}    # lists of one definition count together
    started: set[tuple[str, int]] = set()       # a `startOverride` applies once

    for para in paragraphs:
        num_id, depth = definitions.of(para, default_style)
        if num_id not in definitions.nums:      # "0" takes a paragraph out of its style's list
            continue
        abstract, levels, starts = definitions.nums[num_id]
        level = levels.get(depth)
        if level is None:
            continue
        counter = counters.setdefault(abstract, {})
        if depth in starts and (num_id, depth) not in started:
            started.add((num_id, depth))
            counter[depth] = starts[depth]
        else:
            counter[depth] = counter[depth] + 1 if depth in counter else level.start
        for deeper in [d for d in counter if d > depth and (d not in levels or levels[d].restarts)]:
            del counter[deeper]

        if level.format == "none" or not level.text.strip():
            continue                            # counted, but prints nothing
        if level.format == "bullet" or "%" not in level.text:
            found[para] = ListLevel(depth, ordered=False, list_id=abstract)
        else:
            found[para] = ListLevel(
                depth, True, counter[depth], NUMBER_FORMATS.get(level.format, "decimal"),
                exact=level.format in NUMBER_FORMATS and bool(PLAIN_MARKER.fullmatch(level.text)),
                list_id=abstract)
    return found


def fold_lists(blocks: Sequence[tuple[Optional[ListLevel], Sequence[dict]]]) -> list[dict]:
    """AST blocks, with each run of adjacent items as `list` nodes.

    `blocks` is (the paragraph's marker or None, its AST nodes) in order. A
    deeper item nests in the item before it. An item that does not follow the
    one before -- another kind of marker, or not the next number -- starts a list
    of its own, whose `start` is the number Word printed.
    """
    out: list[dict] = []
    stack: list[tuple[ListLevel, dict]] = []    # the last item and its list, by depth
    for level, nodes in blocks:
        if level is None:
            stack.clear()
            out.extend(nodes)
            continue
        while stack and stack[-1][0].depth > level.depth:
            stack.pop()
        follows = False
        if stack and stack[-1][0].depth == level.depth:
            before, current = stack.pop()
            follows = (before.ordered, before.format) == (level.ordered, level.format) and (
                not level.ordered or level.number == before.number + 1)
        if not follows:
            attrs: dict = {"listType": "ordered" if level.ordered else "unordered"}
            if level.ordered and level.number != 1:
                attrs["start"] = level.number
            if level.format != "decimal":
                attrs["numberFormat"] = level.format
            current = {"type": "list", "attrs": attrs, "content": []}
            (stack[-1][1]["content"][-1]["content"] if stack else out).append(current)
        current["content"].append({"type": "list-item", "content": list(nodes)})
        stack.append((level, current))
    return out
