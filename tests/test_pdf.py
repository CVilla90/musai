"""PDF text and page pictures (`musai/pdf.py`), used by attachments, syllabi and grading."""

import io
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PIL import Image

from musai import pdf
from musai.coursebuild import attachments, syllabus

from tests.pdf_files import LOCKED, make_pdf


def test_text_comes_page_by_page_with_accents_and_plain_line_breaks():
    pages, count = pdf.read_text(make_pdf("Presentación (niñez)\nSegunda línea", "", "Page three"))
    assert count == 3
    assert pages == [(1, "Presentación (niñez)\nSegunda línea"), (3, "Page three")]


def test_a_word_split_across_two_lines_keeps_its_hyphen():
    pages, _ = pdf.read_text(make_pdf("Giving useful sug-\ngestions about well-\nknown texts"))
    assert pages == [(1, "Giving useful sug-\ngestions about well-\nknown texts")]


def test_reading_stops_at_the_limits():
    data = make_pdf("a" * 50, "b" * 50, "c" * 50)
    assert pdf.read_text(data, max_pages=2) == ([], 3)
    pages, count = pdf.read_text(data, max_chars=60)
    assert [number for number, _ in pages] == [1, 2] and count == 3


def test_pages_become_pictures_at_the_requested_size():
    images, count = pdf.render_png(make_pdf("one", "two", width=300, height=400), lambda w, h: 800 / h, max_pages=2)
    assert count == 2 and [Image.open(io.BytesIO(image)).size for image in images] == [(600, 800)] * 2
    assert min(Image.open(io.BytesIO(images[0])).convert("L").tobytes()) < 60  # the text was drawn
    assert pdf.render_png(make_pdf("one", "two"), lambda w, h: 1, max_pages=1) == ([], 2)


def test_locked_and_broken_files_are_told_apart():
    with pytest.raises(pdf.PdfLocked):
        pdf.read_text(LOCKED)
    for broken in (b"", b"not a pdf", b"%PDF-1.4\n" + b"\x00garbage" * 50, LOCKED[:300]):
        with pytest.raises(pdf.PdfUnreadable) as refused:
            pdf.read_text(broken)
        assert not isinstance(refused.value, pdf.PdfLocked)


def test_several_threads_can_read_at_once():
    files = [make_pdf(*[f"file {n} page {page}" for page in range(6)]) for n in range(8)]
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(pdf.read_text, files * 5))
    assert all(pages[5] == (6, f"file {n % 8} page 5") for n, (pages, _) in enumerate(results))
    pdf.read_text(files[0])  # and an error in one use never leaves the next one waiting


def test_a_locked_pdf_can_be_attached_but_not_used_as_a_syllabus(monkeypatch, tmp_path):
    monkeypatch.setattr(attachments, "ROOT", tmp_path)
    saved = attachments.save_document(7, "locked.pdf", LOCKED)
    assert saved["chars"] == 0 and "parts" not in saved
    assert "scanned or locked" in attachments.documents_for_prompt(7, [saved])[0]["note"]
    with pytest.raises(attachments.FileRefused, match="Export a fresh copy"):
        attachments.save_document(7, "broken.pdf", b"%PDF-1.4 nothing here")
    for refused, reason in ((LOCKED, "without a password"), (make_pdf(*["x"] * 61), "up to 60 pages"),
                            (make_pdf(*["\n".join(["word " * 14] * 40)] * 20), "too much text"), (make_pdf(""), "no readable text"),
                            (b"%PDF-1.4 nothing here", "could not be read")):
        with pytest.raises(syllabus.SyllabusError, match=reason):
            syllabus.extract("plan.pdf", refused)


def test_only_the_helper_touches_the_pdf_library():
    package = Path(pdf.__file__).parent
    users = [file.name for file in package.rglob("*.py")
             if any(name in file.read_text(encoding="utf-8") for name in ("pypdfium2", "pymupdf", "fitz"))]
    assert users == ["pdf.py"]
