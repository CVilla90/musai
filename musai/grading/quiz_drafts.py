"""Read unpublished text-essay marks from Moodle's manual grading queue and draft suggestions."""

import hashlib
import json
import math
import re
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import sync_playwright

from musai.automation._loop import ensure_subprocess_capable_loop
from musai.grading.activity_grader import InventoryRefused
from musai.grading import assignment_drafts, student_work, videos
from musai.grading.activity_submission import CANT, fetch_heard, matricula_from_identity, open_mapped_course
from musai.moodle_spaces import course_host
from musai.sega_periods import normalized

_GROUPS = """() => ({
  identified: Boolean(document.querySelector('.toggleincludeauto')),
  links: [...document.querySelectorAll('#questionstograde td a.gradetheselink')]
    .map(link => {
      const query = new URL(link.href).searchParams;
      return {slot: query.get('slot'), question: query.get('qid'), grade: query.get('grade'),
        count: /^([0-9]+)\\b/.exec(link.closest('td').textContent.trim())?.[1]};
    })
})"""
_ANSWERS = r"""() => {
  const form = document.querySelector('#manualgradingform');
  if (!form) return null;
  const ids = form.querySelector('[name="qubaids"]')?.value.split(',') || [];
  const answers = [...form.querySelectorAll('.que')].map(question => {
    const mark = question.querySelector('input[name$="-mark"]');
    const id = /^q([0-9]+):([0-9]+)_-mark$/.exec(mark?.name || '');
    const evidence = question.querySelector('.answer .qtype_essay_response');
    const previous = question.previousElementSibling;
    const heading = previous?.matches('h4') ? previous : previous?.querySelector(':scope > h4');
    const text = element => element?.innerText.trim() || '';
    // What isn't words, as Moodle wrote it: its player rebuilds a recording into a box full of buttons.
    const media = element => {
      const made = document.createElement('div');
      for (const item of element?.querySelectorAll('audio, video, source, img, iframe, embed, object, a[href]') || []) {
        const copy = document.createElement(item.matches('source') ? item.parentElement.localName : item.localName);
        for (const name of ['src', 'data', 'href', 'class', 'data-setup-lazy']) if (item.getAttribute(name)) copy.setAttribute(name, item.getAttribute(name));
        if (['src', 'data', 'href', 'data-setup-lazy'].some(name => copy.hasAttribute(name))) made.append(copy);
      }
      return made.innerHTML;
    };
    const words = element => {
      if (!element?.querySelector('audio, video')) return text(element);
      const copy = element.cloneNode(true);
      copy.querySelectorAll('.mediaplugin, .video-js, audio, video').forEach(player => player.remove());
      document.body.append(copy);
      const typed = text(copy);
      copy.remove();
      return typed;
    };
    return {id: id?.[1], slot: id?.[2], grade: mark?.value,
      comment: question.querySelector('textarea[name$="_-comment"]')?.value.trim() || '',
      sequence: id && form.elements.namedItem(mark.name.replace(/-mark$/, ':sequencecheck'))?.value,
      max: question.querySelector('input[name$="-maxmark"]')?.value,
      heading: text(heading).replace(/\s+/g, ' '),
      prompt: text(question.querySelector('.qtext')), guide: text(question.querySelector('.graderinfo')),
      answer: evidence?.matches('textarea') ? evidence.value.trim() : words(evidence),
      media: media(question.querySelector('.answer')),
      attached: [...question.querySelectorAll('.attachments a[href]')].map(link => link.href),
      simple: question.classList.contains('essay') && !question.querySelector('.qtext img')};
  });
  return {ids, answers};
}"""
#: Where Moodle keeps what a student records or pastes in an essay, and what they attach to it.
FILES = "/question/response_"
_HEADING = re.compile(r"^Attempt number (\d+) for (.+?)(?: \(([^()]*)\))?$", re.I)


def _report_page(browser_page, host, course, activity, **values):
    params = urlencode({"id": activity.moodle_cmid, "mode": "grading", "lang": "en", **values})
    browser_page.goto(f"https://{host}/mod/quiz/report.php?{params}", wait_until="domcontentloaded", timeout=30000)
    url = urlsplit(browser_page.url)
    query = parse_qs(url.query)
    if (url.scheme != "https" or url.hostname != host or url.path != "/mod/quiz/report.php"
            or query.get("id") != [str(activity.moodle_cmid)] or query.get("mode") != ["grading"]
            or not browser_page.locator(f"body.cmid-{activity.moodle_cmid}.course-{course.moodle_course_id}").count()):
        raise InventoryRefused("Moodle returned a different quiz report.")


def select_answers(answers, student):
    candidates = []
    for answer in answers:
        match = _HEADING.fullmatch(answer["heading"])
        if not match:
            continue
        attempt, name, identity = match.groups()
        labels = {normalized(name), *(normalized(part).removeprefix("A") for part in (identity or "").split(","))}
        if not student or normalized(student) in labels:
            candidates.append({**answer, "student": name, "attempt": attempt,
                               "matricula": matricula_from_identity(identity or "")})
    if student and len({answer["id"] for answer in candidates}) > 1:
        raise InventoryRefused("More than one pending attempt matched the student's name. Review in Moodle.")
    return candidates


def with_files(answer, host):
    """The answer with `files`, the addresses of what the student recorded, pasted or attached. It stops being
    `simple` when there is something else in it, like a video from another site."""
    work = student_work.read(answer.get("media") or "", host=host, area=FILES)
    attached = answer.get("attached") or []
    seen = not work.unseen and all(student_work.own(url, host, FILES) for url in attached)
    linked = videos.found(answer.get("answer") or "")
    return {**answer, "files": list(dict.fromkeys(work.files + linked + attached)), "simple": answer["simple"] and seen}


def response_fingerprint(answer):
    parts = [answer.get(key) for key in ("id", "slot", "max", "heading", "prompt", "guide", "answer")]
    parts += [answer["files"]] if answer.get("files") else []
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def report_groups(page, host, course, activity, grade):
    _report_page(page, host, course, activity)
    report = page.evaluate(_GROUPS)
    if not report["identified"]:
        raise InventoryRefused("Moodle did not return its manual grading report.")
    groups = {}
    for group in report["links"]:
        if group.get("grade") != grade:
            continue
        if not all(str(group.get(key) or "").isdigit() for key in ("slot", "question", "count")):
            raise InventoryRefused("The manual grading report is incomplete.")
        key = group["slot"], group["question"]
        if key in groups:
            raise InventoryRefused("The manual grading report lists a question more than once.")
        groups[key] = int(group["count"])
    return groups


def response_page(page, host, course, activity, slot, question, *, grade, index):
    _report_page(page, host, course, activity, slot=slot, qid=question, grade=grade, page=index, pagesize=20, order="date")
    response = page.evaluate(_ANSWERS)
    if not response:
        raise InventoryRefused("Moodle did not provide the expected grading form.")
    answers = response["answers"]
    ids = [answer["id"] for answer in answers]
    if (not ids or len(ids) != len(set(ids)) or set(ids) != set(response["ids"])
            or any(not str(answer["id"] or "").isdigit() or answer["slot"] != slot for answer in answers)):
        raise InventoryRefused("Moodle could not verify the exact quiz responses on this page.")
    return [with_files(answer, host) for answer in answers]


def _verify_quiz_closed(page, course, activity, host, closes_at):
    from musai.coursedates.apply import _FORM_IDENTITY_JS, _READ_FIELD_JS, _as_datetime
    from musai.coursedates.late_windows import _local

    page.goto(f"https://{host}/course/modedit.php?update={activity.moodle_cmid}",
              wait_until="domcontentloaded", timeout=30000)
    identity = page.evaluate(_FORM_IDENTITY_JS)
    if (str(identity.get("course")) != str(course.moodle_course_id)
            or str(identity.get("update")) != str(activity.moodle_cmid)
            or identity.get("modulename") != "quiz"):
        raise InventoryRefused("Moodle could not verify the quiz settings for this course.")
    actual_close = _as_datetime(page.evaluate(_READ_FIELD_JS, "timeclose"))
    if actual_close is None or actual_close > _local(closes_at):
        raise InventoryRefused("Set a Moodle quiz close time at or before the grading deadline.")


def draft(*args, **kwargs):
    with tempfile.TemporaryDirectory(prefix="musai-quiz-drafts-") as folder:
        return _draft(Path(folder), *args, **kwargs)


def _draft(folder, course, activity, identity, *, owner, is_admin, student, on_step, for_save=False,
           closes_at=None, allowed_matriculas=None, for_student=False):
    ensure_subprocess_capable_loop()
    collected = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            context = browser.new_context(accept_downloads=False)
            expected_host = course_host(course)
            page, host = open_mapped_course(context, course, identity)
            if host != expected_host:
                raise InventoryRefused("Moodle opened a different course space.")
            if closes_at is not None:
                _verify_quiz_closed(page, course, activity, host, closes_at)
            groups = report_groups(page, host, course, activity, "needsgrading")
            seen = set()
            for (slot, question), pending in groups.items():
                on_step(f"Reading pending quiz responses for question {slot}…")
                for page_no in range(math.ceil(pending / 20)):
                    answers = response_page(page, host, course, activity, slot, question, grade="needsgrading", index=page_no)
                    if len(answers) != min(20, pending - page_no * 20):
                        raise InventoryRefused("Pending responses changed while Moodle was being read. Run a fresh draft.")
                    for answer in answers:
                        key = (answer["id"], answer["slot"])
                        if key in seen:
                            raise InventoryRefused("Moodle could not verify the exact pending quiz responses.")
                        seen.add(key)
                        collected.append({**answer, "question": question})
            candidates = select_answers(collected, student)
            if allowed_matriculas is not None:
                candidates = [answer for answer in candidates if answer["matricula"] in allowed_matriculas]
            for answer in candidates:
                if answer.get("files") and answer["simple"]:
                    try:
                        answer["own"] = fetch_heard(context, [answer["files"]], host=host, area=FILES, destination=folder)[0]
                    except CANT as exc:
                        answer["problem"] = str(exc)
        finally:
            browser.close()
    if student and not candidates:
        return {"plans": [], "unavailable": [], "state": "student_not_found"}
    plans, unavailable, inferred = [], [], {}
    for index, answer in enumerate(candidates, 1):
        label = f"{answer['student']} · Q{answer['slot']} · attempt {answer['attempt']}"
        try:
            maximum, own = float(answer["max"] or 0), answer.get("own") or []
            if answer.get("problem"):
                raise ValueError(answer["problem"])
            if (not answer["simple"] or not (answer["answer"] or own) or not answer["prompt"] or answer["grade"]
                    or not math.isfinite(maximum) or maximum <= 0):
                raise ValueError("Review this response in Moodle. This draft view supports ungraded text essays.")
            if len(answer["answer"]) > 32000:
                raise ValueError("Open this longer response in Moodle to assess it.")
            if for_save and (not answer["matricula"] or not str(answer.get("sequence") or "").isdigit()):
                raise ValueError("Moodle did not provide the verified student and response identifiers needed to save this mark.")
            on_step(f"Drafting quiz response {index} of {len(candidates)}…")
            guide = answer["guide"] or activity.rubric or inferred.get(answer["question"], "")
            work = [answer["answer"]] if answer["answer"] else []
            own, = videos.handed_in([own], f"{answer['prompt']}\n{answer['guide'] or activity.rubric or ''}",
                                    student_work.count(answer["answer"]))
            result = assignment_drafts.review_evidence(
                answer["prompt"], guide, work + assignment_drafts.evidence(own), owner=owner, is_admin=is_admin,
                spoken=assignment_drafts.spoken(own), **({"for_student": True} if for_student else {}))
            if not guide and result.criteria:
                inferred[answer["question"]] = "\n".join(result.criteria)
            if result.score_percent is None:
                raise ValueError(result.feedback)
            plan = {"full_name": label, "proposed_grade": round(maximum * result.score_percent / 100, 2),
                    "maximum_points": maximum, "proposed_feedback": result.feedback,
                    "criteria": [{"label": rule} for rule in result.criteria],
                    **assignment_drafts.heard(result, own), **({"for_student": True} if for_student else {})}
            if for_save:
                plan.update(matricula=answer["matricula"], usage_id=answer["id"], slot=answer["slot"],
                            question=answer["question"], sequence=answer["sequence"],
                            evidence_hash=response_fingerprint(answer), instructor_note=result.instructor_note)
            plans.append(plan)
        except (ValueError, TypeError) as exc:
            unavailable.append({"name": label, "reason": str(exc), "matricula": answer["matricula"]})
    hidden_labels = sum(not _HEADING.fullmatch(answer["heading"]) for answer in collected)
    if not student and hidden_labels:
        unavailable.append({"name": f"{hidden_labels} quiz responses", "reason": "Moodle did not identify the attempts."})
    return {"plans": plans, "unavailable": unavailable, "inferred_criteria": bool(inferred)}
