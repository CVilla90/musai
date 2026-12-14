"""Participation comparisons use scoped evidence and keep unknowns distinct from zero."""

from datetime import date, datetime
import json

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from musai.assistant import tools as T
from musai.models import Activity, Course, Enrollment, Grade, Partial, PartialGrade, Professor, Semester, Student


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    path = tmp_path / "participation.db"
    writer = create_engine(f"sqlite:///{path.as_posix()}")
    SQLModel.metadata.create_all(writer)
    monkeypatch.setattr("musai.semesters.today_local", lambda: date(2026, 11, 9))
    with Session(writer, expire_on_commit=False) as s:
        sem = Semester(name="2026-2", starts_on=date(2026, 7, 1), ends_on=date(2026, 12, 31))
        old = Semester(name="2026-1", starts_on=date(2026, 1, 1), ends_on=date(2026, 6, 30))
        owner = Professor(email="owner@uach.mx", full_name="Owner")
        other = Professor(email="other@uach.mx", full_name="Other")
        s.add_all([sem, old, owner, other]); s.commit()
        courses = {}
        activities = {}
        partials = {}
        for key, prof, term, code in (("mine", owner.id, sem.id, "G1"),
                                      ("other", other.id, sem.id, "G1"),
                                      ("old", owner.id, old.id, "G1"),
                                      ("unowned", None, sem.id, "UNOWNED")):
            course = Course(professor_id=prof, semester_id=term, subject="English", level=1,
                            group_code=code, gradebook_ingested_at=datetime(2026, 10, 19, 12))
            s.add(course); s.commit()
            courses[key] = course
            for n in (1, 2):
                p = Partial(course_id=course.id, name=f"Parcial {n}", sega_evaluacion=str(n))
                s.add(p); s.commit()
                partials[key, n] = p
                for category, label in (("exam", "Exam"), ("general", "Workbook")):
                    act = Activity(course_id=course.id, partial_id=p.id,
                                   name=f"{label} {n}", category=category)
                    s.add(act); s.commit()
                    activities[key, n, category] = act
        students = {}
        scenarios = (("zero_transition", 70, 0), ("unknown", 80, None),
                     ("continued", 20, 35), ("later_only", 0, 90), ("zeros", 0, 0),
                     ("draft", 60, 95), ("review", 70, 90), ("historical", 70, None))
        for i, (name, earlier, later) in enumerate(scenarios):
            student = Student(full_name=name, matricula=str(1000 + i))
            s.add(student); s.commit()
            students[name] = student
            if name != "historical":
                s.add(Enrollment(course_id=courses["mine"].id, student_id=student.id))
            for n, value in ((1, earlier), (2, later)):
                if value is not None:
                    s.add(Grade(student_id=student.id, activity_id=activities["mine", n, "exam"].id,
                                value=value, graded_at=datetime(2026, 10, 1),
                                source="ai" if name == "draft" and n == 2 else "moodle_csv",
                                needs_review=name == "review" and n == 2))
                s.add(Grade(student_id=student.id, activity_id=activities["mine", n, "general"].id,
                            value=50, graded_at=datetime(2026, 10, 1)))
                # Inflated partial summaries must not influence participation inference.
                s.add(PartialGrade(student_id=student.id, partial_id=partials["mine", n].id,
                                   value_0_10=10, final_value_0_10=10))
        for key in ("other", "old", "unowned"):
            student = Student(full_name=f"HIDDEN_{key}", matricula=key)
            s.add(student); s.commit()
            s.add(Enrollment(course_id=courses[key].id, student_id=student.id))
            for n, value in ((1, 80), (2, 0)):
                s.add(Grade(student_id=student.id, activity_id=activities[key, n, "exam"].id,
                            value=value))
        s.commit()
    # Even an accidental write through the tools' engine would fail at SQLite level.
    reader = create_engine(f"sqlite:///file:{path.as_posix()}?mode=ro&uri=true")
    monkeypatch.setattr(T, "ro_engine", reader)
    yield {"writer": writer, "owner": owner.id, "other": other.id, "courses": courses,
           "students": students, "activities": activities, "partials": partials}
    reader.dispose()
    writer.dispose()


def named(professor_id):
    return {f.__name__: f for f in T.tools_for(professor_id)}


def comparison(data, **kwargs):
    return named(data["owner"])["compare_participation"](category="exam", **kwargs)


def test_comparison_separates_zero_missing_draft_review_and_roster_history(evidence):
    result = comparison(evidence)
    assert result["counts"] == {"positive_to_zero": 1, "later_unknown": 4,
                                 "positive_both": 1, "later_positive_only": 1,
                                 "no_positive_evidence": 1}
    assert result["students_compared"] == 8
    assert result["total_matching_students"] == 5
    rows = {r["name"]: r for r in result["students"]}
    assert rows["zero_transition"]["later"]["zero_scores"] == 1
    assert rows["unknown"]["later"]["missing_grades"] == 1
    assert rows["draft"]["later"]["unusable_grades"] == 1
    assert rows["review"]["later"]["unusable_grades"] == 1
    assert rows["historical"]["in_current_local_roster"] is False
    assert rows["zero_transition"]["earlier"]["examples"][0]["usable_for_inference"] is True
    group = result["groups"][0]
    assert group["historical_students"] == 1
    assert group["current_roster_students"] == 7
    assert group["last_gradebook_import_at"] == "2026-10-19T12:00:00"
    assert group["earlier"]["activities"][0]["name"] == "Exam 1"
    assert "not submission" in result["limitations"]
    assert "Neither confirms withdrawal" in result["limitations"]


def test_all_activities_and_selected_exams_answer_different_questions(evidence):
    tool = named(evidence["owner"])["compare_participation"]
    result = tool()
    assert result["counts"]["positive_both"] == 8  # workbook scores in both partials
    assert result["students"] == []
    selected = tool(earlier_activity="Exam 1", later_activity="Exam 2")
    assert selected["counts"] == comparison(evidence)["counts"]
    all_students = comparison(evidence, include_all_students=True)
    assert len(all_students["students"]) == 8
    assert all_students["student_list_filter"] == "all"


def test_group_activity_lookup_exposes_actual_cells_including_historical_students(evidence):
    result = named(evidence["owner"])["group_activity_grades"]("G1", "Parcial 2", "Exam 2")
    assert result["total_cells"] == 8
    rows = {r["name"]: r for r in result["rows"]}
    assert rows["zero_transition"]["percentage"] == 0
    assert rows["zero_transition"]["evidence"] == "zero_score"
    assert rows["unknown"]["percentage"] is None
    assert rows["unknown"]["status"] == "not_recorded"
    assert rows["draft"]["percentage"] == 95
    assert rows["draft"]["usable_for_inference"] is False
    assert rows["historical"]["in_current_local_roster"] is False
    assert rows["continued"]["recorded_at"] == "2026-10-01T00:00:00"


def test_new_tools_keep_owner_semester_and_unowned_boundaries(evidence):
    owner = named(evidence["owner"])
    for tool, args in (("compare_participation", {}),
                       ("group_activity_grades", {"group_code": "G1", "partial": "Parcial 1"})):
        output = json.dumps(owner[tool](**args))
        assert "HIDDEN" not in output
        assert "error" in named(None)[tool](**args)
        assert "error" in owner[tool](**{**args, "group_code": "UNOWNED"})
        assert "error" in owner[tool](**{**args, "semester": "not-a-semester"})
        history = json.dumps(owner[tool](**{**args, "semester": "2026-1"}))
        assert "HIDDEN_old" in history
        assert "zero_transition" not in history
        colleague = json.dumps(named(evidence["other"])[tool](**args))
        assert "HIDDEN_other" in colleague
        assert "zero_transition" not in colleague


def test_ambiguous_or_missing_mappings_return_choices_without_guesses(evidence):
    tool = named(evidence["owner"])["group_activity_grades"]
    assert "available_partials" in tool("G1", "Parcial")
    assert "available_activities" in tool("G1", "Parcial 1", "does not exist")
    with Session(evidence["writer"]) as s:
        s.add(Activity(course_id=evidence["courses"]["mine"].id,
                       partial_id=evidence["partials"]["mine", 1].id,
                       name="Exam 1", category="exam"))
        s.commit()
    assert "available_activities" in tool("G1", "Parcial 1", "Exam 1")
    act_id = str(evidence["activities"]["mine", 1, "exam"].id)
    assert tool("G1", "Parcial 1", act_id)["total_cells"] == 8
    result = comparison(evidence, earlier_activity="Exam 1")
    assert result["groups_unavailable"] == 1
    assert result["students_compared"] == 0
    assert "available_activities" in result["groups"][0]["earlier_error"]


def test_partial_mapping_to_another_course_is_not_followed(evidence):
    with Session(evidence["writer"]) as s:
        own_exam = s.get(Activity, evidence["activities"]["mine", 1, "exam"].id)
        own_exam.partial_id = evidence["partials"]["other", 1].id
        s.add(own_exam); s.commit()
    result = comparison(evidence)
    assert result["groups_unavailable"] == 1
    assert result["students"] == []
    assert "HIDDEN_other" not in json.dumps(result)


def test_latest_grade_wins_and_review_is_not_replaced_by_older_positive(evidence):
    with Session(evidence["writer"]) as s:
        s.add(Grade(student_id=evidence["students"]["continued"].id,
                    activity_id=evidence["activities"]["mine", 2, "exam"].id,
                    value=0, graded_at=datetime(2026, 11, 1), needs_review=True))
        s.commit()
    result = comparison(evidence)
    row = next(r for r in result["students"] if r["name"] == "continued")
    assert row["classification"] == "later_unknown"
    assert row["later"]["examples"][0]["percentage"] == 0
    assert row["later"]["examples"][0]["needs_review"] is True


@pytest.mark.parametrize("source,status,needs_review,usable", [
    ("moodle_csv", "draft", False, True), ("manual", "draft", False, False),
    ("ai", "draft", False, False), ("ai", "saved", False, True),
    ("manual", "saved", False, True), ("moodle_csv", "saved", True, False),
])
def test_only_usable_grades_support_inference(evidence, source, status, needs_review, usable):
    with Session(evidence["writer"]) as s:
        grade = s.exec(select(Grade).where(
            Grade.student_id == evidence["students"]["zero_transition"].id,
            Grade.activity_id == evidence["activities"]["mine", 2, "exam"].id)).one()
        grade.source, grade.status, grade.needs_review = source, status, needs_review
        s.add(grade); s.commit()
    row = next(r for r in comparison(evidence)["students"] if r["name"] == "zero_transition")
    assert row["classification"] == ("positive_to_zero" if usable else "later_unknown")


def test_zero_plus_missing_is_incomplete_and_does_not_become_zero_only(evidence):
    with Session(evidence["writer"]) as s:
        s.add(Activity(course_id=evidence["courses"]["mine"].id,
                       partial_id=evidence["partials"]["mine", 2].id,
                       name="Exam 2 makeup", category="exam"))
        s.commit()
    result = comparison(evidence)
    row = next(r for r in result["students"] if r["name"] == "zero_transition")
    assert row["classification"] == "later_unknown"
    assert row["later"]["zero_scores"] == 1
    assert row["later"]["missing_grades"] == 1


def test_comparison_pagination_preserves_full_counts_and_all_names(evidence):
    with Session(evidence["writer"]) as s:
        for i in range(35):
            st = Student(full_name=f"Extra {i:02}", matricula=f"extra-{i}")
            s.add(st); s.flush()
            s.add(Enrollment(student_id=st.id, course_id=evidence["courses"]["mine"].id))
            s.add(Grade(student_id=st.id, activity_id=evidence["activities"]["mine", 1, "exam"].id,
                        value=80))
        s.commit()
    first = comparison(evidence)
    second = comparison(evidence, offset=first["next_offset"])
    assert first["counts"] == second["counts"]
    assert first["total_matching_students"] == 40
    assert first["counts"]["later_unknown"] == 39
    assert first["next_offset"] == 30
    assert second["next_offset"] is None
    ids = [r["matricula"] for r in first["students"] + second["students"]]
    assert len(ids) == len(set(ids)) == 40
    tool = named(evidence["owner"])["group_activity_grades"]
    pages, offset = [], 0
    while True:
        page = tool("G1", "Parcial 1", offset=offset)
        pages.extend((r["matricula"], r["activity_id"]) for r in page["rows"])
        offset = page["next_offset"]
        if offset is None:
            break
    assert len(pages) == len(set(pages)) == 86


def test_unavailable_group_is_not_silently_counted_as_no_disengagement(evidence):
    with Session(evidence["writer"]) as s:
        s.add(Course(professor_id=evidence["owner"],
                     semester_id=evidence["courses"]["mine"].semester_id,
                     subject="English", level=1, group_code="EMPTY"))
        s.commit()
    result = comparison(evidence)
    assert result["groups_compared"] == 1
    assert result["groups_unavailable"] == 1
    assert result["students_compared"] == 8


def test_same_activity_cannot_be_compared_to_itself(evidence):
    result = comparison(evidence, later_partial="Parcial 1")
    assert result["groups_unavailable"] == 1
    assert result["students_compared"] == 0


def test_multiple_groups_aggregate_in_one_call_and_group_filter_narrows(evidence):
    with Session(evidence["writer"]) as s:
        course = Course(professor_id=evidence["owner"],
                        semester_id=evidence["courses"]["mine"].semester_id,
                        subject="English", level=2, group_code="G2")
        s.add(course); s.flush()
        student = Student(full_name="Second group student", matricula="g2-student")
        s.add(student); s.flush()
        s.add(Enrollment(course_id=course.id, student_id=student.id))
        for n, value in ((1, 90), (2, 0)):
            p = Partial(course_id=course.id, name=f"Parcial {n}", sega_evaluacion=str(n))
            s.add(p); s.flush()
            a = Activity(course_id=course.id, partial_id=p.id, name=f"Different exam {n}", category="exam")
            s.add(a); s.flush()
            s.add(Grade(student_id=student.id, activity_id=a.id, value=value))
        s.commit()
    combined = comparison(evidence)
    assert combined["groups_compared"] == 2
    assert combined["counts"]["positive_to_zero"] == 2
    assert combined["students_compared"] == 9
    selected = comparison(evidence, group_code=" g2 ")
    assert selected["students_compared"] == 1
    assert selected["students"][0]["name"] == "Second group student"
    assert selected["groups"][0]["last_gradebook_import_at"] is None


@pytest.mark.parametrize("tool_name", ["compare_participation", "group_activity_grades"])
def test_tool_schema_accepted_by_installed_gemini_sdk(tool_name):
    from google.genai import types

    tool = named(None)[tool_name]
    declaration = types.FunctionDeclaration.from_callable_with_api_option(callable=tool)
    assert declaration.name == tool_name
    assert "professor_id" not in declaration.parameters.properties


def test_assistant_turn_receives_and_executes_scoped_comparison_tool(evidence, monkeypatch):
    from musai.ai.gemini import AiResult
    from musai.assistant.agent import ask

    # Exercise the actual account binding, tool invocation and response/accounting flow.
    # Only the model response is simulated; no external requests or real data are used.
    monkeypatch.setattr("musai.db.engine", evidence["writer"])
    called = []

    def fake_generate(*, system, contents, tools, profile):
        tool = next(t for t in tools if t.__name__ == "compare_participation")
        result = tool(category="exam")
        assert result["counts"]["positive_to_zero"] == 1
        assert result["counts"]["later_unknown"] == 4
        assert "HIDDEN" not in json.dumps(result)
        called.append(tool.__name__)
        return AiResult(ok=True, text="One positive-to-zero signal; four cases with incomplete evidence.",
                        tools=called, model="synthetic-test")

    monkeypatch.setattr("musai.ai.gemini.generate", fake_generate)
    result = ask("Compare Exam 1 and Exam 2 for possible desertion.", actor="owner@uach.mx")
    assert result["ok"] is True
    assert result["tools"] == ["compare_participation"]
    assert "incomplete evidence" in result["answer"]
