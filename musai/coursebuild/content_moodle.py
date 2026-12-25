"""Native Moodle forms for the Capacitación Content pilot."""

import json
import re
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation
from html import escape, unescape
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from playwright.sync_api import sync_playwright

from musai.automation._loop import ensure_subprocess_capable_loop
from musai.automation.moodle_direct import MoodleSourceError, open_course
from musai.coursebuild import practice
from musai.coursebuild.content_agent import FORMATS, GAP, PILOT_COURSE, PILOT_SECTION, clean, fingerprint
from musai.moodle_spaces import CAPACITACION

COURSE_FORM = "/course/edit.php"
SECTION_FORM = "/course/editsection.php"
MODULE_FORM = "/course/modedit.php"
QUIZ_EDITOR = "/mod/quiz/edit.php"
QUESTION_CHOOSER = "/question/bank/editquestion/addquestion.php"
QUESTION_FORM = "/question/bank/editquestion/question.php"
#: Bulk deletions: activities per request, and how long to wait for Moodle's background deletion before its tabs.
REMOVE_BATCH = 10
CLEAR_WAIT_S = 300
CLEAR_POLL_S = 3

_FORM = """({html, expected, required}) => {
    const doc = new DOMParser().parseFromString(html, 'text/html');
    const matches = [...doc.forms].filter(form => {
        const values = new FormData(form);
        return Object.entries(expected).every(([key, value]) => values.getAll(key).at(-1) === value)
            && required.every(key => form.elements.namedItem(key));
    });
    if (matches.length !== 1) return null;
    const form = matches[0];
    return {
        action: form.getAttribute('action'), method: form.method,
        values: [...new FormData(form)].filter(([key, value]) => typeof value === 'string'),
        disabled_values: Object.fromEntries([...form.elements].filter(e => e.name && e.matches(':disabled'))
            .map(e => [e.name, e.value])),
        buttons: Object.fromEntries([...form.elements].filter(e => e.type === 'submit' && e.name)
            .map(e => [e.name, e.value])),
        button_ids: Object.fromEntries([...form.elements].filter(e => e.type === 'submit' && e.name && e.id)
            .map(e => [e.id, {name: e.name, value: e.value}])),
        controls: Object.fromEntries([...form.elements].filter(e => e.name)
            .map(e => [e.name, e.options ? [...e.options].filter(o => !o.disabled)
                .map(o => o.value) : null])),
    };
}"""

_LINKS = """html => {
    const doc = new DOMParser().parseFromString(html, 'text/html');
    return {links: [...doc.querySelectorAll('a[href]')].map(a => a.getAttribute('href')),
        classes: [...doc.body.classList]};
}"""

_FORM_ERRORS = """html => [...new DOMParser().parseFromString(html, 'text/html')
    .querySelectorAll('[id^="id_error_"]')]
    .filter(node => node.textContent.trim())
    .map(node => node.id.slice('id_error_'.length))"""

_KEEP_COURSE_FIELDS = (
    "fullname", "shortname", "category", "idnumber", "visible", "summary_editor[text]",
    "lang", "groupmode", "groupmodeforce", "defaultgroupingid", "enablecompletion",
    "startdate[day]", "startdate[month]", "startdate[year]", "enddate[enabled]",
    "enddate[day]", "enddate[month]", "enddate[year]",
)


def require(condition, message):
    if not condition:
        raise MoodleSourceError(message)


def _require_controls(form, changes):
    for name, value in changes.items():
        require(name in form["controls"], "A required Moodle setting is unavailable.")
        options = form["controls"][name]
        require(options is None or value in options, "Moodle does not accept a proposed setting.")


def question_fields(question, index, shuffle):
    # A drag-and-drop question's name shows its gaps as blanks.
    fields = {"name": f"{index}. {GAP.sub('___', question.text)}"[:200],
              "questiontext[text]": f"<p>{escape(question.text)}</p>", "questiontext[format]": "1",
              "status": "ready", "defaultmark": "1"}
    if question.type == "multichoice":
        fields.update(single="1", penalty="0", shuffleanswers=str(int(shuffle)))
        for i, choice in enumerate(question.choices):
            fields[f"answer[{i}][text]"] = f"<p>{escape(choice)}</p>"
            fields[f"answer[{i}][format]"] = "1"
            fields[f"fraction[{i}]"] = "1.0" if i == question.correct else "0.0"
    elif question.type == "truefalse":
        fields["correctanswer"] = str(int(question.truth))
    elif question.type == "match":
        fields.update(shuffleanswers=str(int(shuffle)), penalty="0")
        for i, pair in enumerate(question.pairs):
            fields[f"subquestions[{i}][text]"] = f"<p>{escape(pair.left)}</p>"
            fields[f"subquestions[{i}][format]"] = "1"
            fields[f"subanswers[{i}]"] = pair.right
    elif question.type == "ddwtos":
        # Every choice in one group, each used once: a gap's number names its word (Moodle's `ddwtos`).
        fields.update(shuffleanswers=str(int(shuffle)), penalty="0")
        for i, choice in enumerate(question.choices):
            fields[f"choices[{i}][answer]"] = choice
            fields[f"choices[{i}][choicegroup]"] = "1"
    elif question.type == "shortanswer":
        fields.update(usecase="0", penalty="0")
        for i, answer in enumerate(practice.typed_answers(question.choices)):
            fields[f"answer[{i}]"] = answer
            fields[f"fraction[{i}]"] = "1.0"
    else:
        fields.update(responseformat="plain", responserequired="1", attachments="0")
    return fields


def question_field_matches(field, expected, actual):
    if actual == expected:
        return True
    if field == "questiontext[text]" or field.endswith("][text]"):
        expected_paragraph = re.fullmatch(r"<p>([^<>]*)</p>", expected.strip())
        actual_paragraph = re.fullmatch(r"<p>([^<>]*)</p>", actual.strip())
        return bool(expected_paragraph and actual_paragraph
                    and unescape(expected_paragraph[1]) == unescape(actual_paragraph[1]))
    if field.startswith("fraction[") or field in ("defaultmark", "penalty"):
        try:
            return Decimal(expected) == Decimal(actual)
        except InvalidOperation:
            return False
    return False


_DATE_PARTS = ("year", "month", "day", "hour", "minute")
_DURATION_FIELDS = {"timelimit[number]", "timelimit[timeunit]"}


def timing_fields(form, action, *, new=False):
    fields = {}
    for prefix, date in (("timeopen", action.opens), ("timeclose", action.closes)):
        if new or date is not None:
            fields[f"{prefix}[enabled]"] = str(int(date is not None))
        if date:
            fields.update(date_fields(form, prefix, date))
    if new or action.limit_minutes is not None:
        fields["timelimit[enabled]"] = str(int(action.limit_minutes is not None))
    if action.limit_minutes:
        fields.update({"timelimit[number]": str(action.limit_minutes), "timelimit[timeunit]": "60"})
    if action.attempts is not None:
        attempts = str(action.attempts)
        require(attempts in (form["controls"].get("attempts") or []),
                "Moodle does not offer the requested number of attempts for this quiz.")
        fields["attempts"] = attempts
    if action.show_answers:
        answers = practice.answer_fields(action.show_answers, form["controls"])
        require(answers, "This Moodle does not let MUS+AI choose when the answers show. Set it in the quiz's settings.")
        fields.update(answers)
    return fields


def date_fields(form, prefix, date):
    fields = {f"{prefix}[enabled]": "1"}
    for part in _DATE_PARTS:
        field = f"{prefix}[{part}]"
        options = form["controls"].get(field) or []
        value = next((v for v in options if v.isdecimal() and int(v) == getattr(date, part)), None)
        require(value is not None, "The proposed date is outside Moodle's available dates.")
        fields[field] = value
    return fields


def form_date(data, name):
    if data.get(f"{name}[enabled]") == "1":
        return datetime(*(int(data[f"{name}[{part}]"]) for part in _DATE_PARTS))
    return None


def _quiz_settings_version(prepared):
    entries = []
    for quiz, _, _, form, _ in prepared:
        values = form["data"]
        entries.append({
            "id": quiz["id"],
            "opens": str(form_date(values, "timeopen")),
            "closes": str(form_date(values, "timeclose")),
            "attempts": values.get("attempts"),
            "answers": [values.get(field, "0") for field in practice.answer_fields("never", form["controls"])],
            "visible": values.get("visible"),
            "limit": [values.get("timelimit[number]"), values.get("timelimit[timeunit]")]
            if values.get("timelimit[enabled]") == "1" else None,
        })
    return fingerprint({"quiz_settings": entries})


@contextmanager
def connect(course_id: int, identity, *, host=CAPACITACION):
    ensure_subprocess_capable_loop()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            origin = open_course(page, host=host, idc=str(course_id), identity=identity, lean=True)
            key = page.evaluate("window.M?.cfg?.sesskey")
            require(key, "Moodle did not provide an editing session.")
            yield ContentMoodle(page, origin, course_id, key)
        finally:
            browser.close()


def all_values(form: dict) -> dict:
    """A settings form's values, the ones Moodle locked included. Once an activity has a grade, Moodle shows its
    grade type and maximum but no longer sends them (measured on virtual3, December 21, 2026). For reading only:
    a save sends `data`."""
    return {**form.get("disabled_values", {}), **form["data"]}


class ContentMoodle:
    def __init__(self, page, origin: str, course_id: int, key: str):
        self.page = page
        self.origin = origin
        self.course_id = str(course_id)
        self.key = key
        self.on_event = None
        # Set by the cockpit when this professor may create and change content in this course
        # (`routes_content.authoring_enabled`). Off by default: a session someone opens without
        # deciding that can read, never author.
        self.authoring = False
        # Set by the cockpit only in the owner's local development workspace
        # (`routes_content.owner_pilot`): the Capacitación course-162 pilot extras. Other
        # professors in Capacitación author there as in any production course.
        self.pilot_allowed = False

    def event(self, event, **details):
        if self.on_event:
            self.on_event(event, **details)

    def request(self, path, *, method="GET", timeout=25000, **kwargs):
        url = urljoin(self.origin, path)
        require(url.startswith(self.origin + "/"), "Moodle returned a link outside this space.")
        started = monotonic()
        try:
            response = self.page.request.fetch(url, method=method, max_redirects=0, timeout=timeout, **kwargs)
        except Exception as exc:
            self.event("moodle_request_error", method=method, path=urlsplit(url).path,
                       error_type=type(exc).__name__, elapsed_ms=round((monotonic() - started) * 1000))
            raise
        self.event("moodle_request", method=method, path=urlsplit(url).path, status=response.status,
                   elapsed_ms=round((monotonic() - started) * 1000))
        require(response.ok or response.status in (302, 303), "Moodle refused a course request.")
        return response

    def form(self, path, expected, *, response=None, controls=()):
        response = response or self.request(path)
        form = self.page.evaluate(_FORM, {"html": response.text(), "expected": expected,
                                          "required": list(controls)}) if response.ok else None
        if not form or not form["action"]:
            self.event("moodle_form_unavailable", path=urlsplit(path).path, status=response.status,
                       expected_fields=sorted(expected))
            raise MoodleSourceError("Moodle did not provide the required editing form.")
        form["data"] = dict(form["values"])
        form["url"] = urljoin(response.url, form["action"])
        return form

    def submit(self, path, form, changes, button, *, status=(302, 303), omit=(), timeout=25000):
        require(form["url"] == self.origin + path and form["method"] == "post"
                and form["data"].get("sesskey") == self.key and (button is None or button in form["buttons"]),
                "Moodle returned an unexpected editing form.")
        _require_controls(form, changes)
        pairs = [(key, value) for key, value in form["values"] if key not in changes and key not in omit]
        pairs.extend(changes.items())
        if button is not None:
            pairs.append((button, form["buttons"][button]))
        response = self.request(path, method="POST", timeout=timeout, data=urlencode(pairs),
                                headers={"Content-Type": "application/x-www-form-urlencoded"})
        if response.status not in status:
            invalid_fields = self.page.evaluate(_FORM_ERRORS, response.text()) if response.ok else []
            self.event("moodle_form_rejected", path=path, status=response.status, submit=button,
                       invalid_fields=invalid_fields)
            raise MoodleSourceError("Moodle did not confirm the requested save.")
        return response

    def ajax(self, method, **args):
        return self.call(method, courseid=int(self.course_id), **args)

    def call(self, method, **args):
        response = self.request("/lib/ajax/service.php", method="POST",
                                params={"sesskey": self.key, "info": method},
                                data=[{"index": 0, "methodname": method,
                                       "args": args}])
        try:
            item = response.json()[0]
            data = item["data"]
            if not item.get("error"):
                return json.loads(data) if isinstance(data, str) else data
        except (ValueError, KeyError, IndexError, TypeError):
            pass
        self.event("moodle_ajax_failed", method=method, action=args.get("action"))
        raise MoodleSourceError("Moodle could not verify the current course state.")

    def state(self):
        state = self.ajax("core_courseformat_get_state")
        require(isinstance(state, dict) and str(state.get("course", {}).get("id")) == self.course_id,
                "Moodle returned a different course.")
        return state

    def activity_chooser(self):
        chooser = self.ajax("core_course_get_course_content_items")
        items = chooser.get("content_items") if isinstance(chooser, dict) else None
        require(isinstance(items, list), "Moodle did not return the activity chooser.")
        return {item["name"]: item["title"] for item in items if item.get("name") and item.get("title")}

    def course_form(self):
        return self.form(f"{COURSE_FORM}?id={self.course_id}", {"id": self.course_id})

    def snapshot(self):
        form = self.course_form()
        state = self.state()
        options = form["controls"].get("format")
        require(options and form["data"].get("format"), "Course format settings are unavailable.")
        authoring_pilot = (self.pilot_allowed and self.origin == f"https://{CAPACITACION}"
                           and self.course_id == PILOT_COURSE)
        authoring = authoring_pilot or self.authoring
        return {
            "format": form["data"]["format"], "formats": sorted(set(options) & FORMATS.keys()),
            "introduction_authoring": authoring,
            # The pilot's demo extras (the pilot tab) stay in Capacitación.
            "pilot_course": authoring_pilot,
            "restore_available": authoring,
            "activities": [{"id": str(cm["id"]), "name": clean(unescape(cm["name"])), "module": cm["module"],
                            "section": str(cm["sectionid"]), "visible": bool(cm.get("visible"))}
                           for cm in state["cm"]] if authoring else [],
            "backup_activities": [{"id": str(cm["id"]), "name": clean(unescape(cm["name"])),
                                   "module": cm["module"], "section": str(cm["sectionid"])}
                                  for cm in state["cm"]] if authoring else [],
            "section_zero_above_tabs": form["data"].get("coursedisplay") == "1" if form["data"]["format"] == "onetopic" else False,
            "pilot": authoring_pilot and any(str(s["id"]) == PILOT_SECTION for s in state["section"]),
            "sections": [{"id": str(s["id"]), "number": int(s["number"]),
                          "name": clean(unescape(s.get("rawtitle") or s["title"])),
                          "visible": s["visible"], "modules": [str(cmid) for cmid in s["cmlist"]],
                          # The general section's own text: a home page or a welcome, at the top of the course.
                          **({"text": True} if int(s["number"]) == 0 and s.get("hassummary") else {})}
                         for s in state["section"] if not s.get("component")],
            "quizzes": [{"id": str(cm["id"]), "section": str(cm["sectionid"]),
                         "name": clean(unescape(cm["name"]))}
                        for cm in state["cm"] if cm["module"] == "quiz"],
        }

    def format(self, wanted):
        form = self.course_form()
        current = form["data"]
        state = self.state()
        protected = {field: current.get(field) for field in _KEEP_COURSE_FIELDS}
        after = self.submit(COURSE_FORM, form, {"format": wanted}, "updatecourseformat", status=(200,))
        refreshed = self.form(COURSE_FORM, {"id": self.course_id, "format": wanted}, response=after)
        preserved_options = {name: current[name] for name in ("hiddensections", "coursedisplay")
                             if name in current and current[name] in (refreshed["controls"].get(name) or ())}
        if "automaticenddate" in refreshed["controls"]:
            # Weekly sections recalculate the course end date on save while this is on, its default.
            # December 19, 2026: English IV's switch to weekly sections saved, then failed the end-date
            # check below. Off keeps the end date the professor set.
            preserved_options["automaticenddate"] = "0"
        require(all(refreshed["data"].get(field) == value for field, value in protected.items()),
                "The format form changed another course setting. The save was stopped.")
        self.submit(COURSE_FORM, refreshed, preserved_options, "saveanddisplay")
        saved = self.course_form()["data"]
        verified = self.state()
        require(saved.get("format") == wanted
                and all(saved.get(field) == value for field, value in protected.items())
                and all(saved.get(field) == value for field, value in preserved_options.items())
                and {str(s["id"]) for s in state["section"]} <= {str(s["id"]) for s in verified["section"]}
                and {str(cm["id"]) for cm in state["cm"]} == {str(cm["id"]) for cm in verified["cm"]},
                "Moodle saved the format, but the course could not be fully verified.")
        self.event("format_verified", previous=current.get("format"), format=wanted)
        return {"format": wanted}

    def remove(self, action):
        """Delete one activity, or one empty tab, then read Moodle back to prove it is gone.

        Moodle keeps a deleted activity in the course recycle bin when the site has it on.
        """
        require(self.authoring or self.course_id == PILOT_COURSE, "Changing content is not available in this course.")
        target = action.affected[0]
        if target["type"] == "text":
            return self.clear_text(target["id"])
        before = self.state()
        if target["type"] == "section":
            tab = next((s for s in before["section"] if str(s["id"]) == target["id"]), None)
            require(tab is not None and not tab.get("cmlist"), "Only an empty tab can be removed. Remove its activities first.")
            self.ajax("core_courseformat_update_course", action="section_delete", ids=[int(target["id"])])
            gone = all(str(s["id"]) != target["id"] for s in self.state()["section"])
        else:
            cm = next((cm for cm in before["cm"] if str(cm["id"]) == target["id"]), None)
            require(cm is not None and cm["module"] == target["module"]
                    and clean(unescape(cm["name"])) == target["name"], "The approved activity changed in Moodle.")
            in_bin = self._recycled()
            self.ajax("core_courseformat_update_course", action="cm_delete", ids=[int(target["id"])])
            gone = all(str(item["id"]) != target["id"] for item in self.state()["cm"])
            if gone:  # so that asking for its tab next never finds Moodle still deleting (see `remove_many`)
                self._cleared(in_bin, 1, wait=15)
        require(gone, "Moodle could not verify the removal.")
        self.event("removal_verified", target_type=target["type"], target_id=target["id"])
        return {"name": target["name"], "removed_id": target["id"]}

    def clear_text(self, section_id):
        """Empty the general section's text (`editsection.php`), then open its form again to prove it.

        Moodle has no copy of it anywhere, so nothing is cleared until one is saved on this computer."""
        from musai.coursebuild.publish_section import keep_copy

        require(self.authoring or self.course_id == PILOT_COURSE, "Changing content is not available in this course.")
        general = next((s for s in self.state()["section"] if int(s["number"]) == 0), None)
        require(general is not None and str(general["id"]) == section_id, "The Moodle course changed. Request a new proposal.")
        path, target = f"{SECTION_FORM}?id={section_id}", {"id": section_id, "course": self.course_id}
        form = self.form(path, target)
        name = form["data"].get("name")
        copy = keep_copy(self.course_id, 0, form["data"].get("summary_editor[text]") or "")
        require(copy, "MUS+AI could not save a copy of that text first, so nothing was changed.")
        self.submit(SECTION_FORM, form, {"summary_editor[text]": ""}, "submitbutton")
        saved = self.form(path, target)["data"]
        require(not (saved.get("summary_editor[text]") or "").strip() and saved.get("name") == name,
                "Moodle could not verify the removal.")
        self.event("top_text_cleared", section_id=section_id)
        return {"name": "", "text": True, "copy": Path(copy).name}

    def remove_many(self, action, *, progress, on_removed):
        """Delete the approved activities, then their tabs, reading Moodle back after every step.

        With the recycle bin on, Moodle deletes activities in the background and stops listing them at once. Deleting
        a tab before that ends broke a course page (December 14, 2026), so the tabs wait until the bin holds every
        deleted activity; if it never does, the empty tabs stay and the result names them.
        `on_removed` gets each verified group, so a stopped deletion still says what is gone."""
        require(self.authoring or self.course_id == PILOT_COURSE, "Changing content is not available in this course.")
        items = [entry for entry in action.affected if entry["type"] == "activity"]
        tabs = [entry for entry in action.affected if entry["type"] == "section"]
        texts = [entry for entry in action.affected if entry["type"] == "text"]
        state = self.state()
        listed = {str(cm["id"]): (cm["module"], clean(unescape(cm["name"]))) for cm in state["cm"]}
        sections = {str(s["id"]) for s in state["section"]}
        require(all(listed.get(item["id"]) == (item["module"], item["name"]) for item in items)
                and all(tab["id"] in sections for tab in tabs), "The Moodle course changed. Request a new proposal.")
        in_bin = self._recycled() if items and tabs else None
        for start in range(0, len(items), REMOVE_BATCH):
            batch = items[start:start + REMOVE_BATCH]
            total = len(items)
            progress(f"Deleting activities: {start} of {total} done…")
            left = {entry["id"] for entry in batch}
            try:
                self.ajax("core_courseformat_update_course", action="cm_delete", ids=[int(entry["id"]) for entry in batch])
            finally:
                left &= {str(cm["id"]) for cm in self.state()["cm"]}
                if gone := [entry for entry in batch if entry["id"] not in left]:
                    on_removed(gone)
            require(not left, "Moodle could not verify the removal.")
        for entry in texts:
            progress("Clearing the text at the top of the course…")
            self.clear_text(entry["id"])
            on_removed([entry])
        tabs_left = []
        if tabs and items:
            progress("Waiting for Moodle to finish deleting the activities…")
            if not self._cleared(in_bin, len(items)):
                tabs_left, tabs = tabs, []
        for number, tab in enumerate(tabs):
            total = len(tabs)
            progress(f"Deleting tabs: {number} of {total} done…")
            found = next((s for s in self.state()["section"] if str(s["id"]) == tab["id"]), None)
            if found is None or found.get("cmlist"):  # someone put something in it meanwhile
                tabs_left.append(tab)
                continue
            self.ajax("core_courseformat_update_course", action="section_delete", ids=[int(tab["id"])])
            require(all(str(s["id"]) != tab["id"] for s in self.state()["section"]), "Moodle could not verify the removal.")
            on_removed([tab])
        page = self._check_course_page()
        removed_tabs = len(action.affected) - len(items) - len(texts) - len(tabs_left)
        self.event("bulk_removal_verified", activities=len(items), tabs=removed_tabs, tabs_left=len(tabs_left), page=page)
        return {"activities": len(items), "tabs": removed_tabs, "text": bool(texts),
                "tabs_left": [tab["name"] for tab in tabs_left], "page": page}

    def _recycled(self):
        """How many items the course recycle bin lists; None if this Moodle does not show it. Its link is hidden
        while the bin is empty, so the page is opened by the course's context id."""
        try:
            context = re.search(r'"contextid":(\d+)', self.request(f"/course/view.php?id={self.course_id}").text())
            if not context:
                return None
            page = self.request(f"/admin/tool/recyclebin/index.php?contextid={context[1]}").text()
        except MoodleSourceError:
            return None
        return page.count("action=restore") if "page-admin-tool-recyclebin-index" in page else None

    def _cleared(self, before, count, *, wait=CLEAR_WAIT_S):
        """Wait until the recycle bin holds `count` more items than `before`: Moodle finished deleting them."""
        if before is None:
            return False
        deadline = monotonic() + wait
        while True:
            now = self._recycled()
            if now is not None and now - before >= count:
                return True
            if monotonic() >= deadline:
                self.event("background_deletion_pending", expected=count, listed=None if now is None else now - before)
                return False
            sleep(CLEAR_POLL_S)

    def _course_page_opens(self):
        try:
            response = self.request(f"/course/view.php?id={self.course_id}")
        except MoodleSourceError:
            return False
        return response.status != 200 or 'data-rel="fatalerror"' not in response.text()

    def _check_course_page(self):
        """After a bulk deletion the course must still open. Saving its settings unchanged rebuilds Moodle's saved
        copy of the course, which is what fixed the page on December 14, 2026."""
        if self._course_page_opens():
            return "ok"
        form = self.course_form()
        # Off, as in `format`: a weekly course would otherwise move the end date to fit the tabs that are left.
        keep = {"automaticenddate": "0"} if "automaticenddate" in form["controls"] else {}
        self.submit(COURSE_FORM, form, keep, "saveanddisplay")
        return "repaired" if self._course_page_opens() else "check"

    def section(self, name, *, hidden, progress):
        before = self.state()
        existing = {str(s["id"]) for s in before["section"]}
        self.ajax("core_courseformat_update_course", action="section_add", ids=[])
        added = [s for s in self.state()["section"] if str(s["id"]) not in existing]
        require(len(added) == 1 and not added[0].get("cmlist"),
                "Moodle did not confirm which tab was added. Check the course before trying again.")
        section_id = str(added[0]["id"])
        self.event("section_created", section_id=section_id, hidden_requested=hidden)
        progress(f"Moodle added tab #{section_id}. Setting its name and visibility…")
        if added[0]["visible"] != (not hidden):
            self.ajax("core_courseformat_update_course", action="section_hide" if hidden else "section_show",
                      ids=[int(section_id)])
        path = f"{SECTION_FORM}?id={section_id}"
        target = {"id": section_id, "course": self.course_id}
        form = self.form(path, target)
        self.submit(SECTION_FORM, form, {"name": name}, "submitbutton")
        saved = next((s for s in self.state()["section"] if str(s["id"]) == section_id), {})
        require(self.form(path, target)["data"].get("name") == name
                and saved.get("visible") == (not hidden), "Moodle could not verify the saved tab.")
        self.event("section_verified", section_id=section_id, hidden=hidden)
        return {"id": section_id, "name": name, "hidden": hidden}

    def quiz(self, action, *, hidden, progress):
        snapshot = self.snapshot()
        if action.section_id:
            sections = [s for s in snapshot["sections"] if s["id"] == action.section_id]
        else:
            sections = [s for s in snapshot["sections"] if s["name"].casefold() == action.section.casefold()]
        require(len(sections) == 1 and (hidden or sections[0]["visible"]),
                "The quiz's Moodle tab changed. Request a new proposal.")
        section = sections[0]
        require(not any(q["section"] == section["id"] and q["name"].casefold() == action.name.casefold()
                        for q in snapshot["quizzes"]), "This tab already has a quiz with that name.")
        number = str(section["number"])
        path = f"{MODULE_FORM}?add=quiz&course={self.course_id}&section={number}&return=0&sr=0"
        target = {"course": self.course_id, "section": number, "modulename": "quiz"}
        form = self.form(path, {**target, "update": "0"})
        fields = {"name": action.name, "visible": "0", "shuffleanswers": str(int(action.shuffle)),
                  **timing_fields(form, action, new=True)}
        if action.description:
            from musai.coursebuild.content_lesson import plain_paragraphs

            fields.update({"introeditor[text]": plain_paragraphs(action.description), "introeditor[format]": "1"})
        if "coursecontentnotification" in form["controls"]:
            fields["coursecontentnotification"] = "0"
        self.submit(MODULE_FORM, form, fields, "submitbutton")
        existing = {q["id"] for q in snapshot["quizzes"]}
        added = [cm for cm in self.state()["cm"] if cm["module"] == "quiz" and str(cm["id"]) not in existing]
        require(len(added) == 1 and str(added[0]["sectionid"]) == section["id"] and not added[0]["visible"],
                "Moodle did not confirm the new hidden quiz. Check the course before trying again.")
        cmid = str(added[0]["id"])
        self.event("quiz_created", quiz_id=cmid, section_id=section["id"], hidden=True,
                   question_count=len(action.questions))
        progress(f"Moodle created hidden quiz #{cmid}. Adding the questions…")
        check = self.form(f"{MODULE_FORM}?update={cmid}", {**target, "update": cmid})["data"]
        if action.description:
            from musai.coursebuild.content_lesson import verify_description

            verify_description(self, fields["introeditor[text]"], check.get("introeditor[text]", ""))
        self.verify_quiz_settings(cmid, check, fields, minutes=action.limit_minutes)
        self.event("quiz_settings_verified", quiz_id=cmid, shuffle=action.shuffle)
        return self.finish_quiz(cmid, action, section_id=section["id"], hidden=hidden, progress=progress)

    def verify_quiz_settings(self, cmid, check, fields, *, minutes=None):
        skipped = {"coursecontentnotification", "introeditor[text]", *_DURATION_FIELDS}
        mismatches = [field for field, expected in fields.items()
                      if field not in skipped and check.get(field, "0") != expected]
        if minutes:
            if float(check.get("timelimit[number]", 0)) * int(check.get("timelimit[timeunit]", 1)) != minutes * 60:
                mismatches.append("timelimit")
        if mismatches:
            self.event("quiz_settings_verification_failed", quiz_id=cmid, mismatched_fields=mismatches)
            raise MoodleSourceError("Moodle could not verify the saved quiz settings.")

    def finish_quiz(self, cmid, action, *, section_id, hidden, progress, attached=0):
        for index, question in enumerate(action.questions, 1):
            if index <= attached:
                continue
            self.question(cmid, question, index=index, shuffle=action.shuffle)
            progress(f"Verified question {index} of {len(action.questions)}.")
        question_ids = self.attached_questions(cmid)
        require(len(question_ids) == len(action.questions) == len(set(question_ids)),
                "Moodle could not verify the total number of questions in the quiz.")
        if not hidden:
            self.ajax("core_courseformat_update_course", action="cm_show", ids=[int(cmid)])
        saved = next((cm for cm in self.state()["cm"] if str(cm["id"]) == cmid), {})
        require(saved.get("visible") == (not hidden) and str(saved.get("sectionid")) == section_id,
                "Moodle could not verify the quiz visibility.")
        self.event("quiz_verified", quiz_id=cmid, section_id=section_id, hidden=hidden,
                   question_count=len(action.questions))
        return {"id": cmid, "name": action.name, "hidden": hidden, "questions": len(action.questions)}

    def question_form(self, cmid, kind="multichoice", *, need_rows=0):
        editor_path = f"{QUIZ_EDITOR}?cmid={cmid}"
        editor = self.page.evaluate(_LINKS, self.request(editor_path).text())
        require(f"cmid-{cmid}" in editor["classes"] and f"course-{self.course_id}" in editor["classes"],
                "Moodle did not open the new quiz editor.")
        context_id = next((c.removeprefix("context-") for c in editor["classes"] if c.startswith("context-")), "")
        chooser = next((url for url in editor["links"] if urlsplit(url).path == QUESTION_CHOOSER
                        and parse_qs(urlsplit(url).query).get("cmid") == [cmid]), None)
        require(chooser and context_id, "The quiz cannot add questions in this Moodle space.")
        form = self.form(chooser, {"cmid": cmid, "courseid": self.course_id, "appendqnumstring": "addquestion"})
        require(form["url"] == self.origin + QUESTION_FORM and form["method"] == "get",
                "Moodle returned an unexpected question form.")
        params = {**form["data"], "qtype": kind, "returnurl": editor_path + "&addonpage=0"}
        target = {"cmid": cmid, "courseid": self.course_id, "qtype": kind}
        create = self.form(QUESTION_FORM + "?" + urlencode(params), {**target, "id": ""})
        categories = [c for c in create["controls"].get("category", []) if c.endswith("," + context_id)]
        require(len(categories) == 1, "Moodle did not provide a question category for this quiz.")
        last_row = ({"match": f"subanswers[{need_rows - 1}]", "ddwtos": f"choices[{need_rows - 1}][answer]"}
                    .get(kind, f"answer[{need_rows - 1}]"))
        if need_rows and last_row not in create["controls"]:
            require("addanswers" in create["buttons"], "Moodle did not offer enough answer fields.")
            refreshed = self.submit(QUESTION_FORM, create, {"category": categories[0]}, "addanswers", status=(200,))
            create = self.form(QUESTION_FORM, target, response=refreshed)
            require(create["data"].get("id") in ("", "0") and last_row in create["controls"],
                    "Moodle did not provide the requested answer fields for the new question.")
        return create, categories[0]

    def question(self, cmid, question, *, index, shuffle):
        self.event("question_started", quiz_id=cmid, question_index=index, question_type=question.type)
        need_rows = (len(practice.typed_answers(question.choices)) if question.type == "shortanswer"
                     else len(question.choices) if question.type == "ddwtos" else len(question.pairs))
        create, category = self.question_form(cmid, question.type, need_rows=need_rows)
        fields = question_fields(question, index, shuffle)
        response = self.submit(QUESTION_FORM, create, {**fields, "category": category}, "submitbutton")
        url = urlsplit(urljoin(self.origin, response.headers.get("location", "")))
        query = parse_qs(url.query)
        question_ids = query.get("addquestion", [])
        require(url.path == QUIZ_EDITOR and url.geturl().startswith(self.origin + "/")
                and query.get("cmid") == [cmid] and len(question_ids) == 1 and question_ids[0].isdecimal()
                and query.get("category") == [category], "Moodle did not confirm the new quiz question.")
        question_id = question_ids[0]
        self.event("question_created", quiz_id=cmid, question_id=question_id, question_index=index)
        self.verify_question(cmid, question_id, fields, index=index, kind=question.type)
        require(query.get("sesskey") == [self.key], "Moodle did not authorize attaching the question.")
        self.request(url.geturl())
        require(question_id in self.attached_questions(cmid),
                "Moodle could not confirm that the question was attached to the quiz.")
        self.event("question_attached", quiz_id=cmid, question_id=question_id, question_index=index)

    def verify_question(self, cmid, question_id, fields, *, index, kind="multichoice"):
        editor_path = f"{QUIZ_EDITOR}?cmid={cmid}"
        target = {"cmid": cmid, "courseid": self.course_id, "qtype": kind, "id": question_id}
        path = QUESTION_FORM + "?" + urlencode({"id": question_id, "cmid": cmid, "returnurl": editor_path})
        check = self.form(path, target)["data"]
        mismatches = []
        normalized = []
        # Moodle can omit a false checkbox. Every answer field must be present in the saved form.
        for field, expected in fields.items():
            actual = check.get(field, "0" if field == "shuffleanswers" else "")
            if not question_field_matches(field, expected, actual):
                mismatches.append(field)
            elif actual != expected:
                normalized.append(field)
        extra_answers = sorted(field for field, value in check.items()
                               if re.fullmatch(r"(?:answer\[\d+\](?:\[text\])?|subanswers\[\d+\]|choices\[\d+\]\[answer\])", field)
                               and value.strip()
                               and field not in fields)
        mismatches.extend(extra_answers)
        details = {"quiz_id": cmid, "question_id": question_id, "question_index": index}
        if mismatches:
            self.event("question_verification_failed", **details, mismatched_fields=mismatches)
            raise MoodleSourceError(f"Moodle could not verify question {index} and its answer key.")
        self.event("question_verified", **details, normalized_fields=normalized)

    def attached_questions(self, cmid):
        editor = self.page.evaluate(_LINKS, self.request(f"{QUIZ_EDITOR}?cmid={cmid}").text())
        require(f"cmid-{cmid}" in editor["classes"] and f"course-{self.course_id}" in editor["classes"],
                "Moodle did not open the selected quiz editor.")
        questions = []
        for link in editor["links"]:
            url = urlsplit(link)
            query = parse_qs(url.query)
            if url.path == QUESTION_FORM and query.get("cmid") == [cmid] and query.get("id"):
                questions.append(query["id"][0])
        return questions

    def quiz_tab(self, section_id):
        state = self.state()
        tab = next((s for s in state["section"] if str(s["id"]) == section_id), None)
        require(tab is not None, "Moodle did not return the selected quiz section.")
        return tab, {str(cm["id"]): cm for cm in state["cm"]
                     if str(cm["sectionid"]) == section_id and cm["module"] == "quiz"}

    def change_existing(self, action, *, progress, settings_version=None):
        if not action.settings_only():
            # Any tab of a course with editing on (December 21, 2026); it was the Capacitación test tab only.
            require(self.authoring or (self.pilot_allowed and self.origin == f"https://{CAPACITACION}"
                                       and self.course_id == PILOT_COURSE),
                    "Changing content is not available in this course.")
        tab, quizzes = self.quiz_tab(action.section_id)
        affected = action.affected
        if action.kind == "rename_tab":
            section_id = affected[0]["id"]
            require(section_id == action.section_id and clean(unescape(tab.get("rawtitle") or tab.get("title") or ""))
                    == affected[0]["name"], "The approved tab changed. Request a new proposal.")
            target = {"id": section_id, "course": self.course_id}
            path = f"{SECTION_FORM}?id={section_id}"
            self.submit(SECTION_FORM, self.form(path, target), {"name": action.name}, "submitbutton")
            require(self.form(path, target)["data"].get("name") == action.name,
                    "Moodle could not verify the new tab name.")
            self.event("tab_rename_verified", section_id=section_id)
            return {"id": section_id, "name": action.name}
        for target in affected:
            require(target["id"] in quizzes and clean(unescape(quizzes[target["id"]]["name"])) == target["name"],
                    "A quiz in the approved proposal changed. Request a new proposal.")
        if action.kind == "edit_quiz":
            return self.edit_quizzes(action, tab, progress=progress, settings_version=settings_version)
        cmid = affected[0]["id"]
        original = [str(value) for value in tab["cmlist"]]
        if action.kind == "move_quiz":
            destination = affected[1]["id"]
            expected = [value for value in original if value != cmid]
            expected.insert(expected.index(destination), cmid)
            if expected != original:
                self.ajax("core_courseformat_update_course", action="cm_move", ids=[int(cmid)],
                          targetsectionid=int(action.section_id), targetcmid=int(destination))
            after, _ = self.quiz_tab(action.section_id)
            require([str(value) for value in after["cmlist"]] == expected, "Moodle could not verify the quiz order.")
            self.event("quiz_move_verified", quiz_id=cmid, before_quiz=destination)
            return {"id": cmid, "name": affected[0]["name"], "before": affected[1]["name"]}
        if action.kind == "remove_quiz":
            self.ajax("core_courseformat_update_course", action="cm_delete", ids=[int(cmid)])
            after, current = self.quiz_tab(action.section_id)
            require(cmid not in current and [str(value) for value in after["cmlist"]] == [value for value in original if value != cmid],
                    "Moodle could not verify removal of the selected quiz.")
            self.event("quiz_removal_verified", quiz_id=cmid)
            return {"name": affected[0]["name"], "removed_id": cmid}
        raise MoodleSourceError("This Moodle change is unavailable.")

    def prepare_quiz_edits(self, action, tab):
        prepared = []
        for quiz in action.affected:
            cmid = quiz["id"]
            path = f"{MODULE_FORM}?update={cmid}"
            target = {"course": self.course_id, "modulename": "quiz", "update": cmid, "section": str(tab["number"])}
            form = self.form(path, target)
            require(clean(unescape(form["data"].get("name", ""))) == quiz["name"] and "visible" in form["data"],
                    "Moodle did not confirm the approved quiz and its visibility.")
            fields = timing_fields(form, action)
            settings = {**form["data"], **fields}
            opens, closes = (form_date(settings, key) for key in ("timeopen", "timeclose"))
            require(not (opens and closes and opens >= closes), "The quiz must open before it closes.")
            if action.name:
                fields["name"] = action.name
            if fields and "coursecontentnotification" in form["controls"]:
                fields["coursecontentnotification"] = "0"
            _require_controls(form, fields)
            prepared.append((quiz, path, target, form, fields))
        return prepared

    def preview_quiz_settings(self, action):
        tab, _ = self.quiz_tab(action.section_id)
        return _quiz_settings_version(self.prepare_quiz_edits(action, tab))

    def edit_quizzes(self, action, tab, *, progress, settings_version=None):
        prepared = self.prepare_quiz_edits(action, tab)
        if settings_version is not None:
            require(_quiz_settings_version(prepared) == settings_version,
                    "The quiz settings changed after the preview. Request a new proposal.")
        for quiz, path, target, form, fields in prepared:
            cmid = quiz["id"]
            if fields:
                self.submit(MODULE_FORM, form, fields, "submitbutton")
                saved = self.form(path, target)["data"]
                self.verify_quiz_settings(cmid, saved, {**fields, "visible": form["data"]["visible"]},
                                          minutes=action.limit_minutes)
            if action.questions:
                old_ids = self.attached_questions(cmid)
                shuffle = form["data"].get("shuffleanswers") == "1"
                for index, question in enumerate(action.questions, len(old_ids) + 1):
                    self.question(cmid, question, index=index, shuffle=shuffle)
                    progress(f"Verified appended question {index}.")
                after = self.attached_questions(cmid)
                require(after[:len(old_ids)] == old_ids and len(after) == len(old_ids) + len(action.questions),
                        "Moodle could not verify that the new questions follow the existing quiz questions.")
            self.event("quiz_edit_verified", quiz_id=cmid, fields=sorted(fields), added_questions=len(action.questions))
            progress(f"Verified updates to quiz #{cmid}.")
        return {"id": action.affected[0]["id"] if len(prepared) == 1 else None,
                "name": action.name or (action.affected[0]["name"] if len(prepared) == 1 else action.section),
                "count": len(prepared), "added_questions": len(action.questions)}
