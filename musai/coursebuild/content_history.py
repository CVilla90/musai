"""Recent saved requests for the Course Assistant workspace."""

from datetime import datetime, timedelta, timezone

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


#: A chat turn older than this, or before a request that started a new conversation, is not part
#: of the current conversation: neither shown in the thread nor sent to Gemini.
WINDOW = timedelta(hours=12)
THREAD_TURNS = 8
MEMORY_TURNS = 4


def thread(owner: str, course_id: int, *, before_id: int | None = None, limit: int = THREAD_TURNS) -> list[dict]:
    """Earlier turns of the current Course Assistant conversation in this course, oldest first."""
    from musai import jobs

    rows = [job for kind in (CONTENT_KIND, SYLLABUS_KIND) for job in jobs.recent(owner=owner, kind=kind, limit=25)
            if job["params"].get("target") == course_id and (before_id is None or job["id"] < before_id)]
    rows.sort(key=lambda job: job["id"], reverse=True)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    turns = []
    for job in rows:
        created = job.get("created_at")
        if isinstance(created, datetime) and now - created.replace(tzinfo=None) > WINDOW:
            break
        turns.append(job)
        if job["params"].get("new_conversation") or len(turns) == limit:
            break
    return turns[::-1]


def _clip(text, limit):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def outcome(job: dict) -> str:
    """What became of a turn, in a few English words for Gemini."""
    result = job.get("result") or {}
    actions = (result.get("proposal") or {}).get("actions") or []
    items = "; ".join(
        f'{action["kind"]} "{action.get("name") or action.get("target") or ""}"'
        + (f' in tab "{action["section"]}"' if action.get("section") else "")
        for action in actions[:6])
    if job.get("running"):
        return "still running"
    if result.get("error") and not result.get("completed"):
        return "failed: " + _clip(result["error"], 200)
    if result.get("decision") == "decline":
        return "declined by the professor: " + items
    if result.get("completed"):
        return "applied in Moodle: " + items
    if items:
        return "proposed, not yet approved: " + items
    return "answered without changes"


def memory(owner: str, course_id: int, current_id: int) -> list[dict]:
    """The conversation Gemini sees: the last turn word for word, older ones as memos.

    Bounded on purpose: at most MEMORY_TURNS turns of this professor in this course, inside the
    current conversation, each clipped. A request that starts a new conversation sees none.
    """
    turns = [job for job in thread(owner, course_id, before_id=current_id, limit=MEMORY_TURNS)
             if job["kind"] == CONTENT_KIND]
    out = []
    for index, job in enumerate(turns):
        proposal = (job.get("result") or {}).get("proposal") or {}
        entry = {"outcome": outcome(job)}
        if index == len(turns) - 1:
            entry["professor"] = _clip(job["params"].get("prompt"), 1500)
            entry["assistant"] = _clip(proposal.get("message"), 500)
        else:
            entry["memo"] = _clip(proposal.get("memo") or job["params"].get("prompt"), 300)
        out.append(entry)
    return out


def documents(owner: str, course_id: int, current_id: int) -> list[dict]:
    """Files attached in the earlier turns Gemini remembers, newest first, each once."""
    turns = [job for job in thread(owner, course_id, before_id=current_id, limit=MEMORY_TURNS)
             if job["kind"] == CONTENT_KIND]
    out, seen = [], set()
    for job in reversed(turns):
        for document in job["params"].get("documents") or []:
            if document.get("sha256") not in seen:
                seen.add(document.get("sha256"))
                out.append(document)
    return out
