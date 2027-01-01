"""How MUS+AI is used, as numbers per day (the owner, December 23, 2026: learn what professors ask for that it can't do,
without being invasive).

Three things: the kind of each chat request and how it ended, the thumbs and the one short question, and which pages
are opened. And, for professors who use their own AI (`musai/own_ai`), how many questions it asked and how many were
refused: that one goes with the account and is always told, like the usage of Gemini, so the owner can see misuse.
**Never a word anyone wrote, a name, a grade, a course or the hour of anything.** The professor's computer
adds up its own records and tells the cloud the totals of the last days at each check-in; the cloud replaces what it had
for those days, so telling the same day twice counts it once. Settings has a switch that stops all of it, except the questions of their
own AI, which they stop by disconnecting it.
"""

import json
import logging
import re
import threading
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import delete
from sqlmodel import Session, func, select

from musai import paths
from musai.db import engine
from musai.models import AuditLog, JobRequest, UseCount
from musai.semesters import campus_time, today_local

#: Told again at each check-in: a card can be approved, or a thumb given, days after the request.
DAYS = 14
_CHAT = "content_assistant"
KINDS = ("question", "change", "dates", "student_dates", "mapping", "gradebook", "partials", "weights", "grading", "passing",
         "home", "inbox", "message", "backup", "restore", "audit")
#: `not_done`: the chat asked back, or said it could not. The most useful one.
OUTCOMES = ("answered", "approved", "declined", "waiting", "not_done", "failed")
REASONS = ("not_understood", "wrong", "cannot", "slow")
MOODS = ("good", "ok", "bad", "dismissed")
PAGES = {
    "/": "courses", "/about": "about", "/terms": "terms", "/settings": "settings", "/special-exams": "special_exams",
    "/courses/{course_id}": "course", "/courses/{course_id}/workspace/{area}": "workspace",
    "/courses/{course_id}/overview": "overview", "/courses/{course_id}/activities": "activities",
    "/courses/{course_id}/grades": "gradebook", "/courses/{course_id}/grades/matrix": "grade_matrix",
    "/courses/{course_id}/grades/sega-preview": "sega_preview", "/courses/{course_id}/weights": "weights",
    "/courses/{course_id}/partial/{partial_id}": "partial", "/courses/{course_id}/cronograma": "dates",
    "/courses/{course_id}/grader": "grader", "/courses/{course_id}/activities/{activity_id}/grader": "grader_activity",
    "/courses/{course_id}/recovery": "recovery", "/courses/{course_id}/mensajes": "messages",
    "/courses/{course_id}/special-exams": "course_special_exams", "/courses/{course_id}/scheduled": "scheduled",
    "/courses/{course_id}/history": "history", "/courses/{course_id}/transfer": "backups",
    "/courses/{course_id}/syllabus": "syllabus",
}
#: What a total may be called when it arrives at the cloud: plain words, so nothing else can travel here.
_NAME = re.compile(r"(chat|vote|why|mood|page|own_ai)(\.[a-z_]{1,30}){1,2}")
MOST_NAMES, MOST = 200, 100_000

#: The one question: at most every two weeks, and only to someone who has used the chat this much since.
ASK_EVERY, ASK_AFTER = timedelta(days=14), 10

_opened: Counter = Counter()
_guard = threading.Lock()
_log = logging.getLogger("uvicorn.error")


def sharing() -> bool:
    """Whether this professor's computer counts and tells. Only the desktop app has someone to tell."""
    if paths.MODE != paths.DESKTOP:
        return False
    from musai.desktop import preferences

    return preferences.read()["share_use"]


# ── On the professor's computer ─────────────────────────────────────────────
def outcome(status: str, result: dict) -> tuple[str, str] | None:
    """`(kind, how it ended)` of one finished chat request, from what its card already keeps."""
    if status not in ("done", "failed"):
        return None
    if result.get("ai_off"):
        return None  # the AI was stopped: what the professor did next is its own request
    proposal, kind = result.get("proposal") or {}, result.get("route") or "change"
    if kind not in KINDS:
        kind = "change"
    if result.get("paused"):
        return kind, "waiting"
    if status == "failed" or result.get("error"):
        return kind, "failed"
    if proposal.get("actions"):
        return kind, {"approve": "approved", "auto": "approved", "decline": "declined"}.get(result.get("decision"), "waiting")
    if kind == "question" or kind == "inbox" and result.get("inbox"):
        return kind, "answered"
    if result.get("refreshed"):  # "update the Gradebook": done as asked, there was nothing to approve
        return kind, "approved"
    card = result.get("sega") or result.get(kind)
    if not card:
        return kind, "not_done"
    if any(card.get(flag) for flag in ("saved", "applied", "sent", "scheduled", "started", "restore_job", "job", "save")):
        return kind, "approved"
    return kind, "declined" if card.get("declined") else "waiting"


def opened(email: str, route: str | None) -> None:
    """One page opened. Kept in memory, so no page waits for the disk; `keep` writes them down."""
    if (page := PAGES.get(route or "")) and sharing():
        with _guard:
            _opened[email, today_local(), f"page.{page}"] += 1


def keep(more: Counter | None = None) -> None:
    with _guard:
        waiting = Counter(_opened)
        _opened.clear()
    waiting.update(more or {})
    if not waiting:
        return
    with Session(engine) as sess:
        for (email, day, what), count in waiting.items():
            row = sess.exec(select(UseCount).where(UseCount.actor == email, UseCount.device_id == 0,
                                                   UseCount.day == day, UseCount.what == what)).first()
            row = row or UseCount(actor=email, day=day, what=what)
            row.count += count
            sess.add(row)
        sess.commit()


def mood(email: str, answer: str) -> None:
    if answer in MOODS:
        keep(Counter({(email, today_local(), f"mood.{answer}"): 1}))


def _requests(sess: Session, email: str, since: datetime) -> list:
    return sess.exec(select(JobRequest.created_at, JobRequest.status, JobRequest.result_json).where(
        JobRequest.requested_by == email, JobRequest.kind == _CHAT, JobRequest.created_at >= since)
        .order_by(JobRequest.id.desc()).limit(2000)).all()


def _own_ai(sess: Session, email: str, begin: datetime, first: date, days: dict) -> None:
    """From the activity log: which tool was used or why it was refused, and nothing else of that line."""
    from musai.own_ai import door

    for created, action, raw in sess.exec(select(AuditLog.created_at, AuditLog.action, AuditLog.detail_json).where(
            AuditLog.actor == email, AuditLog.action.in_((door.READ, door.REFUSED)), AuditLog.created_at >= begin)):
        detail, day = json.loads(raw or "{}"), campus_time(created).date()
        if day >= first:
            days[day.isoformat()][f"own_ai.read.{detail.get('tool')}" if action == door.READ
                                  else f"own_ai.refused.{detail.get('why')}"] += 1


def totals(email: str, *, since: datetime | None = None) -> dict[str, dict[str, int]]:
    """`{day: {what: count}}` for the last days: what the check-in tells. `since`: when they signed in here."""
    first = today_local() - timedelta(days=DAYS - 1)
    begin = datetime.combine(first, datetime.min.time())
    begin = max(begin, since) if since else begin
    days: dict = defaultdict(Counter)
    with Session(engine) as sess:
        _own_ai(sess, email, begin, first, days)
    if not sharing():
        return {day: dict(counts) for day, counts in days.items()}
    keep()
    with Session(engine) as sess:
        for created, status, raw in _requests(sess, email, begin):
            result, day = json.loads(raw or "{}"), campus_time(created).date().isoformat()
            if day < first.isoformat() or not (ended := outcome(status, result)):
                continue  # half of a day would replace the whole of it in the cloud
            days[day]["chat.{}.{}".format(*ended)] += 1
            if result.get("vote") in ("up", "down"):
                days[day][f"vote.{ended[0]}.{result['vote']}"] += 1
            if result.get("why") in REASONS:
                days[day][f"why.{result['why']}"] += 1
        begin_day = max(first, campus_time(since).date()) if since else first
        for day, what, count in sess.exec(select(UseCount.day, UseCount.what, UseCount.count).where(
                UseCount.actor == email, UseCount.device_id == 0, UseCount.day >= begin_day)):
            days[day.isoformat()][what] += count
    return {day: dict(counts) for day, counts in days.items()}


def strip(job: dict, email: str) -> dict | None:
    """What goes under the newest reply: the short question when it is time for it, the thumbs otherwise.

    Nothing while MUS+AI is working or waits for an approval: that card has its own buttons.
    """
    result = job.get("result") or {}
    ended = None if job.get("running") or job.get("interrupted") else outcome(job.get("status"), result)
    if not ended or ended[1] == "waiting" or not sharing():
        return None
    if not result.get("vote") and _time_to_ask(email):
        return {"mood": True}
    return {"vote": result.get("vote") or "", "why": result.get("why") or ""}


def _time_to_ask(email: str) -> bool:
    with Session(engine) as sess:
        last = sess.exec(select(func.max(UseCount.day)).where(UseCount.actor == email, UseCount.device_id == 0,
                                                              UseCount.what.startswith("mood."))).one()
        if last and today_local() - last < ASK_EVERY:
            return False
        since = datetime.combine(last, datetime.min.time()) if last else datetime.min
        return sess.exec(select(func.count()).select_from(JobRequest).where(
            JobRequest.requested_by == email, JobRequest.kind == _CHAT, JobRequest.status == "done",
            JobRequest.created_at >= since)).one() >= ASK_AFTER


# ── In the cloud ────────────────────────────────────────────────────────────
def write_down(sess: Session, email: str, device_id: int, days: dict[date, dict[str, int]]) -> None:
    """Replace what this computer had told about these days. The caller commits."""
    today = today_local()
    for day, counts in days.items():
        if not today - timedelta(days=DAYS + 7) <= day <= today + timedelta(days=1):
            continue
        sess.execute(delete(UseCount).where(UseCount.actor == email, UseCount.device_id == device_id, UseCount.day == day))
        for what, count in list(counts.items())[:MOST_NAMES]:
            if _NAME.fullmatch(what) and count > 0:
                sess.add(UseCount(actor=email, device_id=device_id, day=day, what=what, count=min(count, MOST)))


def summary(sess: Session, start: date, end: date) -> dict:
    """For Admin: everyone together, so no professor's own habits are on the page."""
    rows = sess.exec(select(UseCount.what, func.sum(UseCount.count)).where(
        UseCount.day >= start, UseCount.day <= end).group_by(UseCount.what)).all()
    counts = {what: int(count) for what, count in rows}
    chat: dict = defaultdict(lambda: dict.fromkeys((*OUTCOMES, "up", "down"), 0))
    for what, count in counts.items():
        family, _, rest = what.partition(".")
        kind, _, last = rest.partition(".")
        if family in ("chat", "vote") and last in (*OUTCOMES, "up", "down"):
            chat[kind][last] += count
    table = [{"kind": kind, **row, "total": sum(row[name] for name in OUTCOMES)} for kind, row in chat.items()]
    people = sess.exec(select(func.count(func.distinct(UseCount.actor))).where(
        UseCount.day >= start, UseCount.day <= end, ~UseCount.what.startswith("own_ai.", autoescape=True))).one()
    return {"people": people, "chat": sorted(table, key=lambda row: (-row["total"], row["kind"])),
            "why": {name: counts.get(f"why.{name}", 0) for name in REASONS},
            "mood": {name: counts.get(f"mood.{name}", 0) for name in MOODS},
            "pages": sorted(((what.removeprefix("page."), count) for what, count in counts.items() if what.startswith("page.")),
                            key=lambda row: (-row[1], row[0]))}


def own_ai(sess: Session, start: date, end: date) -> list[dict]:
    """For Admin: who uses MUS+AI with their own AI, how much, and what was refused. By account, most refused first."""
    people: dict = defaultdict(lambda: {"questions": 0, "refused": 0, "why": Counter(), "last": start})
    for email, day, what, count in sess.exec(select(UseCount.actor, UseCount.day, UseCount.what, UseCount.count).where(
            UseCount.day >= start, UseCount.day <= end, UseCount.what.startswith("own_ai.", autoescape=True))):
        row, (_, kind, name) = people[email], what.split(".")
        row["questions" if kind == "read" else "refused"] += count
        row["last"] = max(row["last"], day)
        if kind != "read":
            row["why"][name] += count
    return sorted(({"email": email, **row, "why": [name for name, _ in row["why"].most_common(3)]} for email, row in people.items()),
                  key=lambda row: (-row["refused"], -row["questions"], row["email"]))


def daily(sess: Session, start: date, end: date) -> list[tuple]:
    """`(day, what, count)` with everyone together, for the diagnostics ZIP."""
    return [(day.isoformat(), what, int(count)) for day, what, count in sess.exec(select(
        UseCount.day, UseCount.what, func.sum(UseCount.count)).where(UseCount.day >= start, UseCount.day <= end)
        .group_by(UseCount.day, UseCount.what).order_by(UseCount.day, UseCount.what))]
