"""AI-drafted forum grades (the owner's pilot core, December 21, 2026): read, draft, save, verify."""

from contextlib import contextmanager
from datetime import date, datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlmodel import Session

from musai.automation.moodle_direct import MoodleSourceError
from musai.db import engine
from musai.grading import assignment_drafts, automatic, forum_drafts, queue
from musai.grading.activity_grader import InventoryRefused
from musai.models import Activity, Course, Professor, Semester
from musai.coursedates import store

POINTS = {"grade_forum[modgrade_type]": "point", "grade_forum[modgrade_point]": "10", "instance": "77",
          "assessed": "0", "introeditor[text]": "<p>Introduce yourself and reply to <b>two</b> classmates.</p>"}


def post(pid, author, text, *, discussion=1, parent=None, created=1000, files=0, deleted=False):
    return {"id": pid, "author": {"id": author, "fullname": f"Person {author}"}, "subject": f"Re: topic {discussion}",
            "message": f"<p>{text}</p>", "timecreated": created, "timemodified": created, "parentid": parent,
            "attachments": [{}] * files, "isdeleted": deleted, "replysubject": f"Re: topic {discussion} &amp; more",
            "capabilities": {"reply": True, "canreplyprivately": True}}


def payload(*discussions):
    return {"discussions": [{"id": number, "name": f"Topic {number}", "posts": {"userposts": mine, "parentposts": parents}}
                            for number, (mine, parents) in enumerate(discussions, 1)]}


# ── The pure checks ──────────────────────────────────────────────────────────────────────────────

def test_only_a_whole_forum_grade_in_points_is_drafted():
    settings = forum_drafts.forum_settings(POINTS)
    assert settings == {"instance": "77", "maximum": 10.0, "intro": "Introduce yourself and reply to two classmates."}
    with pytest.raises(InventoryRefused, match="ratings"):
        forum_drafts.forum_settings({**POINTS, "grade_forum[modgrade_type]": "none", "assessed": "1"})
    with pytest.raises(InventoryRefused, match="whole-forum grade in points"):
        forum_drafts.forum_settings({**POINTS, "grade_forum[modgrade_type]": "scale"})
    with pytest.raises(InventoryRefused, match="settings"):
        forum_drafts.forum_settings({**POINTS, "grade_forum[modgrade_point]": "0"})


def test_the_context_comes_only_from_this_forums_page():
    html = '<html><body id="page-mod-forum-view" class="format-topics cmid-55 course-9046 context-901 x">'
    assert forum_drafts.context_id(html, cmid="55", course_id="9046") == "901"
    for wrong in ('<body class="cmid-56 course-9046 context-901">', '<body class="cmid-55 course-1 context-901">',
                  '<body class="cmid-55 course-9046">', ""):
        with pytest.raises(InventoryRefused):
            forum_drafts.context_id(wrong, cmid="55", course_id="9046")


def test_students_are_enrolled_participants_with_a_student_email():
    raw = {"me": "3", "rows": [
        {"user_id": "3", "email": "a100003@uach.mx", "name": "The professor"},
        {"user_id": "11", "email": "a100011@uach.mx", "name": "Ana  López"},
        {"user_id": "12", "email": "teacher@uach.mx", "name": "Assistant"},
        {"user_id": "13", "email": "a100013@uach.mx", "name": "Not in MUS+AI"},
    ]}
    found = forum_drafts.students(raw, {"100003", "100011"})
    assert found == {"11": {"matricula": "100011", "name": "Ana López"}}
    assert forum_drafts.only(found, "ana lópez") == found and forum_drafts.only(found, "a100011") == found
    assert forum_drafts.only(found, "Someone else") == {}
    with pytest.raises(InventoryRefused, match="too many participants"):
        forum_drafts.students({"rows": [{}] * forum_drafts.ROSTER_PAGE}, set())
    twins = {"1": {"matricula": "1", "name": "Ana López"}, "2": {"matricula": "2", "name": "Ana Lopez"}}
    with pytest.raises(InventoryRefused, match="More than one"):
        forum_drafts.only(twins, "Ana López")


def test_a_students_posts_and_what_they_replied_to_without_its_author():
    data = payload(
        ([post(21, 11, "Hello, I am Ana.", created=1000), post(22, 12, "Not hers")], []),
        ([post(31, 11, "Nice to meet you!", discussion=2, parent=30, created=2000, files=1),
          post(32, 11, "deleted", discussion=2, deleted=True), post(33, 11, "Too late", discussion=2, created=9000)],
         [post(30, 12, "Hi, I'm Luis from Juárez.", discussion=2)]),
    )
    posts = forum_drafts.user_posts(data, "11", until=datetime.fromtimestamp(5000, timezone.utc))
    assert [p["id"] for p in posts] == ["21", "31"]
    text = "\n\n".join(forum_drafts.evidence(posts))
    assert "Hello, I am Ana." in text and "begins: Hi, I'm Luis from Juárez." in text
    assert "Person 12" not in text and "Sent with this post: 1 file(s)" in text and "Too late" not in text
    assert "Post 1 · a new post · 4 words" in text and "Post 2 · a reply · 4 words" in text
    assert len(forum_drafts.user_posts(data, "11")) == 3
    edited = [{**posts[0], "text": "Hello, I am Ana!"}, posts[1]]
    assert forum_drafts.fingerprint(posts) != forum_drafts.fingerprint(edited)


def test_the_current_grade_is_read_or_refused():
    assert forum_drafts.current_grade({"hasgrade": False, "grade": {"grade": None}}) is None
    assert forum_drafts.current_grade({"hasgrade": True, "grade": {"grade": 7.5}}) == 7.5
    assert forum_drafts.current_grade({"grade": {"grade": ""}}) is None
    assert forum_drafts.current_grade({"hasgrade": True, "grade": {"grade": "8,5"}}) == 8.5  # a Spanish space
    assert forum_drafts.current_grade({"hasgrade": False, "grade": {"grade": -1}}) is None
    assert forum_drafts.current_grade({"grade": {"grade": "-1.00"}}) is None
    # A grade that can't be read is never "not graded yet": a draft would replace the professor's grade.
    for unreadable in ("8.5 / 10", "B+", None, "", "nan"):
        with pytest.raises(InventoryRefused):
            forum_drafts.current_grade({"hasgrade": True, "grade": {"grade": unreadable}})
    with pytest.raises(InventoryRefused):
        forum_drafts.current_grade({"warnings": []})


# ── Drafting and saving, with a fake Moodle ──────────────────────────────────────────────────────

class FakeForum:
    """The forum's Moodle state: who is enrolled, their posts, their grades, and the stores made."""
    people = {"11": {"matricula": "100011", "name": "Ana López"}, "12": {"matricula": "100012", "name": "Luis Pérez"},
              "13": {"matricula": "100013", "name": "Sin Posts"}}
    posts_by = {}
    grades = {}
    stored = []
    refuse_store = False
    keep_old_grade = False

    unmatched = frozenset()
    broken_reads = ()

    def __init__(self, page, host, course, activity):
        self.reads = {}
        self.settings = forum_drafts.forum_settings(POINTS)

    def roster(self, expected):
        return {uid: person for uid, person in self.people.items() if person["matricula"] in expected}

    def posts(self, uid, *, until=None):
        return forum_drafts.user_posts(payload((self.posts_by.get(uid, []), [])), uid, until=until)

    replies, reply_error = [], None

    def reply(self, posts, text, *, private):
        assert self.stored and self.stored[-1][0] in self.people, "the mark goes first"
        type(self).replies.append((posts[0]["id"], text, private))
        if self.reply_error:
            raise self.reply_error
        return True

    def grade(self, uid):
        self.reads[uid] = self.reads.get(uid, 0) + 1
        if (uid, self.reads[uid]) in self.broken_reads:
            raise InventoryRefused("Moodle did not return the student's forum grade.")
        return self.grades.get(uid)

    def store(self, uid, grade):
        if self.refuse_store:
            raise InventoryRefused("Moodle did not return the student's forum grade.")
        type(self).stored.append((uid, grade))
        if not self.keep_old_grade:
            self.grades[uid] = grade


@pytest.fixture
def fake_moodle(monkeypatch):
    @contextmanager
    def playwright():
        yield None

    FakeForum.posts_by = {"11": [post(21, 11, "Hello, I am Ana.")], "12": [post(22, 12, "Hi, I'm Luis.")]}
    FakeForum.grades, FakeForum.stored = {"12": 9.0}, []
    FakeForum.refuse_store = FakeForum.keep_old_grade = False
    FakeForum.replies, FakeForum.reply_error = [], None
    FakeForum.broken_reads, FakeForum.unmatched = (), frozenset()
    monkeypatch.setattr(forum_drafts, "sync_playwright", playwright)
    monkeypatch.setattr(forum_drafts, "_open", lambda pw, course, identity: (SimpleNamespace(close=lambda: None), None, "virtual3.uach.mx"))
    monkeypatch.setattr(forum_drafts, "Forum", FakeForum)
    monkeypatch.setattr(forum_drafts, "_enrolled", lambda course: {"100011", "100012", "100013"})
    seen = []

    def review(instructions, guide, evidence, **_):
        seen.append((instructions, guide, evidence))
        return assignment_drafts.Review(score_percent=85, feedback="Clear introduction.", criteria=["Introduces self"])

    monkeypatch.setattr(assignment_drafts, "review_evidence", review)
    return seen


ACTIVITY = SimpleNamespace(name="Forum 1: introductions", rubric="", moodle_cmid=55, moodle_modname="forum")
COURSE = SimpleNamespace(id=1, moodle_course_id="9046", moodle_server="virtual3")


def test_a_draft_covers_students_who_posted_and_have_no_grade(fake_moodle):
    result = forum_drafts.draft(COURSE, ACTIVITY, None, owner="p@uach.mx", is_admin=False, student="", on_step=lambda _: None)
    assert [(p["full_name"], p["proposed_grade"], p["maximum_points"]) for p in result["plans"]] == [("Ana López", 8.5, 10.0)]
    assert "moodle_user_id" not in result["plans"][0] and result["unavailable"] == []
    instructions, guide, evidence = fake_moodle[0]
    assert instructions.startswith("Forum: Forum 1: introductions\nIntroduce yourself") and "Hello, I am Ana." in evidence[0]
    assert "100011" not in evidence[0] and "Ana López" not in evidence[0]
    saved = forum_drafts.draft(COURSE, ACTIVITY, None, owner="p@uach.mx", is_admin=False, student="",
                               on_step=lambda _: None, for_save=True)["plans"][0]
    assert saved["moodle_user_id"] == "11" and saved["matricula"] == "100011" and saved["evidence_hash"]
    only_luis = forum_drafts.draft(COURSE, ACTIVITY, None, owner="p", is_admin=False, student="Luis Pérez", on_step=print)
    assert only_luis["plans"] == []  # already graded in Moodle
    nobody = forum_drafts.draft(COURSE, ACTIVITY, None, owner="p", is_admin=False, student="Nadie", on_step=print)
    assert nobody["state"] == "student_not_found"


def test_long_posts_are_left_for_the_professor(fake_moodle):
    FakeForum.posts_by["11"] = [post(21, 11, "word " * 6000)]
    result = forum_drafts.draft(COURSE, ACTIVITY, None, owner="p", is_admin=False, student="", on_step=print)
    assert result["plans"] == [] and "longer posts" in result["unavailable"][0]["reason"] and not fake_moodle


@pytest.mark.parametrize("change", [
    {"message": '<p>My presentation:</p><p><img src="https://v/pluginfile.php/1/me.jpg" alt="me"></p>'},
    {"message": '<p>Listen</p><video controls><source src="x.mp4"></video>'}, {"attachments": [{}]}])
def test_posts_with_something_the_ai_cannot_see_are_left_for_the_professor(fake_moodle, change):
    FakeForum.posts_by["11"] = [{**post(21, 11, "Hello"), **change}]
    result = forum_drafts.draft(COURSE, ACTIVITY, None, owner="p", is_admin=False, student="", on_step=print)
    assert result["plans"] == [] and "can't open" in result["unavailable"][0]["reason"] and not fake_moodle


def test_an_emoticon_is_not_a_picture_to_review(fake_moodle):
    FakeForum.posts_by["11"] = [post(21, 11, 'Hello <img class="icon emoticon" src="smile.svg" alt="smile">')]
    assert _plans()


def _plans():
    return forum_drafts.draft(COURSE, ACTIVITY, None, owner="p", is_admin=False, student="",
                              on_step=lambda _: None, for_save=True)["plans"]


def test_an_approved_grade_is_saved_and_read_back(fake_moodle):
    plans = _plans()
    result = forum_drafts.save_marks(COURSE, ACTIVITY, None, plans, on_step=lambda _: None)
    assert result == {"saved": plans, "uncertain": 0, "commented": 0, "reason": None}
    assert FakeForum.stored == [("11", 8.5)] and FakeForum.replies == []  # its text explains the mark to the professor


# ── The comment, as a reply to the student's post ────────────────────────────────────────────────

def _commented(**readers):
    return forum_drafts.draft(COURSE, ACTIVITY, None, owner="p", is_admin=False, student="", on_step=lambda _: None,
                              for_save=True, for_student=True, **readers)["plans"]


@pytest.mark.parametrize("readers", [{}, {"public": True}])
def test_the_comment_is_a_reply_after_the_mark_private_unless_it_was_written_for_the_group(fake_moodle, monkeypatch, readers):
    asked = []
    review = assignment_drafts.review_evidence
    monkeypatch.setattr(assignment_drafts, "review_evidence", lambda *a, **k: asked.append(k) or review(*a, **k))
    plans = _commented(**readers)
    assert plans[0]["for_student"] and plans[0].get("public", False) is asked[0].get("public", False) is bool(readers)
    result = forum_drafts.save_marks(COURSE, ACTIVITY, None, plans, on_step=lambda _: None)
    assert result["commented"] == 1 and FakeForum.replies == [("21", "Clear introduction.", not readers)]
    # The same run again finds the mark, so nobody is ever answered twice.
    again = forum_drafts.save_marks(COURSE, ACTIVITY, None, plans, on_step=lambda _: None)
    assert (again["saved"], again["commented"], len(FakeForum.replies)) == ([], 0, 1)


def test_a_mark_moodle_did_not_confirm_gets_no_comment(fake_moodle):
    plans = _commented()
    FakeForum.keep_old_grade = True
    result = forum_drafts.save_marks(COURSE, ACTIVITY, None, plans, on_step=lambda _: None)
    assert result["uncertain"] == 1 and result["commented"] == 0 and FakeForum.replies == []


@pytest.mark.parametrize(("error", "tries", "reason"), [
    (InventoryRefused("x"), 2, None), (MoodleSourceError("x"), 2, None),
    (forum_drafts.ShownToAll(forum_drafts.SHOWN_TO_ALL), 1, forum_drafts.SHOWN_TO_ALL)])
def test_a_failed_comment_never_costs_a_mark_and_an_exposed_one_stops_the_rest(fake_moodle, error, tries, reason):
    FakeForum.grades = {}
    plans = _commented()
    FakeForum.reply_error = error
    result = forum_drafts.save_marks(COURSE, ACTIVITY, None, plans, on_step=lambda _: None)
    assert result["saved"] == plans and len(plans) == 2 and result["commented"] == 0
    assert len(FakeForum.replies) == tries and result["reason"] == reason


def test_one_students_moodle_error_never_hides_the_marks_already_saved(fake_moodle, monkeypatch):
    FakeForum.grades = {}
    plans, store_mark = _plans(), FakeForum.store

    def store_one(self, uid, grade):
        if uid == "12":
            raise MoodleSourceError("Moodle refused a course request.")
        store_mark(self, uid, grade)

    monkeypatch.setattr(FakeForum, "store", store_one)
    result = forum_drafts.save_marks(COURSE, ACTIVITY, None, plans, on_step=lambda _: None)
    assert [plan["moodle_user_id"] for plan in result["saved"]] == ["11"] and result["uncertain"] == 1


class Service:
    """Moodle 4.5's forum service: without the permission, a private reply is posted for everyone, with no error."""

    def __init__(self, *, may=True, hides=False):
        self.may, self.hides, self.posted, self.key = may, hides, [], "key"

    def request(self, path, *, method, params, data):
        assert (path, method, params["sesskey"]) == ("/lib/ajax/service.php", "POST", "key")
        args, name = data[0]["args"], data[0]["methodname"]
        if name == forum_drafts.REPLY:
            options = {item["name"]: item["value"] for item in args["options"]}
            assert set(args) == {"postid", "subject", "message", "messageformat", "options"} and args["messageformat"] == 1
            assert options["discussionsubscribe"] == "0"  # the professor isn't subscribed to every thread
            mine = {"id": 900, "message": args["message"], "isdeleted": False,
                    "isprivatereply": options.get("private") == "1" and self.may}
            self.posted.append({**args, "private": mine["isprivatereply"]})
            self.shown = [] if self.hides else [mine]
            answer = {"postid": 900, "post": mine, "warnings": []}
        else:
            assert name == forum_drafts.DISCUSSION and args == {"discussionid": 1}
            answer = {"posts": [{"id": 21, "message": "Hello", "isprivatereply": False}, *self.shown]}
        return SimpleNamespace(json=lambda: [{"error": False, "data": answer}])


def _forum(service):
    forum = object.__new__(forum_drafts.Forum)
    forum.site = service
    return forum


def _read(*mine, parents=()):
    return forum_drafts.user_posts(payload((list(mine), list(parents))), "11")


@pytest.mark.parametrize("private", [True, False])
def test_the_reply_goes_under_the_students_own_topic_and_is_read_back(private):
    posts = _read(post(20, 11, "Nice!", parent=5, created=900), post(21, 11, "My topic", created=1000),
                  parents=[post(5, 12, "Luis's topic")])
    service = Service()
    assert _forum(service).reply(posts, "Good <start>\nKeep going", private=private)
    (sent,) = service.posted
    assert sent["postid"] == 21 and sent["private"] is private and sent["subject"] == "Re: topic 1 & more"
    assert sent["message"] == "<p>Good &lt;start&gt;<br>Keep going</p>"
    assert _forum(Service()).reply(posts[:1], "Good", private=private)  # only answered a classmate: there, then
    assert not _forum(Service(hides=True)).reply(posts, "Good", private=private)


def test_without_moodles_permission_a_private_comment_is_not_posted_at_all():
    mine = post(21, 11, "My topic")
    denied = {**mine, "capabilities": {"reply": True, "canreplyprivately": False}}
    service = Service(may=False)
    assert not _forum(service).reply(_read(denied), "You wrote 'I goed'", private=True) and service.posted == []
    assert not _forum(service).reply(_read({**mine, "capabilities": {}}), "x", private=True) and service.posted == []
    closed = {**mine, "capabilities": {"reply": False, "canreplyprivately": True}}
    assert not _forum(service).reply(_read(closed), "x", private=False) and service.posted == []
    # Taken away between the check and the post: the run stops there and says so.
    with pytest.raises(forum_drafts.ShownToAll):
        _forum(service).reply(_read(mine), "You wrote 'I goed'", private=True)


@pytest.mark.parametrize("change", ["edited", "graded", "refused", "not_kept"])
def test_a_grade_is_not_saved_on_changed_work_and_never_reported_unverified(fake_moodle, change):
    plans = _plans()
    if change == "edited":
        FakeForum.posts_by["11"] = [post(21, 11, "Hello, I am Ana. Edited after the draft.")]
    elif change == "graded":
        FakeForum.grades["11"] = 6.0
    elif change == "refused":
        FakeForum.refuse_store = True
    else:
        FakeForum.keep_old_grade = True
    result = forum_drafts.save_marks(COURSE, ACTIVITY, None, plans, on_step=lambda _: None)
    assert result["saved"] == []
    assert result["uncertain"] == (1 if change in ("refused", "not_kept") else 0)
    assert FakeForum.stored == ([("11", 8.5)] if change == "not_kept" else [])


@pytest.mark.parametrize("broken", [{"proposed_grade": 11}, {"proposed_grade": -1}, {"moodle_user_id": ""},
                                    {"evidence_hash": ""}, {"matricula": ""}, {"maximum_points": 0}])
def test_a_malformed_plan_is_refused_before_moodle_opens(fake_moodle, monkeypatch, broken):
    plans = [{**_plans()[0], **broken}]
    monkeypatch.setattr(forum_drafts, "_open", lambda *_: pytest.fail("Moodle must not open"))
    with pytest.raises(InventoryRefused, match="missing or out-of-range"):
        forum_drafts.save_marks(COURSE, ACTIVITY, None, plans, on_step=lambda _: None)


@pytest.mark.parametrize(("read", "uncertain", "stored"), [(1, 0, ["12"]), (2, 1, ["11", "12"])])
def test_one_students_failed_read_never_hides_the_grades_already_saved(fake_moodle, read, uncertain, stored):
    """Read 1 is before the save (skipped), read 2 is the read-back (uncertain). The other student still counts."""
    FakeForum.grades = {}
    plans = _plans()
    assert len(plans) == 2
    FakeForum.broken_reads = (("11", read),)
    result = forum_drafts.save_marks(COURSE, ACTIVITY, None, plans, on_step=lambda _: None)
    assert [plan["moodle_user_id"] for plan in result["saved"]] == ["12"] and result["uncertain"] == uncertain
    assert [uid for uid, _grade in FakeForum.stored] == stored


def test_a_student_moodle_hides_is_reported_never_nothing_pending(fake_moodle, monkeypatch):
    expected = {"100011", "100012"}
    shown = {"me": "9", "rows": [{"user_id": "9", "name": "Teacher", "email": ""},
                                 {"user_id": "11", "name": "Ana López", "email": "a100011@uach.mx"}]}
    found = forum_drafts.students(shown, expected)
    assert forum_drafts.unmatched(shown, found, expected) == set()  # every email shows: Luis left the course
    hidden = {**shown, "rows": [*shown["rows"], {"user_id": "12", "name": "Luis Pérez", "email": ""}]}
    assert forum_drafts.unmatched(hidden, found, expected) == {"100012"}
    assert forum_drafts.unmatched({"me": "9", "rows": []}, {}, expected) == expected
    monkeypatch.setattr(forum_drafts, "_names", lambda matriculas: {"100014": "Eva Ruiz"} if matriculas else {})
    monkeypatch.setattr(FakeForum, "people", {})
    FakeForum.unmatched = frozenset({"100014"})
    everyone = forum_drafts.draft(COURSE, ACTIVITY, None, owner="p", is_admin=False, student="", on_step=print)
    assert [row["name"] for row in everyone["unavailable"]] == ["Eva Ruiz"] and "state" not in everyone
    one = forum_drafts.draft(COURSE, ACTIVITY, None, owner="p", is_admin=False, student="Nadie", on_step=print)
    assert one["state"] == "student_not_found"


def test_a_forum_graded_in_moodle_never_stops_a_scheduled_period(monkeypatch):
    """A scale or ratings forum is read like any other mark given in Moodle; asked by hand, it says why."""
    monkeypatch.setattr(automatic, "_check_scope", lambda *args: None)
    monkeypatch.setattr(automatic.jobs, "update", lambda *args, **kwargs: None)

    def refuse(*args, **kwargs):
        raise forum_drafts.GradedInMoodle(forum_drafts.NOT_POINTS)

    monkeypatch.setattr(forum_drafts, "draft", refuse)
    monkeypatch.setattr(automatic.comments, "wanted", lambda *args: True)
    monkeypatch.setattr(automatic.comments, "private", lambda *args: True)
    activity = SimpleNamespace(id=5, moodle_modname="forum")
    professor = SimpleNamespace(id=1, email="p@uach.mx", is_admin=False)

    def run(options):
        return automatic.run(None, 0, professor, COURSE, [{"activity": activity, "action": "draft"}],
                             {"5": {"state": "changed"}}, None, "",
                             lambda ids, **kwargs: {"matched_activity_ids": ids}, draft_options=options)["activities"]["5"]

    assert run({5: {}}) == {"state": "gradebook"}
    assert run(None) == {"state": "unavailable", "reason": forum_drafts.NOT_POINTS}


def test_a_changed_maximum_stops_the_save(fake_moodle):
    plans = [{**_plans()[0], "maximum_points": 20.0}]
    with pytest.raises(InventoryRefused, match="settings"):
        forum_drafts.save_marks(COURSE, ACTIVITY, None, plans, on_step=lambda _: None)
    assert FakeForum.stored == []


# ── The Grades page and the chat send a forum to its drafter ─────────────────────────────────────

def test_a_forum_with_a_points_grade_is_drafted_like_homework():
    assert automatic.drafter("forum") is forum_drafts
    assert automatic.drafter("quiz").__name__.endswith("quiz_drafts")
    assert automatic.drafter("assign") is assignment_drafts
    with Session(engine, expire_on_commit=False) as sess:
        professor = Professor(email=f"forum-{uuid4().hex}@uach.mx", full_name="Synthetic Professor")
        term = Semester(name="2098-1", starts_on=date(2098, 1, 1), ends_on=date(2098, 6, 30))
        sess.add_all([professor, term])
        sess.flush()
        course = Course(professor_id=professor.id, semester_id=term.id, subject="Synthetic English", level=1,
                        group_code="FORUM", moodle_course_id="4321", moodle_server="virtual3")
        sess.add(course)
        sess.flush()
        points = Activity(course_id=course.id, name="Forum points", category="forum", moodle_item_name="Forum points",
                          moodle_modname="forum", moodle_cmid=91)
        rated = Activity(course_id=course.id, name="Forum ratings", category="forum", moodle_item_name="Forum ratings",
                         moodle_modname="forum", moodle_cmid=92)
        sess.add_all([points, rated])
        store.save_snapshot(sess, course.id, {"moodle_host": "virtual3.uach.mx", "idc": "4321", "sections": [
            {"section": 1, "name": "Unit 1", "activities": [
                {"cmid": "91", "name": points.name, "modname": "forum", "grading_method": "assistant"},
                {"cmid": "92", "name": rated.name, "modname": "forum", "grading_method": "instructor"},
            ]}]}, commit=False)
        sess.flush()
        actions = {row["activity"].name: row["action"] for row in queue.rows(sess, course.id)}
        sess.rollback()
    assert actions["Forum ratings"] == "check"
    assert actions["Forum points"] == "draft"  # it was "moodle": a link to grade it by hand


@pytest.mark.parametrize(("grade", "assessed", "method"), [("point", "0", "assistant"), ("scale", "0", "instructor"),
                                                           ("none", "1", "instructor"), ("none", "0", "ungraded")])
def test_only_a_forum_in_points_is_offered_for_drafts(grade, assessed, method):
    from musai.grading import methods

    site = SimpleNamespace(course_id=9, form=lambda *args: {"data": {"grade_forum[modgrade_type]": grade, "assessed": assessed}})
    snapshot = {"sections": [{"activities": [{"modname": "forum", "cmid": 5}]}]}
    methods.inspect_settings(site, snapshot)
    assert snapshot["sections"][0]["activities"][0]["grading_method"] == method


def test_the_moodle_functions_are_the_ones_its_own_grader_calls():
    """Read live on virtual3, December 21, 2026: the names used before ("…point_external_fetch") don't exist, so
    every forum grade failed while the simulated tests passed."""
    assert forum_drafts.FETCH == "core_grades_grader_gradingpanel_point_fetch"
    assert forum_drafts.STORE == "core_grades_grader_gradingpanel_point_store"


def test_settings_locked_by_the_first_grade_are_still_read():
    """Moodle locks an activity's grade type and maximum once anyone is graded, and stops sending them."""
    from musai.coursebuild.content_moodle import all_values
    from musai.grading import methods

    locked = {"data": {"instance": "77", "assessed": "0"},
              "disabled_values": {"grade_forum[modgrade_type]": "point", "grade_forum[modgrade_point]": "10"}}
    assert forum_drafts.forum_settings(all_values(locked))["maximum"] == 10
    graded = {"data": {}, "disabled_values": {"grade[modgrade_type]": "point", "grade[modgrade_point]": "100"}}
    site = SimpleNamespace(course_id=9, form=lambda url, *args: graded if "update=6" in url else locked)
    snapshot = {"sections": [{"activities": [{"modname": "forum", "cmid": 5}, {"modname": "assign", "cmid": 6}]}]}
    methods.inspect_settings(site, snapshot)
    assert [item["grading_method"] for item in snapshot["sections"][0]["activities"]] == ["assistant", "assistant"]


def test_a_homework_that_already_has_grades_can_still_be_saved_to(monkeypatch):
    from musai.coursebuild import content_moodle
    from musai.grading import activity_submission

    form = {"data": {}, "disabled_values": {"grade[modgrade_type]": "point", "grade[modgrade_point]": "100"}}
    monkeypatch.setattr(content_moodle, "ContentMoodle", lambda *args: SimpleNamespace(form=lambda *a: form))
    page = SimpleNamespace(evaluate=lambda _js: "key")
    course, activity = SimpleNamespace(moodle_course_id="9048"), SimpleNamespace(moodle_cmid=6)
    assert activity_submission.assignment_maximum(page, "virtual3.uach.mx", course, activity) == 100
    form["disabled_values"]["grade[modgrade_type]"] = "scale"
    with pytest.raises(InventoryRefused):
        activity_submission.assignment_maximum(page, "virtual3.uach.mx", course, activity)
