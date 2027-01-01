"""A book's language: declared, else Greek if its text is, else Word's (DH30)."""

from __future__ import annotations

from pathlib import Path

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from publisher_ingest.docx_to_ast import docx_to_ast
from publisher_ingest.language import book_language, word_language

CORPUS = Path(__file__).resolve().parents[3] / "corpus" / "word"
ENGLISH = "It was a bright cold day in April, and the clocks were striking."
GREEK = "Ήταν μια φωτεινή και κρύα μέρα του Απρίλη."


@pytest.mark.parametrize("declared, text, word, expected", [
    ("fr-FR", GREEK, "en-US", "fr-FR"),
    (None, GREEK + " (London)", "en-US", "el-GR"),
    (None, "Ἐν ἀρχῇ ἦν ὁ λόγος", None, "el-GR"),
    (None, ENGLISH + " λόγος", "en-GB", "en-GB"),
    (None, ENGLISH, None, None),
    (None, "", None, None),
])
def test_the_first_rule_that_knows_decides(declared, text, word, expected):
    assert book_language(declared, text, word) == expected


def _set_lang(element, tag: str) -> None:
    properties = element.get_or_add_rPr()
    for old in properties.findall(qn("w:lang")):
        properties.remove(old)
    lang = OxmlElement("w:lang")
    lang.set(qn("w:val"), tag)
    properties.append(lang)


def _document(tmp_path, default: str | None, *paragraphs) -> Path:
    """`paragraphs`: (text, the run's language or None, the paragraph's style or None)."""
    document = Document()
    lang = document.styles.element.find(f"{qn('w:docDefaults')}/{qn('w:rPrDefault')}/{qn('w:rPr')}/{qn('w:lang')}")
    if default:
        lang.set(qn("w:val"), default)
    else:
        lang.getparent().remove(lang)
    _set_lang(document.styles["Quote"].element, "de-DE")
    document.add_heading("Chapter 1", 1)
    for text, tag, style in paragraphs:
        run = document.add_paragraph(style=style).add_run(text)
        if tag:
            _set_lang(run._r, tag)
    path = tmp_path / "book.docx"
    document.save(path)
    return path


@pytest.mark.parametrize("default, paragraphs, expected", [
    ("en-GB", [(ENGLISH, None, None)], "en-GB"),
    ("en-US", [(ENGLISH, "fr-FR", None), ("Short.", None, None)], "fr-FR"),
    ("en-US", [(ENGLISH, None, "Quote")], "de-DE"),
    ("en-US", [(ENGLISH, None, "Intense Quote"), ("Short.", "fr-FR", None)], "en-US"),
    (None, [(ENGLISH, None, None), ("Court.", "fr-FR", None)], None),
    ("x-none", [(ENGLISH, None, None)], None),
    ("sr-Latn-RS", [(ENGLISH, None, None)], "sr-RS"),
    ("es-419", [(ENGLISH, None, None)], "es"),
])
def test_word_s_language_is_the_one_on_most_text(tmp_path, default, paragraphs, expected):
    assert word_language(_document(tmp_path, default, *paragraphs)) == expected


def test_a_style_inherits_its_language(tmp_path):
    path = _document(tmp_path, "en-US", (ENGLISH, None, "Quote"))
    document = Document(path)
    derived = document.styles.add_style("Letter", 1)
    derived.base_style = document.styles["Quote"]
    document.paragraphs[-1].style = derived
    document.save(path)
    assert word_language(path) == "de-DE"


def test_an_english_book_is_not_declared_greek(tmp_path):
    ast = docx_to_ast(_document(tmp_path, "en-US", (ENGLISH, None, None)), author="A. Author")
    assert ast["metadata"]["language"] == "en-US"
    assert ast["metadata"]["contributors"] == [{"role": "author", "displayName": "A. Author"}]


def test_a_book_of_unknown_language_and_author_claims_neither(tmp_path):
    metadata = docx_to_ast(_document(tmp_path, None, (ENGLISH, None, None)))["metadata"]
    assert set(metadata) == {"title"}


def test_a_greek_thesis_word_calls_english_stays_greek():
    path = CORPUS / "word-thesis.docx"
    assert word_language(path) == "en-US"
    assert docx_to_ast(path, store_media=lambda b, t, n: "0" * 64)["metadata"]["language"] == "el-GR"
