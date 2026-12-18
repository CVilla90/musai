"""Job readers share one shape, and duration estimates never contradict the keep-open note."""

import json
from datetime import datetime, timedelta

from sqlmodel import Session

from musai import checklists, jobs
from musai.coursebuild import jobs as publish_jobs
from musai.db import engine
from musai.models import JobRequest


def test_a_publish_job_reports_running_stale_and_age_like_every_job():
    with Session(engine) as sess:
        job = JobRequest(kind=publish_jobs.KIND, status="running", requested_by="professor@uach.mx",
                         params_json=json.dumps({"course_id": 1, "section": 0}),
                         created_at=datetime.utcnow() - timedelta(seconds=jobs.STALE_AFTER_S + 60))
        sess.add(job)
        sess.commit()
        job_id = job.id
    shaped = publish_jobs.get_job(job_id)
    assert shaped["running"] and shaped["stale"] and shaped["age_s"] > jobs.STALE_AFTER_S
    assert shaped["params"]["course_id"] == 1 and shaped["owner"] == "professor@uach.mx"
    assert publish_jobs.get_job(10**9) is None


def test_no_duration_estimate_says_the_page_can_be_closed():
    for kind, text in checklists.DURATION.items():
        assert "close this tab" not in text.lower(), kind
    assert "Keep this page open" in checklists.DURATION["course_restore"]
