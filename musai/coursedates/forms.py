"""An activity's settings form, in the two ways the date writer uses it.

`Sheet` reads the page Moodle sends and posts the form back, without a browser loading it: about 2 s per activity
instead of 12 (December 23, 2026). `Screen` opens it in the browser and clicks, as before; it stays for dry runs, for the
Campus Virtual portal, and for any form `Sheet` does not recognize. Both fail closed: a form that is not exactly the one
asked for is never written.
"""
from __future__ import annotations

import re
from urllib.parse import urlencode, urljoin, urlsplit

PARTS = ("day", "month", "year", "hour", "minute")
SAVE = "submitbutton2"
PATH = "/course/modedit.php"

#: The one settings form in the page, as a browser would send it. The parsed page never runs its scripts.
_FORM = """({html, cmid}) => {
    const doc = new DOMParser().parseFromString(html, 'text/html');
    const forms = [...doc.forms].filter(form => form.elements.namedItem('update')?.value === cmid
        && form.elements.namedItem('modulename') && form.elements.namedItem('sesskey'));
    if (forms.length !== 1) return null;
    const form = forms[0], button = form.elements.namedItem('%s');
    return {
        action: form.getAttribute('action'), method: form.method, save: button ? button.value : null,
        values: [...new FormData(form)].filter(([, value]) => typeof value === 'string'),
        files: [...form.elements].some(e => e.type === 'file'),
        options: Object.fromEntries([...form.elements].filter(e => e.name && e.options)
            .map(e => [e.name, [...e.options].filter(o => !o.disabled).map(o => o.value)])),
        names: [...new Set([...form.elements].filter(e => e.name && !e.disabled).map(e => e.name))],
    };
}""" % SAVE
_ERRORS = """html => [...new Set([...new DOMParser().parseFromString(html, 'text/html')
    .querySelectorAll('.error, .invalid-feedback, [id^="id_error_"], .alert-danger')]
    .map(node => node.textContent.trim()).filter(Boolean))].slice(0, 4)"""


class Sheet:
    """`page` is signed in to the course; it only lends its session and its HTML parser."""

    def __init__(self, page, host: str):
        self.page, self.origin, self.form = page, f"https://{host}", None

    def open(self, cmid) -> bool:
        """False when Moodle did not send one form this class can post: the browser takes that activity."""
        self.form = None
        response = self.page.request.get(f"{self.origin}{PATH}?update={cmid}", max_redirects=0, timeout=30000)
        if response.status != 200:
            return False
        form = self.page.evaluate(_FORM, {"html": response.text(), "cmid": str(cmid)})
        if (not form or form["files"] or form["save"] is None or (form["method"] or "").lower() != "post"
                or urljoin(self.origin + PATH, form["action"] or "") != self.origin + PATH):
            return False
        self.form = form
        return True

    @property
    def _values(self) -> dict:
        return dict(self.form["values"])

    def identity(self) -> dict:
        return {**{key: self._values.get(key) for key in ("update", "course", "modulename")}, "has_save": True,
                "title": self._values.get("name")}

    def read(self, field: str) -> dict | None:
        """The same shape as the browser's reader (`apply._READ_FIELD_JS`)."""
        values, names, options = self._values, self.form["names"], self.form["options"]
        if f"{field}[day]" not in names:
            return None
        toggle = f"{field}[enabled]" in names
        menu = {part: [int(value) for value in options.get(f"{field}[{part}]") or [] if value.isdecimal()] for part in PARTS}
        number = {part: int(values[f"{field}[{part}]"]) if str(values.get(f"{field}[{part}]") or "").isdecimal() else None
                  for part in PARTS}
        return {"enabled": values.get(f"{field}[enabled]") == "1" if toggle else True, "has_toggle": toggle, **number,
                "opts": {"hour": menu["hour"], "minute": menu["minute"]}}

    def write(self, field: str, enable: bool, parts: dict) -> dict:
        """The same outcomes as `apply._WRITE_FIELD_JS`: a value the form does not offer goes to the one below it."""
        names, options = self.form["names"], self.form["options"]
        if f"{field}[day]" not in names:
            return {"status": "missing"}
        switch = f"{field}[enabled]"
        if switch not in names and not enable:
            return {"status": "no-toggle"}
        changes, applied = {}, {}
        for part in PARTS if enable else ():
            offered = {int(value): value for value in options.get(f"{field}[{part}]") or [] if value.isdecimal()}
            lower = [value for value in offered if value <= parts[part]]
            if parts[part] not in offered and not lower:
                return {"status": f"rejected:{part}", "options": sorted(offered)[:12]}
            applied[part] = parts[part] if parts[part] in offered else max(lower)
            changes[f"{field}[{part}]"] = offered[applied[part]]
        if switch in names:
            # An unticked box is not sent at all; a hidden "0" before it, if this form has one, stays.
            values = [(key, value) for key, value in self.form["values"] if (key, value) != (switch, "1")]
            self.form["values"] = values + ([(switch, "1")] if enable else [])
        self.form["values"] = [(key, changes.pop(key, value)) for key, value in self.form["values"]] + list(changes.items())
        return {"status": "set", "applied": applied} if enable else {"status": "disabled"}

    def save(self) -> list[str] | None:
        """Post it with "Save and return to course". None when Moodle took it, else what Moodle said."""
        pairs = [*self.form["values"], (SAVE, self.form["save"])]
        # A browser sends every line break of a text as CRLF; Moodle compares and stores texts as they arrive.
        body = urlencode([(key, re.sub(r"\r\n|\r|\n", "\r\n", value)) for key, value in pairs])
        response = self.page.request.post(self.origin + PATH, data=body, max_redirects=0, timeout=60000,
                                          headers={"Content-Type": "application/x-www-form-urlencoded"})
        if response.status in (302, 303):
            goes = urlsplit(urljoin(self.origin + PATH, response.headers.get("location") or ""))
            if f"{goes.scheme}://{goes.netloc}" == self.origin and goes.path in ("/course/view.php", "/course/section.php"):
                return None
            raise RuntimeError("Moodle did not confirm the requested save.")
        if response.status != 200:
            raise RuntimeError("Moodle did not confirm the requested save.")
        return self.page.evaluate(_ERRORS, response.text())


class Screen:
    """The form opened in the browser, as a professor sees it."""

    def __init__(self, page, host: str):
        self.page, self.host = page, host

    def open(self, cmid) -> bool:
        from musai.coursedates.apply import EXPAND_SCOPE

        self.page.goto(f"https://{self.host}{PATH}?update={cmid}", wait_until="domcontentloaded", timeout=60000)
        self.page.wait_for_load_state("networkidle", timeout=25000)
        # Moodle ships the time section collapsed; the fields must exist in the DOM.
        self.page.evaluate("""(scope) => document.querySelectorAll(scope + ' [aria-expanded=false]')
            .forEach(e => { try { e.click(); } catch (x) {} })""", EXPAND_SCOPE)
        self.page.wait_for_timeout(400)
        return True

    def look(self, cmid) -> bool:
        """Open it only to read. What Moodle kept is in the page it sends, collapsed sections included; only writing
        needs the form's scripts, and waiting for them cost about 4 s per activity."""
        self.page.goto(f"https://{self.host}{PATH}?update={cmid}", wait_until="domcontentloaded", timeout=60000)
        return True

    def identity(self) -> dict:
        from musai.coursedates.apply import _FORM_IDENTITY_JS

        return self.page.evaluate(_FORM_IDENTITY_JS)

    def read(self, field: str) -> dict | None:
        from musai.coursedates.apply import _READ_FIELD_JS

        return self.page.evaluate(_READ_FIELD_JS, field)

    def write(self, field: str, enable: bool, parts: dict) -> dict:
        from musai.coursedates.apply import _WRITE_FIELD_JS

        return self.page.evaluate(_WRITE_FIELD_JS, {"field": field, "enable": enable, "parts": parts})

    def save(self) -> list[str] | None:
        from musai.coursedates.apply import _SAVE_REFUSED_JS, _save

        _save(self.page)
        return self.page.evaluate(_SAVE_REFUSED_JS)
