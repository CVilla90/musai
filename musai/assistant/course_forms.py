"""The chat's actions without AI: a short form gives the answer Gemini would have given (the owner, December 24, 2026).

In the chat Gemini only turns words into a small structured answer. Our own code plans it, shows the card and saves it on
Approve. So a form gives that same answer, and everything after it (the card, its checks, Approve, History) stays the same.
The menu is always there: it spends no AI, and it isn't something that is first tried on the day the AI stops.

`options` is what a form lists, `read` turns what was sent into `(answer, the request in words)`, and `suggest` picks the
form to open first when a request in words can't be read. Words choose a form (and the page marks a name
written in full in its list), never a date or an amount.
"""

import re
from datetime import datetime

from sqlmodel import Session, select

from musai import i18n
from musai.assistant import course_reader
from musai.db import engine

DATES, STUDENT, GRADEBOOK, PARTIAL, WEIGHTS, MESSAGE, VISIBILITY, BACKUP = ACTIONS = (
    "dates", "student-dates", "gradebook", "partial", "weights", "message", "visibility", "backup")
LABELS = {DATES: "Move dates", STUDENT: "More time for a student", GRADEBOOK: "Update the Gradebook",
          PARTIAL: "Compute a partial", WEIGHTS: "Change weights", MESSAGE: "Write to students", VISIBILITY: "Show or hide", BACKUP: "Back up the course"}
GROUPS = (("Dates", (DATES, STUDENT)), ("Grades", (GRADEBOOK, PARTIAL, WEIGHTS)), ("Course", (MESSAGE, VISIBILITY, BACKUP)))
EVERY = "every"  # all the partials at once
MOST_DAYS = 366

CHOOSE = "Choose an option from the list."
WHEN = "Write the new date."
HOW_MANY = "Write how many, as a whole number."
PERCENT = "Write a percent from 0 to 100."
TEXT = "Write the message, up to 2,000 characters."
NO_PERIODS = "This course has no grading periods yet."
NO_STUDENTS = "MUS+AI doesn't have this course's student list yet. Update the Gradebook first."
NOTHING_LISTED = "There is nothing to choose here yet."
SAID = {
    "closes": "{name} closes on {when}.", "student_closes": "For {student}, {activity} closes on {when}.",
    "later": "Move the whole course {count} days later.", "earlier": "Move the whole course {count} days earlier.",
    "extra_days": "{count} more days for {student} in {activity}.", "extra_attempts": "{count} more attempts for {student} in {activity}.",
    "extra_minutes": "{count} more minutes for {student} in {activity}.",
    "one_later": "Move the whole course one day later.", "one_earlier": "Move the whole course one day earlier.",
    "one_extra_days": "One more day for {student} in {activity}.", "one_extra_attempts": "One more attempt for {student} in {activity}.",
    "one_extra_minutes": "One more minute for {student} in {activity}.",
    MESSAGE: "Write to {who}: {text}", "message_later": "On {when}, write to {who}: {text}", "everyone": "the whole group",
    "missing": "whoever hasn't turned in {activity}",
    GRADEBOOK: "Update the Gradebook from Moodle.", PARTIAL: "Compute {name}.",
    WEIGHTS: "{category} is worth {percent}% in {name}.", EVERY: "{category} is worth {percent}% in every partial.",
    "hide": "Hide {name}.", "show": "Show {name}.", BACKUP: "Back up the whole course.",
}
WORDS = (*LABELS.values(), *(name for name, _ in GROUPS), *SAID.values(), CHOOSE, WHEN, HOW_MANY, PERCENT, TEXT, NO_PERIODS, NO_STUDENTS,
         NOTHING_LISTED)


class FormError(ValueError):
    """What to correct in the form, as a sentence for the professor."""


def available(professor, course) -> list[str]:
    """The actions this course can take: the same limits the chat has."""
    from musai.moodle_spaces import dates_and_gradebook
    from musai.web.routes_content import authoring_enabled

    own = dates_and_gradebook(professor, course)
    return [action for action in ACTIONS if (authoring_enabled(professor, course) if action == VISIBILITY
                                             else True if action == STUDENT
                                             else not course.catalog_only if action == MESSAGE else own)]


# ── which form first ─────────────────────────────────────────────────────────

_HIDE = re.compile(r"^(?:(?:please|por favor)[ ,]+)?(?:hide|unhide|show|ocult\w*|muestr\w*|escond\w*)\b")
_SHOW_ME = re.compile(r"^(?:show|muestra)(?:me)? (?:me|the grades?|las calificaciones|how|who|como|quien)\b|^muestrame\b")
_WRITE = re.compile(r"^(?:(?:please|por favor)[ ,]+)?(?:(?:tell|remind|notify|diles?|recuerda(?:les?)?|avisa(?:les?)?|notifica(?:les?)?|escribe(?:les?)?|"
                    r"write to)\b(?! me\b)|(?:send|manda(?:les?)?|envia(?:les?)?|write|message)\b.*\b(?:messages?|mensajes?|reminders?|recordatorios?|avisos?|"
                    r"students?|estudiantes|alumnos)\b)")
_COMPUTE = re.compile(r"^(?:(?:please|por favor)[ ,]+)?(?:re)?(?:comput|calcul)\w*\b")
_REFRESH = re.compile(r"\b(?:update|refresh|sync\w*|reload|actualiza\w*|sincroniza\w*|refresca\w*)\b.*\b(?:gradebook|calificador|calificaciones|grades)\b")
_MOVE = re.compile(r"\b(?:move|mueve\w*|recorre\w*|adelanta\w*|atrasa\w*|aplaza\w*|pospon\w*|postpone|delay|extend|extiende\w*|amplia\w*|"
                   r"close[sd]?|cierr\w*|cierre|deadline|due|vence\w*|entrega|fechas?|dates?|bring)\b")
#: "a Ana", "to Juan", "for María": someone by name. The capital letter is what tells it from "a la semana 3".
_SOMEONE = re.compile(r"\b(?:a|para|to|for|[Gg]ive|[Dd]ale)\s+[A-ZÁÉÍÓÚÑ][a-záéíóúñ]+\b(?!\s*\d)")
_NOT_A_PERSON = re.compile(r"\b(?:a|para|to|for|give)\s+(?:Parciale?s?|Partials?|Quiz\w*|Tareas?|Homework|Week|Semana|Unit|Unidad|Moodle|"
                           r"[A-Z][a-z]*day|January|February|March|April|May|June|July|August|September|October|November|December)\b")
#: The whole course, asked for: "use its backup" and "leave it as in the backup" are restores, and one quiz is a change.
_BACK_UP = re.compile(r"^(?:.{0,24}\b)?(?:back ?up|respalda\w*|(?:make|create|haz|hazme|crea) (?:an? |una? )?(?:full )?(?:back ?up|respaldo|copia de seguridad))"
                      r"\b.*\b(?:course|curso|everything|todo)\b")
#: "Move Quiz 3 to Parcial 2" is where it counts, not when it closes.
_INTO = re.compile(r"\b(?:to|into|al?|en|a la) (?:the )?(?:parcial\w*|partial\w*|\w+ category|categoria)\b")
#: The home page, an introduction and contact details are content: none of the forms does them.
_HOME_PAGE = re.compile(r"\b(?:home ?page|portada|pagina de inicio|inicio del curso|banner|whats ?app|my photo|mi foto|bio|about me|sobre mi)\b")
_MORE = re.compile(r"\b(?:more|mas|another|otr[oa]s?)\b.*\b(?:days?|dias?|weeks?|semanas?)\b|\b(?:days?|dias?|weeks?|semanas?)\b.*\b(?:more|mas|later|after|despues)\b")
_WORTH = re.compile(r"\b(?:worth|weigh\w*|vale[n]?|valgan?|ponder\w*|porcentaje\w*|percent\w*)\b.*\d\s*(?:%|percent|por ciento)|\d\s*%.*\b(?:weigh\w*|peso)\b")
_NOT_WEIGHTS = re.compile(r"\b(?:chances?|oportunidad\w*|late|points|puntos|column\w*|columna\w*|grafica\w*|charts?)\b")
_ELSEWHERE = re.compile(r"\b(?:late|tarde|tardi\w*|extempora\w*|recupera\w*|recover\w*|automatic\w*|sega|grade it|calific\w*|semest\w*|"
                        r"restor\w*|restaur\w*|regresa)\b")


def suggest(prompt: str) -> str:
    """The form that most likely does what these words ask, or "". It only chooses what opens first."""
    plain = course_reader._plain(prompt)
    if course_reader.looks_like_question(prompt) or re.match(r"(?:create|add|crea|agrega|anade)\w*\b", plain):
        return ""
    if _REFRESH.search(plain):
        return GRADEBOOK
    if _COMPUTE.match(plain):
        return PARTIAL
    if _WRITE.match(plain) and not _MOVE.search(plain.split(" and ")[0].split(" y ")[0]):
        return MESSAGE
    if _ELSEWHERE.search(plain) or any(words.search(plain) for words in (
            course_reader._MESSAGE_WORDS, _HOME_PAGE, course_reader._PASSING_WORDS)):
        return ""
    if course_reader._BACKUP_WORDS.search(plain):
        return BACKUP if _BACK_UP.match(plain) else ""
    if _HIDE.match(plain):
        return "" if _SHOW_ME.match(plain) else VISIBILITY
    if _SOMEONE.search(_NOT_A_PERSON.sub("", prompt)) and re.search(
            r"\b(?:days?|dias?|hours?|horas?|minut\w+|attempts?|intentos?|time|tiempo)\b", plain):
        return STUDENT
    if _WORTH.search(plain):
        return "" if _NOT_WEIGHTS.search(plain) else WEIGHTS
    if re.match(r"(?:move|mueve|pon|put)\b", plain) and _INTO.search(plain):
        return ""
    return DATES if (_MOVE.search(plain) or _MORE.search(plain)) and course_reader.mentions_dates(prompt) else ""


# ── what each form lists ─────────────────────────────────────────────────────

def options(action: str, professor, course, load_contents) -> dict:
    """The lists of one form. `load_contents` is the chat's own reading of the course, from its copy when it is fresh."""
    if action == DATES:
        return _dates(course)
    if action in (PARTIAL, WEIGHTS):
        return _periods(course, categories=action == WEIGHTS)
    if action == STUDENT:
        return _students(course, load_contents()[0])
    if action == MESSAGE:
        return _people(course)
    if action == VISIBILITY:
        return _items(load_contents()[0])
    return {}


def _shown(closes, known: bool) -> str:
    """"2027-03-10 23:59", or "": a suggested calendar isn't what Moodle has, so it isn't shown as "now"."""
    return closes.strftime("%Y-%m-%d %H:%M") if known and closes else ""


def _dates(course) -> dict:
    from musai.assistant import course_dates
    from musai.coursedates import editor

    with Session(engine, expire_on_commit=False) as sess:
        definitions, keys, current, source = course_dates._plan_for_prompt(sess, course)
        dated = editor.dated_activities(sess, course, keys)
    known = source != "suggested"
    periods = [{"id": item["key"], "name": item["label"], "now": _shown(current.windows[item["key"]].closes, known),
                "count": sum(1 for info in dated.values() if info["period"] == item["key"])}
               for item in definitions if item["key"] in current.windows]
    activities = [{"id": cmid, "name": info["name"], "now": _shown(course_dates.own_dates(current, cmid, info)[1], known)}
                  for cmid, info in dated.items() if info["period"] in current.windows]
    if not periods:
        raise FormError(NO_PERIODS)
    return {"periods": periods, "activities": activities}


def _periods(course, *, categories: bool) -> dict:
    from musai.assistant import course_weights
    from musai.grading import weights

    with Session(engine, expire_on_commit=False) as sess:
        periods = course_weights._regular(sess, course)
        names = weights.labels_for(weights.settings_for(sess, course.id)) if categories else {}
    if not periods:
        raise FormError(NO_PERIODS)
    return {"periods": [{"id": key, "name": partial.name} for key, partial in periods.items()],
            "categories": [{"id": key, "name": name} for key, name in names.items() if key not in (weights.DEFAULT, weights.UNASSIGNED)]}


def _students(course, snapshot: dict) -> dict:
    from musai.assistant.course_student_dates import MODULES
    from musai.models import Enrollment, Student

    with Session(engine) as sess:
        students = [{"id": student.matricula, "name": student.full_name} for student in sess.exec(
            select(Student).join(Enrollment, Enrollment.student_id == Student.id).where(Enrollment.course_id == course.id))]
    if not students:
        raise FormError(NO_STUDENTS)
    activities = [{"id": str(item["id"]), "name": item["name"], "quiz": item["module"] == "quiz"}
                  for item in snapshot.get("activities", []) if item["module"] in MODULES]
    if not activities:
        raise FormError(NOTHING_LISTED)
    return {"students": sorted(students, key=lambda student: student["name"].casefold()), "activities": activities}


def _people(course) -> dict:
    from musai.assistant import course_messages
    from musai.messaging import store

    with Session(engine, expire_on_commit=False) as sess:
        students = [{"id": student.matricula, "name": student.full_name} for student in store.enrolled_students(sess, course.id)]
        activities = [{"id": cmid, "name": activity.name} for cmid, activity in course_messages._activities(sess, course).items()]
    if not students:
        raise FormError(NO_STUDENTS)
    return {"students": sorted(students, key=lambda student: student["name"].casefold()), "activities": activities}


def _items(snapshot: dict) -> dict:
    tabs = []
    for tab in snapshot.get("sections", []):
        inside = [{"id": f"activity:{item['id']}", "name": item["name"], "visible": bool(item["visible"])}
                  for item in snapshot.get("activities", []) if str(item.get("section")) == str(tab["id"])]
        tabs.append({"id": f"section:{tab['id']}", "name": tab["name"], "visible": bool(tab["visible"]), "items": inside})
    if not tabs:
        raise FormError(NOTHING_LISTED)
    return {"tabs": tabs}


# ── what was sent ────────────────────────────────────────────────────────────

def _one(rows: list[dict], chosen) -> dict:
    found = next((row for row in rows if row["id"] == str(chosen or "")), None)
    if not found:
        raise FormError(CHOOSE)
    return found


def _whole(raw, most: int) -> int:
    text = str(raw or "").strip()
    if not text.isdecimal() or not 0 < int(text) <= most:
        raise FormError(HOW_MANY)
    return int(text)


def _moment(day, clock) -> str:
    """The way Gemini writes a moment: "2027-03-12 18:00". A day with no time closes at the end of that day."""
    try:
        return datetime.fromisoformat(f"{str(day or '').strip()}T{str(clock or '').strip() or '23:59'}").strftime("%Y-%m-%d %H:%M")
    except ValueError:
        raise FormError(WHEN) from None


def read(action: str, sent: dict, lists: dict, lang: str) -> tuple[dict, str]:
    """`(answer, the request in words)`, from the names and dates in `lists` only. Raises FormError."""
    from musai.web.format import short_moment

    def said(key: str, **names) -> str:
        # Filled in here: `translate` escapes its values for a page, and these words are the professor's request.
        return i18n.translate(SAID[f"one_{key}" if names.get("count") == 1 else key], lang).format(**names)

    if action == DATES:
        scope = sent.get("scope")
        if scope == "course":
            days, back = _whole(sent.get("days"), MOST_DAYS), sent.get("direction") == "earlier"
            return {"periods": [], "course_move_days": -days if back else days}, said("earlier" if back else "later", count=days)
        if scope not in ("period", "activity"):
            raise FormError(CHOOSE)
        row = _one(lists["periods" if scope == "period" else "activities"], sent.get(scope))
        closes = _moment(sent.get("day"), sent.get("time"))
        change = {scope: row["id"], "closes": closes}
        return ({"periods": [change]} if scope == "period" else {"periods": [], "activities": [change]},
                said("closes", name=row["name"], when=short_moment(closes, lang)))
    if action == STUDENT:
        student, activity = _one(lists["students"], sent.get("student")), _one(lists["activities"], sent.get("activity"))
        names = {"student": student["name"], "activity": activity["name"]}
        answer = {"students": [student["id"]], "activities": [activity["id"]]}
        change = sent.get("change")
        if change == "closes":
            closes = _moment(sent.get("day"), sent.get("time"))
            return answer | {"closes": closes}, said("student_closes", when=short_moment(closes, lang), **names)
        if change not in ("extra_days", "extra_attempts", "extra_minutes"):
            raise FormError(CHOOSE)
        count = _whole(sent.get("count"), MOST_DAYS)
        return answer | {change: count}, said(change, count=count, **names)
    if action == PARTIAL:
        row = _one(lists["periods"], sent.get("period"))
        return {"intent": "compute", "period": row["id"]}, said(PARTIAL, name=row["name"])
    if action == WEIGHTS:
        category, text = _one(lists["categories"], sent.get("category")), str(sent.get("percent") or "").strip().replace(",", ".")
        if not re.fullmatch(r"\d{1,3}(?:\.\d{1,2})?", text) or float(text) > 100:
            raise FormError(PERCENT)
        every = sent.get("period") == EVERY
        chosen = lists["periods"] if every else [_one(lists["periods"], sent.get("period"))]
        return ({"intent": "set", "periods": [row["id"] for row in chosen], "changes": [{"category": category["id"], "percent": text}]},
                said(EVERY if every else WEIGHTS, category=category["name"], percent=text, name=chosen[0]["name"]))
    if action == MESSAGE:
        return _message(sent, lists, said, lambda at: short_moment(at, lang))
    if action == VISIBILITY:
        row = _one([row for tab in lists["tabs"] for row in (tab, *tab["items"])], sent.get("item"))
        kind = sent.get("to")
        if kind not in ("hide", "show"):
            raise FormError(CHOOSE)
        # "Ready for review" is the chat's own word for "nothing to add": the card has no line of its own.
        return {"message": "Ready for review", "actions": [{"kind": kind, "target": row["id"]}]}, said(kind, name=row["name"])
    if action in (GRADEBOOK, BACKUP):
        return {}, said(action)
    raise FormError(CHOOSE)


def _message(sent: dict, lists: dict, said, shown) -> tuple[dict, str]:
    """The professor's own text, word for word: the card then asks to approve and to confirm, as always."""
    from musai.assistant import course_messages as messages

    text, answer = str(sent.get("text") or "").replace("\r\n", "\n").strip(), {"intent": messages.SEND, "sends": "now"}
    if sent.get("who") == messages.EVERYONE:
        who = said("everyone")
    elif sent.get("who") == messages.MISSING:
        activity = _one(lists["activities"], sent.get("activity"))
        answer["activity"], who = activity["id"], said("missing", activity=activity["name"])
    elif sent.get("who") == messages.STUDENTS:
        student = _one(lists["students"], sent.get("student"))
        answer["students"], who = [student["id"]], student["name"]
    else:
        raise FormError(CHOOSE)
    if not 0 < len(text) <= messages.MAX_TEXT:
        raise FormError(TEXT)
    answer |= {"who": sent["who"], "mode": messages.LITERAL, "text": text}
    if sent.get("send") != "later":
        return answer, said(MESSAGE, who=who, text=text)
    at = _moment(sent.get("day"), sent.get("time"))
    return answer | {"sends": "later", "when": {"at": at}}, said("message_later", who=who, text=text, when=shown(at))
