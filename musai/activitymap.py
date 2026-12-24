"""Import a course's activities from Moodle, and propose what each one counts towards.

The cascade `MAPPING_AUTOMATION.md` designed in June, built for the web. Two halves:

**Import.** A course's activities arrive from `coursedates.discover.read_course_structure` —
the same read the Cronograma already does. One browser trip now feeds both tabs, which matters
because that trip costs a page load per tab and a course has fourteen of them.

**Propose.** For every activity that is *not yet mapped*, work through signals from most
reliable to most general and stop at the first hit, recording which one fired and why.

🔴 **Nothing here ever saves a mapping.** A proposal pre-fills the form; the professor presses
Save. That is a deliberate departure from `MAPPING_AUTOMATION.md`'s *"confidence ≥ threshold →
auto-apply"*, and the reason is the standing rule that weights and grades are the owner's
decision: `Activity.partial_id` and `Activity.category` are **inputs to the grade engine**, so
a confidently wrong auto-mapping does not surface as a wrong label, it surfaces as a wrong
grade — weeks later, in SEGA. Pre-fill plus one click costs the professor a second and keeps
every mapping human-confirmed by construction. It also means the guarantee *"never overwrite a
human-confirmed mapping"* needs no `source` column to enforce: proposals are only ever computed
for activities that are still awaiting a decision.

**The signals, in order:**

1. **Memory** — another course this professor owns, of the same subject, where an activity
   with this exact name is already mapped. This is `MAPPING_AUTOMATION`'s "saved template" and
   "sibling replication" collapsed into one mechanism, because they are the same question
   asked of a different course. Deliberately no `MappingTemplate` table: the previous
   semester's course row **is** the template, it is already there, and a table that duplicates
   it is a second copy of the truth that can disagree with the first.
2. **Structure** — the course's own tab strip, through `coursedates.tabmap.guess()`, which
   already encodes the owner's rule (*"everything in Exam 1 tab and before is partial 1"*). The
   tab decides the partial; the module type and the tab's slot decide the category.
3. **Nothing** — left for the human, which is where the whole cascade is allowed to end.

⚠️ No AI step yet. All of the owner's courses and all of Colleague D's were restored from a handful of
`.mbz` masters, so their activity names are identical and signals 1 and 2 resolve them
outright. The AI fallback is worth building the first time a real course fails to classify —
`Proposal.source == ""` is where it plugs in.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Optional

from sqlmodel import Session, select

from musai import i18n
from musai.coursedates import tabmap
from musai.grading import weights
from musai.grading.weights import UNASSIGNED
from musai.models import Activity, ActivityUnassigned, Course, Grade, Partial, Semester
from musai.sega_periods import is_special_period

#: Module types that can reach the gradebook on this Moodle. Everything else in a course —
#: books, pages, URLs, labels, folders, files — is *content*: real, visible to students, and
#: not something a grade is computed from.
#:
#: 🔴 An allow-list rather than a deny-list, and that direction is the point. `Activity` rows
#: are what the grade engine iterates; an unknown module type silently becoming one adds a
#: zero-scored row to a partial and drags every student's average down. A gradable type this
#: list has not heard of shows up as a *missing* activity, which a professor notices, instead
#: of a *phantom* one, which nobody does.
GRADABLE_MODULES = ("quiz", "assign", "forum", "workshop", "lesson")

#: Names that mean "this is the exam", in both languages the courses are written in.
_EXAM_NAME = re.compile(r"\bexams?\b|\bexamen(es)?\b|midterm|\bparcial\b", re.I)


@dataclass(frozen=True)
class Proposal:
    """One suggested mapping, and the evidence for it. Never saved by anything here."""

    activity_id: int
    name: str
    partial_id: Optional[int]
    partial_name: str
    category: str
    source: str        # "memory" | "structure" | "" (nothing to say)
    why: str


def _norm(name: str) -> str:
    """Fold accents, case and whitespace — `Workbook 1 ` and `workbook 1` are one activity."""
    flat = unicodedata.normalize("NFKD", name or "")
    flat = "".join(c for c in flat if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", flat).strip().lower()


def short_name(name: str) -> str:
    """What people call an activity: "Tarea 1: My daily routine" is "Tarea 1"."""
    return re.split(r"\s*[:·|–—]\s*|\s-\s", (name or "").strip())[0]


# ── import ────────────────────────────────────────────────────────────────────
def activities_in(snapshot: dict) -> list[dict]:
    """Every gradable activity in a course-structure snapshot, with the section it sits in.

    Returns `{"name", "cmid", "modname", "section", "section_name", "hidden"}`. Hidden
    activities are included and flagged rather than dropped: a hidden quiz is still in the
    gradebook, and deciding it does not count is the professor's call, not this function's.
    """
    out = []
    for section in snapshot.get("sections", []):
        for act in section.get("activities", []):
            if act.get("modname") not in GRADABLE_MODULES:
                continue
            if not (act.get("name") or "").strip():
                continue
            out.append({
                "name": act["name"].strip(),
                "cmid": act.get("cmid"),
                "modname": act.get("modname"),
                "section": section.get("section"),
                "section_name": section.get("name") or "",
                "hidden": bool(act.get("hidden") or section.get("hidden")),
                "grading_method": act.get("grading_method"),
            })
    return out


def skipped_types(snapshot: dict) -> dict[str, int]:
    """What was left out of the import, by module type, so the count is explainable.

    A professor who sees "64 activities imported" on a course with 106 things in it needs to
    be able to find out where the other 42 went without asking anyone.
    """
    counts: dict[str, int] = {}
    for section in snapshot.get("sections", []):
        for act in section.get("activities", []):
            mod = act.get("modname") or "unknown"
            if mod not in GRADABLE_MODULES:
                counts[mod] = counts.get(mod, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: -kv[1]))


def moodle_targets(items, rows, activity_ids):
    """Resolve selected rows against the full inventory, including older name-only rows."""
    by_id = defaultdict(list)
    by_name = defaultdict(list)
    for row in rows:
        if row.moodle_modname == "gradebook":
            continue
        if row.moodle_cmid is not None:
            by_id[str(row.moodle_cmid)].append(row)
        by_name[_norm(row.moodle_item_name or row.name)].append(row)
    identities = Counter(str(item["cmid"]) for item in items if item.get("cmid"))
    names = Counter(_norm(item["name"]) for item in items)
    targets = set()
    for item in items:
        cmid = str(item["cmid"] or "")
        if not cmid.isdigit() or identities[cmid] != 1:
            continue
        matches = by_id.get(cmid)
        if not matches:
            name = _norm(item["name"])
            matches = by_name[name]
            if names[name] != 1 or any(row.moodle_cmid is not None for row in matches):
                continue
        if len(matches) == 1 and matches[0].id in activity_ids and matches[0].moodle_modname in (None, item["modname"]):
            targets.add(cmid)
    return targets


def forget(sess: Session, course_id: int, cmids) -> list[str]:
    """Drop MUS+AI's own records of activities it just deleted in Moodle, so its pages stop listing them. Names them.

    Kept: any activity with a grade or a mark of a student, a zero included, and those a recovery window froze
    (the owner's decision, December 23, 2026). What hangs from the record goes by hand: SQLite doesn't cascade."""
    from musai.grading.ingest import protected_activity_ids
    from musai.models import (ActivityGradingOverride, ActivityGradingStatus, GradebookItem, GradebookMark,
                              LateActivityWindow)

    rows = sess.exec(select(Activity).where(Activity.course_id == course_id,
                                            Activity.moodle_cmid.in_([int(cmid) for cmid in cmids]))).all()
    held = protected_activity_ids(sess, course_id) | {
        found for model in (Grade, GradebookMark)
        for found in sess.exec(select(model.activity_id).where(model.activity_id.in_([row.id for row in rows])))}
    gone = [row for row in rows if row.id not in held]
    for model in (ActivityGradingOverride, ActivityGradingStatus, ActivityUnassigned, GradebookItem, LateActivityWindow):
        for row in sess.exec(select(model).where(model.activity_id.in_([row.id for row in gone]))):
            sess.delete(row)
    names = [row.name for row in gone]
    sess.flush()
    for row in gone:
        sess.delete(row)
    return names


def import_activities(sess: Session, course: Course, snapshot: dict, *, commit: bool = True,
                      activity_ids: set[int] | None = None) -> dict:
    """Reconcile stable Moodle identities while preserving grade rows and their assignments."""
    found = activities_in(snapshot)
    rows = [row for row in sess.exec(select(Activity).where(Activity.course_id == course.id))
            if row.moodle_modname != "gradebook"]
    by_name = defaultdict(list)
    by_id = defaultdict(list)
    for row in rows:
        by_name[_norm(row.moodle_item_name or row.name)].append(row)
        if row.moodle_cmid is not None:
            by_id[str(row.moodle_cmid)].append(row)
    seen_names = Counter(_norm(item["name"]) for item in found)
    present_ids = {str(item["cmid"]) for item in found if item.get("cmid")}
    if activity_ids is not None:
        targets = moodle_targets(found, rows, activity_ids)
        found = [item for item in found if str(item["cmid"]) in targets]
    found_names = {_norm(item["name"]) for item in found}
    repeated = sorted(name for name in found_names if seen_names[name] > 1)
    conflicts = set(repeated)
    found.sort(key=lambda item: str(item["cmid"]) not in by_id)
    created, matched, cmids_added = 0, 0, 0
    for item in found:
        key = _norm(item["name"])
        cmid = str(item["cmid"]) if item.get("cmid") else None
        id_rows = by_id.get(cmid, [])
        name_rows = by_name.get(key, [])
        if id_rows:
            row = id_rows[0]
            if len(id_rows) != 1 or row.moodle_modname not in (None, item["modname"]):
                conflicts.add(key)
                continue
            matched += 1
            old_key = _norm(row.moodle_item_name or row.name)
            if seen_names[key] == 1 and all(candidate is row for candidate in name_rows):
                if row.name == (row.moodle_item_name or row.name):
                    row.name = item["name"]
                row.moodle_item_name = item["name"]
                row.moodle_modname = item["modname"]
                if old_key != key:
                    by_name[old_key].remove(row)
                    by_name[key].append(row)
                sess.add(row)
            elif old_key != key:
                conflicts.add(key)
            continue
        if name_rows:
            row = name_rows[0]
            if len(name_rows) != 1 or (cmid and row.moodle_cmid is not None):
                conflicts.add(key)
                continue
            matched += 1
            if cmid and seen_names[key] == 1 and row.moodle_modname in (None, item["modname"]):
                row.moodle_cmid = int(cmid)
                row.moodle_modname = item["modname"]
                by_id[cmid].append(row)
                sess.add(row)
                cmids_added += 1
            continue
        bound = cmid is not None and seen_names[key] == 1
        row = Activity(
            course_id=course.id,
            name=item["name"],
            moodle_item_name=item["name"],
            moodle_cmid=int(cmid) if bound else None,
            moodle_modname=item["modname"] if seen_names[key] == 1 else None,
            category="general",
        )
        sess.add(row)
        by_name[key].append(row)
        if bound:
            by_id[cmid].append(row)
        created += 1
    vanished = sorted(row.name for row in rows if (activity_ids is None or row.id in activity_ids) and (
        str(row.moodle_cmid) not in present_ids if row.moodle_cmid is not None
        else _norm(row.moodle_item_name or row.name) not in seen_names
    ))
    if commit:
        sess.commit()
    return {
        "created": created,
        "matched": matched,
        "cmids_added": cmids_added,
        "found": len(found),
        "vanished": vanished,
        "repeated": repeated,
        "identity_conflicts": sorted(conflicts),
        "skipped": skipped_types(snapshot) if activity_ids is None else {},
    }


# ── propose ───────────────────────────────────────────────────────────────────
def _partials(sess: Session, course_id: int) -> list[Partial]:
    return [p for p in sess.exec(select(Partial).where(Partial.course_id == course_id).order_by(Partial.id))
            if not is_special_period(p.sega_evaluacion)]


def _memory(sess: Session, course: Course) -> dict[str, tuple[int, str, Course]]:
    """`{normalised activity name: (partial INDEX, category, source course)}` from elsewhere.

    Reads every OTHER course this professor owns with the same subject, newest semester first,
    and remembers how each activity name was mapped there.

    🔴 The partial is carried as an **index**, not an id. Partial ids are per course, so
    copying `partial_id=41` from last semester's course points this semester's activity at a
    partial belonging to a different course — which the grade engine would happily compute
    from, producing a number with no relationship to anything.
    """
    if not course.professor_id:
        return {}

    others = sess.exec(
        select(Course).where(
            Course.professor_id == course.professor_id,
            Course.subject == course.subject,
            Course.id != course.id,
        )
    ).all()
    if not others:
        return {}

    # Newest semester first, so this term's sibling beats last year's memory of the same name.
    starts = {s.id: s.starts_on for s in sess.exec(select(Semester)).all()}
    others = sorted(others, key=lambda c: (starts.get(c.semester_id) or _EPOCH), reverse=True)

    memory: dict[str, tuple[int, str, Course]] = {}
    for other in others:
        index_of = {p.id: i for i, p in enumerate(_partials(sess, other.id))}
        for act in sess.exec(select(Activity).where(Activity.course_id == other.id)).all():
            if act.moodle_modname == "gradebook":
                continue
            if act.partial_id is None:
                continue
            idx = index_of.get(act.partial_id)
            if idx is None:
                continue
            memory.setdefault(_norm(act.name), (idx, act.category, other))
    return memory


def _category_from_structure(modname: str, name: str, slot: str, language: str,
                             *, graded: bool = False) -> tuple[str, str]:
    """`(category, why)` from what the activity IS and where it sits.

    A forum counts only when it is graded: Moodle grades it, or it already has grades. Anything
    else (an announcements forum, a discussion with no grade) is Unassigned, so it never
    counts as a zero. The owner's rule, December 13, 2026.
    """
    if modname == "forum" and not graded:
        return UNASSIGNED, i18n.translate("an ungraded forum does not count toward the grade", language)
    if modname in ("assign", "forum"):
        # `MAPPING_AUTOMATION`: the special is usually the one distinctive hand-in, and on
        # these courses that is an assignment or the graded forum.  Test the module type
        # before the title: ``Workbook Activity: Parcial 1`` contains the word ``Parcial``
        # but it is still the 20% hand-in, not the exam.
        # ⚠️ Deliberately NOT the `forum` category, even though the model allows it:
        # `grading/engine.py` folds `forum` into the EXAM weight bucket, which is almost
        # certainly not what a professor picking "forum" from a dropdown expects. Flagged for
        # The owner rather than worked around quietly — see HANDOFF.
        message = (i18n.translate("an assignment is usually the partial's special activity", language)
                   if modname == "assign" else
                   i18n.translate("a graded forum is usually the partial's special activity", language))
        return "special", message
    if _EXAM_NAME.search(name or ""):
        return "exam", i18n.translate("the name says exam", language)
    if slot == tabmap.SLOT_EXAM:
        return "exam", i18n.translate("it sits in the tab that closes the partial", language)
    return "general", i18n.translate("ordinary content in this tab", language)


def unassigned_ids(sess: Session, course_id: int) -> set[int]:
    return set(sess.exec(select(ActivityUnassigned.activity_id)
                         .join(Activity, Activity.id == ActivityUnassigned.activity_id)
                         .where(Activity.course_id == course_id, Activity.partial_id.is_(None))))


def propose(sess: Session, course: Course, snapshot: Optional[dict] = None, *, language: str = "en") -> list[Proposal]:
    """A suggested partial + category for every activity awaiting a decision. Saves nothing.

    Returns proposals in the order the activities are listed. An activity the cascade has
    nothing to say about still gets a `Proposal` with `source=""` — silence about it is worse
    than a row saying "no idea", because the professor cannot tell the two apart on screen.
    """
    partials = _partials(sess, course.id)
    unmapped = [a for a in sess.exec(
        select(Activity).where(Activity.course_id == course.id, Activity.partial_id.is_(None),
                               Activity.id.not_in(select(ActivityUnassigned.activity_id)))
        .order_by(Activity.name)).all()]
    if not unmapped or not partials:
        return []

    memory = _memory(sess, course)
    with_grades = set(sess.exec(select(Grade.activity_id).where(
        Grade.activity_id.in_([act.id for act in unmapped])).distinct()))

    # Structure: which section each activity is in, and what that section is for.
    by_name: dict[str, dict] = {}
    rules: dict[int, tabmap.TabRule] = {}
    conflicts = set(snapshot.get("identity_conflicts", [])) if snapshot else set()
    if snapshot:
        for item in activities_in(snapshot):
            by_name.setdefault(_norm(item["name"]), item)
        tabs = [{"section": s.get("section"), "label": s.get("name") or "",
                 "hidden": bool(s.get("hidden"))} for s in snapshot.get("sections", [])]
        guessed = tabmap.guess(tabs, periods=len(partials))
        rules = {r.section: r for r in guessed.rules}

    out: list[Proposal] = []
    for act in unmapped:
        key = _norm(act.name)
        if _norm(act.moodle_item_name or act.name) in conflicts:
            why = i18n.translate("review the Moodle activity identity before assigning a partial", language)
            out.append(Proposal(activity_id=act.id, name=act.name, partial_id=None,
                                partial_name="", category=act.category, source="", why=why))
            continue

        # ── 1. Memory ────────────────────────────────────────────────────────
        if key in memory:
            idx, category, source_course = memory[key]
            if idx < len(partials):
                p = partials[idx]
                why = i18n.translate("mapped this way in {group}", language).format(group=source_course.group_code)
                out.append(Proposal(
                    activity_id=act.id, name=act.name, partial_id=p.id, partial_name=p.name,
                    category=category, source="memory", why=why))
                continue

        # ── 2. Structure ─────────────────────────────────────────────────────
        item = by_name.get(key)
        rule = rules.get(item["section"]) if item else None
        if rule is not None and rule.kind == tabmap.KIND_PERIOD and rule.period:
            idx = min(rule.period, len(partials)) - 1
            p = partials[idx]
            category, why = _category_from_structure(
                item["modname"], act.name, rule.slot, language,
                graded=item.get("grading_method") in ("assistant", "instructor") or act.id in with_grades)
            reason = i18n.translate("in “{tab}” → {period} · {reason}", language).format(
                tab=rule.label or f"§{rule.section}", period=p.name, reason=why,
            )
            out.append(Proposal(
                activity_id=act.id, name=act.name, partial_id=p.id, partial_name=p.name,
                category=category, source="structure", why=reason))
            continue

        # ── 3. Nothing ───────────────────────────────────────────────────────
        reason = i18n.translate("not in the last course read — read the course to use its tabs", language)
        if rule is not None and rule.kind != tabmap.KIND_PERIOD:
            reason = i18n.translate("its tab is set to “{kind}”, which belongs to no partial", language).format(kind=rule.kind)
        elif not snapshot:
            reason = i18n.translate("MUS+AI has not read this course's tabs yet", language)
        out.append(Proposal(activity_id=act.id, name=act.name, partial_id=None,
                            partial_name="", category=act.category, source="", why=reason))

    return out


def legacy_periods(sess: Session, course_id: int) -> set[int]:
    """Periods still graded by the built-in categories (General, Special, Exam) from before a course named its own."""
    setup = weights.settings_for(sess, course_id)
    return {act.partial_id for act in sess.exec(select(Activity).where(Activity.course_id == course_id))
            if act.partial_id and act.category in weights.BUILTIN and str(act.partial_id) not in setup.periods}


def suggested_category(proposal: Proposal, legacy: set[int]) -> str:
    """The category a suggestion is saved with, on the Activities page and in the chat.

    An ungraded forum stays out of the grade wherever it sits: saved as Default it counted as a zero.
    """
    if proposal.category == UNASSIGNED or proposal.partial_id in legacy:
        return proposal.category
    return weights.DEFAULT


def summarise(proposals: list[Proposal]) -> dict:
    """Counts for the banner. A number a professor can check against the table below it."""
    return {
        "total": len(proposals),
        "memory": sum(1 for p in proposals if p.source == "memory"),
        "structure": sum(1 for p in proposals if p.source == "structure"),
        "unknown": sum(1 for p in proposals if not p.source),
        "confident": sum(1 for p in proposals if p.source),
    }
