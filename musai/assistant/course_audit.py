"""The audit of a whole course, asked for in the chat (ideas 5, 8, 9, 10, 11 and 15 of the owner's list, December 25, 2026).

"Audit this course", "revisa mi curso como lo ve un alumno": MUS+AI opens the course as a phone shows it, reads its settings and
says what to fix, what could be better and an idea or two (`coursebuild.audit_look`, `audit_rules`). It runs only when asked,
changes nothing and uses no AI, so it costs nothing and works with the AI off. What MUS+AI can fix comes as a request the
professor taps, reads and sends like any other; nothing is prepared or changed before that.
"""
from __future__ import annotations

import re

from musai.coursebuild import audit_rules
from musai.coursebuild.audit_rules import BETTER, FIX, IDEA, SAYS, SHOWN, Finding

STARTED = "Opening the course as a student's phone shows it…"
TITLES = {FIX: "**To fix**", BETTER: "**Could be better**", IDEA: "**Ideas, only if you like them**"}
SEEN = "**I looked over the whole course on a phone's screen.** Pages: {pages}. Activities whose settings I read: {forms}. Nothing changed."
CLEAN = "I found nothing to fix."
LEFT = "I didn't get to: {what}."
NOT_SEEN = "I can't hear the audio or judge the content itself."
WHAT = {"closing date": "closing date", "time limit": "time limit", "number of attempts": "number of attempts"}
LEFT_WORDS = {"pages": "{count} pages", "forms": "the settings of {count} activities", "links": "{count} links"}
MORE = "{names} and {count} more"
HOW = "Choose one, complete it if it needs something, and I'll prepare it for your approval:"
PREPARED = 8  # activities named in one request
OFFERED = 6
CLIP = 45  # letters of a name in a sentence; a request has it whole

WORDS = (STARTED, *TITLES.values(), SEEN, CLEAN, LEFT, NOT_SEEN, *WHAT.values(), *LEFT_WORDS.values(), MORE, HOW,
         *(text for _level, one, many, ask in SAYS.values() for text in (one, many, ask) if text))

_COURSE = r"(?:(?:my|this|the)(?: whole| entire| full)? course|(?:el|mi|este|todo el|todo mi|todo este) curso(?: completo| entero)?)"
_SEEN_BY = r"(?: (?:as|like) (?:a|my) students? (?:sees?|would see) it| como (?:lo )?(?:ve|veria|vera) un (?:alumno|estudiante)| (?:on|from) (?:a|the) phone| en (?:un |el )?(?:celular|telefono))?"
_ASKS = re.compile(
    rf"(?:please |por favor )?(?:can you |could you |puedes |podrias )?"
    rf"(?:audit(?: {_COURSE})?|(?:do|run|make) an audit(?: (?:of|on|for) {_COURSE})?|audita(?:r|me)?(?: {_COURSE})?"
    rf"|(?:haz|hazme|hacer|realiza|realizar) una auditoria(?: (?:del curso|al curso|de (?:mi|este) curso|a (?:mi|este) curso))?"
    rf"|(?:check|review|look over|revisa(?:r|me)?) {_COURSE}"
    rf"|(?:how does {_COURSE} look|como se ve {_COURSE})){_SEEN_BY}(?: please| por favor)?")


def asks(prompt: str) -> bool:
    """A plain request for the audit: no AI is needed to understand it. Anything with more words goes to the router."""
    from musai.assistant.course_reader import _plain

    return bool(_ASKS.fullmatch(re.sub(r"\s+", " ", re.sub(r"[¿?¡!.,;:]", " ", _plain(prompt))).strip()))


def _named(names, lang: str, most: int) -> str:
    from musai import i18n

    quoted = [f"“{name if len(name) <= CLIP else name[:CLIP].rstrip() + '…'}”" for name in names[:most]]
    text = ", ".join(quoted)
    return text if len(names) <= most else i18n.translate(MORE, lang, names=text, count=len(names) - most)


def _missing(finding: Finding, lang: str) -> str:
    """"closing date, time limit and number of attempts"."""
    from musai import i18n

    *first, last = [i18n.translate(word, lang) for word in finding.what] or [""]
    return f"{', '.join(first)} {'y' if lang == 'es' else 'and'} {last}" if first else last


def say(finding: Finding, lang: str) -> str:
    from musai import i18n
    from musai.web.format import long_day

    _level, one, many, _ask = SAYS[finding.key]
    text = many if many and (len(finding.names) > 1 or not one) else one
    return i18n.translate(text, lang, names=_named(finding.names, lang, SHOWN), count=len(finding.names),
                          what=_missing(finding, lang), day=long_day(finding.day.date(), lang) if finding.day else "")


def request(finding: Finding, lang: str) -> str:
    """The request that fixes it, ready to send or to complete."""
    from musai import i18n

    ask = SAYS[finding.key][3]
    if not ask:
        return ""
    text = i18n.translate(ask, lang, names=", ".join(f"“{name}”" for name in finding.names[:PREPARED]),
                          what=_missing(finding, lang))
    return text + " " if ask.endswith(" ") and not text.endswith(" ") else text


def report(look, found: list[Finding], lang: str) -> dict:
    """The chat turn: what was found, by level, and the requests MUS+AI can prepare."""
    from musai import i18n

    t = lambda text, **values: i18n.translate(text, lang, **values)
    lines = [t(SEEN, pages=len(look.pages), forms=len(look.forms))]
    if not any(f.level in (FIX, BETTER) for f in found):
        lines += ["", t(CLEAN)]
    for level, title in TITLES.items():
        here = [f for f in found if f.level == level]
        if here:
            lines += ["", t(title), "", *(f"- {say(f, lang)}" for f in here)]
    left = [t(LEFT_WORDS[key], count=count) for key, count in look.left_out.items() if count and key in LEFT_WORDS]
    lines += ["", " ".join([*([t(LEFT, what=", ".join(left))] if left else []), t(NOT_SEEN)])]
    asked = list(dict.fromkeys(filter(None, (request(f, lang) for f in found))))[:OFFERED]
    # What the next turn reads: "fix the exams" then has the activities' names.
    memo = "Audited the course; nothing changed. " + ("Offered: " + "; ".join(text.strip() for text in asked) if asked else "Nothing to fix.")
    return {"ok": True, "route": "audit", "answer": {"text": "\n".join(lines), "sources": [], "tools": []},
            "audit": {"found": [f.key for f in found], "requests": asked, "seconds": look.seconds},
            "proposal": {"message": memo[:500], "actions": [], "notes": [], "memo": memo[:300]}}


def propose(site, *, lang: str, on_step) -> dict:
    """One audit turn. `site` is signed in to the course (`content_moodle.connect`)."""
    from musai.coursebuild import audit_look

    look = audit_look.look(site, on_step=on_step)
    return report(look, audit_rules.findings(look), lang)
