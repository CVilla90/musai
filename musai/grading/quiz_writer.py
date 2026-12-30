"""Save only current, verified marks through Moodle's manual quiz grading form."""

import math
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as BrowserError, sync_playwright

from musai.automation._loop import ensure_subprocess_capable_loop
from musai.grading import comments
from musai.grading.activity_grader import InventoryRefused
from musai.grading.activity_submission import open_mapped_course
from musai.grading.quiz_drafts import report_groups, response_fingerprint, response_page
from musai.moodle_spaces import course_host


def _mark(value):
    try:
        number = Decimal(str(value).replace(",", "."))
    except (InvalidOperation, ValueError):
        raise InventoryRefused("Moodle returned an invalid quiz mark.") from None
    if not number.is_finite():
        raise InventoryRefused("Moodle returned an invalid quiz mark.")
    return number


def prepare_form(page, host, activity, slot, question, plans):
    form = page.locator("#manualgradingform")
    if form.count() != 1 or (form.get_attribute("method") or "").lower() != "post":
        raise InventoryRefused("Moodle did not provide a unique quiz grading form.")
    action = urlsplit(form.evaluate("form => form.action"))
    query = parse_qs(action.query)
    expected = {"id": str(activity.moodle_cmid), "mode": "grading", "slot": slot, "qid": question,
                "grade": "needsgrading"}
    if (action.scheme, action.netloc, action.path) != ("https", host, "/mod/quiz/report.php") or any(
            query.get(key) != [value] for key, value in expected.items()):
        raise InventoryRefused("The Moodle form targets a different quiz or question.")
    save = form.locator('input[type="submit"], button[type="submit"]')
    if save.count() != 1 or save.get_attribute("formaction") is not None:
        raise InventoryRefused("Moodle did not provide a unique quiz save control.")
    marks = {plan["usage_id"]: str(plan["proposed_grade"]) for plan in plans}
    updated = form.evaluate(r"""(form, {slot, marks}) => {
      const usages = form.elements.namedItem('qubaids');
      const slots = form.elements.namedItem('slots');
      const sesskey = form.elements.namedItem('sesskey');
      if (!usages?.value || slots?.value !== slot || !sesskey?.value ||
          sesskey.value !== window.M?.cfg?.sesskey) return false;
      const ids = new Set(usages.value.split(','));
      const selected = Object.entries(marks).map(([id, mark]) => {
        const field = form.elements.namedItem('q' + id + ':' + slot + '_-mark');
        return {id, mark, field};
      });
      if (!selected.length || selected.some(({id, field}) =>
          !ids.has(id) || !(field instanceof HTMLInputElement) || field.disabled || field.readOnly || field.value)) return false;
      for (const field of form.elements) {
        const response = /^q(\d+):(\d+)_/.exec(field.name || '');
        if (response && (!Object.hasOwn(marks, response[1]) || response[2] !== slot)) field.disabled = true;
      }
      usages.value = selected.map(({id}) => id).join(',');
      for (const item of selected) item.field.value = item.mark;
      return true;
    }""", {"slot": slot, "marks": marks})
    if not updated:
        raise InventoryRefused("The approved quiz marks no longer match the Moodle grading form.")
    return save


def add_comments(page, slot, plans):
    """Put each student's comment in the form `prepare_form` left ready. Returns the attempts that carry one.

    Moodle shows the comment in a text editor, which writes its own content over the box when the form is sent. So the
    box gives its name to a hidden field with our text, and whatever the editor does stays behind. A comment that is
    already there is the professor's: it stays."""
    words = {plan["usage_id"]: comments.to_html(comments.of(plan)) for plan in plans if comments.of(plan)}
    if not words:
        return set()
    return set(page.locator("#manualgradingform").evaluate(r"""(form, {slot, words}) =>
      Object.entries(words).filter(([id, text]) => {
        const name = 'q' + id + ':' + slot + '_-comment';
        const box = form.elements.namedItem(name);
        const format = form.elements.namedItem(name + 'format');
        if (!(box instanceof HTMLTextAreaElement) || box.disabled || box.value.trim() || !format || format.disabled) return false;
        if (format instanceof HTMLSelectElement) format.value = '1';
        if (format.value !== '1') return false;
        const field = document.createElement('input');
        field.type = 'hidden';
        field.name = name;
        field.value = text;
        box.removeAttribute('name');
        form.append(field);
        return true;
      }).map(([id]) => id)""", {"slot": slot, "words": words}))


def _applicable(answer, plan):
    return (answer["simple"] and not answer["grade"] and answer.get("sequence") == plan["sequence"]
            and response_fingerprint(answer) == plan["evidence_hash"])


def save_marks(course, activity, identity, plans, *, on_step):
    groups = defaultdict(dict)
    for plan in plans:
        slot, question, uid = (str(plan.get(key) or "") for key in ("slot", "question", "usage_id"))
        maximum, mark = _mark(plan["maximum_points"]), _mark(plan["proposed_grade"])
        if (not all(value.isdigit() for value in (slot, question, uid, str(plan.get("sequence") or "")))
                or not plan.get("matricula") or not plan.get("evidence_hash") or maximum <= 0
                or not 0 <= mark <= maximum or uid in groups[slot, question]):
            raise InventoryRefused("A proposed quiz mark has missing, duplicated, or out-of-range data.")
        groups[slot, question][uid] = plan

    ensure_subprocess_capable_loop()
    attempted = set()
    verified = set()
    commented = set()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page, host = open_mapped_course(browser.new_context(accept_downloads=False), course, identity)
            if host != course_host(course):
                raise InventoryRefused("Moodle opened a different quiz course space.")
            pending = report_groups(page, host, course, activity, "needsgrading")
            for (slot, question), wanted in groups.items():
                pages = math.ceil(pending.get((slot, question), 0) / 20)
                for index in reversed(range(pages)):
                    try:
                        answers = response_page(page, host, course, activity, slot, question, grade="needsgrading", index=index)
                        batch = [wanted[row["id"]] for row in answers if row["id"] in wanted
                                 and (slot, row["id"]) not in attempted and _applicable(row, wanted[row["id"]])]
                        if not batch:
                            continue
                        save = prepare_form(page, host, activity, slot, question, batch)
                        add_comments(page, slot, batch)
                        on_step(f"Saving Moodle quiz marks for question {slot}…")
                        attempted.update((slot, plan["usage_id"]) for plan in batch)
                        try:
                            with page.expect_navigation(wait_until="domcontentloaded", timeout=30000):
                                save.click(timeout=10000)
                        except BrowserError:
                            break
                    except (InventoryRefused, BrowserError):
                        break

            if attempted:
                on_step("Verifying saved quiz marks in Moodle…")
                try:
                    counts = report_groups(page, host, course, activity, "manuallygraded")
                    for (slot, question), wanted in groups.items():
                        remaining = {uid for uid in wanted if (slot, uid) in attempted}
                        for index in range(math.ceil(counts.get((slot, question), 0) / 20)):
                            if not remaining:
                                break
                            answers = response_page(page, host, course, activity, slot, question,
                                                    grade="manuallygraded", index=index)
                            for row in answers:
                                uid = row["id"]
                                if (uid in remaining and response_fingerprint(row) == wanted[uid]["evidence_hash"]
                                        and _mark(row["grade"]) == _mark(wanted[uid]["proposed_grade"])):
                                    verified.add((slot, uid))
                                    words = comments.of(wanted[uid])
                                    if words and comments.same(row.get("comment"), comments.to_html(words)):
                                        commented.add((slot, uid))
                                    remaining.remove(uid)
                except (InventoryRefused, BrowserError):
                    pass
        finally:
            browser.close()
    return {"saved": [plan for plan in plans if (plan["slot"], plan["usage_id"]) in verified],
            "uncertain": len(attempted - verified), "commented": len(commented)}
