"""
Author `word-ole-equation.docx`: a manuscript whose equation is a legacy OLE
object (ProgID Equation.3), the form Word 2003 and MathType write.

NOT made by Word, unlike its neighbours: python-docx writes the package and the
object's bytes are the Equation Native stream LibreOffice wrote for E = 1/2 m v^2
(MTEF v3, with its CompObj and Ole streams), wrapped in a CFB written here.
Pure Python, so it can be re-run anywhere:

    python corpus/word/make_ole_equation.py

`publisher_ingest.ole_math` converts such objects through LibreOffice; a real
MathType file should be added beside this one when one is to hand.
"""

from __future__ import annotations

import struct
import uuid
import zlib
from pathlib import Path

import docx
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from lxml import etree

HERE = Path(__file__).resolve().parent
CLSID = uuid.UUID("0002CE02-0000-0000-C000-000000000046").bytes_le
STREAMS = {
    '\x01CompObj': bytes.fromhex(
        '0100feff030a0000ffffffff02ce020000000000c000000000000046170000004d6963726f736f6674204571756174696f6e20332e30000c0000004453204571756174696f6e000b0000004571756174696f6e2e3300f439b271000000000000000000000000'),
    '\x01Ole': bytes.fromhex(
        '0100000200000000000000000000000000000000'),
    'Equation Native': bytes.fromhex(
        '1c0000000200c6c13d0000000000000090f61400b4eb14000000000003010103000a010a010283450002833d00030e00000a0102813100000a0102813200000002836d0002837600030f00000b11010281320000000a000000'),
}


def cfb(streams, root_clsid):
    """A CFB v3 holding small streams (< 4096 bytes) in its mini stream."""
    names = list(streams)                      # root children, sorted by (len, name) for the tree
    mini = b""; minifat = []; starts = {}
    for n in names:
        d = streams[n]; k = max(1, -(-len(d)//64)); starts[n] = len(minifat)
        for i in range(k): minifat.append(len(minifat)+1 if i < k-1 else 0xFFFFFFFE)
        mini += d.ljust(k*64, b"\0")
    ministream = mini.ljust(512, b"\0")
    END, FREE, FATSECT = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD
    fat = [FATSECT, END, END, END] + [FREE]*124
    mf = (minifat + [FREE]*128)[:128]
    def ent(name, typ, left, right, child, start, size, clsid=b"\0"*16):
        nm = name.encode("utf-16-le") + b"\0\0"
        return (nm.ljust(64, b"\0") + struct.pack("<HBB", len(nm), typ, 1) +
                struct.pack("<III", left, right, child) + clsid + struct.pack("<IQQ", 0, 0, 0)[:4] + b"\0"*16 +
                struct.pack("<IQ", start, size))
    order = sorted(names, key=lambda n: (len(n), n))
    mid = order[len(order)//2]; i = order.index(mid)
    ids = {n: j+1 for j, n in enumerate(order)}
    left = {mid: ids[order[0]] if i > 0 else 0xFFFFFFFF}
    right = {mid: ids[order[-1]] if len(order)-1 > i else 0xFFFFFFFF}
    d = ent("Root Entry", 5, FREE, FREE, ids[mid], 3, len(minifat)*64, root_clsid)
    for n in order:
        d += ent(n, 2, left.get(n, FREE), right.get(n, FREE), FREE, starts[n], len(streams[n]))
    d = d.ljust(512, b"\0")
    hdr = (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0"*16 + struct.pack("<HHHHH", 0x3E, 3, 0xFFFE, 9, 6) + b"\0"*6 +
           struct.pack("<IIIIIIIII", 0, 1, 1, 0, 4096, 2, 1, END, 0) + struct.pack("<I", 0) + struct.pack("<I", FREE)*108)
    return hdr + struct.pack("<128I", *fat) + d + struct.pack("<128I", *mf) + ministream


def png():
    def ch(t, d): return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + ch(b"IDAT", zlib.compress(b"\0\xff\xff\xff")) + ch(b"IEND", b"")


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def build(path, before="The energy is ", after=" here."):
    d = docx.Document(); pkg = d.part.package
    ole = Part(PackURI("/word/embeddings/oleObject1.bin"), "application/vnd.openxmlformats-officedocument.oleObject", cfb(STREAMS, CLSID), pkg)
    img = Part(PackURI("/word/media/image1.png"), "image/png", png(), pkg)
    r_ole = d.part.relate_to(ole, "http://schemas.openxmlformats.org/officeDocument/2006/relationships/oleObject")
    r_img = d.part.relate_to(img, "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image")
    xml = f'''<w:p xmlns:w="{W}" xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><w:r><w:t xml:space="preserve">{before}</w:t></w:r><w:r><w:object w:dxaOrig="1200" w:dyaOrig="620"><v:shape id="_x0000_i1025" type="#_x0000_t75" style="width:60pt;height:31pt"><v:imagedata r:id="{r_img}" o:title=""/></v:shape><o:OLEObject Type="Embed" ProgID="Equation.3" ShapeID="_x0000_i1025" DrawAspect="Content" ObjectID="_1" r:id="{r_ole}"/></w:object></w:r><w:r><w:t xml:space="preserve">{after}</w:t></w:r></w:p>'''
    body = d.element.body; body.insert(len(body)-1, etree.fromstring(xml)); d.save(path)


if __name__ == "__main__":
    build(HERE / "word-ole-equation.docx")
    print("wrote", HERE / "word-ole-equation.docx")
