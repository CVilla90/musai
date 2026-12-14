"""Content editors that are separate from Moodle's common activity form."""

import json
import re
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from musai.coursebuild.content_lesson import plain_paragraphs, verify_description
from musai.coursebuild.content_moodle import _LINKS, require


def link_queries(site, response, path, **expected):
    urls = set()
    for href in site.page.evaluate(_LINKS, response.text())["links"]:
        url = urlsplit(urljoin(response.url, href or ""))
        query = parse_qs(url.query)
        if url.geturl().startswith(site.origin + "/") and url.path == path and all(
            query.get(key) == [value] for key, value in expected.items()
        ):
            urls.add(url.geturl())
    return sorted(urls)


def require_module_page(site, response, cmid):
    classes = site.page.evaluate(_LINKS, response.text())["classes"] if response.ok else []
    require({f"cmid-{cmid}", f"course-{site.course_id}"} <= set(classes),
            "Moodle opened a different activity editor.")


def _location(site, response, path, **expected):
    url = urlsplit(urljoin(site.origin, response.headers.get("location", "")))
    query = parse_qs(url.query)
    require(url.geturl().startswith(site.origin + "/") and url.path == path and all(
        query.get(key) == [value] for key, value in expected.items()
    ), "Moodle did not return the expected activity editor.")
    return url.geturl(), query


def _data(site, action, cmid, saved):
    path = "/mod/data/field.php"
    listing = f"{path}?id={cmid}"
    instance = saved["instance"]
    target = {"d": instance, "type": "text"}
    create = listing + "&mode=new&newtype=text"

    def entries():
        response = site.request(listing)
        require_module_page(site, response, cmid)
        return {parse_qs(urlsplit(url).query)["fid"][0]: url for url in
                link_queries(site, response, path, d=instance, mode="display") if parse_qs(urlsplit(url).query).get("fid")}

    before = entries()
    require(not before, "The database already has fields. Check it before retrying.")
    ids = []
    for item in action.items:
        form = site.form(create, {**target, "mode": "add"})
        fields = {"name": item.title, "description": item.body}
        site.submit(path, form, fields, None, status=(200,))
        after = entries()
        added = after.keys() - before.keys()
        require(len(added) == 1, "Moodle did not identify the new database field.")
        field_id, = added
        result = site.form(after[field_id], {**target, "fid": field_id, "mode": "update"})["data"]
        require(all(result.get(key) == value for key, value in fields.items()),
                "Moodle did not retain the database field and its description.")
        ids.append(field_id)
        before = after
    return {"field_ids": ids}


def _certificate(site, action, cmid, _saved):
    path = "/mod/customcert/edit.php"
    element_path = "/mod/customcert/edit_element.php"
    response = site.request(f"/mod/customcert/view.php?id={cmid}")
    require_module_page(site, response, cmid)
    links = link_queries(site, response, path)
    require(len(links) == 1, "Moodle did not provide the activity's certificate template.")
    template = links[0]
    tid = parse_qs(urlsplit(template).query).get("tid", [""])[0]
    require(tid.isdecimal(), "Moodle did not identify the certificate template.")
    response = site.request(template)
    require_module_page(site, response, cmid)
    require(not link_queries(site, response, element_path, tid=tid, action="edit"),
            "The certificate already has elements. Check it before retrying.")
    form = site.form(template, {"tid": tid}, controls=("name", "submitbtn"), response=response)
    elements = [key for key, options in form["controls"].items() if re.fullmatch(r"element_\d+", key)
                and options and "text" in options]
    require(len(elements) == 1, "Moodle did not provide a page with the text element.")
    selector, = elements
    button = selector.replace("element_", "addelement_")
    require(form["url"].split("?")[0] == site.origin + path, "Moodle did not return a certificate template form.")
    response = site.submit(form["url"].removeprefix(site.origin), form, {selector: "text"}, button)
    url, target = _location(site, response, element_path, tid=tid, action="add", element="text")
    response = site.request(url)
    require_module_page(site, response, cmid)
    form = site.form(url, {}, controls=("name", "text"), response=response)
    item = action.items[0]
    fields = {"name": item.title, "text": "SAMPLE — " + item.body}
    for key, value in {"posx": "25", "posy": "35", "width": "150", "fontsize": "16"}.items():
        if key in form["controls"]:
            fields[key] = value
    require(target.get("pageid") == [selector.removeprefix("element_")] and form["url"].split("?")[0]
            == site.origin + element_path, "Moodle returned a different certificate page.")
    button = next((key for key in ("savechanges", "submitbutton", "submitbtn") if key in form["buttons"]), None)
    require(button, "Moodle did not provide a way to save the certificate element.")
    site.submit(form["url"].removeprefix(site.origin), form, fields, button)
    links = link_queries(site, site.request(template), element_path, tid=tid, action="edit")
    require(len(links) == 1, "Moodle did not identify the saved certificate element.")
    result = site.form(links[0], {}, controls=("name", "text"))["data"]
    require(all(result.get(key) == value for key, value in fields.items()),
            "Moodle did not retain the certificate sample text.")
    return {"template_id": tid}


def _wiki(site, action, cmid, saved):
    path = "/mod/wiki/create.php"
    editor = "/mod/wiki/edit.php"
    instance = saved["instance"]
    response = site.request(f"/mod/wiki/view.php?id={cmid}")
    require(response.status in (302, 303), "The wiki already has a first page. Check it before retrying.")
    create, query = _location(site, response, path, title=action.items[0].title)
    require(not query.get("action") and (query.get("wid") == [instance] or query.get("swid")),
            "Moodle did not return the new wiki page form.")
    response = site.request(create)
    require_module_page(site, response, cmid)
    form = site.form(create, {"action": "create", "pagetitle": action.items[0].title, "pageformat": "html"},
                     controls=("submitbutton",), response=response)
    require(form["url"].split("?")[0] == site.origin + path, "Moodle did not return a wiki creation form.")
    site_page = site.submit(form["url"].removeprefix(site.origin), form, {}, "submitbutton")
    edit_url, query = _location(site, site_page, editor)
    page_id = query.get("pageid", [""])[0]
    require(page_id.isdecimal(), "Moodle did not identify the new wiki page.")
    response = site.request(edit_url)
    require_module_page(site, response, cmid)
    form = site.form(edit_url, {"contentformat": "html"}, controls=("newcontent_editor[text]",), response=response)
    button = form["button_ids"].get("save") or form["button_ids"].get("id_save")
    require(form["url"].split("?")[0] == site.origin + editor and button and button["name"] == "editoption",
            "Moodle did not return the wiki page editor.")
    body = plain_paragraphs(action.items[0].body)
    form["buttons"]["editoption"] = button["value"]
    fields = {"newcontent_editor[text]": body, "newcontent_editor[format]": "1"}
    site.submit(form["url"].removeprefix(site.origin), form, fields, "editoption")
    result = site.form(edit_url, {"contentformat": "html"}, controls=("newcontent_editor[text]",))["data"]
    verify_description(site, body, result["newcontent_editor[text]"])
    return {"page_id": page_id}


def _feedback(site, action, cmid, _saved):
    path = "/mod/feedback/edit_item.php"
    target = {"cmid": cmid, "typ": "multichoice"}
    editor = f"/mod/feedback/edit.php?id={cmid}"
    links = link_queries(site, site.request(editor), path, **target)
    require(len(links) == 1, "Moodle did not provide the survey question editor.")
    new = site.form(links[0], target)
    require(not (set(new["controls"].get("dependitem") or ()) - {"0"}) and new["data"].get("id") in ("0", ""),
            "The survey already has questions. Check it before retrying.")
    item = action.items[0]
    fields = {"name": item.title, "label": "practice-question", "values": item.body, "required": "0",
              "subtype": "r", "horizontal": "0", "hidenoselect": "0", "ignoreempty": "1", "position": "1"}
    site.submit(path, new, fields, "save_item")
    after = site.form(links[0], target)
    item_ids = set(after["controls"].get("dependitem") or ()) - {"0"}
    require(len(item_ids) == 1, "Moodle did not verify the saved survey question.")
    item_id, = item_ids
    saved = site.form(path + "?" + urlencode({**target, "id": item_id, "sesskey": site.key}),
                      {**target, "id": item_id})["data"]
    require(all(saved.get(key) == value for key, value in fields.items()),
            "Moodle did not retain the survey question and its choices.")
    return {"item_ids": [item_id]}


def _glossary(site, action, cmid, _saved):
    path = "/mod/glossary/edit.php"
    view = f"/mod/glossary/view.php?id={cmid}&mode=letter&hook=ALL"

    def entries():
        return {parse_qs(urlsplit(url).query)["id"][0]: url for url in
                link_queries(site, site.request(view), path, cmid=cmid)
                if parse_qs(urlsplit(url).query).get("id")}

    before = entries()
    require(not before, "The glossary already has entries. Check it before retrying.")
    ids = []
    for item in action.items:
        form = site.form(f"{path}?cmid={cmid}", {"cmid": cmid})
        definition = plain_paragraphs(item.body)
        fields = {"concept": item.title, "definition_editor[text]": definition, "definition_editor[format]": "1"}
        site.submit(path, form, fields, "submitbutton")
        after = entries()
        added = after.keys() - before.keys()
        require(len(added) == 1, "Moodle did not identify the new glossary entry.")
        article_id, = added
        saved = site.form(after[article_id], {"cmid": cmid, "id": article_id})["data"]
        require(saved.get("concept") == item.title, "Moodle did not verify the saved glossary term.")
        verify_description(site, definition, saved["definition_editor[text]"])
        ids.append(article_id)
        before = after
    return {"entry_ids": ids}


def _lesson(site, action, cmid, _saved):
    path = "/mod/lesson/editpage.php"
    edit = f"/mod/lesson/edit.php?id={cmid}"
    links = link_queries(site, site.request(edit), path, id=cmid, pageid="0", qtype="20")
    require(len(links) == 1, "Moodle did not provide a blank Lesson content page.")
    form = site.form(links[0], {"id": cmid, "pageid": "0", "qtype": "20"})
    item = action.items[0]
    body = plain_paragraphs(item.body)
    fields = {"title": item.title, "contents_editor[text]": body, "contents_editor[format]": "1",
              "answer_editor[0]": "Finish practice", "jumpto[0]": "-9"}
    site.submit(path, form, fields, "submitbutton")
    links = link_queries(site, site.request(edit), path, id=cmid, edit="1")
    require(len(links) == 1, "Moodle did not identify the new Lesson page.")
    page_id = parse_qs(urlsplit(links[0]).query)["pageid"][0]
    saved = site.form(links[0], {"id": cmid, "pageid": page_id})["data"]
    require(all(saved.get(key) == value for key, value in fields.items() if key != "contents_editor[text]"),
            "Moodle did not retain the Lesson page title and finish action.")
    verify_description(site, body, saved["contents_editor[text]"])
    return {"page_id": page_id}


def _hvp(site, action, cmid, saved):
    try:
        params = json.loads(saved.get("h5pparams", ""))["params"]
    except (ValueError, KeyError, TypeError):
        params = {}
    require(params.get("correct") == "true"
            and params.get("behaviour", {}).get("feedbackOnCorrect") == action.items[0].body
            and params.get("behaviour", {}).get("feedbackOnWrong") == action.items[0].body,
            "Moodle did not verify the H5P answer key and explanation.")
    verify_description(site, plain_paragraphs(action.items[0].title), params["question"])
    response = site.request(f"/mod/hvp/view.php?id={cmid}")
    require_module_page(site, response, cmid)
    require("H5P.TrueFalse" in response.text(), "Moodle did not render the H5P interaction.")
    return {"library": "H5P.TrueFalse"}


def prepare(site, action, cmid, saved):
    editor = {"feedback": _feedback, "glossary": _glossary, "lesson": _lesson, "hvp": _hvp,
              "data": _data, "customcert": _certificate, "wiki": _wiki}.get(action.kind)
    return editor(site, action, cmid, saved) if editor else {}
