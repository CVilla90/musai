"""Native Moodle resource authoring for the Capacitación English I pilot."""

import hashlib
import json
import re
from html import escape, unescape
from urllib.parse import parse_qs, urljoin, urlsplit

from musai.coursebuild.content_agent import INTRO_TITLE, PILOT_COURSE, clean
from musai.coursebuild.content_moodle import COURSE_FORM, MODULE_FORM, _KEEP_COURSE_FIELDS, date_fields, require

BOOK_FORM = "/mod/book/edit.php"
RESOURCE_TYPES = {"label": "label", "forum": "forum", "book": "book", "assignment": "assign", "choice": "choice",
                  "page": "page"}

_MARKUP = """html => {
    const doc = new DOMParser().parseFromString(html, 'text/html');
    return {images: [...doc.querySelectorAll('img')].map(img => ({src: img.getAttribute('src'), alt: img.alt})),
        styled: doc.querySelectorAll('[style]').length,
        colors: [...doc.querySelectorAll('[style]')]
            .map(node => [node.style.backgroundColor, node.style.color, node.style.borderLeftColor,
                          node.style.backgroundImage])
            .filter(colors => colors.some(Boolean)),
        parts: [...doc.querySelectorAll('h2,h3,p,li')].map(node => node.textContent.trim()).filter(Boolean)};
}"""

_TAB_LINKS = """html => [...new DOMParser().parseFromString(html, 'text/html')
    .querySelectorAll('.format_onetopic-tabs a[href]')].map(node => node.getAttribute('href'))"""

_BOOK_CHAPTERS = """html => [...new DOMParser().parseFromString(html, 'text/html')
    .querySelectorAll('.book_toc strong, .book_toc a[href*="view.php"][href*="chapterid="]')]
    .map(node => ({title: node.textContent.trim(), href: node.getAttribute('href')}))"""


_BOLD = re.compile(r"\*\*(.+?)\*\*")
_STEP = re.compile(r"\d{1,2}[.)] ")


def _inline(line):
    # Escape first: the model's text never becomes markup, only the ** pairs do.
    return _BOLD.sub(r"<strong>\1</strong>", escape(line))


def plain_paragraphs(text):
    """Plain text to Moodle-safe HTML, with four light marks and nothing else.

    A blank line separates blocks. A block of "- " lines is a bullet list, a block of "1. "
    lines is a numbered list, a one-line "## " block is a subheading, and **word** is bold.
    Everything else is escaped text, so the model cannot write tags, scripts or classes.
    """
    blocks = []
    for block in re.split(r"\n\s*\n", text):
        lines = [line.strip() for line in block.strip().splitlines() if line.strip()]
        if not lines:
            continue
        if all(line.startswith("- ") for line in lines):
            blocks.append("<ul>" + "".join(f"<li>{_inline(line[2:])}</li>" for line in lines) + "</ul>")
        elif all(_STEP.match(line) for line in lines):
            blocks.append("<ol>" + "".join(f"<li>{_inline(_STEP.sub('', line, 1))}</li>" for line in lines) + "</ol>")
        elif len(lines) == 1 and lines[0].startswith("## "):
            blocks.append(f"<h3>{_inline(lines[0][3:])}</h3>")
        else:
            blocks.append(f"<p>{'<br>'.join(_inline(line) for line in lines)}</p>")
    return "".join(blocks)


def _luminance(color):
    rgb = [int(color[index:index + 2], 16) / 255 for index in (1, 3, 5)]
    linear = [value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4 for value in rgb]
    return sum(channel * weight for channel, weight in zip(linear, (.2126, .7152, .0722)))


def contrasting_text(background):
    return "#000000" if _luminance(background) >= .179 else "#ffffff"


def contrast(first, second):
    lighter, darker = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (lighter + .05) / (darker + .05)


def readable_on(colors, preferred=None):
    """A text color with 4.5:1 contrast on every one of `colors` (preferred first), or None."""
    for candidate in ([preferred] if preferred else []) + ["#000000", "#ffffff"]:
        if all(contrast(candidate, color) >= 4.5 for color in colors):
            return candidate
    return None


def _fill(colors, *, shorthand=False):
    """Inline CSS for a solid color, or a gradient through several (the first stays as a fallback color).

    Labels have always written a solid color as the `background:` shorthand; that form is kept.
    """
    if len(colors) > 1:
        return f"background-color:{colors[0]};background-image:linear-gradient(135deg,{','.join(colors)});"
    if not colors:
        return ""
    return f"background:{colors[0]};" if shorthand else f"background-color:{colors[0]};"


def picture_alt(action):
    return action.image_alt or action.name or "Picture"


def _picture(picture, style):
    """The professor's picture as one <img>. picture: {"url", "alt", "width", "height"}."""
    if not picture:
        return ""
    return (f'<img src="{escape(picture["url"], quote=True)}" alt="{escape(picture["alt"], quote=True)}" '
            f'width="{int(picture["width"])}" height="{int(picture["height"])}" style="{style}">')


def render_description(action, picture=None):
    body = plain_paragraphs(action.description)
    if action.criteria:
        criteria = "".join(f"<li><strong>{item.points} points</strong> — {escape(item.criterion)}</li>"
                           for item in action.criteria)
        total = sum(item.points for item in action.criteria)
        body += f"<h3>Grading criteria · {total} points</h3><ul>{criteria}</ul>"
    palette = action.description_style
    text_color = palette.get("text")
    if not text_color and "background" in palette:
        text_color = contrasting_text(palette["background"])
    if text_color:
        body = re.sub(r"<(p|h3|li|strong)>", rf'<\1 style="color:{text_color}">', body)
    gradient = list(getattr(action, "description_gradient", None) or [])
    if action.kind != "label":
        if picture:
            body = ('<div style="margin:0 0 1rem;">' + _picture(
                picture, "display:block;max-width:100%;height:auto;border-radius:.75rem;") + "</div>" + body)
        layout = action.description_layout
        if not palette and not layout and not gradient:
            return body
        stops = ([palette["background"]] if "background" in palette else []) + gradient
        if gradient:
            ink = readable_on(stops, text_color)
            body = _recolor(body, ink or "#1F2937")
            if not ink:
                # Text that no color reads well on every stop sits on a light panel inside the gradient.
                body = f'<div style="padding:1rem;border-radius:.6rem;background-color:#FFFFFF;">{body}</div>'
        background = _fill(stops)
        accent = palette.get("accent")
        if layout == "banner":
            strip = accent or "#1D4ED8"
            return (f'<div style="border:1px solid {strip};border-radius:.75rem;overflow:hidden;">'
                    f'<h3 style="margin:0;padding:.7rem 1rem;background-color:{strip};color:{contrasting_text(strip)};">'
                    f'{escape(action.name)}</h3><div style="padding:1rem;{background}">{body}</div></div>')
        if layout == "callout":
            edge = accent or "#B45309"
            return (f'<div style="padding:.9rem 1.1rem;border-radius:.6rem;{background or "background-color:#FFF8EB;"}'
                    f'border-left:6px solid {edge};">{body}</div>')
        border = f'border-left:4px solid {accent};' if accent else ""
        return f'<div style="padding:1rem;{background}{border}">{body}</div>'
    return _label(action, body, picture, palette, text_color, gradient)


def _recolor(body, ink):
    """Set one text color on every paragraph, subheading, list item and bold run."""
    body = re.sub(r'<(p|h3|li|strong) style="color:[^"]*">', r"<\1>", body)
    return re.sub(r"<(p|h3|li|strong)>", rf'<\1 style="color:{ink}">', body)


def _label(action, body, picture, palette, text_color, gradient):
    """A label is the whole design on the tab: a card (the default), a compact callout, or a banner.

    With gradient colors the panel runs through them. When no text color reads at 4.5:1 on every
    stop, the words sit on a white panel inside the gradient, so "very colorful" stays legible.
    """
    layout = action.description_layout or "card"
    accent = palette.get("accent")
    stops = [palette.get("background", "#edf6f2")] + gradient
    ink = text_color or "#19372e"
    panel = ""
    if gradient:
        on_gradient = readable_on(stops, text_color)
        if on_gradient:
            ink = on_gradient
        else:
            ink = text_color if text_color and contrast(text_color, "#ffffff") >= 4.5 else "#1F2937"
            panel = "background-color:#FFFFFF;border-radius:.75rem;padding:clamp(.8rem,2.5vw,1.25rem);"
    body = _recolor(body, ink)
    title = escape(action.name)
    if layout == "banner":
        strip_stops = [accent or stops[0]] + gradient
        strip_ink = readable_on(strip_stops) or ("#000000" if contrast("#000000", strip_stops[0]) >= contrast("#ffffff", strip_stops[0]) else "#ffffff")
        if not readable_on(strip_stops):
            strip_stops = strip_stops[:1]  # a title no color reads on every stop gets the solid strip
        photo = _picture(picture, "width:min(12rem,100%);height:auto;border-radius:.75rem;flex:none;")
        return (
            f'<section style="border:1px solid {accent or "#b8d2c8"};border-radius:1rem;overflow:hidden;max-width:64rem;">'
            f'<h2 style="margin:0;padding:.8rem 1.2rem;font-size:1.5rem;{_fill(strip_stops, shorthand=True)}color:{strip_ink};">{title}</h2>'
            f'<div style="padding:clamp(1rem,3vw,1.5rem);{_fill(stops, shorthand=True)}">'
            f'<div style="display:flex;flex-wrap:wrap;gap:1.2rem;align-items:flex-start;{panel}">{photo}'
            f'<div style="flex:1 1 17rem;min-width:0;color:{ink};line-height:1.55;overflow-wrap:anywhere;">{body}</div>'
            '</div></div></section>'
        )
    if layout == "callout":
        edge = accent or "#B45309"
        callout_stops = stops if (gradient or "background" in palette) else ["#FFF8EB"]
        if not (gradient or text_color or "background" in palette):
            ink = "#3D2A05"
            body = _recolor(body, ink)
        photo = _picture(picture, "width:min(7rem,100%);height:auto;border-radius:.6rem;flex:none;")
        return (
            f'<section style="padding:.9rem 1.1rem;border-radius:.6rem;border-left:6px solid {edge};'
            f'{_fill(callout_stops, shorthand=True)}max-width:64rem;">'
            f'<div style="display:flex;flex-wrap:wrap;gap:.9rem;align-items:flex-start;{panel}">{photo}'
            f'<div style="flex:1 1 14rem;min-width:0;color:{ink};overflow-wrap:anywhere;">'
            f'<h3 style="margin:0 0 .4rem;font-size:1.15rem;color:{ink};">{title}</h3>'
            f'<div style="color:{ink};line-height:1.5;">{body}</div></div></div></section>'
        )
    photo = _picture(picture, "width:min(14rem,100%);height:auto;border-radius:1rem;flex:none;")
    border = f"border-left:4px solid {accent};" if accent else ""
    return (
        f'<section style="padding:clamp(1rem,3vw,2rem);border:1px solid {accent or "#b8d2c8"};border-radius:1rem;'
        f'{border}{_fill(stops, shorthand=True)}color:{ink};max-width:64rem;">'
        f'<div style="display:flex;flex-wrap:wrap;gap:1.2rem;align-items:flex-start;{panel}">' + photo + (
            f'<div style="flex:1 1 17rem;min-width:0;color:{ink};overflow-wrap:anywhere;">'
            f'<h2 style="margin:0 0 .75rem;font-size:1.75rem;color:{ink};">{title}</h2>'
            f'<div style="color:{ink};line-height:1.55;">{body}</div></div></div></section>'
        )
    )


def _authoring(site):
    return site.course_id == PILOT_COURSE or getattr(site, "authoring", False)


def introduction(site, section_id=None):
    require(_authoring(site), "Creating content is not available in this course.")
    state = site.state()
    candidates = [s for s in state["section"] if int(s["number"]) > 0 and
                  clean(unescape(s.get("rawtitle") or s["title"])).casefold() == INTRO_TITLE.casefold()]
    require(len(candidates) == 1 and (section_id is None or str(candidates[0]["id"]) == section_id),
            "Moodle did not return the approved Introduction tab.")
    return candidates[0], state


def move_first(site, section_id):
    section, state = introduction(site, section_id)
    form = site.course_form()
    require(form["data"].get("format") == "onetopic" and form["data"].get("hidetabsbar") == "0"
            and "1" in (form["controls"].get("coursedisplay") or []),
            "Moodle did not offer first-tab placement in this course format.")
    ordered = sorted(state["section"], key=lambda value: int(value["number"]))
    first = ordered[0]
    require(int(first["number"]) == 0 and len(ordered) >= 2, "Moodle did not return the course start section.")
    was = [str(s["id"]) for s in ordered]
    expected = [sid for sid in was if sid != section_id]
    expected.insert(1, section_id)
    if was != expected:
        site.ajax("core_courseformat_update_course", action="section_move_after", ids=[int(section_id)],
                  targetsectionid=int(first["id"]))
    if form["data"].get("coursedisplay") != "1":
        # Section zero is fixed in Onetopic. Keep its content above the numbered tabs.
        form = site.course_form()
        protected = {field: form["data"].get(field) for field in _KEEP_COURSE_FIELDS}
        site.submit(COURSE_FORM, form, {"coursedisplay": "1"}, "saveanddisplay")
        saved = site.course_form()["data"]
        require(saved.get("coursedisplay") == "1" and all(saved.get(f) == v for f, v in protected.items()),
                "Moodle could not verify the display setting for the course start section.")
    moved, current = introduction(site, section_id)
    actual = [str(s["id"]) for s in sorted(current["section"], key=lambda s: int(s["number"]))]
    require(actual == expected and int(moved["number"]) == 1 and moved["visible"] == section["visible"],
            "Moodle could not verify the new tab order.")
    response = site.request(f"/course/view.php?id={site.course_id}&section=1")
    links = site.page.evaluate(_TAB_LINKS, response.text())
    require(links and parse_qs(urlsplit(links[0]).query).get("section") == ["1"],
            "Moodle did not render Introduction as the first tab.")
    site.event("introduction_first_verified", section_id=section_id, start_above_tabs=True)
    return {"id": section_id, "name": INTRO_TITLE, "first": True}


def picture_picker(html, item_id, course_id, extension):
    decoder = json.JSONDecoder()
    for loc in re.finditer(r'\{"defaultlicense"', html):
        try:
            config, _ = decoder.raw_decode(html, loc.start())
        except ValueError:
            continue
        if (str(config.get("itemid")) == item_id and config.get("env") == "editor"
                and str(config.get("context", {}).get("instanceid")) == course_id
                and (extension in config.get("accepted_types", []) or "*" in config.get("accepted_types", []))):
            return config
    return None


def upload_picture(site, response, form, picture, blob):
    """Put the professor's picture in this form's editor draft area; returns its draft URL."""
    item_id = form["data"].get("introeditor[itemid]")
    filename = picture["name"]
    extension = "." + filename.rsplit(".", 1)[-1]
    config = picture_picker(response.text(), item_id, site.course_id, extension)
    require(config, "Moodle did not offer a picture upload for this item.")
    repos = [key for key, value in config["repositories"].items() if value["type"] == "upload"]
    require(len(repos) == 1, "Moodle did not offer its file upload repository.")
    require(len(blob) <= int(config["maxbytes"]) or int(config["maxbytes"]) <= 0,
            "The picture is larger than this Moodle site accepts. Attach a smaller one.")
    fields = {"action": "upload", "repo_id": repos[0], "ctx_id": str(config["context"]["id"]),
              "env": "editor", "sesskey": site.key, "client_id": config["client_id"], "itemid": item_id,
              "savepath": "/", "title": filename, "accepted_types[]": extension, "maxbytes": str(config["maxbytes"]),
              "areamaxbytes": str(config["areamaxbytes"]), "license": config["defaultlicense"],
              "author": "MUS+AI", "repo_upload_file": {"name": filename, "mimeType": picture["mime"], "buffer": blob}}
    upload = site.request("/repository/repository_ajax.php", method="POST", multipart=fields).json()
    url = upload.get("url", "")
    path = urlsplit(url).path
    require(not upload.get("error") and url.startswith(site.origin + "/draftfile.php/") and
            path.endswith(f"/{item_id}/{filename}"), "Moodle did not confirm the picture upload.")
    require(site.request(url).body() == blob, "The picture Moodle stored did not match the attached one.")
    site.event("resource_picture_uploaded", bytes=len(blob), sha256=hashlib.sha256(blob).hexdigest())
    return url


def resource_fields(form, action, html, *, syllabus_build=False):
    fields = {"introeditor[text]": html, "introeditor[format]": "1", "visible": "0"}
    if action.kind != "label":
        fields["name"] = action.name
    if "coursecontentnotification" in form["controls"]:
        fields["coursecontentnotification"] = "0"
    if "completion" in form["controls"]:
        fields["completion"] = "0"
    def initial_date(prefix, date):
        if date is not None:
            return date_fields(form, prefix, date)
        return {f"{prefix}[enabled]": "0"}

    if action.kind == "forum":
        # A forum with a rubric is graded as a whole out of 100; without one it is a plain
        # discussion (an ungraded forum is Unassigned in MUS+AI and never counts as zero).
        grading = ({"grade_forum[modgrade_type]": "point", "grade_forum[modgrade_point]": "100"}
                   if action.criteria else {"grade_forum[modgrade_type]": "none"})
        fields.update({"type": "general", "forcesubscribe": "3", "assessed": "0", **grading,
                       **initial_date("duedate", action.closes)})
        if "cutoffdate[enabled]" in form["controls"]:
            fields["cutoffdate[enabled]"] = "0"
        if "grade_forum_notify" in form["controls"]:
            fields["grade_forum_notify"] = "0"
    elif action.kind == "book":
        fields["numbering"] = "1"
    elif action.kind == "assignment":
        fields.update({"grade[modgrade_type]": "point", "grade[modgrade_point]": "100",
                       "assignsubmission_onlinetext_enabled": "1", "assignsubmission_file_enabled": "0",
                       "sendnotifications": "0", "sendlatenotifications": "0", "sendstudentnotifications": "0",
                       **initial_date("allowsubmissionsfromdate", action.opens), **initial_date("duedate", action.closes)})
        for name in ("cutoffdate", "gradingduedate", "timelimit"):
            key = f"{name}[enabled]"
            if key in form["controls"]:
                fields[key] = "0"
        if syllabus_build and "activityeditor[text]" in form["controls"]:
            fields.update({"activityeditor[text]": html, "activityeditor[format]": "1"})
    elif action.kind == "choice":
        fields.update({"allowupdate": "1", "allowmultiple": "0", "showresults": "0", "publish": "0"})
        fields.update({f"option[{index}]": text for index, text in enumerate(action.options)})
    elif action.kind == "page":
        fields.update({"page[text]": html, "page[format]": "1", "printintro": "0"})
    return fields


def inactive_completion_fields(form):
    # The browser disables these when completion tracking is off. A detached Moodle form still
    # includes them, and a forum can otherwise try to require a grade from its unused rating item.
    return {name for name in form["controls"] if name.startswith("completion") and
            name not in ("completion", "completionunlocked")}


def verify_description(site, expected, actual, *, label=False, check_colors=False):
    wanted = site.page.evaluate(_MARKUP, expected)
    got = site.page.evaluate(_MARKUP, actual)
    require([clean(part) for part in got["parts"]] == [clean(part) for part in wanted["parts"]],
            "Moodle could not verify all of the saved instructions and grading criteria.")
    if label:
        require(got["styled"] >= wanted["styled"], "Moodle did not retain the introduction label's styling.")
    if check_colors:
        require(got["colors"] == wanted["colors"], "Moodle did not retain the requested inline colors.")
    return got


def chapters(site, cmid, items, *, progress):
    chapter_ids = []
    for index, chapter in enumerate(items):
        path = f"{BOOK_FORM}?cmid={cmid}&pagenum={index}"
        form = site.form(path, {"cmid": cmid})
        require(not form["data"].get("title") and form["data"].get("chapterid", "0") in ("", "0"),
                "Moodle did not return a blank chapter form.")
        body = plain_paragraphs(chapter.body)
        fields = {"title": chapter.title, "content_editor[text]": body, "content_editor[format]": "1"}
        if "subchapter" in form["controls"]:
            fields["subchapter"] = "0"
        response = site.submit(BOOK_FORM, form, fields, "submitbutton")
        url = urlsplit(urljoin(site.origin, response.headers.get("location", "")))
        query = parse_qs(url.query)
        chapter_id = query.get("chapterid", [""])[0]
        require(url.geturl().startswith(site.origin + "/") and url.path == "/mod/book/view.php" and
                query.get("id") == [cmid] and chapter_id.isdecimal(), "Moodle did not confirm the new book chapter.")
        verify_chapter(site, cmid, chapter_id, chapter, index + 1)
        chapter_ids.append(chapter_id)
        site.event("book_chapter_verified", book_id=cmid, chapter_id=chapter_id, position=index + 1)
        progress(f"Verified book chapter {index + 1} of {len(items)}.")
    verify_book_order(site, cmid, items, chapter_ids)
    return chapter_ids


def verify_chapter(site, cmid, chapter_id, chapter, position):
    saved = site.form(f"{BOOK_FORM}?cmid={cmid}&id={chapter_id}", {"cmid": cmid, "id": chapter_id})["data"]
    require(saved.get("title") == chapter.title and saved.get("pagenum") == str(position),
            "Moodle could not verify the chapter title and position.")
    verify_description(site, plain_paragraphs(chapter.body), saved["content_editor[text]"])


def verify_book_order(site, cmid, items, chapter_ids):
    contents = site.page.evaluate(_BOOK_CHAPTERS, site.request(f"/mod/book/view.php?id={cmid}").text())
    labels = [clean(re.sub(r"^\d+\.\s*", "", item["title"])) for item in contents]
    linked_ids = [parse_qs(urlsplit(item["href"]).query).get("chapterid", [""])[0]
                  for item in contents if item["href"]]
    require(labels == [clean(item.title) for item in items] and contents[0]["href"] is None
            and linked_ids == chapter_ids[1:], "Moodle could not verify the order of the book chapters.")
    site.event("book_order_verified", book_id=cmid, chapter_ids=chapter_ids)


def resource(site, action, *, hidden, progress, syllabus_build=False, picture=None, picture_blob=None):
    if syllabus_build:
        require(_authoring(site) and hidden, "A syllabus build creates hidden activities only.")
    else:
        require(_authoring(site), "Creating content is not available in this course.")
    state = site.state()
    # The course's general section (number 0, "General") is a valid place too: the owner asked for an
    # introduction label there on December 19, 2026, and the proposal had offered it.
    section = next((item for item in state["section"] if str(item["id"]) == action.section_id
                    and int(item["number"]) >= 0 and not item.get("component")), None)
    require(section is not None and
            clean(unescape(section.get("rawtitle") or section["title"])).casefold() == action.section.casefold(),
            "Moodle did not return the approved tab for this activity.")
    section_id = str(section["id"])
    module = RESOURCE_TYPES[action.kind]
    initial_ids = {str(cm["id"]) for cm in state["cm"]}
    require(hidden or section["visible"], "The approved Moodle tab is hidden.")
    require(not any(str(cm["sectionid"]) == section_id and cm["module"] == module and
                    clean(unescape(cm["name"])).casefold() == action.name.casefold() for cm in state["cm"]),
            "A Moodle resource with that title already exists in this tab.")
    number = str(section["number"])
    path = f"{MODULE_FORM}?add={module}&course={site.course_id}&section={number}&return=0&sr={number}"
    response = site.request(path)
    target = {"course": site.course_id, "section": number, "modulename": module}
    form = site.form(path, {**target, "update": "0"}, response=response)
    shown = None
    if action.image:
        require(picture and picture_blob, "The attached picture is no longer available. Attach it again.")
        shown = {"url": upload_picture(site, response, form, picture, picture_blob), "alt": picture_alt(action),
                 "width": picture["width"], "height": picture["height"]}
    html = render_description(action, shown)
    fields = resource_fields(form, action, html, syllabus_build=syllabus_build)
    site.submit(MODULE_FORM, form, fields, "submitbutton2", omit=inactive_completion_fields(form))
    current = site.state()
    added = [cm for cm in current["cm"] if str(cm["id"]) not in initial_ids]
    require(len(added) == 1 and added[0]["module"] == module and str(added[0]["sectionid"]) == section_id
            and not added[0]["visible"], "Moodle could not confirm the new hidden resource.")
    cmid = str(added[0]["id"])
    site.event("lesson_resource_created", module=module, resource_id=cmid, section_id=section_id)
    saved = site.form(f"{MODULE_FORM}?update={cmid}", {**target, "update": cmid})["data"]
    rich_fields = ("introeditor[text]", "page[text]", "activityeditor[text]")
    mismatches = [key for key, value in fields.items() if key not in (*rich_fields, "coursecontentnotification")
                  and saved.get(key, "0") != value]
    if mismatches:
        site.event("lesson_resource_verification_failed", resource_id=cmid, mismatched_fields=mismatches)
        require(False, "Moodle could not verify the saved resource settings.")
    styled = bool(action.description_style or action.description_gradient)
    details = verify_description(site, html, saved["introeditor[text]"], label=module == "label", check_colors=styled)
    for field in rich_fields[1:]:
        if field in fields:
            verify_description(site, html, saved.get(field, ""), check_colors=styled)
    if shown:
        require(len(details["images"]) == 1 and details["images"][0]["alt"] == shown["alt"],
                "Moodle did not keep the picture and its description.")
        display_url = details["images"][0]["src"] or ""
        require(display_url.startswith(site.origin + "/draftfile.php/")
                and urlsplit(display_url).path.endswith("/" + picture["name"])
                and site.request(display_url).body() == picture_blob, "Moodle could not verify the stored picture.")
        site.event("resource_picture_verified", resource_id=cmid, bytes=len(picture_blob))
    book_chapters = chapters(site, cmid, action.chapters, progress=progress) if module == "book" else []
    if not hidden:
        site.ajax("core_courseformat_update_course", action="cm_show", ids=[int(cmid)])
    done = next((cm for cm in site.state()["cm"] if str(cm["id"]) == cmid), {})
    require(done.get("visible") == (not hidden) and str(done.get("sectionid")) == section_id,
            "Moodle could not verify the resource visibility.")
    site.event("lesson_resource_verified", section_id=section_id, module=module, resource_id=cmid,
               hidden=hidden, chapter_ids=book_chapters, graded=bool(action.criteria))
    return {"id": cmid, "name": action.name, "hidden": hidden, "section_id": section_id, "chapters": book_chapters}
