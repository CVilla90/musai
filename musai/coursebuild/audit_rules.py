"""What an audit tells the professor, decided from what was read (`audit_look.Look`). No AI and no Moodle here.

The rules hold for any subject. Each finding says what a student meets and, when MUS+AI can do it, the request that fixes it.
Something the professor chose on purpose is never called an error: only `FIX` is for what fails for a student.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
import re

from musai.coursebuild.audit_look import Look, linked_activity, linked_tab, moment
from musai.coursebuild.practice import LONGEST_NAME, is_exam
from musai.coursedates import breaks

FIX, BETTER, IDEA = "fix", "better", "idea"

#: key: (level, one line, several lines, the request that fixes it or "").
#: `{names}` are the first few; `{count}`, how many. A request that ends in a space waits for the professor's own words.
SAYS = {
    "answers_leak": (FIX, "Students can see the right answers of {names} while others can still take it.",
                     "Students can see the right answers of these exams while others can still take them: {names}.",
                     "Show the right answers only when the exam closes: {names}"),
    "answers_never": (FIX, "{names} shows its right answers when it closes, but it has no closing date, so they never appear.",
                      "These exams show their right answers when they close, but they have no closing date: {names}.",
                      "Set this closing date for {names}: "),
    "backwards": (FIX, "{names} closes before it opens.", "These activities close before they open: {names}.",
                  "Set these opening and closing dates for {names}: "),
    "old_dates": (FIX, "{names} closed before this course starts. The date may be from another term.",
                  "{count} activities closed before this course starts. Their dates may be from another term: {names}.",
                  "Move the dates of this course to the new term. Classes start on "),
    "past": (BETTER, "{names} already closed. To teach this course again, it needs new dates.",
             "{count} activities already closed. To teach this course again, they need new dates.",
             "Move the dates of this course to the new term. Classes start on "),
    "broken": (FIX, "A picture doesn't show in {names}.", "Pictures don't show in: {names}.", ""),
    "missing": (FIX, "A link no longer opens, in {names}.", "Links no longer open, in: {names}.", ""),
    "video": (FIX, "A YouTube video can't be played in the course, in {names}. It may be private or removed.",
              "YouTube videos can't be played in the course, in: {names}. They may be private or removed.", ""),
    "doors": (FIX, "In {names}, a link leads to something students can't open.",
              "Links lead to something students can't open, in: {names}.", ""),
    "leftover": (FIX, "Some code shows as text in {names}.", "Some code shows as text in: {names}.", ""),
    "sideways": (FIX, "On a phone, {names} is wider than the screen.", "On a phone, these pages are wider than the screen: {names}.", ""),
    "exam_limits": (BETTER, "{names} is missing: {what}.",
                    "These exams are missing something ({what}): {names}.", "Set the {what} for {names}: "),
    "no_dates": (BETTER, "{names} counts for the grade and has no closing date, so Moodle doesn't remind students.",
                 "{count} activities count for the grade and have no closing date, so Moodle doesn't remind students: {names}.",
                 "Set this closing date for {names}: "),
    "after_end": (BETTER, "{names} closes after the course ends.", "{count} activities close after the course ends: {names}.",
                  "Set this closing date for {names}: "),
    "in_break": (BETTER, "{names} closes in the spring break.", "{count} activities close in the spring break: {names}.",
                 "Set this closing date for {names}: "),
    "same_day": (BETTER, "", "{count} activities close on the same day, {day}. Some weeks of students are empty and one is full.", ""),
    "criteria": (BETTER, "{names} doesn't say how it is graded.", "{count} assignments don't say how they are graded: {names}.", ""),
    "long_names": (BETTER, "The name of {names} takes several lines on a phone.",
                   "{count} names take several lines on a phone, such as {names}.", "Give shorter names, of 36 letters at most, to these activities: {names}"),
    "empty_tabs": (BETTER, "The tab {names} is empty.", "These tabs are empty: {names}.", "Hide these empty tabs: {names}"),
    "small": (BETTER, "On a phone, some text is very small in {names}.", "On a phone, some text is very small in: {names}.", ""),
    "pale": (BETTER, "Some text is hard to read, its color is close to the background's, in {names}.",
             "Some text is hard to read, its color is close to the background's, in: {names}.", ""),
    "silent": (BETTER, "A picture has no description for students who can't see it, in {names}.",
               "Pictures have no description for students who can't see them, in: {names}.", ""),
    "welcome": (IDEA, "A welcome: who you are and where to start. It can be a letter, a list of first steps, or questions and answers.", "",
                "Add a welcome in the first tab, with who I am and where to start. Style: "),
    "guide": (IDEA, "A page with how the course is graded. It can be a table, a timeline of the partials, or a list of what counts.", "",
              "Add a page that explains how this course is graded. Style: "),
    "practice": (IDEA, "A practice quiz before each exam, with as many attempts as students want and answers right away.", "",
                 "Add a practice quiz before the first exam, with unlimited attempts, about "),
    "questions": (IDEA, "A place to ask: a forum where one answer helps everyone.", "", "Add a forum for questions about the course"),
}

_GUIDE = re.compile(r"c[oó]mo se califica|evaluaci[oó]n|encuadre|r[uú]brica|criterios|programa|s[ií]labo|temario|grading|graded|"
                    r"syllabus|course guide|gu[ií]a del curso|about the course|start here|empieza aqu[ií]|inicio", re.I)
_NEWS = re.compile(r"^(?:avisos|anuncios|announcements|news|noticias|novedades)", re.I)
_WELCOME = re.compile(r"bienvenid|welcome|inicio|start here|empieza|presentaci[oó]n|introduc", re.I)
SHOWN = 3  # names in a sentence
MANY = 6  # closings on one day worth a word
IDEAS = 3
OVER = timedelta(days=14)


@dataclass(frozen=True)
class Finding:
    key: str
    names: tuple = ()
    what: tuple = ()
    day: datetime | None = None

    @property
    def level(self) -> str:
        return SAYS[self.key][0]


def _unique(names) -> tuple:
    return tuple(dict.fromkeys(name for name in names if name))


def _graded(form: dict) -> bool:
    """It gives a grade students are waiting for. A quiz with unlimited attempts is practice."""
    if form.get("modulename") == "quiz":
        return form.get("attempts") not in (None, "", "0") or is_exam(form.get("name", ""))
    return form.get("grade[modgrade_type]") in ("point", "scale")


def _minutes(form: dict) -> bool:
    return form.get("timelimit[enabled]", "1") != "0" and str(form.get("timelimit[number]") or "0") not in ("0", "")


def findings(look: Look, *, now: datetime | None = None) -> list[Finding]:
    """What is worth telling, the most serious first."""
    now = now or datetime.now()
    forms, by_id = look.forms, {a["id"]: a for a in look.activities}
    hidden_tabs = {s["number"] for s in look.sections if not s["visible"]}
    exams = {cmid: form for cmid, form in forms.items() if form.get("modulename") == "quiz" and is_exam(form.get("name", ""))}
    closes = {cmid: moment(form, "timeclose") if form["modulename"] == "quiz" else moment(form, "duedate") or moment(form, "cutoffdate")
              for cmid, form in forms.items()}
    opens = {cmid: moment(form, "timeopen" if form["modulename"] == "quiz" else "allowsubmissionsfromdate") for cmid, form in forms.items()}
    name = lambda cmid: forms[cmid].get("name") or by_id.get(cmid, {}).get("name", "")
    found: list[Finding] = []

    def add(key, names=(), **more):
        names = _unique(names)
        if names or more:
            found.append(Finding(key, names, **more))

    shows = lambda form, *moments: any(form.get(f"rightanswer{at}") == "1" for at in moments)
    add("answers_leak", (name(c) for c, form in exams.items() if shows(form, "immediately", "open")))
    never = [c for c, form in exams.items() if not closes[c] and shows(form, "closed") and not shows(form, "immediately", "open")]
    add("answers_never", map(name, never))
    add("backwards", (name(c) for c in forms if opens[c] and closes[c] and closes[c] <= opens[c]))
    old = [c for c in forms if closes[c] and look.starts and closes[c] < look.starts]
    add("old_dates", map(name, old))
    where = lambda page: page["name"] or page["where"]
    add("broken", (where(p) for p in look.pages if p["broken"]))
    add("missing", (d["where"] for d in look.dead if d["why"] == "missing"))
    add("video", (d["where"] for d in look.dead if d["why"] == "video"))
    closed_doors = []
    for page in look.pages:
        for url in page["links"]:
            cmid = linked_activity(url, look.origin)
            if (cmid and (cmid not in by_id or not by_id[cmid]["visible"])
                    or linked_tab(url, look.origin, look.course_id) in hidden_tabs):
                closed_doors.append(where(page))
    add("doors", closed_doors)
    add("leftover", (where(p) for p in look.pages if p["leftover"]))
    add("sideways", (where(p) for p in look.pages if p["sideways"] > 8))

    loose: dict = {}
    for cmid, form in exams.items():
        lacks = tuple(word for word, there in (("closing date", closes[cmid]), ("time limit", _minutes(form)),
                                               ("number of attempts", form.get("attempts") not in (None, "", "0"))) if not there)
        if lacks and cmid not in never:
            loose.setdefault(lacks, []).append(name(cmid))
    if loose:
        add("exam_limits", [n for names in loose.values() for n in names], what=_unique(word for lacks in loose for word in lacks))
    dateless = [c for c, form in forms.items() if _graded(form) and not closes[c] and c not in exams]
    add("no_dates", map(name, dateless))
    add("after_end", (name(c) for c in forms if closes[c] and look.ends and closes[c] > look.ends and c not in old))
    dated = {c: when for c, when in closes.items() if when and c not in old}
    past = [c for c, when in dated.items() if when < now - OVER]
    if past and len(past) * 5 >= len(dated) * 4:  # a course that is over; its dates only matter if it is taught again
        add("past", map(name, past))
        dated = {}
    resting = [c for c, when in dated.items() if breaks.spring(when.year)[0] <= when.date() <= breaks.spring(when.year)[1]]
    add("in_break", map(name, resting))
    if dated:
        day, count = Counter(when.date() for when in dated.values()).most_common(1)[0]
        if count >= MANY and count * 2 > len(dated):
            found.append(Finding("same_day", tuple(name(c) for c, when in dated.items() if when.date() == day), day=datetime(day.year, day.month, day.day)))
    add("criteria", (name(c) for c, form in forms.items() if form["modulename"] == "assign" and _graded(form)
                     and not form.get("criteria") and not form.get("advancedgradingmethod_submissions")))
    long = [a["name"] for a in look.activities if a["visible"] and a["module"] != "label" and len(a["name"]) > LONGEST_NAME]
    if len(long) > 2:
        add("long_names", sorted(long, key=len, reverse=True))
    if look.format != "onetopic" or not any(s["text"] for s in look.sections if s["number"]):  # a parent of other tabs is empty on purpose
        add("empty_tabs", (s["name"] for s in look.sections if s["number"] and s["visible"] and not s["count"] and not s["text"]))
    add("small", (where(p) for p in look.pages if p["small"]))
    add("pale", (where(p) for p in look.pages if p["pale"]))
    add("silent", (where(p) for p in look.pages if p["silent"]))

    shown = [a for a in look.activities if a["visible"]]
    labels = [a["name"] for a in shown] + [s["name"] for s in look.sections if s["visible"]]
    missing = []
    if shown:
        if not look.welcome and not any(_WELCOME.search(label) for label in labels):
            missing.append("welcome")
        if not any(_GUIDE.search(label) for label in labels):
            missing.append("guide")
        if exams and not any(f.get("modulename") == "quiz" and f.get("attempts") == "0" and c not in exams for c, f in forms.items()):
            missing.append("practice")
        if not any(a["module"] == "forum" and not _NEWS.search(a["name"]) for a in shown):
            missing.append("questions")
    found += [Finding(key) for key in missing[:IDEAS]]
    order = {FIX: 0, BETTER: 1, IDEA: 2}
    return sorted(found, key=lambda f: order[f.level])
