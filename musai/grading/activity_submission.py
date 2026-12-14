"""Private artifact retrieval for Moodle assignment submissions.

The grading inventory deliberately retains file *names*, never authenticated download URLs.
This module re-opens Moodle, proves the requested row is still the same ungraded submitted row,
then downloads its files through that browser session into a caller-owned temporary directory.
It does not call AI and cannot write a grade.
"""

from __future__ import annotations

import hashlib
import io
import math
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import unquote, urlparse

from playwright.sync_api import sync_playwright

from musai.automation._loop import ensure_subprocess_capable_loop
from musai.automation.moodle_direct import open_course
from musai.coursebuild.publish import enter_course
from musai.grading.activity_grader import (
    InventoryRefused,
    read_meta_on_page,
    read_rows_on_page,
)
from musai.sega_periods import normalized
from musai.moodle_spaces import PORTAL, course_host


MAX_ARTIFACT_BYTES = 20 * 1024 * 1024
SUPPORTED_ARTIFACT_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    # Gemini accepts HEIC/HEIF bytes directly.  Keep the original encoding and MIME type so
    # there is no lossy local conversion between the evidence hash and the model input.
    "image/heic": ".heic",
    "image/heif": ".heif",
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    # A student may photograph the required workbook page as a short video.  The original MP4
    # remains the hashed submission artifact; activity_vision samples still frames locally
    # before sending visual evidence to the model.
    "video/mp4": ".mp4",
}


def _expected_host(course) -> str:
    expected = (course.moodle_server or "").strip().lower()
    return expected if not expected or "." in expected else f"{expected}.uach.mx"


def open_mapped_course(context, course, identity):
    page = context.new_page()
    expected = course_host(course)
    if expected and expected != PORTAL:
        open_course(page, host=expected, idc=str(course.moodle_course_id), identity=identity)
        return page, expected
    return enter_course(context, page, str(course.moodle_course_id), identity=identity)


def matricula_from_identity(value):
    matches = {match[1] or match[2] for part in value.split(",")
               if (match := re.fullmatch(r"a([0-9]+)@uach\.mx|([0-9]{5,12})", part.strip(), re.I))}
    return next(iter(matches)) if len(matches) == 1 else ""


def assignment_maximum(page, host, course, activity):
    from musai.coursebuild.content_moodle import ContentMoodle, MODULE_FORM

    site = ContentMoodle(page, f"https://{host}", str(course.moodle_course_id), page.evaluate("window.M?.cfg?.sesskey"))
    form = site.form(f"{MODULE_FORM}?update={activity.moodle_cmid}",
                     {"course": str(course.moodle_course_id), "update": str(activity.moodle_cmid)})["data"]
    try:
        points = float(form.get("grade[modgrade_point]") or 0)
    except ValueError:
        points = 0
    if form.get("grade[modgrade_type]") != "point" or not math.isfinite(points) or points <= 0:
        raise InventoryRefused("Automatic saving requires a verified point-based Moodle assignment.")
    return points


def _safe_artifact_url(url: str, *, host: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != host.lower():
        raise InventoryRefused("A submission file points outside the authenticated Moodle host.")
    path = unquote(parsed.path)
    if "/pluginfile.php/" not in path or "/assignsubmission_file/submission_files/" not in path:
        raise InventoryRefused("A submission link is not a Moodle assignment-file URL.")


def _clean_type(value: str) -> str:
    return (value or "").split(";", 1)[0].strip().lower()


def _normalize_filename_text(value: str) -> str:
    """Match the whitespace normalization used by the browser-side inventory reader."""
    return re.sub(r"\s+", " ", value or "").strip()


def _sniff_iso_image_type(body: bytes) -> str:
    """Identify HEIC/HEIF only from a valid ISO base-media ``ftyp`` box.

    Some Moodle file responses use ``application/octet-stream`` for iPhone photos.  A filename
    suffix is not evidence of a file type, so the generic response is accepted only when the
    container's major/compatible brands identify a HEIC or HEIF image.
    """
    if len(body) < 16 or body[4:8] != b"ftyp":
        return ""
    box_size = int.from_bytes(body[:4], "big")
    if box_size < 16 or box_size > len(body):
        return ""
    brands = {body[8:12]}
    brands.update(body[offset:offset + 4] for offset in range(16, box_size, 4)
                  if offset + 4 <= box_size)
    if brands & {b"heic", b"heix", b"hevc", b"hevx"}:
        return "image/heic"
    if brands & {b"mif1", b"msf1"}:
        return "image/heif"
    return ""


def _sniff_artifact_type(body: bytes) -> str:
    """Identify supported files when Moodle omits a useful Content-Type header."""
    if body.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(body) >= 12 and body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "image/webp"
    if body.startswith(b"%PDF-"):
        return "application/pdf"
    if body.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as document:
                names = set(document.namelist())
                if {'[Content_Types].xml', 'word/document.xml'} <= names:
                    return ('application/vnd.openxmlformats-officedocument.'
                            'wordprocessingml.document')
        except (zipfile.BadZipFile, OSError):
            pass
    iso_type = _sniff_iso_image_type(body)
    if iso_type:
        return iso_type
    if len(body) >= 12 and body[4:8] == b"ftyp":
        box_size = int.from_bytes(body[:4], "big")
        if 12 <= box_size <= len(body):
            brands = {body[8:12]}
            brands.update(body[offset:offset + 4] for offset in range(16, box_size, 4)
                          if offset + 4 <= box_size)
            if brands & {b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"M4V "}:
                return "video/mp4"
    return ""


def fetch_artifacts_on_page(
    context,
    page,
    *,
    host: str,
    moodle_user_id: str,
    destination: Optional[Path] = None,
    max_artifact_bytes: int = MAX_ARTIFACT_BYTES,
) -> list[dict]:
    """Fetch and fingerprint every file linked from one freshly rendered grading row."""
    if not 0 < max_artifact_bytes <= 50 * 1024 * 1024:
        raise InventoryRefused('Artifact retrieval requires a bound of at most 50 MiB.')
    grade = page.locator(f'input[name="quickgrade_{moodle_user_id}"]')
    if grade.count() != 1:
        raise InventoryRefused("The submitted row's grade field is not unique.")
    row = grade.locator("xpath=ancestor::tr[1]")
    links = row.locator(
        'a[href*="pluginfile.php"][href*="assignsubmission_file/submission_files"]')
    if links.count() == 0:
        raise InventoryRefused("The submitted row has no downloadable assignment file.")

    if destination is not None:
        destination = Path(destination).resolve()
        if not destination.is_dir():
            raise InventoryRefused("The private artifact destination does not exist.")

    artifacts = []
    for index in range(links.count()):
        link = links.nth(index)
        url = link.get_attribute("href") or ""
        _safe_artifact_url(url, host=host)
        response = context.request.get(url, timeout=60000, fail_on_status_code=False)
        if not response.ok:
            raise InventoryRefused(
                f"Moodle returned HTTP {response.status} for submission file {index + 1}.")
        body = response.body()
        if not body or len(body) > max_artifact_bytes:
            raise InventoryRefused(
                f"Submission file {index + 1} contains {len(body)} bytes; it is empty or exceeds {max_artifact_bytes} bytes.")
        content_type = _clean_type(response.headers.get("content-type", ""))
        if content_type in {"", "application/octet-stream", "binary/octet-stream"}:
            content_type = _sniff_artifact_type(body)
        suffix = SUPPORTED_ARTIFACT_TYPES.get(content_type)
        if suffix is None:
            raise InventoryRefused(
                f"Submission file {index + 1} has unsupported type "
                f"{content_type or 'unknown'}; supported evidence is images, PDFs, DOCX, and MP4s.")
        digest = hashlib.sha256(body).hexdigest()
        item = {
            "sha256": digest,
            "bytes": len(body),
            "content_type": content_type,
            # The inventory's browser-side text helper collapses whitespace. Apply the same
            # normalization here so a filename rendered across lines is still the same file.
            "original_name": _normalize_filename_text(link.inner_text() or ""),
        }
        if destination is not None:
            path = destination / f"artifact-{index + 1}-{digest[:12]}{suffix}"
            path.write_bytes(body)
            item["path"] = str(path)
        artifacts.append(item)
    return artifacts


def choose_single_ungraded_submission(inventory: dict) -> dict:
    """Return the only ungraded submitted row, refusing an ambiguous implicit choice."""
    rows = [row for row in inventory.get("rows") or []
            if row.get("status") == "submitted" and not str(row.get("current_grade") or "").strip()]
    if len(rows) != 1:
        raise InventoryRefused(
            f"Expected exactly one ungraded submitted row, found {len(rows)}.")
    return rows[0]


def _accept_target(row: dict, *, allow_existing: bool) -> None:
    if row.get("status") != "submitted":
        raise InventoryRefused("The requested row is no longer a submitted assignment.")
    if not allow_existing and (str(row.get("current_grade") or "").strip() or
                               str(row.get("current_comment") or "").strip()):
        raise InventoryRefused(
            "The requested row already has a grade or feedback; an explicit regrade is required.")


def _pending_targets(rows, student, *, include_commented=False):
    if student:
        label = normalized(student)
        rows = [row for row in rows if label in {
            normalized(row["full_name"]), normalized(row["email"].split("@", 1)[0]).removeprefix("A"),
        }]
        if len(rows) != 1:
            raise InventoryRefused("Use the student's exact Moodle name or matrícula.")
    return [row for row in rows if row["status"] == "submitted" and not row["current_grade"]
            and (include_commented or not row["current_comment"])]


def download_submissions(
    *,
    course,
    activity,
    identity,
    destination: Path,
    moodle_user_ids: Optional[list[str]] = None,
    allow_existing: bool = False,
    headless: bool = True,
    on_step: Optional[Callable[[str], None]] = None,
    pending_only: bool = False,
    student: str = "",
    verify_maximum: bool = False,
    submission_interval: tuple[datetime | None, datetime] | None = None,
    allowed_matriculas: set[str] | None = None,
) -> dict:
    """Fresh-read and privately download a checked set of submitted rows in one login.

    ``allow_existing`` is deliberately explicit.  It is needed when students submit after a
    deterministic no-submission zero was saved; the returned draft binds itself to that exact
    current grade and comment so the writer cannot overwrite a later teacher edit.
    """
    if not course.moodle_course_id or not activity.moodle_cmid:
        raise InventoryRefused("The course and assignment must both be mapped to Moodle.")
    if activity.course_id != course.id:
        raise InventoryRefused("The activity does not belong to this course.")
    destination = Path(destination).resolve()
    if not destination.is_dir():
        raise InventoryRefused("The private artifact destination does not exist.")

    requested = ([str(uid) for uid in moodle_user_ids]
                 if moodle_user_ids is not None else None)
    if requested is not None and (not requested or len(requested) != len(set(requested))):
        raise InventoryRefused("The requested Moodle student ids are empty or duplicated.")

    def step(message: str) -> None:
        if on_step:
            on_step(message)

    ensure_subprocess_capable_loop()
    step("Signing in and re-reading all submitted rows…")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        try:
            context = browser.new_context(accept_downloads=False)
            page, host = open_mapped_course(context, course, identity)
            expected = _expected_host(course)
            if expected and host != expected:
                raise InventoryRefused(
                    f"Course mapping says {expected}, but Moodle opened {host}.")

            maximum = assignment_maximum(page, host, course, activity) if verify_maximum else None
            meta = read_meta_on_page(page, host=host, activity=activity)
            rows = read_rows_on_page(
                page, host=host, activity=activity, participants=meta["participants"])
            by_id = {row["moodle_user_id"]: row for row in rows}
            targets = (_pending_targets(rows, student, include_commented=submission_interval is not None) if pending_only else
                       [by_id[uid] for uid in requested if uid in by_id]
                       if requested is not None
                       else [row for row in rows if row["status"] == "submitted"])
            if requested is not None and len(targets) != len(requested):
                missing = sorted(set(requested) - set(by_id))
                raise InventoryRefused(
                    f"Requested Moodle student row(s) are missing: {', '.join(missing)}.")
            if not targets and not pending_only:
                raise InventoryRefused("The assignment has no submitted rows to download.")
            unreadable = []
            if allowed_matriculas is not None:
                targets = [row for row in targets if matricula_from_identity(row["email"]) in allowed_matriculas]
            if submission_interval is not None:
                targets, unreadable = scheduled_targets(targets, *submission_interval)
            for target in targets:
                _accept_target(target, allow_existing=allow_existing)

            downloads = []
            for index, target in enumerate(targets, start=1):
                # An opaque per-row directory prevents repeated artifact-1 names from colliding
                # without putting a student name, email or Moodle id in the filesystem.
                opaque = hashlib.sha256(
                    f"{activity.moodle_cmid}:{target['moodle_user_id']}".encode()
                ).hexdigest()[:12]
                row_dir = destination / f"submission-{index:03d}-{opaque}"
                row_dir.mkdir()
                try:
                    artifacts = fetch_artifacts_on_page(
                        context, page, host=host,
                        moodle_user_id=target["moodle_user_id"], destination=row_dir)
                except InventoryRefused:
                    if not pending_only:
                        raise
                    unreadable.append(target["full_name"])
                    continue
                if [item["original_name"] for item in artifacts] != target["file_names"]:
                    raise InventoryRefused(
                        "Downloaded filenames no longer match the freshly read row.")
                downloads.append({
                    "ok": True,
                    "course_id": course.id,
                    "activity_id": activity.id,
                    "moodle_cmid": activity.moodle_cmid,
                    "activity_name": activity.name,
                    "description": str(meta.get("description") or "").strip(),
                    "deadline": meta.get("deadline") or "",
                    "participants": meta["participants"] or len(rows),
                    "moodle_user_id": target["moodle_user_id"],
                    "full_name": target["full_name"],
                    "email": target["email"],
                    "submitted_at": target["submitted_at"],
                    "current_grade": target["current_grade"],
                    "current_comment": target["current_comment"],
                    "file_names": target["file_names"],
                    "artifacts": artifacts,
                })
                step(f"Downloaded {index}/{len(targets)} submitted row(s) privately…")

            step("Private submission batch download complete.")
            return {
                "ok": True,
                "course_id": course.id,
                "activity_id": activity.id,
                "moodle_cmid": activity.moodle_cmid,
                "activity_name": activity.name,
                "description": str(meta.get("description") or "").strip(),
                "deadline": meta.get("deadline") or "",
                "participants": meta["participants"] or len(rows),
                "maximum_points": maximum,
                "inventory_rows": rows,
                "downloads": downloads,
                "unreadable": unreadable,
            }
        finally:
            browser.close()


def scheduled_targets(rows, starts_after, closes_at):
    from musai.coursedates.late_windows import submission_time

    targets, unreadable = [], []
    for row in rows:
        submitted = submission_time(row["submitted_at"])
        if submitted is None:
            unreadable.append(row["full_name"])
        elif submitted <= closes_at and (starts_after is None or submitted > starts_after):
            if row["current_comment"]:
                unreadable.append(row["full_name"])
            else:
                targets.append(row)
    return targets, unreadable


def download_submission(
    *,
    course,
    activity,
    identity,
    destination: Path,
    moodle_user_id: Optional[str] = None,
    allow_existing: bool = False,
    headless: bool = True,
    on_step: Optional[Callable[[str], None]] = None,
) -> dict:
    """Fresh-read and download one submitted row's image files into ``destination``.

    Filenames on disk are opaque hashes, so a temp-directory listing does not expose a student
    name, email, Moodle id, or the student's original filename.
    """
    if not course.moodle_course_id or not activity.moodle_cmid:
        raise InventoryRefused("The course and assignment must both be mapped to Moodle.")
    if activity.course_id != course.id:
        raise InventoryRefused("The activity does not belong to this course.")
    destination = Path(destination).resolve()
    if not destination.is_dir():
        raise InventoryRefused("The private artifact destination does not exist.")

    def step(message: str) -> None:
        if on_step:
            on_step(message)

    ensure_subprocess_capable_loop()
    step("Signing in and re-reading the submitted row…")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        try:
            context = browser.new_context(accept_downloads=False)
            portal = context.new_page()
            page, host = enter_course(
                context, portal, str(course.moodle_course_id), identity=identity)
            expected = _expected_host(course)
            if expected and host != expected:
                raise InventoryRefused(
                    f"Course mapping says {expected}, but Moodle opened {host}.")

            meta = read_meta_on_page(page, host=host, activity=activity)
            rows = read_rows_on_page(
                page, host=host, activity=activity, participants=meta["participants"])
            inventory = {
                "ok": True,
                "course_id": course.id,
                "activity_id": activity.id,
                "moodle_cmid": activity.moodle_cmid,
                "activity_name": activity.name,
                "description": str(meta.get("description") or "").strip(),
                "deadline": meta.get("deadline") or "",
                "participants": meta["participants"] or len(rows),
                "rows": rows,
            }
            if moodle_user_id is None:
                target = choose_single_ungraded_submission(inventory)
            else:
                matches = [row for row in rows
                           if row["moodle_user_id"] == str(moodle_user_id)]
                if len(matches) != 1:
                    raise InventoryRefused("The requested Moodle student row is not unique.")
                target = matches[0]
                _accept_target(target, allow_existing=allow_existing)

            uid = target["moodle_user_id"]
            step(f"Downloading {len(target['file_names'])} submitted file(s) privately…")
            artifacts = fetch_artifacts_on_page(
                context, page, host=host, moodle_user_id=uid, destination=destination)

            if [item["original_name"] for item in artifacts] != target["file_names"]:
                raise InventoryRefused(
                    "The downloaded filenames no longer match the freshly read row.")
            step("Private submission download complete.")
            return {
                "ok": True,
                "course_id": course.id,
                "activity_id": activity.id,
                "moodle_cmid": activity.moodle_cmid,
                "activity_name": activity.name,
                "description": inventory["description"],
                "deadline": inventory["deadline"],
                "participants": inventory["participants"],
                "moodle_user_id": uid,
                "full_name": target["full_name"],
                "email": target["email"],
                "submitted_at": target["submitted_at"],
                "current_grade": target["current_grade"],
                "current_comment": target["current_comment"],
                "file_names": target["file_names"],
                "artifacts": artifacts,
            }
        finally:
            browser.close()
