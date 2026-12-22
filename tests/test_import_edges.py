"""Moodle exports that used to import a wrong grade without a word (the December 22, 2026 review), and rounding."""
import pandas as pd
import pytest
from sqlmodel import Session, select

from musai.db import engine
from musai.grading.engine import one_decimal, pct_to_10
from musai.grading.importer import _coerce_pct, load_gradebook
from musai.grading.ingest import ingest_gradebook
from musai.models import Activity, Course, Enrollment, Grade, PartialGrade, Student
from tests.test_course_weights import weighted_course  # noqa: F401  (fixture)

IDENTITY = ["Nombre", "Apellido(s)", "Número de ID", "Dirección Email"]


def _file(path, columns, *rows):
    pd.DataFrame([IDENTITY + columns, *rows]).to_excel(path, sheet_name="Calificaciones", header=False, index=False)
    return path


@pytest.mark.parametrize(("cell", "value"), [
    ("90.00 %", 90.0), ("59,50 %", 59.5), ("0,50 %", 0.5), ("1,050.00 %", 1050.0), ("100", 100.0), ("0.9", 90.0),
    ("0,9", 90.0), ("-", None), ("", None), ("Excelente", None)])
def test_a_decimal_comma_is_a_decimal(cell, value):
    assert _coerce_pct(cell) == value


def test_activities_that_share_a_name_are_left_out_and_totals_are_not_activities(tmp_path):
    read = load_gradebook(_file(
        tmp_path / "same.xlsx",
        ["Examen:Unidad 1 (Real)", "Examen:Unidad 1 (Porcentaje)", "Tarea:Unidad 1 (Porcentaje)",
         "Tarea:Ensayo (Porcentaje)", "Tarea:Ensayo (Porcentaje)", "Tarea:Total recall (Porcentaje)",
         "Total Tareas (Porcentaje)", "Tarea:Video (Real)", "Tarea:Video (Porcentaje)"],
        ["Ana", "López", "694215", "a@x", "9", "90.00 %", "30.00 %", "80.00 %", "70.00 %", "60.00 %", "55.00 %", "4", "40.00 %"]))
    assert dict(zip(read["activity"], read["pct"])) == {"Total recall": 60.0, "Video": 40.0}
    assert sorted(read.attrs["ambiguous"]) == ["Ensayo", "Unidad 1"]


def test_a_mark_deleted_in_moodle_goes_and_one_moodle_does_not_have_yet_stays(weighted_course, tmp_path):  # noqa: F811
    _client, course_id, _period, activities, _token = weighted_course
    with Session(engine) as sess:
        course = sess.get(Course, course_id)
        rows = [sess.get(Activity, number) for number in activities]
        for activity in rows:
            activity.moodle_item_name = activity.name
        student = sess.exec(select(Student).join(Enrollment).where(Enrollment.course_id == course_id)).one()
        grades = {activity.name: sess.exec(select(Grade).where(Grade.activity_id == activity.id)).one() for activity in rows}
        grades["Project"].source = grades["Practice A"].source = grades["Practice B"].source = "moodle_csv"
        grades["Exam"].source = "assistant"
        sess.commit()
        path = _file(tmp_path / "gone.xlsx", [f"Tarea:{activity.name} (Porcentaje)" for activity in rows],
                     ["Weights", "Fixture", student.matricula, "w@x", "-", "-", "20.00 %", "Excelente"])
        counts = ingest_gradebook(sess, course, path)
        sess.commit()
        left = {activity.name for activity in rows
                if sess.exec(select(Grade).where(Grade.activity_id == activity.id)).first()}
    assert counts["grades_removed"] == 1 and counts["grades_updated"] == 0
    assert left == {"Exam", "Practice A", "Practice B"}


@pytest.mark.parametrize(("percent", "grade"), [(72.5, 7.3), (84.5, 8.5), (94.5, 9.5), (59.49, 5.9),
                                                (59.5, 6.0), (59.49999999999999, 6.0), (69.4, 6.9), (0, 0.1), (100, 10.0)])
def test_a_half_goes_up_as_in_the_excel_file(percent, grade):
    assert pct_to_10(percent) == grade


def test_float_dust_under_a_half_still_goes_up():
    total = 100 * 0.1 + 55 * 0.2 + 55 * 0.7  # 59.5 by hand
    assert pct_to_10(total) == 6.0
    assert one_decimal(5.949999999999999) == 6.0 and one_decimal(5.9499) == 5.9
    assert PartialGrade(student_id=1, partial_id=1, value_0_10=7.0, extra_points=0.25).sega_value == 7.3
