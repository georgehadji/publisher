"""
Word's legacy equations (Equation 3.0, MathType: an OLE object holding MTEF
bytes, drawn as a picture) as the MathML the Book AST carries.

Nothing here reads MTEF. LibreOffice does: the worker image already has it for
legacy `.doc`, and it imports these objects as formulas. So conversion is three
steps, the middle one a subprocess that belongs to the stage (services run no
binaries):

1. `ole_equation_count` / `strip_math_copy`: how many equations a DOCX holds
   as OLE objects, and a copy with Word's own equations (OMML) removed, so
   every formula LibreOffice finds is one of these.
2. the stage runs `soffice --convert-to odt` on that copy.
3. `mathml_from_odt`: each formula, in document order, as allowlisted MathML.

The result is not checked against the source: the object holds no text the walk
can read, only a picture. What a reader sees is LibreOffice's reading of the
MTEF -- usually exact, sometimes set as text (`mtext`) where it was structure --
and the review panel is where a person compares it with the picture.
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

from lxml import etree

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
O = "{urn:schemas-microsoft-com:office:office}"
MATHML_NS = "http://www.w3.org/1998/Math/MathML"
_DRAW = "{urn:oasis:names:tc:opendocument:xmlns:drawing:1.0}"
_XLINK = "{http://www.w3.org/1999/xlink}"

# Equation Editor 3.0 ("Equation.3") and MathType ("Equation.DSMT4", "DSMT7"...).
_PROG_ID = re.compile(r"^(Equation\.(3|DSMT\d+)|DSMT\d+)$")

# What `publisher_structure.mathml` allows. Services do not import one another, so
# the lists are repeated here and the AST gate (`ast-assemble`) is the check.
_ELEMENTS = frozenset({
    "math", "mrow", "mi", "mn", "mo", "mtext", "ms", "mspace",
    "msup", "msub", "msubsup", "mmultiscripts", "mprescripts", "none",
    "mfrac", "msqrt", "mroot", "mover", "munder", "munderover",
    "mtable", "mtr", "mtd", "mstyle", "mpadded", "menclose",
})
_ATTRIBUTES = frozenset({
    "mathvariant", "stretchy", "fence", "separator", "form", "accent",
    "accentunder", "largeop", "movablelimits", "symmetric", "lspace", "rspace",
    "linethickness", "notation", "columnalign", "rowalign", "displaystyle",
    "scriptlevel", "width", "height", "depth",
})


class UnsupportedOle(RuntimeError):
    """An OLE equation LibreOffice returned in a form this module will not pass on."""


def is_ole_equation(obj: etree._Element) -> bool:
    """`w:object` whose embedded object is an Equation Editor or MathType equation."""
    return any(_PROG_ID.match(o.get("ProgID") or "") for o in obj.iter(f"{O}OLEObject"))


def _countable(obj: etree._Element) -> bool:
    # A text box's content is stored twice (Choice and Fallback) and a note's
    # equation sits elsewhere in LibreOffice's order: neither can be matched.
    return not any(a.tag in (f"{W}txbxContent", f"{W}footnote", f"{W}endnote") for a in obj.iterancestors())


def ole_equation_count(document_xml: bytes) -> int:
    root = etree.fromstring(document_xml)
    objs = [o for o in root.iter(f"{W}object") if is_ole_equation(o)]
    if any(not _countable(o) for o in objs):
        raise UnsupportedOle("an equation object inside a text box or a note cannot be converted; "
                             "retype it as a Word equation (Alt+=) or move it into the body")
    return len(objs)


def strip_math_copy(docx: Path, dest: Path) -> int:
    """Write `dest`, `docx` without its OMML equations, and return the number of
    OLE equations it holds (0: no copy is written)."""
    with zipfile.ZipFile(docx) as src:
        body = src.read("word/document.xml")
        count = ole_equation_count(body)
        if not count:
            return 0
        root = etree.fromstring(body)
        for el in [e for e in root.iter(f"{M}oMathPara", f"{M}oMath")
                   if not any(a.tag in (f"{M}oMathPara", f"{M}oMath") for a in e.iterancestors())]:
            el.getparent().remove(el)
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as out:
            for item in src.infolist():
                data = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True) \
                    if item.filename == "word/document.xml" else src.read(item.filename)
                out.writestr(item, data)
    return count


def _local(el: etree._Element) -> str:
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def _emit(el: etree._Element) -> str:
    name = _local(el)
    if name not in _ELEMENTS:
        raise UnsupportedOle(f"LibreOffice returned <{name}>, which an equation may not hold")
    attrs = "".join(f' {k}="{_esc(v)}"' for k, v in sorted(el.attrib.items()) if k in _ATTRIBUTES)
    kids = [c for c in el if isinstance(c.tag, str)]
    text = (el.text or "")
    if kids:
        if text.strip() or any((c.tail or "").strip() for c in kids):
            raise UnsupportedOle(f"<{name}> mixes text and elements")
        return f"<{name}{attrs}>{''.join(_emit(c) for c in kids)}</{name}>"
    return f"<{name}{attrs}>{_esc(text)}</{name}>" if text else f"<{name}{attrs}/>"


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def formula_mathml(content_xml: bytes) -> str:
    """One formula's `content.xml` as compact, allowlisted MathML: LibreOffice's
    `semantics` wrapper and its StarMath `annotation` removed, and the
    attributes the AST has no use for (`mathsize`) dropped."""
    root = etree.fromstring(content_xml)
    if _local(root) != "math":
        raise UnsupportedOle(f"a formula's root is <{_local(root)}>, not <math>")
    kids = [c for c in root if isinstance(c.tag, str)]
    if len(kids) == 1 and _local(kids[0]) == "semantics":
        kids = [c for c in kids[0] if isinstance(c.tag, str) and _local(c) != "annotation"]
    inner = "".join(_emit(c) for c in kids)
    if not "".join(etree.fromstring(f"<r>{inner}</r>").itertext()).strip():
        raise UnsupportedOle("LibreOffice returned an equation with no text")
    return f'<math xmlns="{MATHML_NS}">{inner}</math>'


def mathml_from_odt(odt: Path) -> list[str]:
    """Every formula in `odt`, in document order."""
    with zipfile.ZipFile(odt) as z:
        content = etree.fromstring(z.read("content.xml"))
        out = []
        for obj in content.iter(f"{_DRAW}object"):
            href = (obj.get(f"{_XLINK}href") or "").removeprefix("./")
            if href:
                out.append(formula_mathml(z.read(f"{href}/content.xml")))
    return out
