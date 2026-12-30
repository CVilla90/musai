"""Draft whole-forum grades from each student's posts, and save them in Moodle (the pilot core).

The owner grades forums a lot (December 21, 2026): this gives a forum the same road as homework and
quiz essays. A forum with a **whole-forum grade in points** (`grade_forum[modgrade_type]=point`, what the
chat creates) is read through the calls Moodle's own forum grader makes:

* `mod_forum_get_discussion_posts_by_userid` — one student's posts, and the posts they replied to;
* `core_grades_grader_gradingpanel_point_fetch` — that student's current forum grade;
* `core_grades_grader_gradingpanel_point_store` — the grade, saved only after the professor's
  second confirmation, and read back with `fetch`;
* `mod_forum_add_discussion_post` — MUS+AI's comment, as a reply to the student's post (`musai.grading.comments`),
  read back with `mod_forum_get_discussion_posts`. 🔴 Moodle posts a private reply for the whole group, without an
  error, when the teacher may not reply in private: that permission is read first, and without it nothing is posted.

Students are the course's participants whose student email (`a<matrícula>@uach.mx`) matches MUS+AI's
enrolment, read in the same session: Moodle user ids differ between spaces, so none is reused from storage.
A forum graded with ratings (`assessed`) is refused: its grade comes from rating each post, in Moodle.

A student's work goes to Gemini as text: their posts, the discussion names and a short excerpt of each post
they replied to, without its author. Their voice notes, pictures and documents go with the post they came in,
recorded in Moodle or attached, and so do their public YouTube videos; a post with anything else (a video from
another site, an embedded page) is left for the professor.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import tempfile
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from urllib.parse import urlencode

from playwright.sync_api import Error as BrowserError, sync_playwright

from musai.automation._loop import ensure_subprocess_capable_loop
from musai.automation.moodle_direct import MoodleSourceError
from musai.grading import comments, student_work, videos
from musai.grading.activity_grader import InventoryRefused
from musai.grading.activity_submission import CANT, fetch_heard, matricula_from_identity, open_mapped_course
from musai.moodle_spaces import course_host
from musai.sega_periods import normalized

COMPONENT, ITEM = "mod_forum", "forum"
FETCH = "core_grades_grader_gradingpanel_point_fetch"
STORE = "core_grades_grader_gradingpanel_point_store"
POSTS = "mod_forum_get_discussion_posts_by_userid"
REPLY = "mod_forum_add_discussion_post"
DISCUSSION = "mod_forum_get_discussion_posts"
#: The most text one student's posts may have for a draft; past it the professor reads them in Moodle.
MAX_TEXT = 24000
#: The participants page is read at this size; a course that fills it is refused, never cut.
ROSTER_PAGE = 200
REPLY_EXCERPT = 400

RATINGS = "This forum is graded with ratings on each post. Rate the posts in Moodle; MUS+AI reads the grade when the Gradebook refreshes."
NOT_POINTS = "MUS+AI drafts forum grades for a whole-forum grade in points. Set one in the forum's settings, or grade it in Moodle."
CHANGED_SINCE = "A student posted again or was graded after the draft. Preview this forum again."
SHOWN_TO_ALL = "Moodle showed a private comment to the whole group. Check this forum in Moodle; MUS+AI stopped sending comments."
WORDS = (RATINGS, NOT_POINTS, CHANGED_SINCE, SHOWN_TO_ALL,
         "Moodle did not confirm this forum's settings.",
         "Moodle opened a different course space.",
         "Moodle did not identify this forum.",
         "The course has too many participants to read on one page. Grade this forum in Moodle.",
         "More than one student matched the name. Use the student's full name or matrícula.",
         "Open this forum in Moodle to assess these longer posts.",
         "A proposed forum grade has missing or out-of-range data.",
         "Moodle could not read this student's posts.",
         "Moodle did not return the student's forum grade.",
         "Moodle doesn't show this student's email, so MUS+AI can't match them. Grade them in Moodle.")


class GradedInMoodle(InventoryRefused):
    """The professor grades this forum in Moodle (ratings, or no whole-forum grade in points): nothing to draft."""

_TAGS = re.compile(r"<[^>]+>")
#: Where Moodle keeps what is recorded or pasted in a post, and what is attached to it.
FILES = "/mod_forum/"
_BODY_CLASSES = re.compile(r"<body\b[^>]*\bclass=\"([^\"]*)\"", re.I)


def plain(html: str) -> str:
    text = re.sub(r"<(br|/p|/div|/li|/h\d)\b[^>]*>", "\n", html or "", flags=re.I)
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", unescape(_TAGS.sub("", text)))).strip()


def forum_settings(data: dict) -> dict:
    """`{instance, maximum, intro}` from the forum's own settings form, or a refusal that says why."""
    kind = data.get("grade_forum[modgrade_type]") or ""
    if kind != "point":
        if (data.get("assessed") or "0") != "0":
            raise GradedInMoodle(RATINGS)
        raise GradedInMoodle(NOT_POINTS)
    try:
        maximum = float(data.get("grade_forum[modgrade_point]") or 0)
    except ValueError:
        maximum = 0
    if not math.isfinite(maximum) or maximum <= 0 or not str(data.get("instance") or "").isdigit():
        raise InventoryRefused("Moodle did not confirm this forum's settings.")
    return {"instance": str(data["instance"]), "maximum": maximum, "intro": plain(data.get("introeditor[text]") or "")}


def context_id(html: str, *, cmid, course_id) -> str:
    """The forum's context id, from its page's `<body class>`, only when the page is this forum."""
    match = _BODY_CLASSES.search(html or "")
    classes = set(match.group(1).split()) if match else set()
    contexts = [name.removeprefix("context-") for name in classes if re.fullmatch(r"context-\d+", name)]
    if {f"cmid-{cmid}", f"course-{course_id}"} - classes or len(contexts) != 1:
        raise InventoryRefused("Moodle did not identify this forum.")
    return contexts[0]


def students(raw: dict, expected: set[str]) -> dict[str, dict]:
    """`{moodle_user_id: {matricula, name}}` for the participants enrolled in MUS+AI as students."""
    rows = raw.get("rows") or []
    if len(rows) >= ROSTER_PAGE:
        raise InventoryRefused("The course has too many participants to read on one page. Grade this forum in Moodle.")
    found = {}
    for row in rows:
        uid, matricula = str(row.get("user_id") or ""), matricula_from_identity(row.get("email") or "")
        if uid.isdigit() and matricula and matricula in expected and uid != str(raw.get("me") or ""):
            found[uid] = {"matricula": matricula, "name": " ".join(str(row.get("name") or "").split())}
    return found


def unmatched(raw: dict, found: dict[str, dict], expected: set[str]) -> set[str]:
    """Enrolled matrículas that may be hiding behind a participant whose email Moodle doesn't show. With every
    email shown, a missing student is simply not in the course, so there is nothing to grade."""
    me = str(raw.get("me") or "")
    hidden = any(not (row.get("email") or "").strip() and str(row.get("user_id") or "") != me
                 for row in raw.get("rows") or [])
    return expected - {person["matricula"] for person in found.values()} if hidden or not raw.get("rows") else set()


def only(found: dict[str, dict], student: str) -> dict[str, dict]:
    """The one student the professor named (full name or matrícula), or everyone."""
    if not student:
        return found
    wanted = normalized(student)
    matches = {uid: item for uid, item in found.items()
               if wanted == normalized(item["name"]) or wanted.removeprefix("A") == item["matricula"]}
    if len(matches) > 1:
        raise InventoryRefused("More than one student matched the name. Use the student's full name or matrícula.")
    return matches


def user_posts(payload: dict, uid: str, *, host: str = "", until: datetime | None = None) -> list[dict]:
    """The student's own posts, oldest first, each with the excerpt of the post it replies to, the addresses of its
    own files, and `unseen` when it has something else in it."""
    posts = []
    for discussion in (payload or {}).get("discussions") or []:
        container = discussion.get("posts") or {}
        parents = {str(post.get("id")): post for post in container.get("parentposts") or []}
        for post in container.get("userposts") or []:
            if str((post.get("author") or {}).get("id")) != uid or post.get("isdeleted"):
                continue
            created = int(post.get("timecreated") or 0)
            if until is not None and created > until.timestamp():
                continue
            parent = parents.get(str(post.get("parentid") or ""))
            work = student_work.read(post.get("message") or "", host=host, area=FILES)
            attached = [str(item.get("url") or "") for item in post.get("attachments") or []]
            answered = plain((parent or {}).get("message") or "")[:REPLY_EXCERPT]
            may = post.get("capabilities") or {}
            posts.append({"id": str(post.get("id")), "discussion": plain(discussion.get("name") or ""),
                          "subject": plain(post.get("subject") or ""), "text": work.text,
                          "files": work.files + attached, "created": created,
                          "unseen": work.unseen or not all(student_work.own(url, host, FILES) for url in attached),
                          "modified": int(post.get("timemodified") or created),
                          "reply_to": answered or ("(a recording, picture or file)" if parent else ""),
                          "thread": str(discussion.get("id") or ""), "answer": plain(post.get("replysubject") or ""),
                          "open": bool(may.get("reply")), "open_private": bool(may.get("canreplyprivately"))})
    return sorted(posts, key=lambda post: (post["created"], post["id"]))


def evidence(posts: list[dict]) -> list[str]:
    """One block of text for each post."""
    blocks = []
    for number, post in enumerate(posts, 1):
        # Counted here: Gemini told a 12-word post it met a 60-word minimum (live check, December 21, 2026).
        words = student_work.count(post["text"])
        kind = "a reply" if post["reply_to"] else "a new post"
        lines = [f"Post {number} · {kind} · {words} words · discussion: {post['discussion']}"]
        if post["reply_to"]:
            lines.append(f"(A reply to a classmate's post that begins: {post['reply_to']})")
        lines.append(f"{post['subject']}\n{post['text']}".strip())
        if post["files"]:
            lines.append(f"[Sent with this post: {len(post['files'])} file(s), next]")
        blocks.append("\n".join(lines))
    return blocks


def fingerprint(posts: list[dict]) -> str:
    parts = [[post[key] for key in ("id", "discussion", "subject", "text", "files", "modified")] for post in posts]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def current_grade(payload: dict):
    """The student's forum grade, or None when Moodle has none. A payload without `grade`, or a grade that can't
    be read, is refused: reading it as "no grade" would let a draft replace the professor's own grade."""
    if not isinstance(payload, dict) or not isinstance(payload.get("grade"), dict):
        raise InventoryRefused("Moodle did not return the student's forum grade.")
    if payload.get("hasgrade") is False:
        return None
    value = payload["grade"].get("grade")
    if value in (None, "") and not payload.get("hasgrade"):
        return None
    try:
        number = float(re.sub(r"^\s*(-?\d+),(\d+)\s*$", r"\1.\2", str(value)))  # "8,5" in a Spanish space
    except ValueError:
        number = math.nan
    if number < 0 and not payload.get("hasgrade"):
        return None  # Moodle's own "no grade"
    if not math.isfinite(number) or number < 0:
        raise InventoryRefused("Moodle did not return the student's forum grade.")
    return number


def place(posts: list[dict], *, private: bool) -> dict | None:
    """The post the comment answers: the first one the student started, or else their first reply. None when Moodle
    doesn't let this teacher answer there, in private when it has to be."""
    free = [post for post in posts if post["open"] and (post["open_private"] or not private)]
    return next((post for post in free if not post["reply_to"]), free[0] if free else None)


class ShownToAll(InventoryRefused):
    """A reply meant for one student can be read by the group."""


class Forum:
    """One forum, read and graded through the professor's own Moodle session."""

    def __init__(self, page, host: str, course, activity):
        from musai.coursebuild.content_moodle import MODULE_FORM, ContentMoodle, all_values

        self.page, self.host, self.course, self.activity = page, host, course, activity
        self.cmid, self.idc = str(activity.moodle_cmid), str(course.moodle_course_id)
        self.site = ContentMoodle(page, f"https://{host}", self.idc, page.evaluate("window.M?.cfg?.sesskey") or "")
        form = self.site.form(f"{MODULE_FORM}?update={self.cmid}", {"course": self.idc, "update": self.cmid})
        values = all_values(form)
        if values.get("modulename") not in (None, "forum"):
            raise InventoryRefused("Moodle did not identify this forum.")
        self.settings = forum_settings(values)
        view = self.site.request(f"/mod/forum/view.php?id={self.cmid}")
        self.context = context_id(view.text(), cmid=self.cmid, course_id=self.idc)

    def call(self, method: str, **args):
        response = self.site.request("/lib/ajax/service.php", method="POST",
                                     params={"sesskey": self.site.key, "info": method},
                                     data=[{"index": 0, "methodname": method, "args": args}])
        try:
            item = response.json()[0]
            if not item.get("error"):
                data = item["data"]
                return json.loads(data) if isinstance(data, str) else data
        except (ValueError, KeyError, IndexError, TypeError):
            pass
        raise InventoryRefused("Moodle could not read this student's posts." if method == POSTS
                               else "Moodle did not return the student's forum grade.")

    def roster(self, expected: set[str]) -> dict[str, dict]:
        from musai.automation.messaging import _ROSTER_JS

        self.page.goto(f"https://{self.host}/user/index.php?id={self.idc}&perpage={ROSTER_PAGE}",
                       wait_until="domcontentloaded", timeout=30000)
        if not self.page.locator(f"body.course-{self.idc}").count():
            raise InventoryRefused("Moodle opened a different course space.")
        raw = self.page.evaluate(_ROSTER_JS)
        found = students(raw, expected)
        self.unmatched = unmatched(raw, found, expected)
        return found

    def posts(self, uid: str, *, until=None) -> list[dict]:
        return user_posts(self.call(POSTS, userid=int(uid), cmid=int(self.cmid)), uid, host=self.host, until=until)

    def grade(self, uid: str):
        return current_grade(self.call(FETCH, component=COMPONENT, contextid=int(self.context), itemname=ITEM,
                                       gradeduserid=int(uid)))

    def store(self, uid: str, grade: float):
        return self.call(STORE, component=COMPONENT, contextid=int(self.context), itemname=ITEM,
                         gradeduserid=int(uid), notifyuser=False, formdata=urlencode({"grade": _mark(grade)}))

    def reply(self, posts: list[dict], text: str, *, private: bool) -> bool:
        """Post the comment once and read it back: whether Moodle shows it, to whom it was meant for."""
        to = place(posts, private=private)
        if not to:
            return False
        options = [{"name": "discussionsubscribe", "value": "0"}, *([{"name": "private", "value": "1"}] if private else [])]
        sent = self.call(REPLY, postid=int(to["id"]), subject=(to["answer"] or f"Re: {to['subject']}")[:255],
                         message=f"<p>{comments.to_html(text)}</p>", messageformat=1, options=options)
        if private and (sent.get("post") or {}).get("isprivatereply") is False:
            raise ShownToAll(SHOWN_TO_ALL)
        shown = next((post for post in self.call(DISCUSSION, discussionid=int(to["thread"])).get("posts") or []
                      if str(post.get("id")) == str(sent.get("postid"))), None)
        if not shown or shown.get("isdeleted") or not plain(shown.get("message") or ""):
            return False
        if private and not shown.get("isprivatereply"):
            raise ShownToAll(SHOWN_TO_ALL)
        return True


def _mark(value) -> str:
    return f"{round(float(value), 2):g}"


def _enrolled(course) -> set[str]:
    from sqlmodel import Session, select

    from musai.db import engine
    from musai.models import Enrollment, Student

    with Session(engine) as sess:
        return set(sess.exec(select(Student.matricula).join(Enrollment, Enrollment.student_id == Student.id)
                             .where(Enrollment.course_id == course.id)).all())


def _names(matriculas: set[str]) -> dict[str, str]:
    from sqlmodel import Session, select

    from musai.db import engine
    from musai.models import Student

    if not matriculas:
        return {}
    with Session(engine) as sess:
        return dict(sess.exec(select(Student.matricula, Student.full_name).where(Student.matricula.in_(matriculas))
                              .order_by(Student.full_name)).all())


def _open(pw, course, identity):
    browser = pw.chromium.launch(headless=True)
    page, host = open_mapped_course(browser.new_context(accept_downloads=False), course, identity)
    if host != course_host(course):
        browser.close()
        raise InventoryRefused("Moodle opened a different course space.")
    return browser, page, host


def draft(*args, **kwargs):
    """`{plans, unavailable}` for the students who posted and have no forum grade yet. Saves nothing."""
    with tempfile.TemporaryDirectory(prefix="musai-forum-drafts-") as folder:
        return _draft(Path(folder), *args, **kwargs)


def _draft(folder, course, activity, identity, *, owner, is_admin, student, on_step, for_save=False,
           allowed_matriculas=None, submission_interval=None, closes_at=None, for_student=False, public=False):
    from musai.grading import assignment_drafts

    readers = {key: True for key, on in (("for_student", for_student), ("public", for_student and public)) if on}

    until = (submission_interval or (None, None))[1] or closes_at
    until = until.replace(tzinfo=timezone.utc) if isinstance(until, datetime) and until.tzinfo is None else until
    expected = _enrolled(course)
    if allowed_matriculas is not None:
        expected &= set(allowed_matriculas)
    ensure_subprocess_capable_loop()
    waiting = []
    with sync_playwright() as pw:
        browser, page, host = _open(pw, course, identity)
        try:
            forum = Forum(page, host, course, activity)
            on_step("Reading the forum's participants…")
            people = only(forum.roster(expected), student)
            for index, (uid, person) in enumerate(people.items(), 1):
                on_step(f"Reading forum posts for student {index} of {len(people)}…")
                posts = forum.posts(uid, until=until)
                if posts and forum.grade(uid) is None:
                    problem, files = "", [[] for _ in posts]
                    try:
                        if any(post["unseen"] for post in posts):
                            raise student_work.Unread(student_work.UNSEEN)  # half of the work would look like any other
                        if any(post["files"] for post in posts):
                            files = fetch_heard(page.context, [post["files"] for post in posts], host=host, area=FILES,
                                                destination=folder)
                    except CANT as exc:
                        problem = str(exc)
                    waiting.append((uid, person, posts, files, problem))
        finally:
            browser.close()
    if student and not people and not forum.unmatched:
        return {"plans": [], "unavailable": [], "state": "student_not_found"}
    settings, plans = forum.settings, []
    # Never "nothing pending" for someone MUS+AI could not look up: a period would be computed without their grade.
    hidden = _names(forum.unmatched)
    unavailable = [{"name": name, "matricula": matricula,
                    "reason": "Moodle doesn't show this student's email, so MUS+AI can't match them. Grade them in Moodle."}
                   for matricula, name in hidden.items()
                   if not student or normalized(student) == normalized(name)
                   or normalized(student).removeprefix("A") == matricula]
    if student and not people and not unavailable:
        return {"plans": [], "unavailable": [], "state": "student_not_found"}
    instructions = f"Forum: {activity.name}\n{settings['intro']}".strip()
    for index, (uid, person, posts, files, problem) in enumerate(waiting, 1):
        on_step(f"Drafting forum grade {index} of {len(waiting)}…")
        try:
            if problem:
                raise ValueError(problem)
            files = videos.handed_in(files, f"{instructions}\n{activity.rubric or ''}",
                                     sum(student_work.count(post["text"]) for post in posts))
            blocks, sent = evidence(posts), [item for items in files for item in items]
            if sum(map(len, blocks)) > MAX_TEXT:
                raise ValueError("Open this forum in Moodle to assess these longer posts.")
            assignment_drafts.fits(sent)
            work = [part for block, items in zip(blocks, files) for part in (block, *assignment_drafts.evidence(items))]
            review = assignment_drafts.review_evidence(
                instructions, activity.rubric or "", work if sent else ["\n\n".join(blocks)], owner=owner,
                is_admin=is_admin, spoken=assignment_drafts.spoken(sent), **readers)
            if review.score_percent is None:
                raise ValueError(review.feedback)
            plan = {"full_name": person["name"], "proposed_grade": round(settings["maximum"] * review.score_percent / 100, 2),
                    "maximum_points": settings["maximum"], "proposed_feedback": review.feedback,
                    "criteria": [{"label": rule} for rule in review.criteria], "posts": len(posts),
                    **assignment_drafts.heard(review, sent), **readers}
            if for_save:
                plan.update(matricula=person["matricula"], moodle_user_id=uid, evidence_hash=fingerprint(posts),
                            until=until.isoformat() if until else None, instructor_note=review.instructor_note)
            plans.append(plan)
        except ValueError as exc:
            unavailable.append({"name": person["name"], "reason": str(exc), "matricula": person["matricula"]})
    return {"plans": plans, "unavailable": unavailable, "inferred_criteria": not bool(activity.rubric)}


def _valid(plan) -> bool:
    try:
        maximum, grade = float(plan["maximum_points"]), float(plan["proposed_grade"])
    except (KeyError, TypeError, ValueError):
        return False
    return (str(plan.get("moodle_user_id") or "").isdigit() and bool(plan.get("matricula"))
            and bool(plan.get("evidence_hash")) and math.isfinite(grade) and 0 < maximum and 0 <= grade <= maximum)


def save_marks(course, activity, identity, plans, *, on_step):
    """Save the approved grades: each one only if the student's posts are unchanged and still ungraded,
    then read back. `{saved, uncertain, commented}` like the quiz and assignment writers. The comment goes after its
    mark is confirmed, so a run repeated later finds the mark and never comments twice."""
    if not plans or not all(_valid(plan) for plan in plans) or len({p["moodle_user_id"] for p in plans}) != len(plans):
        raise InventoryRefused("A proposed forum grade has missing or out-of-range data.")
    ensure_subprocess_capable_loop()
    saved, uncertain, commented, reason, comment = [], 0, 0, None, True
    with sync_playwright() as pw:
        browser, page, host = _open(pw, course, identity)
        try:
            forum = Forum(page, host, course, activity)
            if any(abs(float(plan["maximum_points"]) - forum.settings["maximum"]) > 1e-9 for plan in plans):
                raise InventoryRefused("Moodle did not confirm this forum's settings.")
            on_step("Saving forum grades in Moodle…")
            for plan in plans:
                uid = plan["moodle_user_id"]
                until = datetime.fromisoformat(plan["until"]) if plan.get("until") else None
                # One student's failed read never hides the grades already saved for the others (found in review,
                # December 21, 2026): before the save it is a skip, after it the result is uncertain.
                try:
                    posts = forum.posts(uid, until=until)
                    if fingerprint(posts) != plan["evidence_hash"] or forum.grade(uid) is not None:
                        reason = reason or CHANGED_SINCE
                        continue
                except InventoryRefused as exc:
                    reason = str(exc)
                    continue
                except (MoodleSourceError, BrowserError):
                    continue
                try:
                    forum.store(uid, plan["proposed_grade"])
                    after = forum.grade(uid)
                except (InventoryRefused, MoodleSourceError, BrowserError):
                    uncertain += 1
                    continue
                if after is None or abs(after - float(plan["proposed_grade"])) >= 0.005:
                    uncertain += 1
                    continue
                saved.append(plan)
                if not (comment and comments.of(plan)):
                    continue
                try:
                    commented += forum.reply(posts, comments.of(plan), private=not plan.get("public"))
                except ShownToAll as exc:
                    comment, reason = False, str(exc)
                except (InventoryRefused, MoodleSourceError, BrowserError):
                    pass  # the mark stands, and the run says this comment is missing
        finally:
            browser.close()
    return {"saved": saved, "uncertain": uncertain, "commented": commented, "reason": reason}
