"""Read current course messages without storing bodies or changing Moodle read state."""

from collections import defaultdict
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import Error as BrowserError
from sqlmodel import Session, select

from musai.automation import moodle_direct
from musai.automation.credentials import CredentialsMissing, resolve_for_professor
from musai.automation.messaging import (
    MessagingRefused, MessagingSession, _MESSAGE_CONFIG_JS, _ROSTER_JS, _session_user_id, build_roster,
)
from musai.db import engine
from musai.messaging.store import enrolled_students
from musai.models import Course, Enrollment, Professor
from musai.moodle_spaces import course_host

SCAN_LIMIT = 100
DISPLAY_LIMIT = 25
UNAVAILABLE = "Could not load the Moodle inbox. Check your Moodle sign-in and try again."
IMPORT_ROSTER = "Import the Moodle gradebook to load the student list."


class MessageText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def _text(value):
    parser = MessageText()
    parser.feed(value[:12000])
    parser.close()
    return " ".join(" ".join(parser.parts).split())[:1500]


def _incoming(page, origin, own_id, sesskey):
    method = "core_message_get_messages"
    response = page.request.post(
        f"{origin}/lib/ajax/service.php", params={"sesskey": sesskey, "info": method},
        data=[{"index": 0, "methodname": method, "args": {
            "useridto": int(own_id), "useridfrom": 0, "type": "conversations",
            "read": 2, "newestfirst": True, "limitnum": SCAN_LIMIT,
        }}], max_redirects=0, timeout=20000,
    )
    if not response.ok:
        raise MessagingRefused(UNAVAILABLE)
    result, = response.json()
    if result.get("error") is not False or not isinstance(result.get("data", {}).get("messages"), list):
        raise MessagingRefused(UNAVAILABLE)
    return result["data"]["messages"]


def _read_moodle(identity, host, moodle_id, names):
    with MessagingSession(identity=identity) as browser:
        context = browser.context(username=identity.username, reusable=False)
        try:
            page = context.new_page()
            origin = moodle_direct.open_course(page, host=host, idc=moodle_id, identity=identity)
            roster_url = f"{origin}/user/index.php?id={moodle_id}&perpage={max(200, len(names) + 25)}"
            moodle_direct.open_page(page, roster_url, origin=origin)
            landed = urlsplit(page.url)
            if landed.path != "/user/index.php" or parse_qs(landed.query).get("id") != [moodle_id]:
                raise MessagingRefused(UNAVAILABLE)
            page.locator("input.usercheckbox").first.wait_for(state="attached", timeout=10000)
            raw_roster = page.evaluate(_ROSTER_JS)
            config = page.evaluate(_MESSAGE_CONFIG_JS)
            own = str(_session_user_id(config) or "")
            profile_id = raw_roster.get("me")
            if (not own.isdecimal() or int(own) <= 0
                    or (profile_id is not None and str(profile_id) != own)
                    or (config.get("wwwroot") or "").rstrip("/") != origin
                    or not config.get("sesskey")):
                raise MessagingRefused(UNAVAILABLE)
            raw_roster["me"] = own
            roster = build_roster(raw_roster, expected_matriculas=tuple(names))
            peers = {r.moodle_user_id: r.matricula for r in roster.included if r.matricula in names}
            if len(peers) != sum(r.matricula in names for r in roster.included):
                raise MessagingRefused(UNAVAILABLE)
            return own, peers, _incoming(page, origin, own, config["sesskey"])
        finally:
            browser.release(context)


def read_course_inbox(professor_id, course_id):
    with Session(engine, expire_on_commit=False) as sess:
        professor, course = sess.get(Professor, professor_id), sess.get(Course, course_id)
        if professor is None or course is None or course.professor_id != professor.id:
            raise MessagingRefused(UNAVAILABLE)
        host, moodle_id = course_host(course), course.moodle_course_id or ""
        if not host or not moodle_id.isdecimal():
            raise MessagingRefused(UNAVAILABLE)
        students = enrolled_students(sess, course.id)
        if not students:
            raise MessagingRefused(IMPORT_ROSTER)
        student_names = {student.matricula: student.full_name for student in students}
        numbers = {student.id: student.matricula for student in students}
        memberships = sess.exec(
            select(Enrollment.student_id, Course.group_code, Course.subject)
            .join(Course, Course.id == Enrollment.course_id)
            .where(Course.professor_id == professor.id, Course.semester_id == course.semester_id,
                   Enrollment.student_id.in_(numbers)).distinct()
            .order_by(Course.group_code, Course.subject)
        )
        groups = defaultdict(list)
        for student_id, group, subject in memberships:
            groups[numbers[student_id]].append(f"{group} · {subject}")

    try:
        own, peers, messages = _read_moodle(
            resolve_for_professor(professor), host, moodle_id, student_names,
        )
        result = {}
        for message in messages:
            sender = peers.get(str(message.get("useridfrom")))
            if not sender or str(message.get("useridto")) != own:
                continue
            when = datetime.fromtimestamp(int(message["timecreated"]), tz=timezone.utc)
            result[int(message["id"])] = {
                "name": student_names[sender], "groups": groups[sender],
                "text": _text(message.get("text") or message.get("fullmessage") or ""),
                "timestamp": when.isoformat(),
                "local_time": when.astimezone(ZoneInfo("America/Mexico_City")).strftime("%d/%m/%Y %H:%M"),
            }
        ordered = sorted(result.values(), key=lambda item: item["timestamp"], reverse=True)
        return {"messages": ordered[:DISPLAY_LIMIT], "scanned": len(messages)}
    except (BrowserError, CredentialsMissing, RuntimeError, AttributeError, TypeError,
            ValueError, KeyError, OverflowError, OSError):
        raise MessagingRefused(UNAVAILABLE) from None
