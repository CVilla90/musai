"""Find every sentence a professor can read, and whether it can be read in Spanish.

Two questions, and the second one is the one that keeps the feature honest:

* **`calls()`** — which strings does a template hand to `t()`? Feeds the catalogue-completeness
  check: a call site with no Spanish entry is a red test, not a paragraph of English in the
  middle of a Spanish page.
* **`stray()`** — which visible text is *not* wrapped in `t()` at all? This is the one that
  matters. Without it, "MUSAI is translated" degrades quietly the first time someone adds a
  button, and nobody finds out until a colleague is looking at it.

⭐ Same doctrine as `tests/test_help_docs.py`: **enumerate from the system, never from your own
inventory.** A checklist of "templates I translated" is a cache of the templates and goes stale
the day someone adds one. This walks the template directory.

⚠️ It is a heuristic — HTML is not parsed, it is stripped. The bias is deliberately toward
false positives: a string it wrongly flags costs one line in `NEUTRAL`, a string it wrongly
clears is a Spanish page with an English sentence in it that nobody is looking for.

Run it as a worklist:

    python -m musai.i18n.audit            # what is still untranslated, by template
    python -m musai.i18n.audit --missing  # call sites with no Spanish yet
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from musai import i18n

TEMPLATES = Path(__file__).resolve().parents[1] / "web" / "templates"

#: `{{ t("…") }}` and `{{ t('…', n=1) }}`, including strings that wrap across lines — Jinja's
#: own string lexer is `re.S`, so a paragraph may be written the way it reads.
_CALL = re.compile(r"""\bt\(\s*(?P<q>['"])(?P<text>.*?)(?<!\\)(?P=q)""", re.S)

_COMMENT = re.compile(r"\{#.*?#\}", re.S)
# The base template uses this block as a data-feature key, including in page CSS.
_FEATURE = re.compile(r"\{%\s*block feature\s*%\}\s*[a-z][a-z-]*\s*\{%\s*endblock\s*%\}")
_SCRIPT = re.compile(r"<(script|style|pre|code)\b[^>]*>.*?</\1>", re.S | re.I)
_INLINE_JS = re.compile(r"<script\b[^>]*>(?P<js>.*?)</script>", re.S | re.I)
_JS_STRING = re.compile(r"""(?P<q>['"])(?P<v>(?:[^'"\\\n]|\\.)*)(?P=q)""")
#: A JS literal that is code rather than copy. Selectors, event names, URLs, CSS, media queries
#: and class lists are all strings too, and none of them are read by a human.
_JS_CODE = re.compile(r"[<>{};=#]|://|htmx:|^\.|^\(|^[a-z-]+:[a-z-]+$|px |rgba|^\s*$")
#: JS comments. Stripped before the literals are read, or a comment *about* a string counts as
#: one — `/* … "follow the system" … */` is documentation, not copy on the page.
#: ⚠️ The line-comment rule requires the `//` not to be preceded by `:`, so `"https://…"`
#: survives to be recognised as a URL rather than being cut in half.
_JS_COMMENT = re.compile(r"/\*.*?\*/|(?<!:)//[^\n]*", re.S)
_JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.S)
_TAG = re.compile(r"<[^>]*>", re.S)
_ENTITY = re.compile(r"&[a-zA-Z]+;|&#\d+;")

#: Attributes a professor actually reads. `title` is the tooltip on the dry-run badge and on
#: half the icons in the app; `placeholder` is the only text in an empty search box.
_ATTRS = re.compile(
    r"""\b(?:title|placeholder|alt|aria-label|data-loading|data-steps)\s*=\s*"(?P<v>[^"]*)\"""", re.S)

#: A JS `confirm()` string is the last thing between a professor and a delete.
_CONFIRM = re.compile(r"""confirm\(\s*'(?P<v>[^']*)'""", re.S)

#: Text that is the same in both languages, so wrapping it in `t()` would add a catalogue entry
#: whose two sides are identical — noise that makes a real gap harder to see. Product names,
#: institutions, hostnames, units, and the handful of Spanish words MUSAI shows on purpose
#: because they are what Moodle and SEGA call the thing.
NEUTRAL: frozenset[str] = frozenset({
    "MUSAI", "MUS+AI", "SUSAI", "Moodle", "SEGA", "UACH", "Gemini", "Google", "WhatsApp", "LinkedIn", "Playwright",
    "MUSAI — Cockpit", "Moodle · campusvirtual.uach.mx",
    "SEGA · sega.uach.mx", "campusvirtual.uach.mx", "sega.uach.mx", "virtual3", "aulas1", "aulas4.uach.mx",
    "Parcial 1", "Parcial 2", "Examen Final Ordinario", "Cronograma", "idc", "cmid",
    "DRY-RUN", "LIVE", "AI", "OK", "id", "URL", ".env", "CREDENTIAL_KEY", "GEMINI_API_KEY",
    "SESSION_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "tok", "vCPU", "GiB", "MB",
})

#: Must contain a run of at least two letters to be prose at all. `—`, `·`, `↗`, `%`, `0s` and
#: a bare number are furniture, not sentences.
_HAS_WORD = re.compile(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]{2,}")


def templates() -> list[Path]:
    """Every template, walked from disk. Never a list someone maintains by hand."""
    return sorted(TEMPLATES.glob("*.html"))


def calls(source: str) -> set[str]:
    """Every string this template hands to `t()`, normalised to its catalogue key.

    Comments are stripped first: a `{# … #}` block explaining how `t()` works contains a `t()`
    that nothing renders, and requiring a translation for it would put a sentence in the
    catalogue that no professor can ever reach.
    """
    return {i18n.norm(m.group("text")) for m in _CALL.finditer(_COMMENT.sub(" ", source))}


def _script_prose(source: str) -> list[str]:
    """Sentences hard-coded in an inline `<script>`.

    🔴 Not an afterthought. `base.html`'s loader says *"Working…"* and *"browser jobs can take a
    minute"* from JavaScript, and the spinner is the only thing on screen while a professor
    waits — the single most-read string in the app, sitting in the one region an HTML scanner
    skips. A guard with a blind spot at exactly the place the user is looking is not a guard.

    The filter is "does this read like a sentence": a word, and either a space or terminal
    punctuation. Selectors, event names and CSS have neither.
    """
    out: list[str] = []
    for block in _INLINE_JS.finditer(source):
        js = _JS_COMMENT.sub(" ", _JINJA.sub(" ", block.group("js")))
        for m in _JS_STRING.finditer(js):
            value = m.group("v")
            if _JS_CODE.search(value) or not _HAS_WORD.search(value):
                continue
            if " " in value.strip() or value.rstrip().endswith(("…", ".", "?", "!")):
                out.append(value)
    return out


def _visible(source: str) -> list[str]:
    """The text a browser would paint, roughly, with everything translated already removed."""
    body = _FEATURE.sub(" ", _COMMENT.sub(" ", source))
    js = _script_prose(body)
    body = _SCRIPT.sub(" ", body)

    # Attributes and confirm() strings are pulled out BEFORE the tags are stripped, because
    # stripping a tag takes its tooltip with it — and a tooltip is the only documentation some
    # controls have.
    extra: list[str] = []
    for pattern in (_ATTRS, _CONFIRM):
        for m in pattern.finditer(body):
            # An attribute is often half expression (`title="{{ e.detail }}"`) or a whole
            # `{% if %}`. Strip the Jinja out of the value the same way it is stripped out of
            # the body, so what is left is only the part a reader sees as words.
            extra += _JINJA.sub("\x00", m.group("v")).split("\x00")

    # Anything inside `{{ … }}` or `{% … %}` is either an expression or an already-translated
    # `t(…)` call. Replaced with a separator rather than deleted, so `{{ a }}and{{ b }}` does
    # not become the word "and" glued to its neighbours.
    body = _JINJA.sub("\x00", body)
    body = _TAG.sub("\x00", body)
    body = _ENTITY.sub(" ", body)
    return [*re.split(r"[\x00\n]", body), *extra, *js]


def stray(source: str) -> list[str]:
    """Visible text in this template that no `t()` covers. The untranslated worklist."""
    out: list[str] = []
    for chunk in _visible(source):
        text = i18n.norm(chunk)
        # `MUSAI —` is the page-title separator left behind once `{{ t("Cockpit") }}` is
        # stripped out. Trimming the joining punctuation is what lets a product name in
        # NEUTRAL cover it without listing every arrangement of dots and dashes around it.
        bare = text.strip(" —–·-|:,.")
        if not text or text in NEUTRAL or bare in NEUTRAL or not _HAS_WORD.search(text):
            continue
        out.append(text)
    return out


def python_strings() -> set[str]:
    """User-facing sentences that live in Python and reach the page through `t(variable)`.

    🔴 The audit's one structural blind spot, closed by hand. `calls()` finds string
    *literals*, so `{{ t(row.label) }}` looks like a translated string to a reader and like
    nothing at all to the scanner — the label would render English on a Spanish page with every
    check still green. That is the same shape as `docs/help/` being gitignored: correct-looking
    output from a broken build.

    So every table of professor-facing text declared in Python is named here, and the test
    requires Spanish for all of it. Adding a new one and forgetting this list is the remaining
    way to regress — which is why the tables are read from the modules that own them rather
    than copied, and why each entry says which template renders it.
    """
    from musai import activitymap, checklists, metering, professors, transfer
    from musai.assistant import agent
    from musai.coursebuild import activity_restore, hub
    from musai.coursedates import editor, plan
    from musai.grading import gradebook_changes, gradebook_prompt, gradebook_workbook, weights
    from musai.grading.curve import PROTOCOL_LABELS, STANDARD
    from musai.messaging import inbox
    import musai.web.app  # noqa: F401  (register routes before importing their modules)
    from musai.web import routes_course, routes_dates, routes_gradebook, routes_grader, routes_settings

    out: set[str] = set()
    # work_progress.html and partial_grades.html use these internal display labels.
    out |= {step.label for steps in checklists.CHECKLISTS.values() for step in steps}
    out |= set(checklists.DURATION.values())
    # The chat's date proposals (content_assistant_status.html, through answer text).
    from musai.ai import refusals
    from musai.assistant import (course_forms, course_start, course_backups, course_restores, course_dates, course_gradebook, course_grading, course_mapping,
                                 course_partials, course_inbox, course_messages, course_sega, course_weights, dictation)
    from musai.coursedates import current as current_dates
    from musai import my_courses
    from musai.assistant import charts
    from musai.own_ai import catalog as own_ai
    out |= set(dictation.WORDS) | set(charts.WORDS) | set(my_courses.WORDS)
    out |= set(course_forms.WORDS) | set(refusals.SHORT.values())  # the chat's actions without AI, and why they open
    out |= set(course_dates.WORDS) | set(course_mapping.WORDS) | set(course_start.WORDS) | set(course_gradebook.WORDS) | set(current_dates.WORDS)
    out |= set(editor.WORDS) | set(course_grading.WORDS) | set(course_partials.WORDS) | set(course_sega.WORDS)
    from musai.automation.restore import STILL_RUNNING
    out |= set(course_backups.WORDS) | set(course_restores.WORDS) | {STILL_RUNNING}
    from musai.assistant import course_history
    from musai.coursedates import upcoming
    from musai.desktop import account
    out |= set(account.WHY.values())  # why the last check of the account failed (desktop_signin.html)
    from musai.assistant import course_passing, course_student_dates
    from musai.coursebuild import content_changes, label_text
    from musai.messaging import scheduled
    from musai.web import routes_work
    out |= set(course_history.WORDS) | set(course_history.LABELS.values()) - NEUTRAL  # the History tab
    out |= set(upcoming.WORDS) | set(routes_work.WORDS) | set(scheduled.WORDS) | set(content_changes.WORDS) | set(label_text.WORDS) | set(course_passing.WORDS) | set(course_student_dates.WORDS)  # the Scheduled tab
    from musai import jobs
    from musai.grading import empty_marks, freshness
    out |= set(empty_marks.WORDS)  # what is missing before a period is closed
    from musai.assistant import course_missing
    from musai.grading import empty_in_moodle
    out |= set(course_missing.WORDS) | set(empty_in_moodle.WORDS)  # and counted as 0 in Moodle too
    out.add(jobs.COURSE_BUSY)
    out |= set(freshness.WORDS)  # weights that lower every grade, on the SEGA and recompute cards
    from musai.grading import forum_drafts
    from musai.automation import sega as _sega
    out |= set(_sega.SPECIAL_WORDS)  # why a special exam can't go to SEGA yet, on the chat's SEGA card
    from musai.grading import drafts as grading_drafts
    out |= set(grading_drafts.WORDS)  # why a preview's drafts can't be changed or saved
    from musai.grading.automatic import IN_RECOVERY
    out |= {IN_RECOVERY}
    from musai.grading import recordings, student_work, videos
    out |= set(recordings.WORDS) | set(student_work.WORDS) | set(videos.WORDS)  # why a student's voice or files can't be graded
    out |= set(forum_drafts.WORDS)  # a forum draft's refusal, shown on the grading card and the Grades page
    out |= {transfer.MOVED, transfer.CHANGED, transfer.CHAT_CHECK}  # shown on the job card through msg()
    out |= set(course_weights.WORDS) | set(course_inbox.WORDS) | set(course_messages.WORDS)  # validation and exclusions (Codex's 22J request)
    out.add(PROTOCOL_LABELS[STANDARD])
    # The course home editor keeps the field descriptions alongside the saved field names.
    out |= {text for field in hub.FIELDS for text in (field.label, field.help)}
    out |= {label for labels in hub.CHOICE_LABELS.values() for label in labels.values()}
    # settings.html ▸ Passwords — what each stored credential is used for.
    out |= {info["why"] for info in professors.SYSTEM_INFO.values()}
    out |= set(metering.KINDS.values())  # Admin, Usage
    # assistant_reply.html — every way the assistant can decline to answer. 🔴 A refusal that
    # stays English on a Spanish page is the one message a professor most needs to understand.
    out |= set(agent._MESSAGES.values())
    out.add("Assistant error: {reason}")
    out |= set(activity_restore.UPLOAD_MESSAGES.values())
    out |= set(weights.LABELS.values())
    out |= set(editor.TERM_LABELS.values())
    out |= set(gradebook_workbook.MARK_LABELS.values())
    out.add(inbox.UNAVAILABLE)
    out |= job_messages()
    from musai.automation import sega_writer
    from musai.assistant import course_audit
    from musai.coursebuild import content_agent, practice
    out |= set(own_ai.WORDS)  # the last questions of the professor's own AI, in Settings
    out |= set(course_audit.WORDS)
    out.add(sega_writer.SavePaused.MESSAGE)
    out.add(content_agent.InvalidProposal.MESSAGE)
    out |= {content_agent.ABOVE_TABS, content_agent.UNKNOWN_LINK, content_agent.NO_TOP_TEXT}
    out |= {content_agent.FIRST_TAB_TIP, practice.EXAM_LIMITS, practice.ANSWERS_NEED_A_DATE}  # proposal.notes, rendered with t(note)
    out.add(content_agent.TITLES_NUMBERED)  # raised through super().__init__, which the scan skips
    for module in (activitymap, gradebook_changes, gradebook_prompt, gradebook_workbook, hub, plan,
                   routes_course, routes_dates, routes_gradebook, routes_grader, routes_settings):
        for call in ast.walk(ast.parse(Path(module.__file__).read_text(encoding="utf-8"))):
            if not isinstance(call, ast.Call) or not call.args:
                continue
            name = call.func.id if isinstance(call.func, ast.Name) else getattr(call.func, "attr", "")
            argument = call.args[-1] if name == "named_choice" else call.args[0]
            if name in {"tr", "translate", "InvalidChange", "named_choice"} and isinstance(argument, ast.Constant):
                if isinstance(argument.value, str):
                    out.add(argument.value)
    return {i18n.norm(s) for s in out if s}


#: Modules whose messages reach a page as a job error or progress step (rendered with
#: `msg()`), or as a refusal on the Course Assistant's own pages. Every literal message they
#: raise or report needs Spanish; `test_i18n` enforces it.
JOB_MESSAGE_MODULES = (
    "musai/coursebuild/content_agent.py", "musai/coursebuild/content_moodle.py", "musai/coursebuild/content_changes.py", "musai/coursebuild/label_text.py",
    "musai/coursebuild/content_lesson.py", "musai/coursebuild/content_activities.py",
    "musai/coursebuild/content_activity_details.py", "musai/coursebuild/content_resume.py",
    "musai/coursebuild/activity_restore.py", "musai/coursebuild/activity_backup.py",
    "musai/web/routes_content.py", "musai/web/routes_syllabus.py",
    "musai/grading/mapping_changes.py", "musai/grading/mapping_prompt.py",
    "musai/coursebuild/attachments.py", "musai/assistant/course_dates.py", "musai/assistant/course_mapping.py",
    "musai/assistant/course_gradebook.py", "musai/assistant/course_grading.py",
    "musai/assistant/course_partials.py", "musai/assistant/course_sega.py",
)
_MESSAGE_CALLS = {"ReviewError", "require", "MoodleSourceError", "RestoreAborted", "ResumeRefused",
                  "HTTPException", "MappingError", "progress", "_unique", "PictureRefused",
                  "FileRefused", "DateError", "translate", "Question", "explain"}
#: Elsewhere, only these calls' `error=` reach a page: the Course Assistant's mapping review.
_ERROR_PAGES = {"musai/web/routes_course.py": {"_mapping_page"}}


def job_messages() -> set[str]:
    """Literal messages in JOB_MESSAGE_MODULES: raised errors, `require` refusals, progress steps.

    Scanned, not listed by hand, so a new refusal cannot ship English-only: the next test run
    names it. A sentence is a literal that starts with a capital letter and has a space;
    f-strings are skipped (they carry data and fall back to English by design).
    """
    root = Path(__file__).resolve().parents[2]
    out: set[str] = set()
    for name in (*JOB_MESSAGE_MODULES, *_ERROR_PAGES):
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        pages_only = _ERROR_PAGES.get(name)
        for node in ast.walk(tree):
            texts = []
            if pages_only is not None:
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in pages_only):
                    texts += [kw.value.value for kw in node.keywords
                              if kw.arg == "error" and isinstance(kw.value, ast.Constant)]
            elif isinstance(node, ast.Call):
                func = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
                if func in _MESSAGE_CALLS:
                    texts += [arg.value for arg in node.args if isinstance(arg, ast.Constant)]
                texts += [kw.value.value for kw in node.keywords
                          if kw.arg in ("step", "message") and isinstance(kw.value, ast.Constant)]
            elif isinstance(node, ast.Dict):
                values = [v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
                if values and all(value.endswith("…") for value in values):
                    texts += values  # the per-operation step tables in routes_content
            out |= {text for text in texts if isinstance(text, str) and " " in text and text[:1].isupper()}
    # Every refusal has a page now (`problem.html`), whichever file raises it.
    for path in (root / "musai/web").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("HTTPException", "_problem"):
                out |= {arg.value for arg in (*node.args, *(kw.value for kw in node.keywords if kw.arg == "detail"))
                        if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and " " in arg.value}
    out.add("This page doesn't exist.")
    return out


#: Modules whose steps, refusals and errors a professor reads as finished sentences, with the names and
#: numbers already in them. `i18n.translate` finds the entry through its `{placeholders}`.
SPOKEN_MODULES = tuple("musai/" + name + ".py" for name in """
    activitysync mapping transfer professors
    automation/backup automation/credentials automation/moodle_direct automation/moodle_export automation/restore
    automation/sega_exams automation/sega_session automation/sega_writer
    assistant/course_audit assistant/course_messages assistant/course_reader assistant/course_sega
    coursebuild/audit_look coursebuild/content_activities coursebuild/content_changes coursebuild/content_lesson coursebuild/content_moodle coursebuild/content_resume
    coursebuild/jobs coursebuild/publish_section coursebuild/syllabus
    coursedates/discover coursedates/editor coursedates/late_windows coursedates/scheduled_grading
    grading/activity_grader grading/activity_submission grading/activity_submission_writer grading/activity_writer
    grading/assignment_drafts grading/automatic grading/forum_drafts grading/importer grading/quiz_drafts
    grading/quiz_writer grading/status
    web/routes_content web/routes_course web/routes_dates web/routes_gradebook web/routes_grader web/routes_messages
    web/routes_partial web/routes_recovery web/routes_settings web/routes_special_exams web/routes_transfer
    web/routes_weights web/routes_work
""".split())
_SPOKEN_CALLS = {"step", "on_step", "progress", "require", "_unique"}
_SPOKEN_ERRORS = re.compile(r"^[A-Z]\w*(?:Error|Aborted|Refused|Unavailable|Missing|Opened|Unresolved|Paused|Exception|Unverified)$")
#: Said to whoever runs a script here, or already in Spanish: no professor's page shows these in English.
_NOT_SPOKEN = re.compile(r"\.env\b|UACH_|`identity`|scratchpad|force=True|M\.cfg|#id_|#section|sesskey|no moodle_course_id"
                         r"|as_user|<strong>|^\w+$|did not reopen|^Abriendo |^Revisa y |\bas another professor\b|colleague|[áéíóúñ¿¡«]|\b(?:curso|actividades|envío)\b", re.I)


def _slot(node) -> str:
    """The placeholder an f-string value gets in the catalogue: `{course.group_code}` is `{group_code}`."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
        return node.slice.value
    if isinstance(node, ast.Call):
        if getattr(node.func, "id", "") == "len":
            return "count"
        if node.args:
            return _slot(node.args[0])
        if isinstance(node.func, ast.Attribute):
            return _slot(node.func.value)
    return "value"


def sentence(node) -> str | None:
    """A literal, or an f-string as its catalogue key: `f"Opening {name}…"` is `Opening {name}…`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if not isinstance(node, ast.JoinedStr):
        return None
    out, seen = "", {}
    for part in node.values:
        if isinstance(part, ast.Constant):
            out += part.value
        else:
            name = re.sub(r"\W", "", _slot(part.value)).strip("_").lower() or "value"
            seen[name] = seen.get(name, 0) + 1
            out += "{" + name + (str(seen[name]) if seen[name] > 1 else "") + "}"
    return out


def spoken_messages() -> set[str]:
    """Steps, refusals and errors in SPOKEN_MODULES, f-strings included. Scanned, so none ships English-only."""
    root = Path(__file__).resolve().parents[2]
    out: set[str] = set()
    for name in SPOKEN_MODULES:
        for node in ast.walk(ast.parse((root / name).read_text(encoding="utf-8"))):
            values = []
            if isinstance(node, ast.Call):
                called = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
                owner = getattr(getattr(node.func, "value", None), "id", "")
                if called in _SPOKEN_CALLS and owner not in ("log", "_log", "logger") or _SPOKEN_ERRORS.match(called):
                    values += node.args
                values += [kw.value for kw in node.keywords if kw.arg in ("step", "message", "error")]
            elif isinstance(node, ast.Dict):
                values += [value for key, value in zip(node.keys, node.values)
                           if isinstance(key, ast.Constant) and key.value == "error"]
            elif isinstance(node, ast.Assign) and any(isinstance(target, ast.Subscript) and isinstance(
                    target.slice, ast.Constant) and target.slice.value == "error" for target in node.targets):
                values.append(node.value)
            elif isinstance(node, ast.FunctionDef) and node.name == "trouble":
                values += [item.value for item in ast.walk(node) if isinstance(item, ast.Return)]
            values += [branch for value in values if isinstance(value, ast.IfExp) for branch in (value.body, value.orelse)]
            for text in map(sentence, values):
                words = re.sub(r"\{\w+\}", " ", text or "")
                if len(re.findall(r"[A-Za-z]{2,}", words)) >= 2 and not _NOT_SPOKEN.search(text):
                    out.add(text)
    return out


def desktop_messages() -> set[str]:
    """What the desktop app says from Python: `say(…)`, `both(…)`, a Settings notice, a job's `error`
    and the reason its database can't be opened."""
    out: set[str] = set()
    package = Path(__file__).resolve().parents[1]
    for path in (*sorted((package / "desktop").glob("*.py")), package / "web" / "routes_desktop.py",
                 package / "security" / "vault.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            values = []
            if isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
                if name in ("say", "_settings", "both", "_fail", "VaultCorrupt") or name.startswith("Database"):
                    values = [*node.args[:1], *(kw.value for kw in node.keywords if kw.arg in ("notice", "error"))]
            elif isinstance(node, ast.Dict):
                values = [value for key, value in zip(node.keys, node.values)
                          if isinstance(key, ast.Constant) and key.value == "error"]
            values += [branch for value in values if isinstance(value, ast.IfExp) for branch in (value.body, value.orelse)]
            out |= {value.value for value in values if isinstance(value, ast.Constant) and value.value}
    return out


def all_calls() -> set[str]:
    """Every translatable string in the app: template literals plus the Python-side tables."""
    used: set[str] = set(python_strings()) | desktop_messages() | {i18n.norm(text) for text in spoken_messages()}
    for path in templates():
        used |= calls(path.read_text(encoding="utf-8"))
    return used


def all_stray() -> dict[str, list[str]]:
    """Untranslated visible text, per template. Empty dict is the goal."""
    out: dict[str, list[str]] = {}
    for path in templates():
        found = stray(path.read_text(encoding="utf-8"))
        if found:
            out[path.name] = found
    return out


def _main() -> None:                                              # pragma: no cover - a tool
    import sys

    if "--missing" in sys.argv:
        gaps = i18n.missing("es", all_calls())
        print(f"{len(gaps)} call site(s) with no Spanish:")
        for text in gaps:
            print(f"  {text}")
        orphans = i18n.unused("es", all_calls())
        print(f"\n{len(orphans)} catalogue entr(ies) nothing calls:")
        for text in orphans:
            print(f"  {text}")
        return

    found = all_stray()
    total = sum(len(v) for v in found.values())
    for name, items in found.items():
        print(f"\n── {name} ({len(items)})")
        for text in items:
            print(f"   {text}")
    print(f"\n{total} untranslated string(s) in {len(found)} template(s).")


if __name__ == "__main__":                                        # pragma: no cover
    _main()
