"""A saved partial grade that today's marks would change never reaches SEGA (the December 22, 2026 review)."""
import pytest
from sqlmodel import Session, select

from musai.automation import sega, sega_writer
from musai.db import engine
from musai.grading import freshness, matrix, sega_preview
from musai.models import Activity, Course, Grade, Partial, PartialGrade
from tests.test_course_weights import weighted_course  # noqa: F401  (fixture)
from tests.test_partials_chat import _page, _saved, partials  # noqa: F401  (fixture)
from tests.test_sega_chat import _send, sega_chat  # noqa: F401  (fixture)


@pytest.fixture
def saved(sega_chat):  # noqa: F811
    """One period computed and ready for SEGA."""
    client, course_id, period, ana, answers, *_ = sega_chat
    _page(client, course_id, period, "compute")
    assert _outdated(period) == set()
    return client, course_id, period, ana, answers


def _outdated(period):
    with Session(engine) as sess:
        return freshness.outdated(sess, sess.get(Partial, period))


def _refused(client, course_id, period, answers):
    """The chat's card, the check and the save all refuse; the pages ask to recompute."""
    job = _send(client, course_id, period, answers)
    assert "sega" not in job["result"] and "Recompute" in job["result"]["answer"]["text"]
    with Session(engine) as sess:
        course, partial = sess.get(Course, course_id), sess.get(Partial, period)
        with pytest.raises(RuntimeError, match="Recompute grades"):
            sega.dry_run_plan(sess, course, partial)
        with pytest.raises(sega_writer.SaveRefused, match="Recompute grades"):
            sega_writer._operation_for(sess, course, partial)
        activities = list(sess.exec(select(Activity).where(Activity.course_id == course_id)))
        assert sega_preview.periods(sess, course, [partial], activities)[0]["needs_recompute"]
    assert "Recompute grades to use the current marks" in client.get(f"/courses/{course_id}/partial/{period}/dryrun").text


def test_marks_that_changed_after_the_period_was_computed(saved):
    client, course_id, period, ana, answers = saved
    before = _saved(period, ana.id).sega_value
    with Session(engine) as sess:  # what a new Moodle import, or a mark graded with AI, does
        for grade in sess.exec(select(Grade).join(Activity).where(Activity.course_id == course_id)):
            grade.value = 100.0
            sess.add(grade)
        sess.commit()
        rows = matrix.build_grade_matrix(sess, sess.get(Course, course_id))["matrix_rows"]
    parts = [part for row in rows for part in row["partials"] if part["adjustment"]]
    assert parts and all(part["needs_recompute"] and not part["adjusted"] for part in parts)
    assert ana.id in _outdated(period)
    _refused(client, course_id, period, answers)
    _page(client, course_id, period, "compute")
    assert _outdated(period) == set() and _saved(period, ana.id).sega_value == 10.0 != before
    assert "sega" in _send(client, course_id, period, answers)["result"]


def test_an_activity_moved_to_another_period_with_the_built_in_weights(saved):
    client, course_id, period, ana, answers = saved
    with Session(engine) as sess:
        other = Partial(course_id=course_id, name="Partial 2", sega_evaluacion="PARCIAL 2")
        sess.add(other)
        sess.flush()
        activities = list(sess.exec(select(Activity).where(Activity.course_id == course_id).order_by(Activity.id)))
        for activity, category in zip(activities, ("special", "exam", "general", "general")):
            activity.category, activity.partial_id = category, period
        sess.commit()
        moved = activities[1].id
        other_id = other.id
    _page(client, course_id, period, "compute")
    assert _outdated(period) == set()
    with Session(engine) as sess:
        sess.get(Activity, moved).partial_id = other_id
        sess.commit()
    assert ana.id in _outdated(period)
    _refused(client, course_id, period, answers)


def test_a_category_with_weight_and_no_activities_stops_sega_and_warns_first(saved):
    """Homework and an exam under the built-in 60/20/20 gave 4.0 to a student with 100 in everything."""
    client, course_id, period, ana, answers = saved
    with Session(engine) as sess:
        activities = list(sess.exec(select(Activity).where(Activity.course_id == course_id).order_by(Activity.id)))
        for activity, category in zip(activities, ("special", "exam", "special", "special")):
            activity.category = category
        activities[2].category, activities[2].name = "default", "Let's talk"
        sess.commit()
    from tests.test_partials_chat import _ask

    card = _ask(client, course_id, "recompute partial 1", answers, {"intent": "compute", "period": str(period)})
    text = card["result"]["answer"]["text"]
    assert "General is worth 60% of Partial 1 and has no activities" in text
    assert "counts for nothing in Partial 1" in text and "Ask to change the weights of Partial 1" in text
    _page(client, course_id, period, "compute")
    page = client.get(f"/courses/{course_id}/partial/{period}").text
    assert "General is worth 60% of Partial 1" in page and "“Let&#39;s talk”" in page
    job = _send(client, course_id, period, answers)
    assert "sega" not in job["result"] and "General is worth 60%" in job["result"]["answer"]["text"]
    with Session(engine) as sess:
        with pytest.raises(sega_writer.SaveRefused, match="has no activities"):
            sega_writer._operation_for(sess, sess.get(Course, course_id), sess.get(Partial, period))


def test_a_period_left_with_no_activities(saved):
    _client, course_id, period, ana, _answers = saved
    with Session(engine) as sess:
        for activity in sess.exec(select(Activity).where(Activity.partial_id == period)):
            activity.partial_id = None
        row = sess.exec(select(PartialGrade).where(PartialGrade.partial_id == period,
                                                   PartialGrade.student_id == ana.id)).one()
        sess.commit()
        assert ana.id in freshness.outdated(sess, sess.get(Partial, period))
        row.components_json = "{}"  # a total that never came from activities stays good
        sess.commit()
        assert ana.id not in freshness.outdated(sess, sess.get(Partial, period))
