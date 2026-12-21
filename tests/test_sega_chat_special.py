"""Special exams (Extraordinario, Título de Suficiencia) from the Course Assistant chat (December 21, 2026).

"Send the Extraordinario to SEGA" offers only the students registered for it, each with their exam grade, and the
same read-only check, typed confirmation and single save as an ordinary period. SEGA's read is faked as in
`test_sega_chat`; the last tests drive the real writer against `devtools/sega_sim.py`. Nothing reaches SEGA.
"""
import json
from datetime import datetime

import pytest
from sqlmodel import Session

from musai import special_exams
from musai.assistant import course_sega
from musai.automation import sega
from musai.db import engine
from musai.mapping import sega_group_code
from musai.models import Activity, Course, Enrollment, Grade, Partial, SegaExamSnapshot, Student
from tests.test_course_weights import weighted_course  # noqa: F401  (fixture)
from tests.test_partials_chat import OWNER, _ask, partials  # noqa: F401  (fixture)
from tests.test_sega_chat import TODAY, _check, _finished, _save, _saved_job, sega_chat, sega_save  # noqa: F401
from tests.test_sega_sim import STUDENTS, _operation, _write, sim, writer  # noqa: F401  (fixtures)


def _registrations(course, students, *, current=True):
    exam = {"key": f"{course.id}:12", "group_id": str(course.id), "period": "EXTRAORDINARIO", "date": "2026-12-09",
            "group": sega_group_code(course.sega_group_label or course.group_code), "subject": course.subject,
            "students": [{"matricula": s.matricula, "name": s.full_name} for s in students] if current else None}
    return special_exams.merge([], [exam], at=datetime(2026, 12, 5))


@pytest.fixture
def special(sega_save):
    client, course_id, period, ana, answers, read, reads, saves, fake = sega_save
    with Session(engine, expire_on_commit=False) as sess:
        course = sess.get(Course, course_id)
        course.group_code = f"EXTRA-{course_id}"  # its own group: registrations never match an ambiguous course
        extra = Partial(course_id=course_id, name="Extraordinario", sega_evaluacion="EXTRAORDINARIO",
                        weight_general=0, weight_special=0, weight_exam=1)
        sess.add(extra)
        sess.flush()
        exam = Activity(course_id=course_id, name="Examen extraordinario", category="exam", moodle_modname="quiz",
                        moodle_cmid=9901, moodle_item_name="Examen extraordinario", partial_id=extra.id)
        uno = Student(full_name="Registrada Prueba Uno", matricula=str(611000000 + course_id))
        dos = Student(full_name="Registrado Prueba Dos", matricula=str(612000000 + course_id))
        sess.add_all([exam, uno, dos])
        sess.flush()
        sess.add_all([Enrollment(course_id=course_id, student_id=uno.id), Enrollment(course_id=course_id, student_id=dos.id),
                      Grade(activity_id=exam.id, student_id=uno.id, value=85, source="moodle_csv"),
                      Grade(activity_id=exam.id, student_id=dos.id, value=92, source="moodle_csv"),
                      # Enrolled, graded, but not registered: never sent.
                      Grade(activity_id=exam.id, student_id=ana.id, value=100, source="moodle_csv")])
        key = (course.professor_id, course.semester_id)
        snapshot = sess.get(SegaExamSnapshot, key) or SegaExamSnapshot(
            professor_id=key[0], semester_id=key[1], job_id=1, checked_at=datetime(2026, 12, 5))
        snapshot.exams_json = json.dumps(_registrations(course, [uno, dos]))
        sess.add(snapshot)
        sess.commit()
    state = {"client": client, "course": course, "extra": extra, "exam": exam, "uno": uno, "dos": dos, "ana": ana,
             "answers": answers, "read": read, "saves": saves}
    yield state
    with Session(engine) as sess:  # the snapshot is per professor and semester: don't leak it into other tests
        row = sess.get(SegaExamSnapshot, key)
        if row:
            sess.delete(row)
            sess.commit()


def _send_special(s):
    return _ask(s["client"], s["course"].id, "Send the Extraordinario to SEGA", s["answers"],
                {"intent": "sega", "period": str(s["extra"].id)})


def test_a_special_exam_card_offers_only_the_registered_students(special):
    job = _send_special(special)
    assert "sega" in job["result"], json.dumps(job["result"], ensure_ascii=False)[:800]
    card = job["result"]["sega"]
    assert card["values"] == {special["uno"].matricula: 8.5, special["dos"].matricula: 9.2}
    assert card["evaluation"] == "EXTRAORDINARIO" and card["count"] == 2
    text = json.dumps(job["result"]["answer"], ensure_ascii=False)
    assert "2 registered students' exam grades would go to SEGA" in text
    assert "Registrada Prueba Uno" in text and special["ana"].full_name not in text


def test_a_registered_student_without_a_grade_stops_the_card_and_is_named(special):
    with Session(engine) as sess:
        grade = sess.exec(Grade.__table__.select().where(Grade.activity_id == special["exam"].id,
                                                         Grade.student_id == special["dos"].id)).first()
        sess.delete(sess.get(Grade, grade.id))
        sess.commit()
    job = _send_special(special)
    assert "sega" not in job["result"]
    text = json.dumps(job["result"], ensure_ascii=False)
    assert "1 registered student has no grade in Extraordinario yet" in text and "Registrado Prueba Dos" in text


def test_without_a_checked_registration_list_the_chat_sends_to_the_special_exams_page(special):
    with Session(engine) as sess:
        course = sess.get(Course, special["course"].id)
        row = sess.get(SegaExamSnapshot, (course.professor_id, course.semester_id))
        row.exams_json = json.dumps(_registrations(course, [], current=False))
        sess.add(row)
        sess.commit()
    job = _send_special(special)
    assert "sega" not in job["result"]
    assert "Check who is registered for Extraordinario on the Special Exams page first." in json.dumps(job["result"])


def test_a_registered_student_sega_does_not_list_blocks_the_save(special, monkeypatch):
    only_uno = special["uno"].matricula

    def read(plan, user, pwd, *, headless, with_state=False):
        rows = {only_uno: {"grade": None, "source": "select_blank"}}
        return (rows, {"date": "", "closed": None}) if with_state else rows

    monkeypatch.setattr(sega, "_read_sega", read)
    job = _send_special(special)
    client, course_id = special["client"], special["course"].id
    _check(client, course_id, job["id"])
    check = _finished(course_id, job["id"])
    assert check["result"]["ok"] and not check["result"]["ready"] and check["result"]["error"] == course_sega.NOT_LISTED
    shown = client.get(f"/courses/{course_id}/content-assistant/{job['id']}/sega/check/{check['id']}").text
    assert "list every registered student" in shown and "Registered but not in SEGA" in shown
    assert "data-sega-save" not in shown
    refused = _save(client, course_id, job["id"], course_sega.phrase(job["result"]["sega"]), TODAY)
    assert refused.status_code == 409 and not special["saves"]


def test_a_clean_check_saves_the_registered_exam_grades_once(special):
    job = _send_special(special)
    client, course_id = special["client"], special["course"].id
    _check(client, course_id, job["id"])
    check = _finished(course_id, job["id"])
    assert check["result"]["ready"], check["result"]
    started = _save(client, course_id, job["id"], course_sega.phrase(job["result"]["sega"], "es").lower(), TODAY)
    assert started.status_code == 200, started.text[:300]
    assert _saved_job()["status"] == "done"
    (call,) = special["saves"]
    operation = call["operation"]
    assert operation["evaluacion"] == "EXTRAORDINARIO" and operation["origin"] == "chat"
    assert operation["computed"] == operation["planned"] == job["result"]["sega"]["values"]
    assert special["ana"].matricula not in operation["computed"] and operation["skipped_deactivated"] == []


def test_a_grade_changed_after_the_review_is_refused(special):
    job = _send_special(special)
    with Session(engine) as sess:
        row = sess.exec(Grade.__table__.select().where(Grade.activity_id == special["exam"].id,
                                                       Grade.student_id == special["uno"].id)).first()
        sess.get(Grade, row.id).value = 60
        sess.commit()
    client, course_id = special["client"], special["course"].id
    refused = _check(client, course_id, job["id"])
    assert refused.status_code == 409 and "changed" in refused.text


# ── the real writer, against the simulator ───────────────────────────────────

def test_the_writer_saves_a_special_exam_for_the_registered_students_only(writer):
    fake, _ = writer
    registered = [STUDENTS[0][0], STUDENTS[2][0]]
    fake.evaluation("1ED-A", "EXTRAORDINARIO").registered = registered
    result = _write(_operation(evaluacion="EXTRAORDINARIO", computed={registered[0]: 7.0, registered[1]: 6.5}))
    assert result["outcome"] == "saved", result
    assert fake.saves == [{"grupo": "1ED-A", "evaluacion": "EXTRAORDINARIO", "fecha": TODAY,
                           "grades": {registered[0]: "7.0", registered[1]: "6.5"}}]
    assert fake.evaluation("1ED-A", "PARCIAL 1").grades == {}


def test_the_writer_refuses_a_special_exam_roster_that_isnt_segas(writer):
    fake, _ = writer
    fake.evaluation("1ED-A", "EXTRAORDINARIO").registered = [STUDENTS[0][0]]
    with pytest.raises(Exception, match="roster differs"):
        _write(_operation(evaluacion="EXTRAORDINARIO", computed={STUDENTS[0][0]: 7.0, STUDENTS[1][0]: 8.0}))
    assert not fake.saves


# ── "who is registered for the Extraordinario?" ──────────────────────────────

def test_the_chat_can_read_who_is_registered_and_their_exam_grades(special):
    from musai.assistant import course_reader

    tools = {tool.__name__: tool for tool in course_reader.course_tools(special["course"].id, lambda: ({}, 0))}
    (period,) = tools["special_exams"]()["special_periods"]
    assert period["period"] == "Extraordinario" and period["sega_evaluation"] == "EXTRAORDINARIO"
    assert period["registered"] == 2 and period["graded"] == 2 and period["exam_date"] == "2026-12-09"
    assert {(s["name"], s["exam_grade"]) for s in period["students"]} == {
        ("Registrada Prueba Uno", 8.5), ("Registrado Prueba Dos", 9.2)}
    assert special["ana"].full_name not in json.dumps(period, ensure_ascii=False)


def test_without_a_registration_list_the_tool_says_where_to_check(special):
    from musai.assistant import course_reader

    with Session(engine) as sess:
        course = sess.get(Course, special["course"].id)
        row = sess.get(SegaExamSnapshot, (course.professor_id, course.semester_id))
        sess.delete(row)
        sess.commit()
    tools = {tool.__name__: tool for tool in course_reader.course_tools(special["course"].id, lambda: ({}, 0))}
    (period,) = tools["special_exams"]()["special_periods"]
    assert period["registrations"] == "unknown" and "Special Exams page" in period["note"]
