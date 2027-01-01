"""
Ingest stage -- real manuscript acquisition (docs/ARCHITECTURE_UPLIFT_PLAN.md U2).

`acquire` loads a fixture ast/1 JSON straight into the CAS -- the tracer-bullet
path for a machine with no real manuscript storage. This stage is the production
alternative: it takes the DOCX bytes the API's upload route stored in CAS and
converts them to the same `raw-source/1` (an ast/1 JSON document) via
services/ingest's `docx_to_ast`.

Both stages declare `implements="ingest"` -- they are alternative
implementations of one logical step. Exactly one is selected per process:
`stages/__init__.py` defaults to this stage (a build must render what the
tenant submitted, never a fixture); the local dev harness (tracer_bullet.py)
explicitly selects `acquire` so it can keep running off the synthetic corpus.

The DAG derives the new `ingest -> extract` edge automatically: `extract`
consumes `raw-source/1`, which this stage produces. No executor change was
needed -- that is the registry design (derived DAG) paying off.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

from publisher_ingest.docx_to_ast import IngestError, docx_to_ast, drawings_dropped
from publisher_ingest.ole_math import UnsupportedOle, mathml_from_odt, strip_math_copy
from publisher_stages import (
    stage, StageCtx, StageResult, StageError, ErrorKind, Diagnostic,
    ArtifactRef as StageArtifactRef,
)
from publisher_cas import ContentAddressedStore, CasConfig, MediaType
from publisher_sandbox import SandboxConfig, ThreatMonitor

# U5/S9 -- zip-bomb caps. A DOCX is a ZIP archive; a hostile file can declare
# huge uncompressed sizes or a huge entry count while being small on the wire
# (the API already caps the uploaded BYTES). python-docx then decompresses on
# parse -- cap what it is allowed to decompress here, where the bytes are about
# to be trusted. Inspecting the central directory (infolist) reads no entry
# data, so the check is cheap.
MAX_DOCX_ENTRIES = int(os.environ.get("PUBLISHER_MAX_DOCX_ENTRIES", "4096"))
MAX_DOCX_DECOMPRESSED = int(os.environ.get("PUBLISHER_MAX_DOCX_DECOMPRESSED_BYTES", str(256 * 1024 * 1024)))
# E3.4 audit: entry count and total uncompressed size were bounded, but an
# individual entry's NAME was not -- a single absurdly long central-directory
# filename can bypass a count-based cap. Real OOXML part names are always
# short ("word/document.xml", "word/media/image12.png").
MAX_DOCX_ENTRY_NAME_CHARS = int(os.environ.get("PUBLISHER_MAX_DOCX_ENTRY_NAME_CHARS", "512"))


# Legacy binary Word (.doc) is an OLE2 compound file, not a ZIP. python-docx
# cannot read it and no pure-Python library can; LibreOffice headless is the
# converter of record (docs/ARCHITECTURE.md §1.2 stage 3, `legacy-convert`).
# Done inline rather than as its own stage on purpose: a separate stage
# producing raw-docx/1 would become a mandatory DAG edge for every build,
# including the 95% that upload a real .docx.
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
SOFFICE_TIMEOUT_S = int(os.environ.get("PUBLISHER_SOFFICE_TIMEOUT_S", "180"))


def _is_legacy_doc(source: Path) -> bool:
    with source.open("rb") as fh:
        return fh.read(8) == _OLE2_MAGIC


def _soffice(source: Path, fmt: str, work_dir: Path, what: str) -> Path:
    """Run LibreOffice headless on `source`, converting it to `fmt`, and return
    the converted file. `what` names the job in an error message."""
    soffice = (os.environ.get("PUBLISHER_SOFFICE_BIN")
               or shutil.which("soffice") or shutil.which("libreoffice"))
    if not soffice:
        raise StageError(
            kind=ErrorKind.INFRA,
            message=f"{what} needs LibreOffice ('soffice'), which is not installed. Install it "
                    "on the worker, or upload the manuscript without it.",
        )

    out_dir = work_dir / f"soffice-{fmt}"
    out_dir.mkdir(parents=True, exist_ok=True)
    # LibreOffice needs a WRITABLE user profile; the worker's rootfs is
    # read-only, so point it at the build's scratch dir instead of $HOME.
    user_profile = (work_dir / "lo-profile")
    user_profile.mkdir(parents=True, exist_ok=True)

    try:
        proc = subprocess.run(
            [soffice, "--headless", "--norestore", "--nolockcheck",
             f"-env:UserInstallation={user_profile.as_uri()}",
             "--convert-to", fmt, "--outdir", str(out_dir), str(source)],
            capture_output=True, timeout=SOFFICE_TIMEOUT_S,
        )
    except OSError as e:
        raise StageError(kind=ErrorKind.INFRA,
                         message=f"LibreOffice could not be run: {e}") from e
    except subprocess.TimeoutExpired as e:
        raise StageError(
            kind=ErrorKind.INFRA,
            message=f"LibreOffice ({what}) timed out after {SOFFICE_TIMEOUT_S}s",
        ) from e

    converted = sorted(out_dir.glob(f"{source.stem}.{fmt}"))
    if proc.returncode != 0 or not converted:
        tail = (proc.stderr or b"").decode("utf-8", "replace").strip()[-1000:]
        raise StageError(
            kind=ErrorKind.BAD_INPUT,
            message=f"LibreOffice could not convert the upload ({what}; exit "
                    f"{proc.returncode}): {tail or 'no output produced'}",
        )
    return converted[0]


def _convert_legacy_doc(source: Path, work_dir: Path) -> Path:
    """Convert a legacy `.doc` to `.docx` with LibreOffice headless.

    The conversion is not lossless in the way the rest of the pipeline is: it
    is the point where a 1997 binary format becomes something the AST gate can
    reason about. Everything downstream -- including ast-assemble's text
    integrity check -- then runs against the CONVERTED document, so a
    conversion that dropped text still fails the build; it just fails at the
    gate rather than here.
    """
    converted = _soffice(source, "docx", work_dir, "a legacy binary .doc")
    print(f"  [ingest] legacy .doc -> {converted.name} via LibreOffice")
    return converted


def _ole_equations(source: Path, work_dir: Path) -> list[str] | None:
    """The MathML of a manuscript's Equation Editor / MathType equations, which
    Word stores as OLE objects (a picture and bytes only MathType reads).
    LibreOffice reads those bytes; see `publisher_ingest.ole_math`. None when
    the manuscript holds none, so a book without them never starts LibreOffice."""
    copy = work_dir / f"{source.stem}-ole.docx"
    try:
        count = strip_math_copy(source, copy)
        if not count:
            return None
        found = mathml_from_odt(_soffice(copy, "odt", work_dir, "OLE equations"))
    except UnsupportedOle as e:
        raise StageError(kind=ErrorKind.BAD_INPUT, message=f"an OLE equation could not be converted: {e}") from e
    if len(found) != count:
        raise StageError(kind=ErrorKind.BAD_INPUT,
                         message=f"the manuscript holds {count} OLE equations; LibreOffice found {len(found)}")
    print(f"  [ingest] {count} OLE equation(s) -> MathML via LibreOffice")
    return found


def _check_zip_limits(source: Path) -> None:
    """Delegates to `publisher_sandbox.ThreatMonitor` (E3.3) rather than
    re-implementing entry-count/size caps inline -- `ingest_stage.py` and
    `publisher_sandbox` had two zip-bomb checks that could silently drift out
    of sync; deleting this one also means the caps here get
    ThreatMonitor's compression-ratio check for free, which this inline
    version never had."""
    try:
        with zipfile.ZipFile(source) as zf:
            infos = zf.infolist()
    except zipfile.BadZipFile as e:
        raise StageError(
            kind=ErrorKind.BAD_INPUT,
            message=f"{source.name} is not a valid ZIP/DOCX archive: {e}",
        ) from e

    monitor = ThreatMonitor(SandboxConfig(
        max_zip_entries=MAX_DOCX_ENTRIES,
        max_zip_uncompressed_bytes=MAX_DOCX_DECOMPRESSED,
    ))
    monitor.check_zip_bomb(
        file_size=sum(i.file_size for i in infos),
        compressed_size=sum(i.compress_size for i in infos),
        entry_count=len(infos),
    )
    if monitor.has_violations:
        raise StageError(
            kind=ErrorKind.BAD_INPUT,
            message=f"{source.name} failed the zip bomb guard: {'; '.join(monitor.violations)}",
        )

    longest = max((i.filename for i in infos), key=len, default="")
    if len(longest) > MAX_DOCX_ENTRY_NAME_CHARS:
        raise StageError(
            kind=ErrorKind.BAD_INPUT,
            message=f"{source.name} has an entry name of {len(longest)} characters, "
                    f"over the {MAX_DOCX_ENTRY_NAME_CHARS} cap: {longest[:80]!r}...",
        )


@stage(
    name="ingest",
    # v2: a legacy binary .doc is converted to .docx with LibreOffice before
    # parsing. v1 rejected those bytes outright, so no v1 result may be replayed
    # for an upload this version now accepts.
    # v3: chapters and front/back-matter sections carry `confidence`, scored by
    # docx_to_ast from the evidence each decision rested on. A cached v2 AST has
    # none, and would read downstream as "unscored" for every book.
    # v4: every chapter and block node carries a content-derived
    # `sourceRef.docxId`, the id overrides target. A cached v3 AST has none, so
    # every override on it would match nothing.
    # v5: text inside tracked insertions, content controls, nested tables, text
    # boxes and endnotes reaches the AST (a v4 AST silently lacks it), a Word
    # TOC no longer merges into chapter one's title, and an equation is refused.
    # v6: from the first real manuscript -- bold numbered lines are headings (a
    # whole book was one chapter), back matter keeps its Heading-styled entries,
    # notes keep their pictures, SmartArt text is kept, an EMF image is refused.
    # v7: memory budget 128 -> 512 MB (see memory_budget_mb below).
    # v8 (W9): symbol-font characters (w:sym) are kept, bold set through a style
    # finds headings, a prose caption under a figure becomes its caption, and
    # the shapes and objects ingest cannot keep are counted and warned about.
    # v9: front/back-matter sections carry a `sourceRef.docxId` too, so a model's
    # verdict on a doubtful one can become a proposal a reviewer accepts.
    # v10: a back-matter section that folded in a heading with prose under it
    # scores 0.5, not 0.9, so it is sent for review (B1, STRUCTURE_REPAIR_PLAN.md).
    # v11: a heading or paragraph ingest doubts carries `confidence` -- a
    # bold sub-heading's, a title back matter folded in, a title-like
    # paragraph nobody styled (B6).
    version=20,  # v20: an equation in a chapter title or a caption is refused; a line of capitals around one is a paragraph. v19: Word's automatic numbers and bullets make lists, and a number the book cannot print is warned about. v18: a heading deeper than the chapters' level is a heading inside its chapter, no longer a chapter; adjacent headings of different levels are separate titles; a first chapter of short paragraphs is body. v17: a table row or cell inside a content control is read. v16: a line break in a heading or caption is a space; every picture of a group is read, once; the book's author and language are inputs, and an undeclared language comes from the manuscript, no longer always Greek. v15: the book's title is an input, no longer the CAS file name (a hash). v14: Equation Editor / MathType OLE equations are read by LibreOffice (publisher_ingest.ole_math). v13: a number after a Word equation ("(1)") is dropped and the equation marked numbered.
    inputs={"docx_path": "raw-docx/1", "title": "book-title/1",
            "author": "book-author/1", "language": "book-language/1"},
    outputs={"source": "raw-source/1"},
    root_inputs=["docx_path", "title", "author", "language"],
    # Absent: the file name (local runs), no author, and the manuscript's own language.
    optional_root_inputs=["title", "author", "language"],
    implements="ingest",  # alternative to `acquire`; see module docstring
    toolchain=[],
    fixtures=None,
    # Measured, not guessed: the first real book (6.4 MB DOCX, 2 M characters,
    # 477 notes) grew the worker's address space by 135 MB here, and the
    # 128 MB budget -- sized on toy manuscripts, and never enforced off Linux --
    # failed it at the first stage in the worker image. Images are held in
    # memory, so an illustrated book needs more; 512 is ~4x the measured need.
    memory_budget_mb=512,
    queue="q.ingest",
    description="Convert an uploaded DOCX manuscript into the ast/1 source",
)
def ingest(ctx: StageCtx, docx_path: str | None = None, title: str | None = None,
           author: str | None = None, language: str | None = None) -> StageResult:
    """
    Convert a tenant's DOCX (bytes stored in CAS by the upload route) into an
    ast/1 document, and store that as `raw-source/1` for the rest of the DAG.

    Raises `StageError(BAD_INPUT)` -- never a silent fixture substitution --
    when the bytes are missing or cannot be faithfully converted. The text
    must survive the conversion verbatim: `docx_to_ast` enforces its own
    no-loss post-condition, and `ast-assemble` re-checks losslessness against
    this AST later in the build.
    """
    cas_root = Path(ctx.cas_root)
    cas = ContentAddressedStore(CasConfig(local_cache_root=cas_root))

    if not docx_path:
        raise StageError(
            kind=ErrorKind.BAD_INPUT,
            message="ingest requires 'docx_path' (the CAS path of the uploaded "
                    "manuscript bytes). Refusing to substitute a fixture for a "
                    "manuscript that was never uploaded.",
        )
    source = Path(docx_path)
    if not source.is_file():
        raise StageError(
            kind=ErrorKind.BAD_INPUT,
            message=f"Uploaded manuscript bytes not found at {docx_path}. The "
                    "upload is incomplete or the API and worker are looking at "
                    "different CAS roots.",
        )

    # A legacy binary .doc becomes a .docx first; everything after this point
    # sees one format. The zip-bomb guard then runs on the CONVERTED file,
    # which is the archive python-docx is about to decompress.
    if _is_legacy_doc(source):
        source = _convert_legacy_doc(source, Path(ctx.work_dir))

    # U5/S9 -- zip-bomb and malformed-archive guard before python-docx trusts
    # the bytes.
    _check_zip_limits(source)

    def store_media(data: bytes, media_type: str, name: str) -> str:
        """Give an embedded image a home in CAS and return its sha256.

        This has to happen during ingest: the AST references figures by hash
        alone, and by the time any later stage sees that AST the DOCX is gone
        and the bytes are unrecoverable.
        """
        return str(cas.put(data, media_type=MediaType(media_type)).hash)

    try:
        lost_numbers: dict[str, int] = {}
        ast = docx_to_ast(source, title=title, author=author, language=language,
                          manuscript_id=ctx.build_id, store_media=store_media,
                          ole_mathml=_ole_equations(source, Path(ctx.work_dir)),
                          lost_numbers=lost_numbers)
    except IngestError as e:
        raise StageError(
            kind=ErrorKind.BAD_INPUT,
            message=f"DOCX could not be ingested: {e}",
        ) from e

    data = json.dumps(ast, ensure_ascii=False).encode("utf-8")
    ref = cas.put(data, media_type=MediaType("application/json"))
    dropped = drawings_dropped(source)

    print(f"  [ingest] {source.name} -> {ref.hash} ({ref.size} bytes, "
          f"{len(ast.get('body') or [])} chapters)")

    return StageResult(
        artifacts=[StageArtifactRef(
            kind="source",   # must exactly equal the declared output key "source"
            hash=str(ref.hash),
            media_type="application/json",
            size=ref.size,
        )],
        metrics={"size_bytes": ref.size, "chapters": float(len(ast.get("body") or [])),
                 **{f"{kind}_dropped": float(n) for kind, n in dropped.items()},
                 "numbers_lost": float(sum(lost_numbers.values()))},
        warnings=[*([Diagnostic(
            code="list-numbers-lost", severity="warning",
            human_message="Word's automatic numbers are not printed as Word shows them on "
                          f"{lost_numbers['headings']} heading(s) and {lost_numbers['items']} list item(s).",
            suggested_fix="Type the number into the heading or item if the book needs it.",
        )] if any(lost_numbers.values()) else []), *([Diagnostic(
            code="drawings-dropped", severity="warning",
            human_message="Not in the book: " + ", ".join(
                f"{n} {kind}" for kind, n in dropped.items() if n) +
                ". Their text, if any, is kept; the drawing itself is not.",
            suggested_fix="Replace each diagram in Word with a picture (PNG or JPEG) of it.",
        )] if any(dropped.values()) else [])],
    )
