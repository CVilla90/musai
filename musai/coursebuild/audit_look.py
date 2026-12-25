"""Look at a whole course for the audit: its settings, and its pages as a phone shows them. Only reads.

Nothing here answers, saves, sends or turns editing on. Moodle handles one page of a session at a time, so the look has a
limit of pages and of time, and what was left out is said (`Look.left_out`), never hidden.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html import unescape
import ipaddress
import re
from time import monotonic
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

#: Pages worth opening: the others download a file, leave Moodle or start something.
PAGES = ("page", "assign", "forum", "quiz", "book", "choice", "feedback", "lesson", "glossary", "data", "wiki")
FORMS = ("quiz", "assign")
MOST_FORMS, MOST_PAGES, MOST_LINKS = 90, 100, 150
SECONDS = 210  # for the whole look; the chat says how it goes
PHONE = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 1, "is_mobile": True, "has_touch": True}

#: The settings the rules read, from the forms Moodle sends. The parsed page never runs its scripts.
_SETTINGS = r"""async ids => {
  const wanted = /^(name|modulename|course|attempts|gradecat|availabilityconditionsjson|visible|grade\[modgrade_(type|point)\]|advancedgradingmethod_submissions|(rightanswer|specificfeedback|generalfeedback)(immediately|open|closed)|(timeopen|timeclose|timelimit|allowsubmissionsfromdate|duedate|cutoffdate)\[(enabled|number|timeunit|day|month|year|hour|minute)\])$/;
  const out = {};
  await Promise.all(ids.map(async id => {
    try {
      const answer = await fetch(`/course/modedit.php?update=${id}`, {redirect: 'error', signal: AbortSignal.timeout(30000)});
      if (!answer.ok) return;
      const doc = new DOMParser().parseFromString(await answer.text(), 'text/html');
      const form = [...doc.forms].find(f => f.elements.namedItem('update')?.value === id && f.elements.namedItem('modulename'));
      if (!form) return;
      const values = {};
      for (const e of form.elements) {
        if (!wanted.test(e.name || '')) continue;
        if (e.type === 'checkbox') values[e.name] = e.checked ? e.value : values[e.name] ?? '0';  // off is said, not left out
        else if (e.type === 'radio') { if (e.checked) values[e.name] = e.value; }
        else values[e.name] = e.value;
      }
      const text = [...form.elements].filter(e => /^(introeditor|activityeditor)\[text\]$/.test(e.name || '')).map(e => e.value).join(' ');
      const body = new DOMParser().parseFromString(text, 'text/html').body;
      values.words = body.textContent.trim().split(/\s+/).filter(Boolean).length;
      values.criteria = /criteri|r[uú]bric|punt(o|aje|uaci)|\bpoints?\b|calific|eval[uú]a|grad(e|ing)\b|ponderaci|\d\s*%/i.test(body.textContent);
      values.has_media = !!body.querySelector('img,video,audio,iframe');
      out[id] = values;
    } catch (e) {}
  }));
  return out;
}"""

#: What a page is like on this screen. Hidden and screen-reader text is left out.
_MEASURE = r"""() => {
  const main = document.querySelector('[role=main]') || document.body, W = document.documentElement.clientWidth;  // innerWidth grows when a phone zooms out to fit a wide page
  const seen = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e); return r.width > 1 && r.height > 1 && s.visibility !== 'hidden' && s.opacity !== '0' && !e.closest('.sr-only,.visually-hidden,.accesshide') };
  const rgb = c => (c.match(/[\d.]+/g) || [0, 0, 0, 0]).map(Number);
  const lum = c => { const f = c.slice(0, 3).map(v => (v /= 255) <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4); return .2126 * f[0] + .7152 * f[1] + .0722 * f[2] };
  const back = e => { for (; e; e = e.parentElement) { const s = getComputedStyle(e); if (s.backgroundImage !== 'none') return null; const b = rgb(s.backgroundColor); if (b.length < 4 || b[3] > .95) return b; if (b[3] > .05) return null } return [255, 255, 255] };
  const clip = t => t.trim().replace(/\s+/g, ' ').slice(0, 60);
  const small = new Set(), pale = new Set(), own = '.no-overflow, .summary, .summarytext, .course-description-item, .activity-description, .contentwithoutlink, .generalbox, .book_content';
  const walk = document.createTreeWalker(main, NodeFilter.SHOW_TEXT);
  while (walk.nextNode()) {
    const t = clip(walk.currentNode.textContent), e = walk.currentNode.parentElement;
    if (t.length < 3 || !e || /^(SCRIPT|STYLE|NOSCRIPT|OPTION)$/.test(e.tagName) || !e.closest(own) || !seen(e)) continue;  // the course's own text, not the theme's
    const s = getComputedStyle(e), px = parseFloat(s.fontSize), b = back(e);
    if (px < 12) small.add(t);
    const ink = rgb(s.color);
    if (b && (ink.length < 4 || ink[3] > .95)) { const x = lum(ink), y = lum(b); if ((Math.max(x, y) + .05) / (Math.min(x, y) + .05) < (px >= 24 || (px >= 18.6 && +s.fontWeight >= 700) ? 2.5 : 3.5)) pale.add(t) }
  }
  const images = [...main.querySelectorAll('img')].filter(i => !i.closest('.activityiconcontainer') && !/\bicon\b|userpicture/.test(i.className));
  return {
    login: !!document.querySelector('form#login, input[name=logintoken]'),
    sideways: document.documentElement.scrollWidth - W,
    above: (() => { const c = document.querySelector('.course-content .section-item, .course-content li.section, .tab-content .content, .onetopic .content'); return c ? Math.round(c.getBoundingClientRect().top + scrollY) : 0 })(),
    small: [...small].slice(0, 4), pale: [...pale].slice(0, 4),
    broken: images.filter(i => i.complete && !i.naturalWidth && i.loading !== 'lazy' && i.src).map(i => i.src),
    silent: images.filter(i => seen(i) && !i.hasAttribute('alt')).length,
    links: [...new Set([...main.querySelectorAll('a[href]')].map(a => a.href))].filter(u => /^https?:/.test(u)),
    media: [...new Set([...main.querySelectorAll('iframe[src], audio[src], video[src], source[src]')].map(e => e.src))].filter(u => /^https?:/.test(u)),
    leftover: [...new Set((main.innerText.match(/@@PLUGINFILE@@|\{mlang[^}]*\}|\{GENERICO[^}]*\}|lorem ipsum/gi) || []))].slice(0, 3),
  };
}"""


@dataclass
class Look:
    """What was read. `forms`: settings by activity id. `pages`: `{"name", "where", ...measures}`."""

    course_id: str = ""
    origin: str = ""
    sections: list = field(default_factory=list)
    activities: list = field(default_factory=list)
    forms: dict = field(default_factory=dict)
    pages: list = field(default_factory=list)
    dead: list = field(default_factory=list)     # {"where", "url", "why": "missing" | "video"}
    welcome: bool = False
    format: str = ""
    starts: datetime | None = None
    ends: datetime | None = None
    left_out: dict = field(default_factory=dict)  # {"forms" | "pages" | "links": how many}
    seconds: float = 0


def moment(values: dict, name: str) -> datetime | None:
    """A date of a settings form; None when it is off or absent."""
    try:
        if f"{name}[enabled]" in values and values[f"{name}[enabled]"] != "1":
            return None
        return datetime(*(int(values[f"{name}[{part}]"]) for part in ("year", "month", "day", "hour", "minute")))
    except (KeyError, ValueError):
        return None


def look(site, *, on_step=lambda message: None, clock=monotonic) -> Look:
    """`site` is a `content_moodle.ContentMoodle`: signed in, in this course."""
    began, out = clock(), Look(course_id=str(site.course_id), origin=site.origin)
    left = lambda: SECONDS - (clock() - began)
    state, form = site.state(), site.course_form()["data"]
    out.format = form.get("format") or ""
    out.starts = moment(form, "startdate")
    if out.starts and abs(out.starts - datetime.now()) < timedelta(hours=26):
        out.starts = None  # a course without a first day: Moodle's form then shows this very moment, in its own time zone
    out.ends = moment(form, "enddate") if form.get("enddate[enabled]") == "1" else None
    parts = [s for s in state["section"] if not s.get("component")]
    out.welcome = any(int(s["number"]) == 0 and s.get("hassummary") for s in parts)
    names = {str(s["id"]): _clean(s.get("rawtitle") or s["title"]) for s in parts}
    shown = {str(s["id"]): bool(s["visible"]) for s in parts}
    out.sections = [{"id": str(s["id"]), "number": int(s["number"]), "name": names[str(s["id"])], "visible": bool(s["visible"]),
                     "count": len(s["cmlist"]), "text": bool(s.get("hassummary"))} for s in parts]
    out.activities = [{"id": str(cm["id"]), "name": _clean(cm["name"]), "module": cm["module"], "tab": names[str(cm["sectionid"])],
                       "visible": bool(cm.get("visible")) and shown[str(cm["sectionid"])], "locked": bool(cm.get("hascmrestrictions"))}
                      for cm in state["cm"] if str(cm["sectionid"]) in names]
    asked = [a["id"] for a in out.activities if a["module"] in FORMS and a["visible"]]
    for at in range(0, min(len(asked), MOST_FORMS), 8):
        if left() < SECONDS * .55:
            break
        on_step("Reading the settings of the activities…")
        out.forms.update(site.page.evaluate(_SETTINGS, asked[at:min(at + 8, MOST_FORMS)]))
    if len(out.forms) < len(asked):
        out.left_out["forms"] = len(asked) - len(out.forms)
    _pages(site, out, on_step, left)
    _links(site, out, on_step, left)
    out.seconds = round(clock() - began, 1)
    return out


def _clean(text) -> str:
    return " ".join(unescape(str(text or "")).split())


def _addresses(site, out: Look) -> list[tuple[str, str, str]]:
    """`(name, tab, url)`: every tab students see, then one activity of each tab at a time, so that no tab is left without a look."""
    course = f"{site.origin}/course/view.php?"
    single = out.format in ("onetopic", "tiles")
    tabs = [(s["name"], s["name"], course + urlencode({"id": site.course_id, "section": s["number"]}))
            for s in out.sections if s["visible"] and (s["number"] or s["text"] or s["count"])] if single else [
            ("", "", course + urlencode({"id": site.course_id}))]
    by_tab: dict = {}
    for a in out.activities:
        if a["visible"] and a["module"] in PAGES:
            by_tab.setdefault(a["tab"], []).append((a["name"], a["tab"], f"{site.origin}/mod/{a['module']}/view.php?id={a['id']}"))
    turns = [queue[i] for i in range(max(map(len, by_tab.values()), default=0)) for queue in by_tab.values() if i < len(queue)]
    return tabs + turns


def _pages(site, out: Look, on_step, left) -> None:
    from playwright.sync_api import Error

    addresses = _addresses(site, out)
    todo = addresses[:max(MOST_PAGES, sum(1 for a in addresses if "/course/view.php" in a[2]))]
    context = site.page.context.browser.new_context(**PHONE, storage_state=site.page.context.storage_state())
    try:
        tabs = [context.new_page() for _ in range(min(3, len(todo)))]
        for at in range(0, len(todo), len(tabs) or 1):
            if left() < 30:
                break
            if at % 12 == 0:
                on_step(f"Looking at the course on a phone's screen: {at} of {len(todo)} pages…")
            group = list(zip(tabs, todo[at:at + len(tabs)]))
            for tab, (_name, _where, url) in group:  # all start at once; Moodle answers them in turn
                tab.evaluate("url => { setTimeout(() => location.assign(url), 0) }", url)
            for tab, (name, where, url) in group:
                try:
                    tab.wait_for_url(lambda now, url=url: now.split("#")[0] == url, wait_until="load", timeout=30000)
                    seen = tab.evaluate(_MEASURE)
                except Error:
                    continue
                if not seen.pop("login"):
                    out.pages.append({"name": name, "where": where, "url": url, **seen})
    finally:
        context.close()
    if len(out.pages) < len(addresses):
        out.left_out["pages"] = len(addresses) - len(out.pages)


def _public(host: str) -> bool:
    """A site on the internet, never the professor's own computer or network."""
    if not host or "." not in host or host.endswith((".local", ".internal", ".lan")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return True


_VIDEO = re.compile(r"(?:youtube(?:-nocookie)?\.com/(?:watch\?(?:.*&)?v=|embed/|shorts/|live/)|youtu\.be/)([\w-]{11})")


def _links(site, out: Look, on_step, left) -> None:
    """Links and videos that no longer open. A site that refuses a program is not called broken: only "not found" is."""
    from playwright.sync_api import Error

    targets: dict = {}
    for page in out.pages:
        for url in [*page["links"], *page["media"]]:
            parts = urlsplit(url)
            if parts.netloc == urlsplit(site.origin).netloc:
                if "/pluginfile.php/" not in parts.path:
                    continue  # Moodle's own pages; links to activities are checked against the course (`audit_rules`)
            elif not _public(parts.hostname or ""):
                continue
            targets.setdefault(url.split("#")[0], page["name"] or page["where"])
    inside = {url for url in targets if url.startswith(site.origin)}
    todo = [*(u for u in targets if u not in inside), *inside]
    if len(todo) > MOST_LINKS:
        out.left_out["links"] = len(todo) - MOST_LINKS
        todo = todo[:MOST_LINKS]
    outside = site.page.context.browser.new_context()  # nobody's session goes to another site
    try:
        for at, url in enumerate(todo):
            if left() < 8:
                out.left_out["links"] = out.left_out.get("links", 0) + len(todo) - at
                break
            if at % 10 == 0:
                on_step("Checking the links and videos…")
            video = _VIDEO.search(url)
            try:
                if video:
                    watch = f"https://www.youtube.com/watch?v={video[1]}"
                    status = outside.request.get("https://www.youtube.com/oembed?" + urlencode({"url": watch, "format": "json"}), timeout=6000).status
                    why = "video" if status in (400, 401, 403, 404) else None
                else:
                    asker = site.page.request if url in inside else outside.request
                    status = asker.fetch(url, method="HEAD", timeout=6000).status
                    if status in (404, 410):  # some sites only answer a full request
                        status = asker.get(url, timeout=6000, headers={"Range": "bytes=0-0"}).status
                    why = "missing" if status in (404, 410) else None
            except Error as exc:
                why = "missing" if re.search("ENOTFOUND|NAME_NOT_RESOLVED", str(exc)) else None
            if why:
                out.dead.append({"where": targets[url], "url": url, "why": why})
    finally:
        outside.close()


def linked_activity(url: str, origin: str) -> str | None:
    """The activity id a link inside the course points to."""
    parts = urlsplit(urljoin(origin, url))
    if parts.netloc != urlsplit(origin).netloc or not re.fullmatch(r"/mod/\w+/view\.php", parts.path):
        return None
    return (parse_qs(parts.query).get("id") or [None])[0]


def linked_tab(url: str, origin: str, course_id) -> int | None:
    """The number of the tab a link inside this course points to."""
    parts, query = urlsplit(urljoin(origin, url)), parse_qs(urlsplit(url).query)
    number = (query.get("section") or [""])[0]
    if parts.netloc != urlsplit(origin).netloc or parts.path != "/course/view.php" or query.get("id") != [str(course_id)]:
        return None
    return int(number) if number.isdecimal() else None
