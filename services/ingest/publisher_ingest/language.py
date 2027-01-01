"""Which language a manuscript is in, as `ast/1`'s `metadata.language` spells it.

The renderers hyphenate by it, and the EPUB and ONIX files declare it, so a
wrong one is worse than none: with none, nothing is hyphenated.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn

_TAG = re.compile(r"([a-z]{2,3})(?:-[A-Za-z]{4})?(?:-([A-Z]{2}))?(?:-|$)")


def book_language(declared: str | None, text: str, word_language: str | None) -> str | None:
    """What the publisher declared; else Greek if the text is, whatever Word
    says (its proofing language is often left at English); else what Word says.
    None: not known."""
    if declared:
        return declared
    if _mostly_greek(text):
        return "el-GR"
    return word_language


def _mostly_greek(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    greek = sum("\u0370" <= c <= "\u03ff" or "\u1f00" <= c <= "\u1fff" for c in letters)
    return greek * 2 > len(letters)


def word_language(path: str | Path) -> str | None:
    """The proofing language Word has on most of the text (`w:lang`): set on the
    run, or inherited from its character style, its paragraph's style or the
    document's defaults. None if most of the text has none."""
    document = Document(str(path))
    styles = document.styles.element
    by_id = {s.get(qn("w:styleId")): s for s in styles.iter(qn("w:style"))}
    default_paragraph = next(
        (i for i, s in by_id.items()
         if s.get(qn("w:type")) == "paragraph" and s.get(qn("w:default")) in ("1", "true", "on")), None)
    defaults = _own(styles.find(f"{qn('w:docDefaults')}/{qn('w:rPrDefault')}"))

    def of_style(style_id: str | None) -> str | None:
        seen = set()
        while style_id in by_id and style_id not in seen:
            seen.add(style_id)
            style = by_id[style_id]
            if found := _own(style):
                return found
            style_id = _val(style.find(qn("w:basedOn")))
        return None

    letters: Counter[str | None] = Counter()
    for run in document.element.body.iter(qn("w:r")):
        length = sum(len(t.text or "") for t in run.findall(qn("w:t")))
        if not length:
            continue
        paragraph = next(run.iterancestors(qn("w:p")), None)
        p_style = None if paragraph is None else _val(paragraph.find(f"{qn('w:pPr')}/{qn('w:pStyle')}"))
        letters[_own(run)
                or of_style(_val(run.find(f"{qn('w:rPr')}/{qn('w:rStyle')}")))
                or of_style(p_style or default_paragraph)
                or defaults] += length
    return _normalize(letters.most_common(1)[0][0]) if letters else None


def _val(element) -> str | None:
    return None if element is None else element.get(qn("w:val"))


def _own(element) -> str | None:
    return None if element is None else _val(element.find(f"{qn('w:rPr')}/{qn('w:lang')}"))


def _normalize(tag: str | None) -> str | None:
    """Word's tag as `ast/1` writes it: `sr-Latn-RS` is `sr-RS`, `x-none` nothing."""
    found = _TAG.match(tag or "")
    return "-".join(part for part in found.groups() if part) if found else None
