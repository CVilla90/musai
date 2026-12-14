import hashlib
from pathlib import Path
from types import SimpleNamespace

from musai.grading import workbook_workflow
from musai.grading.workbook_profiles import BY_KEY, options


def _batch(artifact: Path):
    body = artifact.read_bytes()
    download = {
        "ok": True,
        "course_id": 10,
        "activity_id": 30,
        "moodle_cmid": 40,
        "activity_name": "Workbook",
        "moodle_user_id": "123",
        "full_name": "Student One",
        "email": "a123456@uach.mx",
        "submitted_at": "today",
        "file_names": ["page.jpg"],
        "current_grade": "",
        "current_comment": "",
        "artifacts": [{
            "path": str(artifact),
            "sha256": hashlib.sha256(body).hexdigest(),
            "bytes": len(body),
            "content_type": "image/jpeg",
            "original_name": "page.jpg",
        }],
    }
    return {
        "participants": 2,
        "deadline": "tomorrow",
        "downloads": [download],
        "inventory_rows": [{"status": "submitted"}, {"status": "missing"}],
    }


def _vision():
    return {
        "ok": True,
        "proposed_grade": 95.0,
        "proposed_feedback": "95/100: falta la fecha.",
        "criteria": [],
        "needs_human_review": False,
        "review_reasons": [],
        "calls": 1,
        "cache_hit": False,
        "tokens_in": 100,
        "tokens_out": 20,
    }


def test_supported_profiles_are_a_ui_safe_catalog():
    rows = options()
    assert [row["value"] for row in rows] == [
        "sparkling_1_page_12_v1",
        "sparkling_2_page_10_v1",
        "sparkling_3_pages_60_61_v1",
    ]
    assert all("reference_path" not in row for row in rows)


def test_draft_batch_checkpoints_and_resumes_unchanged_rows(tmp_path, monkeypatch):
    artifact = tmp_path / "student.jpg"
    artifact.write_bytes(b"student photo")
    output = tmp_path / "draft.json"
    batch = _batch(artifact)
    course = SimpleNamespace(id=10, group_code="1-LED-A")
    partial = SimpleNamespace(id=20)
    activity = SimpleNamespace(id=30, moodle_cmid=40, max_points=100)
    profile = BY_KEY["sparkling_1_page_12_v1"]
    calls = []

    def fake_grade(*args, **kwargs):
        calls.append((args, kwargs))
        return _vision()

    monkeypatch.setattr(workbook_workflow, "grade_download", fake_grade)
    first = workbook_workflow.draft_batch(
        batch=batch,
        course=course,
        partial=partial,
        activity=activity,
        profile=profile,
        output=output,
    )
    assert first["workflow_status"] == "ready_for_review"
    assert first["usage"] == {
        "ai_calls": 1,
        "cache_hits": 0,
        "resumed_rows": 0,
        "tokens_in": 100,
        "tokens_out": 20,
    }

    monkeypatch.setattr(
        workbook_workflow, "grade_download",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("AI should not run")),
    )
    second = workbook_workflow.draft_batch(
        batch=batch,
        course=course,
        partial=partial,
        activity=activity,
        profile=profile,
        output=output,
    )
    assert second["usage"]["resumed_rows"] == 1
    assert second["usage"]["ai_calls"] == 0
    assert len(calls) == 1
