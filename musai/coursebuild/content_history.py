"""Recent saved requests for the Course Assistant workspace."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import JSON, cast, func
from sqlmodel import Session, select

from musai.models import JobRequest

CONTENT_KIND = "content_assistant"
SYLLABUS_KIND = "syllabus_plan"


def _fields(sess: Session):
    """`(target, prompt)` read from a job's params, in this database's JSON dialect."""
    if sess.get_bind().dialect.name == "postgresql":
        params = cast(JobRequest.params_json, JSON)
        return params["target"].as_integer(), params["prompt"].as_string()
    return (func.json_extract(JobRequest.params_json, "$.target"),
            func.json_extract(JobRequest.params_json, "$.prompt"))


def recent(sess: Session, *, owner: str, course_id: int, current_id: int = 0,
           include_content: bool = True) -> list[dict]:
    target, prompt = _fields(sess)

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


#: Turns per "Earlier messages" batch.
HISTORY_PAGE = 10


def _turns_query(sess: Session, owner: str, course_id: int):
    target, _prompt = _fields(sess)
    return (JobRequest.requested_by == owner, JobRequest.kind.in_((CONTENT_KIND, SYLLABUS_KIND)),
            target == course_id)


def history(sess: Session, *, owner: str, course_id: int, before: int | None,
            limit: int = HISTORY_PAGE) -> tuple[list[dict], int | None]:
    """This professor's turns in this course with ids below `before` (all when `None`), oldest first.

    Not bounded by the 12-hour window or by "new conversation": these are records to read,
    shown on demand. What Gemini remembers stays `memory()`, which is unchanged. Returns the
    turns and the cursor for the batch before them (`None` at the start of the history).
    """
    from musai import jobs

    conditions = list(_turns_query(sess, owner, course_id))
    if before is not None:
        conditions.append(JobRequest.id < before)
    rows = sess.exec(select(JobRequest).where(*conditions)
                     .order_by(JobRequest.id.desc()).limit(limit + 1)).all()
    turns = [jobs.as_dict(row) for row in reversed(rows[:limit])]
    return turns, (turns[0]["id"] if len(rows) > limit else None)


def history_before(sess: Session, *, owner: str, course_id: int, shown: list[int]) -> int | None:
    """The first "Earlier messages" cursor: below the oldest turn on screen, or below everything
    when nothing is on screen. `None` when there is nothing older to show."""
    floor = min(shown) if shown else None
    conditions = list(_turns_query(sess, owner, course_id))
    if floor is not None:
        conditions.append(JobRequest.id < floor)
    newest_older = sess.exec(select(func.max(JobRequest.id)).where(*conditions)).one()
    if newest_older is None:
        return None
    return floor if floor is not None else newest_older + 1


def mark_attachments(professor_id: int, turns: list[dict]) -> list[dict]:
    """Say on each turn whether its picture and files are still stored (they go after a day).

    Sets `picture_available` on the turn and `available` on each `params.documents` entry.
    """
    from musai.coursebuild import attachments

    for turn in turns:
        if not turn:
            continue
        params = turn.get("params") or {}
        turn["picture_available"] = attachments.picture_available(professor_id, params.get("picture"))
        for document in params.get("documents") or []:
            document["available"] = attachments.document_available(professor_id, document)
    return turns


def _clip(text, limit):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def outcome(job: dict) -> str:
    """What became of a turn, in a few English words for Gemini."""
    result = job.get("result") or {}
    actions = (result.get("proposal") or {}).get("actions") or []
    # A format change names the format and, once applied, the one it replaced: December 19, 2026,
    # "rollback your last change" got "already in one-topic format" because the memo said `format ""`.
    previous = next((event.get("previous") for event in result.get("events") or []
                     if event.get("event") == "format_verified"), None)

    def item(action):
        if action["kind"] == "format":
            return f'format "{action.get("format") or ""}"' + (f' (was "{previous}")' if previous else "")
        entries = action.get("affected") or []
        if action["kind"] in ("remove_many", "rename", "move") or action.get("targets"):
            names = [f'"{entry["name"]}" to "{entry["to"]}"' if entry.get("to") else entry["name"] for entry in entries]
            return (f'{action["kind"]} ' + ", ".join(names[:8]) + (f" and {len(names) - 8} more" if len(names) > 8 else "")
                    + (f' to tab "{action["section"]}"' if action["kind"] == "move" else ""))
        if action["kind"] == "edit_label" and entries:  # so that "put it back" has something to go by
            changes = "; ".join(f'"{_clip(row["before"], 160)}" → "{_clip(row["after"], 160)}"' for row in (action.get("changes") or [])[:6])
            return f'edit_label "{entries[0]["name"]}" ({changes})'
        return (f'{action["kind"]} "{action.get("name") or action.get("target") or ""}"'
                + (f' in tab "{action["section"]}"' if action.get("section") else ""))

    items = "; ".join(item(action) for action in actions[:6])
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


def said(owner: str, course_id: int, current_id: int) -> list[str]:
    """What the professor wrote in the turns Gemini remembers, in full and without MUS+AI's own words."""
    return [str(job["params"].get("prompt") or "") for job in thread(owner, course_id, before_id=current_id, limit=MEMORY_TURNS)]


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
