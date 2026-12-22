"""Read PDF files: their text, page by page, or their pages as pictures.

Uses pdfium (the PDF engine in Chrome and Edge) through `pypdfium2`. pdfium is not safe to call
from two threads at once, and MUS+AI reads files from several jobs, so every use holds `_LOCK`.
Nothing outside this module may import `pypdfium2`.
"""

import io
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from threading import Lock

import pypdfium2 as pdfium
from pypdfium2 import raw

_LOCK = Lock()


class PdfUnreadable(ValueError):
    """Not a PDF, or too damaged to open."""


class PdfLocked(PdfUnreadable):
    """The PDF asks for a password."""


def _plain(text: str) -> str:
    """pdfium ends lines with CR LF, and joins a word split across two lines around a control
    character (U+0002, U+FFFE in some versions). Give back the hyphen and the line break: only a
    reader can tell "exam-/ple" from "well-/known"."""
    return re.sub("[\x02\ufffe]", "-\n", text.replace("\r\n", "\n").replace("\r", "\n"))


@contextmanager
def _open(data: bytes) -> Iterator[pdfium.PdfDocument]:
    with _LOCK:
        try:
            document = pdfium.PdfDocument(data)
        except pdfium.PdfiumError as error:
            if getattr(error, "err_code", None) == raw.FPDF_ERR_PASSWORD:
                raise PdfLocked("The PDF asks for a password.") from None
            raise PdfUnreadable("The PDF could not be opened.") from None
        try:
            yield document
        except pdfium.PdfiumError:
            raise PdfUnreadable("A page of the PDF could not be read.") from None
        finally:
            document.close()


def read_text(data: bytes, *, max_pages: int | None = None, max_chars: int | None = None) -> tuple[list[tuple[int, str]], int]:
    """([(page number from 1, its text)…], pages in the file), leaving out pages without text.

    Past `max_pages` no page is read, so the caller can refuse by the count. Reading stops after
    the page that takes the text past `max_chars`.
    """
    with _open(data) as document:
        count, pages, length = len(document), [], 0
        if max_pages is not None and count > max_pages:
            return [], count
        for number in range(count):
            page = document[number]
            try:
                textpage = page.get_textpage()
                try:
                    text = textpage.get_text_bounded()
                finally:
                    textpage.close()
            finally:
                page.close()
            text = _plain(text).strip()
            if text:
                pages.append((number + 1, text))
                length += len(text)
            if max_chars is not None and length > max_chars:
                break
        return pages, count


def render_png(data: bytes, scale: Callable[[float, float], float], *, max_pages: int) -> tuple[list[bytes], int]:
    """(each page as a PNG, pages in the file). `scale(width, height)` picks each page's zoom from
    its size in points. With more than `max_pages` pages nothing is drawn."""
    with _open(data) as document:
        count, images = len(document), []
        if count > max_pages:
            return [], count
        for number in range(count):
            page = document[number]
            try:
                bitmap = page.render(scale=scale(*page.get_size()))
                try:
                    out = io.BytesIO()
                    bitmap.to_pil().convert("RGB").save(out, "PNG")
                    images.append(out.getvalue())
                finally:
                    bitmap.close()
            finally:
                page.close()
        return images, count
