"""Pictures and files a professor attaches to a Course Assistant request.

Every picture is decoded and re-encoded before it is stored, so what reaches Moodle is a plain
JPEG or PNG: no phone metadata (GPS position, camera serial), turned upright, and at most
MAX_SIDE pixels on its longest side. The stored file is named by its hash, and the request keeps
only that description, never the original bytes or the professor's file path.

Files (PDF, Word, Excel, PowerPoint, Markdown, text, CSV) are kept byte for byte, because the
professor may ask to post them in the course as they are. Their text is read once, when they
arrive, and stored next to them: Gemini reads that text, never the file itself.

MUS+AI is not storage (owner, December 15, 2026). Attachments are working material for one
conversation and its approvals, and are deleted RETENTION after they arrive (`sweep`). Professors
keep their own copies; anything that must last lives in Moodle.
"""

import hashlib
import io
import os
import re
import time
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Lock
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

import pymupdf
from PIL import Image, ImageOps, UnidentifiedImageError

ROOT = Path(__file__).resolve().parent.parent.parent / "uploads" / "assistant"
MAX_UPLOAD = 10 * 1024 * 1024
MAX_SIDE = 1600
ACCEPTED = ".jpg,.jpeg,.png,.webp,.gif"
_TYPES = {"image/jpeg": ".jpg", "image/png": ".png"}

#: Files the Assistant reads and can post, by extension: (MIME type, the name professors know).
DOCUMENTS = {
    ".pdf": ("application/pdf", "PDF"),
    ".docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "Word"),
    ".xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "Excel"),
    ".pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", "PowerPoint"),
    ".md": ("text/markdown", "Markdown"),
    ".txt": ("text/plain", "Text"),
    ".csv": ("text/csv", "CSV"),
}
DOCUMENT_ACCEPT = ",".join(DOCUMENTS)
MAX_DOCUMENT = 20 * 1024 * 1024
MAX_DOCUMENTS = 5
#: Text kept per file, and text Gemini reads from all of a request's files together. Past these
#: the text is cut and Gemini is told so; the file itself is still posted whole.
STORED_TEXT = 200_000
PROMPT_TEXT = 60_000
_OOXML_PARTS = {".docx": "word/document.xml", ".xlsx": "xl/workbook.xml", ".pptx": "ppt/presentation.xml"}
_OOXML_UNPACKED = 150 * 1024 * 1024
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
#: A conversation lasts 12 hours (content_history.WINDOW); a day leaves time to approve its proposals.
RETENTION = timedelta(hours=24)
_SWEEP_EVERY_S = 600
_sweep_lock = Lock()
_last_sweep = None


class AttachmentRefused(ValueError):
    """An attachment the professor can fix: the message says what to do."""


class PictureRefused(AttachmentRefused):
    """A picture the professor can fix: the message says what to do."""


class FileRefused(AttachmentRefused):
    """A file the professor can fix: the message says what to do."""


def _stem(filename: str) -> str:
    text = unicodedata.normalize("NFKD", Path(filename or "").stem).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")[:40] or "picture"


def _folder(professor_id: int) -> Path:
    return ROOT / str(int(professor_id))


def _store(path: Path, blob: bytes) -> None:
    """Write once by hash; the same file sent again only restarts its retention clock."""
    if path.is_file():
        os.utime(path)
        return
    partial = path.with_name(path.name + ".part")
    partial.write_bytes(blob)
    partial.replace(path)


def sweep(now: float | None = None) -> int:
    """Delete every attachment that arrived more than RETENTION ago. Returns how many files went."""
    cutoff = (time.time() if now is None else now) - RETENTION.total_seconds()
    removed = 0
    if not ROOT.is_dir():
        return 0
    for folder in ROOT.iterdir():
        if not folder.is_dir():
            continue
        for path in folder.iterdir():
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue  # in use or already gone: the next sweep tries again
        try:
            folder.rmdir()  # only succeeds when empty
        except OSError:
            pass
    return removed


def sweep_now_and_then() -> None:
    """Sweep at most every _SWEEP_EVERY_S seconds: called on uploads and page visits, cheap otherwise."""
    global _last_sweep
    with _sweep_lock:
        if _last_sweep is not None and time.monotonic() - _last_sweep < _SWEEP_EVERY_S:
            return
        _last_sweep = time.monotonic()
    sweep()


def save(professor_id: int, filename: str, data: bytes) -> dict:
    """Validate, clean and store one picture. Returns the description kept with the request."""
    if not data:
        raise PictureRefused("The picture is empty. Choose the file again.")
    if len(data) > MAX_UPLOAD:
        raise PictureRefused("The picture is larger than 10 MB. Choose a smaller one.")
    try:
        with Image.open(io.BytesIO(data)) as probe:
            probe.verify()
        with Image.open(io.BytesIO(data)) as source:
            if source.format not in ("JPEG", "PNG", "WEBP", "GIF", "MPO"):
                raise PictureRefused("Attach a JPG, PNG, WebP or GIF picture.")
            picture = ImageOps.exif_transpose(source)
            picture.thumbnail((MAX_SIDE, MAX_SIDE))
            transparent = picture.mode in ("RGBA", "LA", "PA") or (
                picture.mode == "P" and "transparency" in picture.info)
            out = io.BytesIO()
            if transparent:
                picture.convert("RGBA").save(out, "PNG", optimize=True)
                mime = "image/png"
            else:
                picture.convert("RGB").save(out, "JPEG", quality=86, optimize=True)
                mime = "image/jpeg"
            width, height = picture.size
    except PictureRefused:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise PictureRefused("Attach a JPG, PNG, WebP or GIF picture.") from None
    blob = out.getvalue()
    digest = hashlib.sha256(blob).hexdigest()
    ext = _TYPES[mime]
    folder = _folder(professor_id)
    folder.mkdir(parents=True, exist_ok=True)
    _store(folder / f"{digest}{ext}", blob)
    sweep_now_and_then()
    return {"sha256": digest, "name": f"{_stem(filename)}{ext}", "mime": mime,
            "width": width, "height": height, "bytes": len(blob)}


def load(professor_id: int, picture: dict) -> bytes:
    """The stored bytes of a picture description, checked against its hash."""
    digest = str(picture.get("sha256") or "")
    ext = _TYPES.get(str(picture.get("mime") or ""))
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or not ext:
        raise PictureRefused("The attached picture is no longer available. Attach it again.")
    path = _folder(professor_id) / f"{digest}{ext}"
    try:
        blob = path.read_bytes()
    except OSError:
        raise PictureRefused("The attached picture is no longer available. Attach it again.") from None
    if hashlib.sha256(blob).hexdigest() != digest:
        raise PictureRefused("The attached picture is no longer available. Attach it again.")
    return blob


def for_prompt(picture: dict | None) -> dict | None:
    """What Gemini is told about the picture: only its shape.

    Not its bytes, hash or file name: given "carlos-villa.jpg" with a request from Ana López, Gemini
    refused because the names did not match. File names are arbitrary and can carry personal data.
    """
    if not picture:
        return None
    shape = "portrait" if picture["height"] > picture["width"] * 1.1 else (
        "landscape" if picture["width"] > picture["height"] * 1.1 else "square")
    return {"attached": True, "shape": shape}


def is_picture(filename: str, content_type: str | None = None) -> bool:
    """Whether an upload from the composer's single attach button is a picture, not a file."""
    return Path(filename or "").suffix.lower() in ACCEPTED.split(",") or (
        (content_type or "").startswith("image/") and Path(filename or "").suffix.lower() not in DOCUMENTS)


def _file_name(filename: str, extension: str) -> str:
    """The name students see in Moodle: the professor's own, without path or characters Moodle drops."""
    stem = Path((filename or "").replace("\\", "/")).stem
    stem = re.sub(r"[^\w\s.,()\-]+", "-", unicodedata.normalize("NFC", stem))
    stem = " ".join(stem.split()).strip(" .-")[:80].rstrip(" .-")
    return (stem or "file") + extension


def _ooxml(data: bytes, extension: str) -> ZipFile:
    """Open a Word, Excel or PowerPoint file, refusing what could exhaust the reader."""
    try:
        archive = ZipFile(io.BytesIO(data))
        entries = archive.infolist()
    except (BadZipFile, OSError, ValueError):
        raise FileRefused("The file could not be read. Save a fresh copy and attach it again.") from None
    names = {entry.filename for entry in entries}
    if _OOXML_PARTS[extension] not in names:
        raise FileRefused("The file could not be read. Save a fresh copy and attach it again.")
    if len(entries) > 10_000 or sum(entry.file_size for entry in entries) > _OOXML_UNPACKED:
        raise FileRefused("The file is too large to read. Attach a smaller one.")
    for entry in entries:
        if entry.filename.endswith((".xml", ".rels")):
            with archive.open(entry) as part:
                if b"<!DOCTYPE" in part.read(4096).upper():
                    raise FileRefused("The file uses an unsupported format. Save a fresh copy and attach it again.")
    return archive


def _xml(archive: ZipFile, name: str):
    return ElementTree.fromstring(archive.read(name))


def _clip(parts, limit=STORED_TEXT) -> str:
    out, length = [], 0
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if length + len(part) > limit:
            out.append(part[: max(0, limit - length)])
            break
        out.append(part)
        length += len(part) + 2
    return "\n\n".join(out)


def _pdf_text(data: bytes) -> tuple[str, int]:
    try:
        document = pymupdf.open(stream=data, filetype="pdf")
    except (pymupdf.FileDataError, RuntimeError, ValueError):
        raise FileRefused("The PDF could not be opened. Export a fresh copy and attach it again.") from None
    with document:
        if document.needs_pass:
            return "", len(document)

        def pages():
            length = 0
            for page in document:
                text = page.get_text().strip()
                if text:
                    yield f"[Page {page.number + 1}]\n{text}"
                    length += len(text)
                if length > STORED_TEXT:
                    return

        return _clip(pages()), len(document)


def _docx_text(data: bytes) -> tuple[str, int]:
    with _ooxml(data, ".docx") as archive:
        root = _xml(archive, "word/document.xml")
    return _clip("".join(run.text or "" for run in paragraph.iter(_W + "t"))
                 for paragraph in root.iter(_W + "p")), 0


def _cell(value) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M") if (value.hour or value.minute) else value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return " ".join(str(value).split())


def _xlsx_text(data: bytes) -> tuple[str, int]:
    from openpyxl import load_workbook

    _ooxml(data, ".xlsx").close()
    try:
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:  # openpyxl raises many kinds for a damaged workbook
        raise FileRefused("The file could not be read. Save a fresh copy and attach it again.") from None
    try:
        sheets = [sheet for sheet in book.worksheets if hasattr(sheet, "iter_rows")]

        def rows():
            length = 0
            for sheet in sheets:
                yield f"[Sheet {sheet.title}]"
                for row in sheet.iter_rows(values_only=True):
                    cells = [_cell(value) if value is not None else "" for value in row]
                    while cells and not cells[-1]:
                        cells.pop()
                    if cells:
                        line = " | ".join(cells)
                        length += len(line)
                        yield line
                    if length > STORED_TEXT:
                        return

        # Rows go one per line; _clip separates blocks with a blank line, so join sheets here.
        text, block = [], []
        for line in rows():
            if line.startswith("[Sheet ") and block:
                text.append("\n".join(block))
                block = []
            block.append(line)
        if block:
            text.append("\n".join(block))
        return _clip(text), len(sheets)
    finally:
        book.close()


def _pptx_text(data: bytes) -> tuple[str, int]:
    with _ooxml(data, ".pptx") as archive:
        presentation = _xml(archive, "ppt/presentation.xml")
        rels = {rel.get("Id"): rel.get("Target", "") for rel in
                _xml(archive, "ppt/_rels/presentation.xml.rels").iter(_REL + "Relationship")} \
            if "ppt/_rels/presentation.xml.rels" in archive.namelist() else {}
        order = [rels.get(slide.get(_R + "id"), "") for slide in presentation.iter(_P + "sldId")]
        paths = ["ppt/" + target.lstrip("/").removeprefix("ppt/") for target in order if target]
        names = set(archive.namelist())
        slides = []
        for number, path in enumerate((path for path in paths if path in names), start=1):
            root = _xml(archive, path)
            lines = ["".join(run.text or "" for run in paragraph.iter(_A + "t"))
                     for paragraph in root.iter(_A + "p")]
            body = "\n".join(line for line in lines if line.strip())
            if body:
                slides.append(f"[Slide {number}]\n{body}")
    return _clip(slides), len(paths)


def _plain_text(data: bytes) -> tuple[str, int]:
    if b"\x00" in data:
        raise FileRefused("The file is not plain text. Attach a PDF, Word, Excel, PowerPoint, Markdown, text or CSV file.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")  # Excel's CSV export on Spanish Windows
    return _clip([text.replace("\r\n", "\n")]), 0


_READERS = {".pdf": _pdf_text, ".docx": _docx_text, ".xlsx": _xlsx_text, ".pptx": _pptx_text,
            ".md": _plain_text, ".txt": _plain_text, ".csv": _plain_text}


def save_document(professor_id: int, filename: str, data: bytes) -> dict:
    """Check, read and store one file as it is. Returns the description kept with the request."""
    extension = Path((filename or "").replace("\\", "/")).suffix.lower()
    if extension in (".doc", ".xls", ".ppt"):
        raise FileRefused("Save older Word, Excel or PowerPoint files in the current format "
                          "(.docx, .xlsx or .pptx) and attach them again.")
    if extension not in DOCUMENTS:
        raise FileRefused("Attach a PDF, Word, Excel, PowerPoint, Markdown, text or CSV file.")
    if not data:
        raise FileRefused("The file is empty. Choose it again.")
    if len(data) > MAX_DOCUMENT:
        raise FileRefused("The file is larger than 20 MB. Choose a smaller one.")
    if extension == ".pdf" and b"%PDF-" not in data[:1024]:
        raise FileRefused("The PDF could not be opened. Export a fresh copy and attach it again.")
    try:
        text, parts = _READERS[extension](data)
    except FileRefused:
        raise
    except (ElementTree.ParseError, KeyError, BadZipFile, OSError, ValueError, RuntimeError):
        raise FileRefused("The file could not be read. Save a fresh copy and attach it again.") from None
    digest = hashlib.sha256(data).hexdigest()
    folder = _folder(professor_id)
    folder.mkdir(parents=True, exist_ok=True)
    _store(folder / f"{digest}{extension}", data)
    _store(folder / f"{digest}{extension}.txt", text.encode("utf-8"))
    sweep_now_and_then()
    mime, kind = DOCUMENTS[extension]
    described = {"sha256": digest, "name": _file_name(filename, extension), "ext": extension, "mime": mime,
                 "kind": kind, "bytes": len(data), "chars": len(text)}
    if parts:
        described["parts"] = parts
    return described


def _document_path(professor_id: int, document: dict, suffix: str = "") -> Path:
    digest = str(document.get("sha256") or "")
    extension = str(document.get("ext") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or extension not in DOCUMENTS:
        raise FileRefused("An attached file is no longer available. Attach it again.")
    return _folder(professor_id) / f"{digest}{extension}{suffix}"


def picture_available(professor_id: int, picture: dict | None) -> bool:
    """Is this picture still stored? A cheap check for the chat; `load` still verifies the hash."""
    digest = str((picture or {}).get("sha256") or "")
    ext = _TYPES.get(str((picture or {}).get("mime") or ""))
    return bool(re.fullmatch(r"[0-9a-f]{64}", digest) and ext
                and (_folder(professor_id) / f"{digest}{ext}").is_file())


def document_available(professor_id: int, document: dict) -> bool:
    """Is this file still stored? A cheap check for the chat; `load_document` verifies the hash."""
    try:
        return _document_path(professor_id, document).is_file()
    except FileRefused:
        return False


def load_document(professor_id: int, document: dict) -> bytes:
    """The stored bytes of a file description, checked against its hash."""
    try:
        blob = _document_path(professor_id, document).read_bytes()
    except OSError:
        raise FileRefused("An attached file is no longer available. Attach it again.") from None
    if hashlib.sha256(blob).hexdigest() != document["sha256"]:
        raise FileRefused("An attached file is no longer available. Attach it again.")
    return blob


def document_text(professor_id: int, document: dict) -> str:
    try:
        return _document_path(professor_id, document, ".txt").read_text(encoding="utf-8")
    except OSError:
        raise FileRefused("An attached file is no longer available. Attach it again.") from None


def documents_for_prompt(professor_id: int, documents: list[dict], *, earlier: int = 0) -> list[dict]:
    """What Gemini reads about the files: numbered from 1, with their text shared fairly within PROMPT_TEXT.

    The last `earlier` files came with an earlier turn of this chat, which Gemini is told.
    """
    texts = [document_text(professor_id, document) for document in documents]
    shares, remaining = {}, PROMPT_TEXT
    order = sorted(range(len(texts)), key=lambda index: len(texts[index]))
    for position, index in enumerate(order):
        shares[index] = min(len(texts[index]), remaining // (len(order) - position))
        remaining -= shares[index]
    out = []
    for index, (document, text) in enumerate(zip(documents, texts)):
        entry = {"file": index + 1, "name": document["name"], "type": document["kind"],
                 "attached": "earlier in this chat" if index >= len(documents) - earlier else "with this request"}
        if document.get("parts"):
            entry[{"PDF": "pages", "PowerPoint": "slides", "Excel": "sheets"}.get(document["kind"], "parts")] = document["parts"]
        if text:
            entry["text"] = text[: shares[index]]
            entry["text_cut"] = shares[index] < len(text) or len(text) >= STORED_TEXT
        else:
            entry["text"] = ""
            entry["note"] = "No readable text: a scanned or locked file. It can still be shared as it is."
        out.append(entry)
    return out
