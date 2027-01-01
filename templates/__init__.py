"""
DesignSpec template presets.

From ARCHITECTURE.md §2.7 and BUILD_PLAN.md §3.7:
the genre presets and Greek trade sizes in TEMPLATES, plus HOUSE_DESIGNSPEC (the
default every build completes against), each with:
- Trim size, margins, typography, grid
- Folio and running head policies
- Chapter opening treatments
- Font pairings (from the built-in OFL vault)

Leading is house-standard across every preset: 14.173pt is 5.000mm exactly, so
the baseline grid lands on whole millimetres and a spread's baselines back up
against each other. Presets used to carry eight different values (13 to 18pt);
they were not derived from anything, and a book set on a non-millimetre baseline
cannot be checked against an imposition measured in millimetres.
"""

import copy as _copy
import json as _json
from pathlib import Path as _Path

from publisher_stages import with_schema_defaults as _with_schema_defaults

_SCHEMA = _json.loads((_Path(__file__).resolve().parent.parent / "schemas" / "designspec"
                       / "designspec.schema.json").read_text(encoding="utf-8"))

# 5.000 mm exactly (14.173 / 72 * 25.4), read from the DesignSpec schema's
# `typography.leading` default -- the one place the number is written.
DEFAULT_LEADING_PT = _SCHEMA["$defs"]["typography"]["properties"]["leading"]["default"]

# The house DesignSpec: what a build uses when it supplies none, and the base
# every spec is completed from. It carries only what the schema cannot default
# (the required fields and the house face); everything else comes from the
# schema's own `default`s (complete_designspec).
HOUSE_DESIGNSPEC = {
    "schema": "designspec/1",
    "name": "House -- Literary 6x9",
    "trimSize": {"width": 152.4, "height": 228.6},
    "typography": {
        "bodyFont": {"family": "GFS Didot"},
        "bodySize": 10.5,
        "measure": 66,
    },
    "grid": {"baselineIncrement": DEFAULT_LEADING_PT},
    "margins": {"top": 18, "bottom": 20, "inside": 15, "outside": 20},
    "fonts": [{"family": "GFS Didot", "source": "bundled_ofl"}],
}

_MM_PER_IN = 25.4


def house_designspec() -> dict:
    """A copy of HOUSE_DESIGNSPEC, safe to modify."""
    return _copy.deepcopy(HOUSE_DESIGNSPEC)


def _over(base: dict, spec: dict) -> dict:
    """`spec` laid over `base`: nested objects merge, anything else replaces."""
    out = dict(base)
    for key, value in spec.items():
        out[key] = _over(base[key], value) if isinstance(value, dict) and isinstance(base.get(key), dict) else value
    return out


def complete_designspec(spec: dict | None) -> dict:
    """`spec` over HOUSE_DESIGNSPEC, with every schema default filled in and the
    trim in millimetres.

    The one place a DesignSpec gets its missing values. The CSS, Typst and IDML
    emitters read the completed spec and restate no default of their own; they
    used to carry three sets that disagreed (trim 152x229 against 152.4x228.6,
    GFS Didot against EB Garamond). A trim given in inches is converted here --
    every emitter used to read its numbers as millimetres.
    """
    done = _with_schema_defaults(_over(HOUSE_DESIGNSPEC, spec or {}), _SCHEMA)
    trim = done["trimSize"]
    if trim["unit"] == "in":
        done["trimSize"] = {"width": trim["width"] * _MM_PER_IN,
                            "height": trim["height"] * _MM_PER_IN, "unit": "mm"}
    return done


def design_salt(inputs: dict) -> str:
    """`cache_salt` of a stage that takes `designspec_path`: the house design and
    the schema defaults. Also when a design is supplied: it is completed from
    both, and its own file is already hashed as an input."""
    return _json.dumps(complete_designspec(None), sort_keys=True)

# ── Literary Novel (5.5x8.5, EB Garamond 12) ───────────────────────────

LITERARY = {
    "schema": "designspec/1",
    "name": "Literary Novel",
    # "chrome-pagedjs": only a CSS/Paged.js emitter exists today. The O1 renderer
    # decision (BUILD_PLAN.md §5.1 P0) has not been run; declaring "typst" here
    # would fail design-compile's engine-implemented check (F4.1).
    "preferredEngine": "chrome-pagedjs",
    "trimSize": {"width": 139.7, "height": 215.9, "unit": "mm"},
    "typography": {
        "bodyFont": {"family": "EB Garamond 12"},
        "headingFont": {"family": "EB Garamond 12"},
        "bodySize": 10.5,
        "leading": DEFAULT_LEADING_PT,
        "scaleRatio": 1.25,
        "measure": 66,
        "bodyAlignment": "justified",
        "paragraphIndent": 1.5,
        "opticalMargins": True,
    },
    "grid": {"type": "single", "baselineIncrement": DEFAULT_LEADING_PT},
    "margins": {"top": 18, "bottom": 20, "inside": 15, "outside": 20},
    "folio": {
        "position": "bottom-center",
        "style": "arabic",
        "suppressOn": ["chapter-opening"],
        "startNumber": 1,
    },
    "runningHeads": {
        "rectoSource": "chapter-title",
        "versoSource": "book-title",
        "style": "centered",
    },
    "chapterOpenings": {
        "startsOn": "recto",
        "dropCap": True,
        "dropCapLines": 3,
        "titleTreatment": "centered",
        "firstParagraphStyle": "no-indent",
    },
    "fonts": [
        {"family": "EB Garamond 12", "style": "regular", "source": "bundled_ofl"},
        {"family": "EB Garamond 12", "style": "italic", "source": "bundled_ofl"},
        {"family": "EB Garamond 12", "style": "bold", "source": "bundled_ofl"},
    ],
    "colors": {"text": "#000000", "paper": "#FFFFFF"},
}

# ── Thriller (6x9, Noto Serif, tighter margins) ───────────

THRILLER = {
    "schema": "designspec/1",
    "name": "Thriller",
    # "chrome-pagedjs": only a CSS/Paged.js emitter exists today. The O1 renderer
    # decision (BUILD_PLAN.md §5.1 P0) has not been run; declaring "typst" here
    # would fail design-compile's engine-implemented check (F4.1).
    "preferredEngine": "chrome-pagedjs",
    "trimSize": {"width": 152.4, "height": 228.6, "unit": "mm"},
    "typography": {
        "bodyFont": {"family": "Noto Serif"},
        "headingFont": {"family": "Source Sans 3"},
        "bodySize": 11.0,
        "leading": DEFAULT_LEADING_PT,
        "scaleRatio": 1.2,
        "measure": 68,
        "bodyAlignment": "justified",
        "paragraphIndent": 1.2,
        "opticalMargins": True,
    },
    "grid": {"type": "single", "baselineIncrement": DEFAULT_LEADING_PT},
    "margins": {"top": 15, "bottom": 18, "inside": 13, "outside": 18},
    "folio": {
        "position": "bottom-outside",
        "style": "arabic",
        "suppressOn": ["chapter-opening"],
    },
    "runningHeads": {
        "rectoSource": "chapter-title",
        "versoSource": "book-title",
        "style": "outer-margin",
    },
    "chapterOpenings": {
        "startsOn": "recto",
        "dropCap": True,
        "dropCapLines": 2,
        "titleTreatment": "recto-only",
        "firstParagraphStyle": "small-caps",
    },
    "fonts": [
        {"family": "Noto Serif", "style": "regular", "source": "bundled_ofl"},
        {"family": "Noto Serif", "style": "bold", "source": "bundled_ofl"},
        {"family": "Source Sans 3", "style": "regular", "source": "bundled_ofl"},
    ],
    "colors": {"text": "#1a1a1a", "paper": "#FFFFFF"},
}

# ── Memoir (5.5x8.5, elegant, chapter ornaments) ────────────────

MEMOIR = {
    "schema": "designspec/1",
    "name": "Memoir",
    # "chrome-pagedjs": only a CSS/Paged.js emitter exists today. The O1 renderer
    # decision (BUILD_PLAN.md §5.1 P0) has not been run; declaring "typst" here
    # would fail design-compile's engine-implemented check (F4.1).
    "preferredEngine": "chrome-pagedjs",
    "trimSize": {"width": 139.7, "height": 215.9, "unit": "mm"},
    "typography": {
        "bodyFont": {"family": "Linux Libertine O"},
        "headingFont": {"family": "Linux Libertine O"},
        "bodySize": 10.0,
        "leading": DEFAULT_LEADING_PT,
        "scaleRatio": 1.3,
        "measure": 62,
        "bodyAlignment": "justified",
        "paragraphIndent": 1.5,
        "opticalMargins": True,
    },
    "grid": {"type": "single", "baselineIncrement": DEFAULT_LEADING_PT},
    "margins": {"top": 20, "bottom": 22, "inside": 16, "outside": 22},
    "folio": {
        "position": "bottom-center",
        "style": "roman-lower",
        "suppressOn": ["chapter-opening"],
    },
    "runningHeads": {
        "rectoSource": "chapter-title",
        "versoSource": "book-title",
        "style": "centered",
        "suppressOn": ["chapter-opening"],
    },
    "chapterOpenings": {
        "startsOn": "recto",
        "dropCap": True,
        "dropCapLines": 3,
        "titleTreatment": "centered",
        "ornament": "fleuron",
        "firstParagraphStyle": "no-indent",
    },
    "ornaments": {
        "dinkus": "❦",
        "chapterOrnament": "❧",
    },
    "fonts": [
        {"family": "Linux Libertine O", "style": "regular", "source": "bundled_ofl"},
        {"family": "Linux Libertine O", "style": "italic", "source": "bundled_ofl"},
    ],
    "colors": {"text": "#000000", "paper": "#FAF8F5"},
}

# ── Academic (6x9, serif body, sans headings, footnotes) ────────

ACADEMIC = {
    "schema": "designspec/1",
    "name": "Academic",
    # "chrome-pagedjs": only a CSS/Paged.js emitter exists today. The O1 renderer
    # decision (BUILD_PLAN.md §5.1 P0) has not been run; declaring "typst" here
    # would fail design-compile's engine-implemented check (F4.1).
    "preferredEngine": "chrome-pagedjs",
    "trimSize": {"width": 152.4, "height": 228.6, "unit": "mm"},
    "typography": {
        "bodyFont": {"family": "Noto Serif"},
        "headingFont": {"family": "Noto Sans"},
        "bodySize": 10.5,
        "leading": DEFAULT_LEADING_PT,
        "scaleRatio": 1.25,
        "measure": 66,
        "bodyAlignment": "justified",
        "paragraphIndent": 0,
        "paragraphSpacing": 0.5,
        "opticalMargins": False,
    },
    "grid": {"type": "single", "baselineIncrement": DEFAULT_LEADING_PT},
    "margins": {"top": 18, "bottom": 22, "inside": 18, "outside": 22},
    "folio": {
        "position": "bottom-center",
        "style": "arabic",
    },
    "runningHeads": {
        "rectoSource": "chapter-title",
        "versoSource": "book-title",
        "style": "centered",
    },
    "chapterOpenings": {
        "startsOn": "recto",
        "dropCap": False,
        "titleTreatment": "centered",
        "firstParagraphStyle": "normal",
    },
    "fonts": [
        {"family": "Noto Serif", "style": "regular", "source": "bundled_ofl"},
        {"family": "Noto Serif", "style": "italic", "source": "bundled_ofl"},
        {"family": "Noto Sans", "style": "regular", "source": "bundled_ofl"},
        {"family": "Noto Sans Mono", "style": "regular", "source": "bundled_ofl"},
    ],
    "colors": {"text": "#000000", "paper": "#FFFFFF"},
}

# ── Poetry (5.5x8.5, generous margins, elegant) ─────────────────

POETRY = {
    "schema": "designspec/1",
    "name": "Poetry",
    # "chrome-pagedjs": only a CSS/Paged.js emitter exists today. The O1 renderer
    # decision (BUILD_PLAN.md §5.1 P0) has not been run; declaring "typst" here
    # would fail design-compile's engine-implemented check (F4.1).
    "preferredEngine": "chrome-pagedjs",
    "trimSize": {"width": 139.7, "height": 215.9, "unit": "mm"},
    "typography": {
        "bodyFont": {"family": "EB Garamond 12"},
        "headingFont": {"family": "EB Garamond 12"},
        "bodySize": 11.0,
        "leading": DEFAULT_LEADING_PT,
        "scaleRatio": 1.2,
        "measure": 55,
        "bodyAlignment": "ragged-right",
        "paragraphIndent": 0,
        "opticalMargins": True,
    },
    "grid": {"type": "single", "baselineIncrement": DEFAULT_LEADING_PT},
    "margins": {"top": 22, "bottom": 25, "inside": 20, "outside": 25},
    "folio": {
        "position": "bottom-center",
        "style": "roman-lower",
        "suppressOn": ["chapter-opening", "title-page"],
    },
    "runningHeads": {
        "rectoSource": "chapter-title",
        "versoSource": "book-title",
        "style": "centered",
    },
    "chapterOpenings": {
        "startsOn": "recto",
        "dropCap": False,
        "titleTreatment": "centered",
        "firstParagraphStyle": "normal",
    },
    "fonts": [
        {"family": "EB Garamond 12", "style": "regular", "source": "bundled_ofl"},
        {"family": "EB Garamond 12", "style": "italic", "source": "bundled_ofl"},
    ],
    "colors": {"text": "#000000", "paper": "#FFFFFF"},
}

# ── Sci-Fi / Fantasy (6x9, bold modern face) ────────────────────

SCIFI = {
    "schema": "designspec/1",
    "name": "Science Fiction",
    # "chrome-pagedjs": only a CSS/Paged.js emitter exists today. The O1 renderer
    # decision (BUILD_PLAN.md §5.1 P0) has not been run; declaring "typst" here
    # would fail design-compile's engine-implemented check (F4.1).
    "preferredEngine": "chrome-pagedjs",
    "trimSize": {"width": 152.4, "height": 228.6, "unit": "mm"},
    "typography": {
        "bodyFont": {"family": "Noto Serif"},
        "headingFont": {"family": "Noto Serif"},
        "bodySize": 10.5,
        "leading": DEFAULT_LEADING_PT,
        "scaleRatio": 1.3,
        "measure": 65,
        "bodyAlignment": "justified",
        "paragraphIndent": 1.5,
        "opticalMargins": True,
    },
    "grid": {"type": "single", "baselineIncrement": DEFAULT_LEADING_PT},
    "margins": {"top": 16, "bottom": 20, "inside": 15, "outside": 20},
    "folio": {
        "position": "bottom-center",
        "style": "arabic",
        "suppressOn": ["chapter-opening"],
    },
    "runningHeads": {
        "rectoSource": "chapter-title",
        "versoSource": "book-title",
        "style": "centered",
    },
    "chapterOpenings": {
        "startsOn": "recto",
        "dropCap": True,
        "dropCapLines": 3,
        "titleTreatment": "centered",
        "firstParagraphStyle": "no-indent",
    },
    "fonts": [
        {"family": "Noto Serif", "style": "regular", "source": "bundled_ofl"},
        {"family": "Noto Serif", "style": "italic", "source": "bundled_ofl"},
        {"family": "Noto Serif", "style": "bold", "source": "bundled_ofl"},
    ],
    "colors": {"text": "#000000", "paper": "#FFFFFF"},
}

# ── Children's / Middle Grade (7x10, large type) ────────────────

CHILDRENS = {
    "schema": "designspec/1",
    "name": "Children's",
    # "chrome-pagedjs": only a CSS/Paged.js emitter exists today. The O1 renderer
    # decision (BUILD_PLAN.md §5.1 P0) has not been run; declaring "typst" here
    # would fail design-compile's engine-implemented check (F4.1).
    "preferredEngine": "chrome-pagedjs",
    "trimSize": {"width": 177.8, "height": 254.0, "unit": "mm"},
    "typography": {
        "bodyFont": {"family": "Noto Serif"},
        "headingFont": {"family": "Source Sans 3"},
        "bodySize": 13.0,
        "leading": DEFAULT_LEADING_PT,
        "scaleRatio": 1.2,
        "measure": 55,
        "bodyAlignment": "ragged-right",
        "paragraphIndent": 0,
        "paragraphSpacing": 0.5,
        "opticalMargins": True,
    },
    "grid": {"type": "single", "baselineIncrement": DEFAULT_LEADING_PT},
    "margins": {"top": 20, "bottom": 22, "inside": 18, "outside": 22},
    "folio": {
        "position": "bottom-center",
        "style": "arabic",
        "suppressOn": ["chapter-opening"],
    },
    "runningHeads": {
        "rectoSource": "chapter-title",
        "versoSource": "book-title",
        "style": "centered",
    },
    "chapterOpenings": {
        "startsOn": "recto",
        "dropCap": True,
        "dropCapLines": 2,
        "titleTreatment": "centered",
        "firstParagraphStyle": "no-indent",
    },
    "fonts": [
        {"family": "Noto Serif", "style": "regular", "source": "bundled_ofl"},
        {"family": "Source Sans 3", "style": "regular", "source": "bundled_ofl"},
        {"family": "Source Sans 3", "style": "bold", "source": "bundled_ofl"},
    ],
    "colors": {"text": "#000000", "paper": "#FFFFFF"},
}

# ── Reference / Nonfiction (7.5x9.25, two-column, compact) ──────

REFERENCE = {
    "schema": "designspec/1",
    "name": "Reference",
    # "chrome-pagedjs": only a CSS/Paged.js emitter exists today. The O1 renderer
    # decision (BUILD_PLAN.md §5.1 P0) has not been run; declaring "typst" here
    # would fail design-compile's engine-implemented check (F4.1).
    "preferredEngine": "chrome-pagedjs",
    "trimSize": {"width": 190.5, "height": 235.0, "unit": "mm"},
    "typography": {
        "bodyFont": {"family": "Noto Serif"},
        "headingFont": {"family": "Noto Sans"},
        "bodySize": 9.5,
        "leading": DEFAULT_LEADING_PT,
        "scaleRatio": 1.2,
        "measure": 72,
        "bodyAlignment": "justified",
        "paragraphIndent": 0,
        "paragraphSpacing": 0.3,
        "opticalMargins": False,
    },
    "grid": {"type": "double", "baselineIncrement": DEFAULT_LEADING_PT},
    "margins": {"top": 15, "bottom": 18, "inside": 14, "outside": 16, "gutter": 8},
    "folio": {
        "position": "top-outside",
        "style": "arabic",
    },
    "runningHeads": {
        "rectoSource": "chapter-title",
        "versoSource": "book-title",
        "style": "centered",
    },
    "chapterOpenings": {
        "startsOn": "recto",
        "dropCap": False,
        "titleTreatment": "centered",
        "firstParagraphStyle": "normal",
    },
    "fonts": [
        {"family": "Noto Serif", "style": "regular", "source": "bundled_ofl"},
        {"family": "Noto Sans", "style": "regular", "source": "bundled_ofl"},
        {"family": "Noto Sans", "style": "bold", "source": "bundled_ofl"},
        {"family": "Noto Sans Mono", "style": "regular", "source": "bundled_ofl"},
    ],
    "colors": {"text": "#000000", "paper": "#FFFFFF"},
}

# ── Registry ─────────────────────────────────────────────────────

# ── Greek trade sizes ───────────────────────────────────────────
#
# Written as a factory rather than four more literal dicts: these differ only in
# trim and margins, and the eight presets above already show what four more
# copies of the same forty lines would cost the next person to change a default.
#
# Leading is 14.173pt on all four -- 5.00mm exactly (14.173 / 72 * 25.4). Greek
# houses set the baseline grid in whole millimetres, so the grid's
# baselineIncrement matches it and every line sits on a 5mm rule.
#
# Pair each with the same-named profile in profiles/greek/standard-sizes.yaml.
# The profile is what `design-compile` and `finish` actually read for page
# geometry and bleed; `trimSize` here must agree with it, and is kept so the
# preset stands on its own when listed.

GREEK_LEADING_PT = DEFAULT_LEADING_PT   # kept as a name; same 5.00 mm value

# Greek presets are set in GFS Didot: full polytonic coverage, OFL, and in the
# worker image. Minion Pro and PN Katsoulidis are the licensed alternatives
# (see fontvault); a DesignSpec may name either where the fonts are installed.


def _greek_preset(name: str, width: float, height: float, margins: dict) -> dict:
    return {
        "schema": "designspec/1",
        "name": name,
        "preferredEngine": "chrome-pagedjs",
        "trimSize": {"width": width, "height": height, "unit": "mm"},
        "typography": {
            "bodyFont": {"family": "GFS Didot"},
            "headingFont": {"family": "GFS Didot"},
            "bodySize": 10.5,
            "leading": GREEK_LEADING_PT,
            "scaleRatio": 1.25,
            "measure": 66,
            "bodyAlignment": "justified",
            "paragraphIndent": 1.5,
            "opticalMargins": True,
        },
        "grid": {"type": "single", "baselineIncrement": GREEK_LEADING_PT},
        "margins": margins,
        "folio": {
            "position": "bottom-center",
            "style": "arabic",
            "suppressOn": ["chapter-opening"],
            "startNumber": 1,
        },
        "runningHeads": {
            "rectoSource": "chapter-title",
            "versoSource": "book-title",
            "style": "centered",
        },
        "chapterOpenings": {
            "startsOn": "recto",
            "dropCap": False,
            "dropCapLines": 3,
            "titleTreatment": "centered",
            "firstParagraphStyle": "no-indent",
        },
        "fonts": [
            {"family": "GFS Didot", "style": "regular", "source": "bundled_ofl"},
            {"family": "GFS Didot", "style": "italic", "source": "bundled_ofl"},
            {"family": "GFS Didot", "style": "bold", "source": "bundled_ofl"},
        ],
        "colors": {"text": "#000000", "paper": "#FFFFFF"},
    }


GREEK_17X24 = _greek_preset(
    "Greek 17x24", 170.0, 240.0,
    {"top": 20, "bottom": 22, "inside": 18, "outside": 22},
)
GREEK_14X21 = _greek_preset(
    "Greek 14x21", 140.0, 210.0,
    {"top": 18, "bottom": 20, "inside": 15, "outside": 20},
)
GREEK_12X17 = _greek_preset(
    "Greek 12x17", 120.0, 170.0,
    {"top": 15, "bottom": 17, "inside": 13, "outside": 16},
)
GREEK_21X29 = _greek_preset(
    "Greek 21x29", 210.0, 290.0,
    {"top": 22, "bottom": 25, "inside": 20, "outside": 25},
)


TEMPLATES = {
    "literary": LITERARY,
    "greek-17x24": GREEK_17X24,
    "greek-14x21": GREEK_14X21,
    "greek-12x17": GREEK_12X17,
    "greek-21x29": GREEK_21X29,
    "thriller": THRILLER,
    "memoir": MEMOIR,
    "academic": ACADEMIC,
    "poetry": POETRY,
    "scifi": SCIFI,
    "childrens": CHILDRENS,
    "reference": REFERENCE,
}


def get_template(name: str) -> dict | None:
    """Get a template by name."""
    return TEMPLATES.get(name)


def list_templates() -> list[dict]:
    """List all available templates with metadata."""
    return [
        {
            "id": tid,
            "name": t["name"],
            "trimSize": t["trimSize"],
            "bodyFont": t["typography"]["bodyFont"]["family"],
            "preferredEngine": t["preferredEngine"],
        }
        for tid, t in TEMPLATES.items()
    ]
