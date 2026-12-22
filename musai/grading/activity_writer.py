"""Verified Moodle quick-grade writer for the deterministic no-submission batch.

This writer does one deliberately narrow thing: assign ``0`` to the exact students whose
fresh Moodle rows still say *no submission* and still have no grade.  It never grades submitted
work, never changes feedback, never overwrites an existing grade, and never retries a save.

The dry-run plan is a snapshot of the complete roster.  A second fresh read must have the same
fingerprint immediately before any field is filled; one new submission, enrolment or grade
refuses the whole batch rather than applying a stale subset.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

from musai.automation._loop import ensure_subprocess_capable_loop
from musai.grading.activity_grader import (
    InventoryRefused,
    open_mapped_course,
    read_meta_on_page,
    read_rows_on_page,
)


MONTHS = {
    "january": 1, "enero": 1,
    "february": 2, "febrero": 2,
    "march": 3, "marzo": 3,
    "april": 4, "abril": 4,
    "may": 5, "mayo": 5,
    "june": 6, "junio": 6,
    "july": 7, "julio": 7,
    "august": 8, "agosto": 8,
    "september": 9, "septiembre": 9,
    "october": 10, "octubre": 10,
    "november": 11, "noviembre": 11,
    "december": 12, "diciembre": 12,
}


def _fold(value: str) -> str:
    flat = unicodedata.normalize("NFKD", value or "")
    return "".join(ch for ch in flat if not unicodedata.combining(ch)).casefold()


def parse_deadline(value: str, *, timezone: str) -> Optional[datetime]:
    """Parse the bilingual long date of Moodle's assignment page, with a 24-hour or an AM/PM clock."""
    text = _fold(value)
    match = re.search(
        r"(\d{1,2})\s+(?:de\s+)?([a-z]+)\s+(?:de\s+)?(\d{4})\D+(\d{1,2}):(\d{2})\s*([ap]\.?\s?m\b)?",
        text,
    )
    if not match:
        return None
    day, month_name, year, hour, minute, half = match.groups()
    hour = int(hour)
    if half and 1 <= hour <= 12:
        hour = hour % 12 + (12 if half[0] == "p" else 0)
    month = MONTHS.get(month_name)
    if month is None:
        return None
    try:
        return datetime(int(year), month, int(day), hour, int(minute),
                        tzinfo=ZoneInfo(timezone))
    except (ValueError, KeyError):
        return None


def _roster_fingerprint(inventory: dict) -> str:
    rows = [{
        "moodle_user_id": row.get("moodle_user_id"),
        "email": row.get("email"),
        "status": row.get("status"),
        "submitted_at": row.get("submitted_at"),
        "file_names": row.get("file_names") or [],
        "current_grade": row.get("current_grade"),
    } for row in inventory.get("rows") or []]
    payload = {
        "activity_id": inventory.get("activity_id"),
        "moodle_cmid": inventory.get("moodle_cmid"),
        "deadline": inventory.get("deadline"),
        "rows": sorted(rows, key=lambda row: str(row["moodle_user_id"])),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def build_zero_plan(inventory: dict, *, timezone: str,
                    now: Optional[datetime] = None) -> dict:
    """A JSON-safe dry run: all and only ungraded no-submission rows become proposed zeroes."""
    if not inventory.get("ok"):
        raise InventoryRefused("A complete assignment inventory is required for a zero plan.")
    targets, existing = [], []
    for row in inventory.get("rows") or []:
        if row.get("status") != "missing":
            continue
        shaped = {
            "moodle_user_id": str(row.get("moodle_user_id") or ""),
            "full_name": str(row.get("full_name") or ""),
            "email": str(row.get("email") or ""),
            "current_grade": str(row.get("current_grade") or ""),
            "proposed_grade": "0",
        }
        if shaped["current_grade"]:
            existing.append(shaped)
        else:
            targets.append(shaped)

    deadline = parse_deadline(str(inventory.get("deadline") or ""), timezone=timezone)
    zone = ZoneInfo(timezone)
    current = now or datetime.now(zone)
    if current.tzinfo is None:
        current = current.replace(tzinfo=zone)
    return {
        "ok": True,
        "mode": "zero_dryrun",
        "outcome": "planned",
        "course_id": inventory.get("course_id"),
        "activity_id": inventory.get("activity_id"),
        "moodle_cmid": inventory.get("moodle_cmid"),
        "activity_name": inventory.get("activity_name"),
        "deadline": inventory.get("deadline") or "",
        "deadline_iso": deadline.isoformat() if deadline else "",
        # A date that can't be read counts as not passed yet: early zeroes always ask.
        "before_deadline": bool(str(inventory.get("deadline") or "").strip()) and (
            deadline is None or current < deadline),
        "participants": inventory.get("participants"),
        "target_count": len(targets),
        "already_graded_missing_count": len(existing),
        "submitted_count": sum(1 for row in inventory.get("rows") or []
                               if row.get("status") == "submitted"),
        "other_count": sum(1 for row in inventory.get("rows") or []
                           if row.get("status") == "other"),
        "targets": targets,
        "already_graded_missing": existing,
        "roster_fingerprint": _roster_fingerprint(inventory),
    }


def _zero(value: str) -> bool:
    try:
        return Decimal((value or "").strip().replace(",", ".")) == 0
    except InvalidOperation:
        return False


#: Moodle's one "save quick grades" button: named in older versions, unnamed in the sticky footer of newer
#: ones (measured on virtual3, December 21, 2026).
SAVE_CONTROL = '[name="savequickgrades"], [data-region="quick-grading-save"] button[type="submit"]'

#: Turns "Notify student" off in the save button's own form and says whether the form now sends exactly "no".
#: Moodle ticks it by default, and some versions read a missing value as yes, so the "0" is always sent.
_MUTE_JS = """button => {
  const form = button.form, name = 'sendstudentnotifications';
  if (!form) return false;
  for (const field of [...form.elements].filter(field => field.name === name)) {
    if (field.type === 'checkbox' || field.type === 'radio') field.checked = false;
    field.disabled = true;
  }
  const no = document.createElement('input');
  no.type = 'hidden'; no.name = name; no.value = '0';
  form.append(no);
  const sent = new FormData(form).getAll(name);
  return sent.length === 1 && sent[0] === '0';
}"""


def save_once(page, save) -> bool:
    """Click Moodle's quick-grade save once, with student notifications off. True when the answer timed out:
    the caller's fresh read decides what was saved, never a second click."""
    if not save.evaluate(_MUTE_JS):
        raise InventoryRefused("Moodle's student notifications could not be turned off, so nothing was saved.")
    try:
        with page.expect_navigation(wait_until="domcontentloaded", timeout=60000):
            save.click()
    except PWTimeout:
        return True
    return False


def prepare_zero_form(page, target_ids: list[str]):
    """Fill only the approved grade inputs; return their form and its one save control."""
    if not target_ids:
        raise InventoryRefused("There are no approved zero-grade targets.")
    first = page.locator(f'input[name="quickgrade_{target_ids[0]}"]')
    if first.count() != 1:
        raise InventoryRefused("The first approved quick-grade field is no longer unique.")
    form = first.locator("xpath=ancestor::form[1]")
    save = form.locator(SAVE_CONTROL)
    if save.count() != 1:
        raise InventoryRefused(
            "The approved rows do not have one quick-grading save control.")
    for user_id in target_ids:
        grade = form.locator(f'input[name="quickgrade_{user_id}"]')
        if grade.count() != 1 or (grade.input_value() or "").strip():
            raise InventoryRefused(
                f"quickgrade_{user_id} changed after the fresh-page check.")
        grade.fill("0")
    return form, save


def write_zero_plan(
    *,
    course,
    activity,
    identity,
    expected_plan: dict,
    timezone: str,
    allow_before_deadline: bool = False,
    headless: bool = True,
    on_step: Optional[Callable[[str], None]] = None,
) -> dict:
    """Apply one approved plan once, then verify it from a freshly fetched grading page."""
    if expected_plan.get("mode") != "zero_dryrun":
        raise InventoryRefused("The approved job is not a no-submission zero dry run.")
    if (int(expected_plan.get("course_id") or 0) != int(course.id) or
            int(expected_plan.get("activity_id") or 0) != int(activity.id) or
            int(expected_plan.get("moodle_cmid") or 0) != int(activity.moodle_cmid or 0)):
        raise InventoryRefused("The approved plan belongs to a different course or activity.")

    def step(message: str) -> None:
        if on_step:
            on_step(message)

    ensure_subprocess_capable_loop()
    step("Re-reading Moodle before touching any grade field…")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        try:
            context = browser.new_context(accept_downloads=False)
            page, host = open_mapped_course(context, course, identity)
            expected_host = (course.moodle_server or "").strip().lower()
            if expected_host:
                expected_host = (expected_host if "." in expected_host
                                 else f"{expected_host}.uach.mx")
                if host != expected_host:
                    raise InventoryRefused(
                        f"Course mapping says {expected_host}, but Moodle opened {host}.")

            meta = read_meta_on_page(page, host=host, activity=activity)
            rows = read_rows_on_page(
                page, host=host, activity=activity, participants=meta["participants"])
            inventory = {
                "ok": True,
                "course_id": course.id,
                "activity_id": activity.id,
                "moodle_cmid": activity.moodle_cmid,
                "activity_name": activity.name,
                "deadline": meta["deadline"],
                "participants": meta["participants"] or len(rows),
                "rows": rows,
            }
            current_plan = build_zero_plan(inventory, timezone=timezone)
            if current_plan["roster_fingerprint"] != expected_plan.get("roster_fingerprint"):
                return {
                    "ok": True, "mode": "zero_apply", "outcome": "refused",
                    "reason": "The Moodle roster, submission states, files or grades changed "
                              "since the dry run. Refresh and review a new plan.",
                    "expected_count": expected_plan.get("target_count", 0),
                    "current_count": current_plan["target_count"],
                }
            if current_plan["before_deadline"] and not allow_before_deadline:
                return {
                    "ok": True, "mode": "zero_apply", "outcome": "refused",
                    "reason": "The assignment deadline has not passed. Early zeroes require "
                              "the separate confirmation.",
                    "target_count": current_plan["target_count"],
                }
            target_ids = [row["moodle_user_id"] for row in current_plan["targets"]]
            if not target_ids:
                return {
                    "ok": True, "mode": "zero_apply", "outcome": "refused",
                    "reason": "There are no ungraded no-submission rows left to save.",
                    "target_count": 0,
                }

            _form, save = prepare_zero_form(page, target_ids)

            step(f"Saving {len(target_ids)} zero grades once…")
            # On a timeout, never retry. Verification below decides whether the intended values
            # are visible; if it cannot, the result remains unknown.
            save_timed_out = save_once(page, save)

            step("Verifying every intended zero on a freshly fetched grading page…")
            verified_rows = read_rows_on_page(
                page, host=host, activity=activity, participants=meta["participants"])
            by_id = {row["moodle_user_id"]: row for row in verified_rows}
            verified = [uid for uid in target_ids
                        if uid in by_id and _zero(by_id[uid]["current_grade"])]
            missing = [uid for uid in target_ids if uid not in set(verified)]
            outcome = "saved" if not missing else "unknown"
            return {
                "ok": True,
                "mode": "zero_apply",
                "outcome": outcome,
                "target_count": len(target_ids),
                "verified_count": len(verified),
                "unverified_count": len(missing),
                "verified_user_ids": verified,
                "unverified_user_ids": missing,
                "save_timed_out": save_timed_out,
                "before_deadline": current_plan["before_deadline"],
                "deadline": current_plan["deadline"],
                "roster_fingerprint": current_plan["roster_fingerprint"],
            }
        finally:
            browser.close()
