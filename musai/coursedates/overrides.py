"""One student's own dates, attempts or time in an assignment or a quiz: Moodle's user overrides ("Anulaciones").

Measured on virtual3, December 23, 2026, on hidden test items:

- The "add" form (`overrideedit.php?action=adduser&cmid=`) starts from the group's values and lists the students with
  their email. A quiz leaves out who already has an override; an assignment doesn't.
- The "edit" form (`?id=`) shows what the student has now: their own values, the group's for the rest.
- Moodle stores only what differs from the group, and refuses an override where nothing does.
- Nothing is sent to anyone.

Every write starts from a fresh read, is refused if the student's values changed since the card, and is read back.
"""
from __future__ import annotations

from musai.coursebuild.content_moodle import date_fields, form_date, require

#: What can differ for one student, and Moodle's own name for each date.
DATES = {"assign": {"opens": "allowsubmissionsfromdate", "closes": "duedate", "cutoff": "cutoffdate"},
         "quiz": {"opens": "timeopen", "closes": "timeclose"}}
CHANGED = "This student's dates changed in Moodle since this proposal. Ask the Course Assistant again."
UNVERIFIED = "Moodle did not keep the new dates for this student."

_PEOPLE = """html => [...new DOMParser().parseFromString(html, 'text/html').querySelectorAll('select[name=userid] option')]
    .filter(option => option.value).map(option => [option.value, option.textContent.trim()])"""
#: `[user, override, text]` for each student with values of their own. "Duplicate" is the edit page too, with an action.
_ROWS = """html => [...new DOMParser().parseFromString(html, 'text/html').querySelectorAll('table tbody tr')].flatMap(row => {
    const links = [...row.querySelectorAll('a[href]')].map(link => new URL(link.getAttribute('href'), 'https://moodle.invalid'));
    const user = links.find(url => url.pathname.endsWith('/user/view.php'));
    const edit = links.find(url => url.pathname.endsWith('/overrideedit.php') && !url.searchParams.has('action'));
    return user && edit ? [[user.searchParams.get('id'), edit.searchParams.get('id'),
        [...row.cells].map(cell => cell.textContent.trim().replace(/[*]$/, '')).join(', ')]] : [];
})"""


def values(form: dict, module: str) -> dict:
    data = form["data"]
    out = {key: form_date(data, name) for key, name in DATES[module].items()}
    if module == "quiz":
        limited = data.get("timelimit[enabled]") == "1"
        seconds = float(data.get("timelimit[number]") or 0) * int(data.get("timelimit[timeunit]") or 60) if limited else 0
        out |= {"limit": round(seconds / 60, 2) or None, "attempts": int(data.get("attempts") or 0)}
    return out


def _form(site, module: str, cmid: str, override: str | None):
    path = f"/mod/{module}/overrideedit.php"
    query, expected = (f"id={override}", {"id": override}) if override else (
        f"action=adduser&cmid={cmid}", {"action": "adduser", "cmid": cmid})
    response = site.request(f"{path}?{query}")
    return path, site.form(path, expected, response=response, controls=("userid",)), response.text()


def _overridden(site, module: str, cmid: str) -> dict:
    """`{user: (override, text of the row)}`."""
    html = site.request(f"/mod/{module}/overrides.php?cmid={cmid}&mode=user").text()
    return {user: (override, text) for user, override, text in site.page.evaluate(_ROWS, html)}


def read(site, module: str, cmid: str, find) -> dict:
    """`{"group": values, "students": {key: {"user", "override", "values"} | None}}`.

    `find` gets `{user: text}`, everyone Moodle names here, and returns `{key: user | None}`.
    """
    had = _overridden(site, module, cmid)
    _, form, html = _form(site, module, cmid, None)
    named = {**{user: text for user, (_, text) in had.items()}, **dict(site.page.evaluate(_PEOPLE, html))}
    group, students = values(form, module), {}
    for key, user in find(named).items():
        override = had[user][0] if user in had else None
        students[key] = user and {"user": user, "override": override,
                                  "values": values(_form(site, module, cmid, override)[1], module) if override else group}
    return {"group": group, "students": students}


def _fields(form: dict, module: str, before: dict, after: dict) -> dict:
    fields = {}
    for key, value in after.items():
        if value == before[key]:
            continue
        if key == "attempts":
            fields["attempts"] = str(value)
        elif key == "limit":
            fields |= {"timelimit[enabled]": "1", "timelimit[number]": f"{value:g}", "timelimit[timeunit]": "60"}
        else:
            fields |= date_fields(form, DATES[module][key], value)
    return fields


def write(site, module: str, cmid: str, user: str, *, before: dict, after: dict | None) -> None:
    """Give the student `after`, or, with None, take their own values away. Raises when Moodle doesn't confirm it."""
    override = _overridden(site, module, cmid).get(user, (None,))[0]
    path, form, _ = _form(site, module, cmid, override)
    require(values(form, module) == before and (override or after), CHANGED)
    if after is None:
        path = f"/mod/{module}/overridedelete.php"
        page = site.request(f"{path}?id={override}")
        site.submit(path, site.form(path, {"id": override, "confirm": "1"}, response=page), {}, None)
        require(user not in _overridden(site, module, cmid), UNVERIFIED)
        return
    if override:
        require(form["data"].get("userid") == user, CHANGED)
    site.submit(path, form, {**({} if override else {"userid": user}), **_fields(form, module, before, after)}, "submitbutton")
    saved = _overridden(site, module, cmid).get(user, (None,))[0]
    require(saved and values(_form(site, module, cmid, saved)[1], module) == after, UNVERIFIED)
