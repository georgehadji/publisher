"""
ONIX 3.0 Metadata Writer — AST -> ONIX XML.

From BUILD_PLAN.md §3.15:
Produces ONIX 3.0 metadata for distribution to vendors, retailers, and libraries.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree as ET


def _reproducible_utc(explicit: str | None = None) -> datetime:
    """Timestamp for embedding in a delivered artifact — never the wall clock."""
    if explicit:
        return datetime.fromisoformat(explicit.replace("Z", "+00:00"))
    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    return datetime.fromtimestamp(int(epoch) if epoch else 0, tz=timezone.utc)

# ONIX LanguageCode (List 74) is ISO 639-2/B; a book declares ISO 639-1 or 639-3.
_ISO_639_1 = dict(pair.split(":") for pair in """
aa:aar ab:abk ae:ave af:afr ak:aka am:amh an:arg ar:ara as:asm av:ava ay:aym az:aze
ba:bak be:bel bg:bul bi:bis bm:bam bn:ben bo:bod br:bre bs:bos ca:cat ce:che ch:cha
co:cos cr:cre cs:ces cu:chu cv:chv cy:cym da:dan de:deu dv:div dz:dzo ee:ewe el:ell
en:eng eo:epo es:spa et:est eu:eus fa:fas ff:ful fi:fin fj:fij fo:fao fr:fra fy:fry
ga:gle gd:gla gl:glg gn:grn gu:guj gv:glv ha:hau he:heb hi:hin ho:hmo hr:hrv ht:hat
hu:hun hy:hye hz:her ia:ina id:ind ie:ile ig:ibo ii:iii ik:ipk io:ido is:isl it:ita
iu:iku ja:jpn jv:jav ka:kat kg:kon ki:kik kj:kua kk:kaz kl:kal km:khm kn:kan ko:kor
kr:kau ks:kas ku:kur kv:kom kw:cor ky:kir la:lat lb:ltz lg:lug li:lim ln:lin lo:lao
lt:lit lu:lub lv:lav mg:mlg mh:mah mi:mri mk:mkd ml:mal mn:mon mr:mar ms:msa mt:mlt
my:mya na:nau nb:nob nd:nde ne:nep ng:ndo nl:nld nn:nno no:nor nr:nbl nv:nav ny:nya
oc:oci oj:oji om:orm or:ori os:oss pa:pan pi:pli pl:pol ps:pus pt:por qu:que rm:roh
rn:run ro:ron ru:rus rw:kin sa:san sc:srd sd:snd se:sme sg:sag si:sin sk:slk sl:slv
sm:smo sn:sna so:som sq:sqi sr:srp ss:ssw st:sot su:sun sv:swe sw:swa ta:tam te:tel
tg:tgk th:tha ti:tir tk:tuk tl:tgl tn:tsn to:ton tr:tur ts:tso tt:tat tw:twi ty:tah
ug:uig uk:ukr ur:urd uz:uzb ve:ven vi:vie vo:vol wa:wln wo:wol xh:xho yi:yid yo:yor
za:zha zh:zho zu:zul
""".split())
# The twenty languages whose 639-2/B code is not the 639-3 one.
_BIBLIOGRAPHIC = dict(pair.split(":") for pair in """
bod:tib ces:cze cym:wel deu:ger ell:gre eus:baq fas:per fra:fre hye:arm isl:ice
kat:geo mkd:mac mri:mao msa:may mya:bur nld:dut ron:rum slk:slo sqi:alb zho:chi
""".split())


def _onix_language(tag: str | None) -> str | None:
    code = (tag or "").partition("-")[0]
    code = code if len(code) == 3 else _ISO_639_1.get(code)
    return _BIBLIOGRAPHIC.get(code, code)


class ONIXWriter:
    """Generates ONIX 3.0 metadata from a Book AST."""
    
    def __init__(self, ast: dict, sent_at: str | None = None):
        self.ast = ast
        self.metadata = ast.get("metadata", {})
        # See module note: reproducible, not wall-clock.
        self._sent_at = _reproducible_utc(sent_at)
    
    def write(self, output_path: str | Path) -> Path:
        """Generate an ONIX 3.0 XML file."""
        output_path = Path(output_path)
        if output_path.suffix:
            output_path = output_path.with_name(output_path.stem + ".onix.xml")
        else:
            output_path = output_path.with_suffix(".onix.xml")
        
        root = ET.Element("ONIXMessage", {
            "release": "3.0",
            "xmlns": "http://ns.editeur.org/onix/3.0/reference",
        })
        
        header = ET.SubElement(root, "Header")
        ET.SubElement(header, "Sender").text = "Publisher"
        ET.SubElement(header, "SentDateTime").text = self._sent_at.isoformat()
        
        product = ET.SubElement(root, "Product")
        ET.SubElement(product, "RecordReference").text = self.metadata.get("isbn", "unknown")
        ET.SubElement(product, "NotificationType").text = "03"  # notification confirmed on publication
        
        # Descriptive detail
        desc = ET.SubElement(product, "DescriptiveDetail")
        ET.SubElement(desc, "ProductComposition").text = "00"  # single item
        ET.SubElement(desc, "ProductForm").text = "BB"  # paperback
        
        # Title
        title_detail = ET.SubElement(desc, "TitleDetail")
        ET.SubElement(title_detail, "TitleType").text = "01"  # distinctive title
        title_element = ET.SubElement(title_detail, "TitleElement")
        ET.SubElement(title_element, "TitleElementLevel").text = "01"  # product
        ET.SubElement(title_element, "TitleText").text = self.metadata.get("title", "Untitled")
        
        # Contributors
        for contributor in self.metadata.get("contributors", []):
            c = ET.SubElement(desc, "Contributor")
            ET.SubElement(c, "SequenceNumber").text = "1"
            role_map = {"author": "A01", "editor": "B01", "translator": "B06", "illustrator": "A12"}
            ET.SubElement(c, "ContributorRole").text = role_map.get(contributor.get("role", ""), "A01")
            person = ET.SubElement(c, "PersonName")
            person.text = contributor.get("displayName", "")
        
        # Language
        if lang := _onix_language(self.metadata.get("language")):
            lang_el = ET.SubElement(desc, "Language")
            ET.SubElement(lang_el, "LanguageRole").text = "01"  # language of text
            ET.SubElement(lang_el, "LanguageCode").text = lang
        
        # Extent (page count)
        extent = ET.SubElement(product, "Extent")
        ET.SubElement(extent, "ExtentType").text = "00"  # main content
        ET.SubElement(extent, "ExtentValue").text = str(self._page_count())
        ET.SubElement(extent, "ExtentUnit").text = "03"  # pages
        
        # Publisher
        pub = ET.SubElement(product, "PublishingDetail")
        ET.SubElement(pub, "Publisher").text = "Publisher"
        ET.SubElement(pub, "PublishingStatus").text = "04"  # active
        
        # Product identifiers
        isbn = self.metadata.get("isbn", "")
        if isbn:
            pid = ET.SubElement(product, "ProductIdentifier")
            ET.SubElement(pid, "ProductIDType").text = "03"  # GTIN-13
            ET.SubElement(pid, "IDValue").text = isbn
        
        xml = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        output_path.write_bytes(xml)
        
        return output_path
    
    def _page_count(self) -> int:
        body = self.ast.get("body", [])
        total = sum(len(ch.get("content", [])) for ch in body)
        return max(total // 20, 1)  # rough estimate


def generate_onix(ast_path: str | Path, output_path: str | Path) -> Path:
    """Convenience: load AST JSON and generate ONIX."""
    import json
    ast = json.loads(Path(ast_path).read_bytes())
    writer = ONIXWriter(ast)
    return writer.write(output_path)
