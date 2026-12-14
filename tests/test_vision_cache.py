import hashlib
import json

from musai.ai.gemini import AiResult
from musai.config import settings
from musai.grading import activity_vision
from musai.grading.vision_cache import VisionCache, cache_identity


def _download(path, *, declared_hash=True):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    artifact = {
        "path": str(path),
        "content_type": "image/jpeg",
        "bytes": path.stat().st_size,
    }
    if declared_hash:
        artifact["sha256"] = digest
    return {
        "full_name": "Student One",
        "activity_name": "Workbook",
        "artifacts": [artifact],
    }


def _evidence_json():
    return json.dumps({
        "correct_page_12": True,
        "whole_page_visible": True,
        "page_readable": True,
        "student_name_visible": True,
        "student_name_matches_expected": True,
        "date_visible": True,
        "vocabulary_lines_1_to_4": [
            "challenges", "skills", "mental health", "adaptability"
        ],
        "academic_words_1_to_5": [
            "access", "awareness", "collaboratively", "expectations", "participate"
        ],
        "reading_choices_1_to_4": ["c", "b", "b", "a"],
        "uncertain_fields": [],
        "observation": "",
    })


def test_cache_identity_binds_model_prompt_rubric_reference_and_artifacts(tmp_path):
    reference = tmp_path / "reference.jpg"
    artifact = tmp_path / "student.jpg"
    reference.write_bytes(b"reference")
    artifact.write_bytes(b"student")
    download = _download(artifact)
    key, identity = cache_identity(
        download,
        reference_path=reference,
        workbook_profile="sparkling_1_page_12_v1",
        prompt_version="evidence-v1",
        rubric_version="rubric-v1",
        model="gemini-3.5-flash-lite",
    )
    changed, _ = cache_identity(
        download,
        reference_path=reference,
        workbook_profile="sparkling_1_page_12_v1",
        prompt_version="evidence-v2",
        rubric_version="rubric-v1",
        model="gemini-3.5-flash-lite",
    )
    assert len(key) == 64
    assert key != changed
    serialized = json.dumps(identity)
    assert "Student One" not in serialized
    assert str(artifact) not in serialized


def test_grade_download_reuses_structured_evidence_without_a_second_ai_call(
    tmp_path, monkeypatch
):
    reference = tmp_path / "reference.jpg"
    artifact = tmp_path / "student.jpg"
    reference.write_bytes(b"reference jpeg bytes")
    artifact.write_bytes(b"student jpeg bytes")
    calls = []

    def fake_generate(**kwargs):
        calls.append(kwargs)
        return AiResult(
            ok=True,
            text=_evidence_json(),
            tokens_in=321,
            tokens_out=45,
            calls=1,
            model="gemini-3.5-flash-lite",
        )

    monkeypatch.setattr(activity_vision, "generate", fake_generate)
    monkeypatch.setattr(activity_vision.budget, "check", lambda *a, **k: (True, ""))
    monkeypatch.setattr(activity_vision.budget, "record", lambda *a, **k: None)
    monkeypatch.setattr(activity_vision, "record_safely", lambda *a, **k: None)
    monkeypatch.setattr(settings, "workbook_ai_enabled", True)
    monkeypatch.setattr(settings, "workbook_ai_cache_enabled", True)

    first = activity_vision.grade_download(
        _download(artifact),
        reference_path=reference,
        cache_dir=tmp_path / "cache",
    )
    second = activity_vision.grade_download(
        _download(artifact),
        reference_path=reference,
        cache_dir=tmp_path / "cache",
    )

    assert first["cache_hit"] is False
    assert first["tokens_in"] == 321
    assert second["cache_hit"] is True
    assert second["tokens_in"] == 0
    assert second["source_tokens_in"] == 321
    assert second["proposed_grade"] == 100
    assert len(calls) == 1


def test_corrupt_cache_entry_is_ignored(tmp_path):
    cache = VisionCache(tmp_path)
    key = "a" * 64
    path = cache.path_for(key)
    path.parent.mkdir(parents=True)
    path.write_text("not-json", encoding="utf-8")
    assert cache.load(key) is None
