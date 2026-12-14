"""Recent saved requests for the Course Assistant workspace."""

from sqlalchemy import JSON, cast, func
from sqlmodel import Session, select

from musai.models import JobRequest

CONTENT_KIND = "content_assistant"
SYLLABUS_KIND = "syllabus_plan"


def recent(sess: Session, *, owner: str, course_id: int, current_id: int = 0,
           include_content: bool = True) -> list[dict]:
    if sess.get_bind().dialect.name == "postgresql":
        params = cast(JobRequest.params_json, JSON)
        target, prompt = params["target"].as_integer(), params["prompt"].as_string()
    else:
        target = func.json_extract(JobRequest.params_json, "$.target")
        prompt = func.json_extract(JobRequest.params_json, "$.prompt")

    kinds = (CONTENT_KIND, SYLLABUS_KIND) if include_content else (SYLLABUS_KIND,)
    rows = sess.exec(select(JobRequest.id, JobRequest.kind, prompt).where(
        JobRequest.requested_by == owner, JobRequest.kind.in_(kinds),
        JobRequest.id != current_id, target == course_id, func.trim(prompt) != "",
    ).order_by(JobRequest.id.desc()).limit(6)).all()
    return [{"id": job_id, "kind": kind, "prompt": text} for job_id, kind, text in rows]
