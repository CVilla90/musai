"""Resumable workbook-draft service shared by the CLI and the future cockpit job.

The service consumes an already downloaded, hash-bound Moodle batch.  Browser retrieval and
approval/writes remain separate stages.  It checkpoints after every student, reuses unchanged
completed rows, and reports the exact number of paid calls and tokens used in this run.
"""

from __future__ import annotations

import json
import os
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Callable

from musai.config import settings
from musai.grading.activity_submission_writer import (
    artifact_fingerprint,
    build_submission_plan,
)
from musai.grading.activity_vision import grade_download
from musai.grading.workbook_profiles import WorkbookProfile


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def workflow_contract(profile: WorkbookProfile) -> dict:
    """The reusable settings shape a future UI may display and persist."""
    return {
        "engine": "partial1-workbook-v2",
        "model": settings.workbook_ai_model,
        "prompt_version": profile.prompt_version,
        "rubric_version": profile.rubric_version,
        "review_policy": settings.workbook_review_policy,
        "cache_enabled": settings.workbook_ai_cache_enabled,
    }


def validate_live_assignment(
    batch: dict, *, roster_count: int, profile: WorkbookProfile
) -> None:
    description = str(batch.get("description") or "").casefold()
    missing = [marker for marker in profile.assignment_markers if marker not in description]
    if missing:
        raise RuntimeError(
            f"The live assignment does not match profile {profile.key}: " + ", ".join(missing))
    if int(batch.get("participants") or 0) != roster_count:
        raise RuntimeError(
            f"Moodle assignment has {batch.get('participants')} participants but the fresh "
            f"gradebook has {roster_count}.")


def _resumable_rows(output: Path, expected: dict, contract: dict) -> dict[str, dict]:
    if not output.is_file():
        return {}
    try:
        prior = json.loads(output.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if any(prior.get(key) != value for key, value in expected.items()):
        return {}
    if prior.get("workflow") != contract:
        return {}
    rows = {}
    for row in prior.get("rows") or []:
        plan = row.get("plan") or {}
        if row.get("vision", {}).get("ok") and plan.get("moodle_user_id"):
            rows[str(plan["moodle_user_id"])] = row
    return rows


def draft_batch(
    *,
    batch: dict,
    course,
    partial,
    activity,
    profile: WorkbookProfile,
    output: Path,
    on_step: Callable[[str], None] | None = None,
    allow_existing: bool = False,
) -> dict:
    """Create/checkpoint drafts; no Moodle or SEGA write occurs here."""
    step = on_step or (lambda _message: None)
    contract = {**workflow_contract(profile), "allow_existing": allow_existing}
    identity = {
        "mode": "partial1_workbook_drafts",
        "group": course.group_code,
        "course_id": course.id,
        "partial_id": partial.id,
        "activity_id": activity.id,
        "moodle_cmid": activity.moodle_cmid,
        "participants": batch["participants"],
        "profile": profile.key,
    }
    reusable = _resumable_rows(output, identity, contract)
    rows: list[dict] = []
    usage = {"ai_calls": 0, "cache_hits": 0, "resumed_rows": 0,
             "tokens_in": 0, "tokens_out": 0}
    payload = {
        **identity,
        "created_at": datetime.utcnow().isoformat(timespec="seconds") + "Z",
        "workflow_status": "in_progress",
        "submitted": len(batch["downloads"]),
        "missing": sum(row["status"] == "missing" for row in batch["inventory_rows"]),
        "deadline": batch["deadline"],
        "model": settings.workbook_ai_model,
        "workflow": contract,
        "usage": usage,
        "rows": rows,
    }
    _atomic_json(output, payload)

    for index, download in enumerate(batch["downloads"], start=1):
        current_fingerprint = artifact_fingerprint(download["artifacts"])
        prior = reusable.get(str(download["moodle_user_id"]))
        prior_plan = (prior or {}).get("plan") or {}
        if (prior and prior_plan.get("artifact_fingerprint") == current_fingerprint and
                prior_plan.get("expected_current_grade") ==
                str(download.get("current_grade") or "").strip() and
                prior_plan.get("expected_current_comment") ==
                str(download.get("current_comment") or "").strip()):
            rows.append(prior)
            usage["resumed_rows"] += 1
            step(f"Resume {index}/{len(batch['downloads'])} · unchanged")
            _atomic_json(output, payload)
            continue

        step(f"Vision {index}/{len(batch['downloads'])}")
        vision = grade_download(
            download,
            reference_path=profile.reference_path,
            workbook_profile=profile.key,
        )
        usage["ai_calls"] += int(vision.get("calls") or 0)
        usage["cache_hits"] += int(bool(vision.get("cache_hit")))
        usage["tokens_in"] += int(vision.get("tokens_in") or 0)
        usage["tokens_out"] += int(vision.get("tokens_out") or 0)
        if not vision.get("ok"):
            rows.append({
                "decision": "needs_review",
                "moodle_user_id": download["moodle_user_id"],
                "full_name": download["full_name"],
                "error": vision.get("reason") or "vision_failed",
            })
            _atomic_json(output, payload)
            continue

        plan = build_submission_plan(
            download,
            maximum_points=activity.max_points,
            grade=vision["proposed_grade"],
            feedback=vision["proposed_feedback"],
            criteria=vision["criteria"],
            allow_existing=allow_existing,
        )
        rows.append({
            "decision": ("needs_review" if vision["needs_human_review"] else "approved"),
            "review_reasons": vision["review_reasons"],
            "vision": vision,
            "plan": plan,
        })
        step(f"  {vision['proposed_grade']:g}/100 · {rows[-1]['decision']}")
        _atomic_json(output, payload)

    payload["workflow_status"] = "ready_for_review"
    payload["completed_at"] = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    _atomic_json(output, payload)
    return payload


def draft_summary(payload: dict, output: Path) -> dict:
    approved = [row for row in payload.get("rows") or []
                if row.get("decision") == "approved"]
    needs_review = [row for row in payload.get("rows") or []
                    if row.get("decision") != "approved"]
    distribution = Counter(
        row["plan"]["proposed_grade"] for row in approved if row.get("plan"))
    return {
        "group": payload["group"],
        "participants": payload["participants"],
        "submitted": payload["submitted"],
        "missing": payload["missing"],
        "approved": len(approved),
        "needs_review": len(needs_review),
        "usage": payload["usage"],
        "approved_distribution": dict(
            sorted(distribution.items(), key=lambda pair: float(pair[0]))),
        "draft": str(output.resolve()),
    }
