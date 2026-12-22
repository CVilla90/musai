"""What the app tells the cloud at a check-in: which jobs finished or failed, and which error codes.

Never a name, a grade, a title or a sentence. The cloud says how far it has read (`cursor`), so an
answer lost on the way repeats nothing.
"""

import json
from datetime import datetime, timedelta

from sqlmodel import Session, select

from musai import diagnostics, observability
from musai.db import engine
from musai.models import AuditLog, JobRequest

AT_ONCE = 200
#: A job still open after this long was cut off; the ones after it are not kept waiting.
ABANDONED = timedelta(days=1)


def batch(jobs_after: int, events_after: int, *, email: str, since: datetime | None = None) -> dict:
    """`since`: when this professor signed in here. What came before was another sign-in's to tell."""
    now, jobs, last_job = datetime.utcnow(), [], jobs_after
    with Session(engine) as sess:
        rows = sess.exec(select(
            JobRequest.id, JobRequest.kind, JobRequest.status, JobRequest.created_at, JobRequest.finished_at,
            JobRequest.result_json).where(
            JobRequest.id > jobs_after, JobRequest.requested_by == email,
            *([JobRequest.created_at >= since] if since else [])).order_by(JobRequest.id).limit(AT_ONCE)).all()
        for row in rows:
            if row[2] in ("done", "failed"):
                seen = diagnostics._job_event(row, now)
                jobs.append({"kind": observability.identifier(row[1]), "status": row[2],
                             "created": row[3].isoformat(), "finished": (row[4] or row[3]).isoformat(),
                             "code": seen["error_code"] or "", "release": seen["release"],
                             "check_moodle": seen["write_needs_verification"]})
            elif now - row[3] < ABANDONED:
                break
            last_job = row[0]
        events = sess.exec(select(AuditLog.id, AuditLog.action, AuditLog.created_at, AuditLog.detail_json).where(
            AuditLog.id > events_after, AuditLog.action.in_((observability.HTTP_ERROR, observability.AI_TURN)),
            *([AuditLog.created_at >= since] if since else []),
        ).order_by(AuditLog.id).limit(AT_ONCE)).all()
    return {"jobs": jobs, "jobs_to": last_job, "events_to": events[-1][0] if events else events_after,
            "events": [{"action": action, "at": at.isoformat(), "detail": observability.shareable(json.loads(raw or "{}"))}
                       for _, action, at, raw in events]}
