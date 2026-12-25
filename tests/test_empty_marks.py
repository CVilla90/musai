"""Before a period is closed, the professor sees which marks are empty and count as 0 (December 25, 2026)."""

from sqlmodel import Session, select

from musai.assistant import tools
from musai.db import engine
from musai.grading import empty_marks
from musai.models import Activity, ActivityGradingStatus, Course, Grade, Partial
from tests.test_course_weights import weighted_course  # noqa: F401  (fixture)
from tests.test_partials_chat import _ask, _page, partials  # noqa: F401  (fixture)
from tests.test_sega_chat import _send, sega_chat  # noqa: F401  (fixture)


def _drop(activity_id, student_id=None):
    with Session(engine) as sess:
        for grade in sess.exec(select(Grade).where(Grade.activity_id == activity_id)):
            if student_id in (None, grade.student_id):
                sess.delete(grade)
        sess.commit()


def _activities(course_id):
    with Session(engine) as sess:
        return [a.id for a in sess.exec(select(Activity).where(Activity.course_id == course_id).order_by(Activity.id))]


def _found(period):
    with Session(engine) as sess:
        return empty_marks.find(sess, sess.get(Partial, period))


def _waiting(course_id, activity_id, submitted, graded, cmid=None):
    with Session(engine) as sess:
        course, activity = sess.get(Course, course_id), sess.get(Activity, activity_id)
        activity.moodle_modname = "assign"
        host, moodle_course, real, module = empty_marks.status.binding(course, activity)
        sess.add(ActivityGradingStatus(activity_id=activity_id, moodle_host=host, moodle_course_id=moodle_course,
                                       moodle_cmid=cmid or real, moodle_modname=module, submitted=submitted, graded=graded))
        sess.commit()


def test_a_complete_period_says_nothing(partials):  # noqa: F811
    client, course_id, period, ana, answers = partials
    assert _found(period) == []
    text = _ask(client, course_id, "Compute Partial 1", answers, {"intent": "compute", "period": str(period)})["result"]["answer"]["text"]
    assert "empty mark" not in text


def test_the_compute_card_lists_what_is_missing(partials):  # noqa: F811
    client, course_id, period, ana, answers = partials
    project, exam, practice, _ = _activities(course_id)
    _drop(project, ana.id)
    _drop(exam)
    _drop(practice, ana.id)
    _waiting(course_id, practice, submitted=2, graded=1)
    text = _ask(client, course_id, "Compute Partial 1", answers, {"intent": "compute", "period": str(period)})["result"]["answer"]["text"]
    assert "**4 empty marks count as 0 in Partial 1:**" in text
    assert "- **Exam**: nobody has a mark, so every grade comes out lower." in text
    assert f"- **Project**: {ana.full_name}." in text
    assert f"- **Practice A**: {ana.full_name}. 1 handed in and not graded yet. Grade it first." in text
    assert text.index("Practice A") < text.index("**Exam**") < text.index("**Project**")     # what the professor can fix goes first
    assert "Moodle leaves empty marks out" in text


def test_a_zero_is_a_mark(partials):  # noqa: F811
    _, course_id, period, ana, _ = partials
    project = _activities(course_id)[0]
    _drop(project, ana.id)
    with Session(engine) as sess:
        sess.add(Grade(student_id=ana.id, activity_id=project, value=0))
        sess.commit()
    assert _found(period) == []


def test_what_does_not_count_is_not_missing(partials):  # noqa: F811
    _, course_id, period, ana, _ = partials
    project = _activities(course_id)[0]
    _drop(project)
    with Session(engine) as sess:
        sess.get(Activity, project).category = "unassigned"
        sess.commit()
    assert _found(period) == []


def test_a_status_of_another_activity_is_not_used(partials):  # noqa: F811
    _, course_id, period, ana, _ = partials
    practice = _activities(course_id)[2]
    _drop(practice, ana.id)
    _waiting(course_id, practice, submitted=9, graded=1, cmid=99999)
    assert [item["waiting"] for item in _found(period)] == [0]


def test_more_attempts_than_empty_marks_never_say_more(partials):  # noqa: F811
    _, course_id, period, ana, _ = partials
    practice = _activities(course_id)[2]
    _drop(practice, ana.id)
    _waiting(course_id, practice, submitted=9, graded=1)
    assert [item["waiting"] for item in _found(period)] == [1]


def test_the_sega_card_says_it_too(sega_chat):  # noqa: F811
    client, course_id, period, ana, answers, _, reads = sega_chat
    _drop(_activities(course_id)[0], ana.id)
    _page(client, course_id, period, "compute")
    result = _send(client, course_id, period, answers)["result"]
    assert "1 empty mark counts as 0 in Partial 1" in result["answer"]["text"] and result["sega"]["approval"] and not reads


def test_long_lists_are_cut_and_spanish_reads_well():
    found = [{"id": n, "name": f"Tarea {n}", "students": [f"Alumno {k}" for k in range(6)], "everyone": False, "waiting": 0} for n in range(10)]
    text = "\n".join(empty_marks.lines(found, "Parcial 1", "es"))
    assert "**60 calificaciones vacías cuentan como 0 en Parcial 1:**" in text
    assert "Alumno 3 y 2 más." in text and "y 2 actividades más" in text and "Tarea 8" not in text


def test_the_assistant_can_answer_what_is_missing(partials):  # noqa: F811
    _, course_id, period, ana, _ = partials
    _drop(_activities(course_id)[1], ana.id)
    with Session(engine) as sess:
        told = tools._lowered(sess, sess.get(Partial, period))
    assert told["empty_marks_counted_as_0"] == [{"activity": "Exam", "empty_marks": 1, "students": [ana.full_name]}]
