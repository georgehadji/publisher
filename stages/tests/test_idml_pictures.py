"""The pictures travel inside the InDesign file (DH35).

The story linked to `media/<hash>`, a path only the build machine ever had, so
the designer got empty frames -- and with two pictures pandoc's repeated Self
ids failed the build.
"""

import base64
import hashlib
import io
import json
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

import pytest
from PIL import Image

from publisher_idml import IDMLValidationError, IDMLWriter, Picture, validate_idml
from profiles import resolve_profile
from publisher_stages import StageCtx, StageError
from stages.rendering import design_plan
from templates import complete_designspec

needs_pandoc = pytest.mark.skipif(not shutil.which("pandoc"), reason="pandoc is not installed")


def _image(size, colour, fmt="PNG") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, colour).save(out, format=fmt)
    return out.getvalue()


def _build(tmp_path: Path, *images: tuple[bytes, str], in_cas: bool = True) -> Path:
    from stages.idml_stage import idml

    cas, content = tmp_path / "cas", [{"type": "paragraph", "content": [{"type": "text", "text": "Words."}]}]
    for n, (data, media_type) in enumerate(images, 1):
        digest = hashlib.sha256(data).hexdigest()
        if in_cas:
            blob = cas / digest[:2] / digest[2:4] / digest
            blob.parent.mkdir(parents=True, exist_ok=True)
            blob.write_bytes(data)
        content.append({"type": "figure", "attrs": {
            "mediaRef": {"hash": digest, "mediaType": media_type}, "caption": f"Figure {n}", "altText": "A box"}})
    doc = {"schema": "doc-effective/1", "metadata": {"title": "T", "language": "en"}, "frontMatter": [],
           "backMatter": [], "body": [{"type": "chapter", "attrs": {"id": "ch1", "number": 1, "title": "One"},
                                       "content": content}]}
    (tmp_path / "doc.json").write_text(json.dumps(doc), encoding="utf-8")
    ctx = StageCtx(build_id="test-idml", deterministic_seed="test-idml", deadline=datetime.now(timezone.utc),
                   memory_budget_mb=256, work_dir=str(tmp_path), cas_root=str(cas))
    digest = idml(ctx, doc_path=str(tmp_path / "doc.json")).artifacts[0].hash
    return cas / digest[:2] / digest[2:4] / digest


def _story(package: Path) -> ElementTree.Element:
    with zipfile.ZipFile(package) as zf:
        return ElementTree.fromstring(zf.read("Stories/Story_ustory.xml"))


def _frame(rectangle: ElementTree.Element) -> tuple[float, float]:
    xs, ys = zip(*(map(float, p.get("Anchor").split()) for p in rectangle.iter("PathPointType")))
    return max(xs) - min(xs), max(ys) - min(ys)


@needs_pandoc
def test_every_picture_is_inside_the_package_byte_for_byte(tmp_path):
    images = [(_image((200, 100), "red"), "image/png"), (_image((60, 90), "blue", "JPEG"), "image/jpeg"),
              (_image((60, 90), "blue", "TIFF"), "image/tiff")]
    story = _story(_build(tmp_path, *images))

    assert [base64.b64decode(i.findtext("Properties/Contents")) for i in story.iter("Image")] == [
        data for data, _ in images]
    assert [l.get("LinkResourceFormat") for l in story.iter("Link")] == [
        "$ID/Portable Network Graphics (PNG)", "$ID/JPEG", "$ID/TIFF"]
    assert {l.get("StoredState") for l in story.iter("Link")} == {"Embedded"}


@needs_pandoc
def test_the_same_picture_twice_is_two_pictures(tmp_path):
    image = (_image((20, 10), "red"), "image/png")
    assert len(list(_story(_build(tmp_path, image, image)).iter("Image"))) == 2


@needs_pandoc
def test_a_picture_has_its_printed_size_and_fits_the_page(tmp_path):
    """The transform maps the picture's pixels onto exactly its frame."""
    plan = design_plan(complete_designspec(None), resolve_profile())
    width = (plan["trim_mm"][0] - plan["margins_mm"]["inside"] - plan["margins_mm"]["outside"]) * 72 / 25.4
    story = _story(_build(tmp_path, (_image((200, 100), "red"), "image/png"),
                          (_image((3000, 1000), "red"), "image/png"), (_image((100, 4000), "red"), "image/png")))
    small, wide, tall = story.iter("Rectangle")

    assert _frame(small) == pytest.approx((150, 75), abs=0.01)
    assert _frame(wide) == pytest.approx((width, width / 3), abs=0.01)
    assert _frame(tall)[1] <= plan["trim_mm"][1] * 72 / 25.4 * 0.85 + 0.01
    for rectangle in (small, wide, tall):
        bounds = rectangle.find("Image/Properties/GraphicBounds")
        scale, _, _, scale_y, x, y = map(float, rectangle.find("Image").get("ItemTransform").split())
        frame = _frame(rectangle)
        assert (scale * int(bounds.get("Right")), scale_y * int(bounds.get("Bottom"))) == pytest.approx(frame, abs=0.01)
        assert (-2 * x, -2 * y) == pytest.approx(frame, abs=0.01)


@needs_pandoc
def test_a_pictures_line_is_as_tall_as_the_picture(tmp_path):
    package = _build(tmp_path, (_image((20, 10), "red"), "image/png"))
    styles = {r.get("AppliedParagraphStyle") for r in _story(package).iter("ParagraphStyleRange")
              if r.find(".//Rectangle") is not None}
    assert styles == {"ParagraphStyle/Figure"}
    with zipfile.ZipFile(package) as zf:
        defined = {s.get("Self"): s.find("Properties/Leading") for s in
                   ElementTree.fromstring(zf.read("Resources/Styles.xml")).iter("ParagraphStyle")}
    assert (defined["ParagraphStyle/Figure"].get("type"), defined["ParagraphStyle/Figure"].text) == (
        "enumeration", "Auto")
    assert defined["ParagraphStyle/Paragraph"].get("type") == "unit"


@needs_pandoc
def test_a_picture_the_file_cannot_hold_is_refused(tmp_path):
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9"/>'
    with pytest.raises(StageError) as refused:
        _build(tmp_path, (svg, "image/svg+xml"))
    assert "image/svg+xml" in refused.value.message and "re-save it as PNG" in refused.value.message


@needs_pandoc
def test_a_picture_missing_from_cas_fails_the_stage(tmp_path):
    with pytest.raises(FileNotFoundError, match="not in CAS"):
        _build(tmp_path, (_image((20, 10), "red"), "image/png"), in_cas=False)


def _package(tmp_path, pictures):
    story = ('<ParagraphStyleRange AppliedParagraphStyle="ParagraphStyle/Figure"><CharacterStyleRange '
             'AppliedCharacterStyle="$ID/NormalCharacterStyle"><Rectangle Self="uec" StrokeWeight="0">'
             '<Image Self="ue6"><Link Self="ueb" LinkResourceURI="file:media/a.png" /></Image></Rectangle>'
             "</CharacterStyleRange></ParagraphStyleRange>")
    return IDMLWriter(story, title="T", plan=design_plan(complete_designspec(None), resolve_profile()),
                      pictures=pictures).write(tmp_path / "book.idml")


def test_a_package_that_only_links_to_a_picture_is_invalid(tmp_path):
    with pytest.raises(IDMLValidationError, match="media/a.png is not embedded"):
        validate_idml(_package(tmp_path, {}))


@pytest.mark.external
def test_scribus_opens_a_package_with_a_picture(tmp_path):
    from publisher_idml.scribus_check import find_scribus, scribus_opens

    if find_scribus() is None:
        pytest.skip("Scribus is not installed (set PUBLISHER_SCRIBUS_BIN to point at it)")
    package = _package(tmp_path, {"media/a.png": Picture(_image((200, 100), "red"), "image/png", 200, 100)})
    validate_idml(package)
    assert scribus_opens(package).opened
