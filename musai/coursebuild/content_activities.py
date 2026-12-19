"""Native creation of the additional Capacitación activity chooser types."""

import json
import re
from html import escape, unescape
from io import BytesIO
from pathlib import PurePosixPath
from urllib.parse import unquote, urlencode, urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

from musai.coursebuild import activity_catalog, content_activity_details, content_lesson
from musai.coursebuild.content_agent import PILOT_COURSE, clean
from musai.coursebuild.content_moodle import MODULE_FORM, require
from musai.moodle_spaces import CAPACITACION


_DRAFT_FIELDS = {"resource": "files", "folder": "files", "imscp": "package", "scorm": "packagefile"}
_MODULE_SETTINGS = {
    "customcert": {"emailstudents": "0", "emailteachers": "0", "emailothers": "", "verifyany": "0"},
    "data": {"assessed": "0"},
    "feedback": {"anonymous": "1", "email_notification": "0", "publish_stats": "0"},
    "glossary": {"mainglossary": "0", "usedynalink": "0", "assessed": "0"},
    "lesson": {"practice": "1"},
    "scorm": {"maxgrade": "0"},
    "wiki": {"wikimode": "collaborative", "defaultformat": "html"},
    "workshop": {"submissiontypetextavailable": "1", "submissiontypetextrequired": "1",
                 "submissiontypefileavailable": "0", "submissiontypefilerequired": "0"},
}

_SCORM_SCRIPT = """<button type="button" id="finish">Mark practice complete</button>
<p id="result" role="status"></p>
<script>
let frame = window;
while (!frame.API && frame.parent !== frame) frame = frame.parent;
const api = frame.API;
const connected = api && api.LMSInitialize("") === "true";
document.getElementById("finish").addEventListener("click", () => {
  const saved = connected && api.LMSSetValue("cmi.core.lesson_status", "completed") === "true"
    && api.LMSCommit("") === "true";
  if (saved) api.LMSFinish("");
  document.getElementById("result").textContent = saved ? "Practice complete." : "Completion could not be recorded.";
});
</script>"""


def _package(action):
    item = action.items[0]
    scorm = action.kind == "scorm"
    namespace = "http://www.imsproject.org/xsd/imscp_rootv1p1p2" if scorm else "http://www.imsglobal.org/xsd/imscp_v1p1"
    extra = ' xmlns:adlcp="http://www.adlnet.org/xsd/adlcp_rootv1p2"' if scorm else ""
    sco = ' adlcp:scormtype="sco"' if scorm else ""
    metadata = "<metadata><schema>ADL SCORM</schema><schemaversion>1.2</schemaversion></metadata>" if scorm else ""
    title = escape(item.title)
    manifest = f"""<?xml version="1.0" encoding="UTF-8"?>
<manifest identifier="MUSAI_ENGLISH" version="1.0" xmlns="{namespace}"{extra}>
  {metadata}
  <organizations default="course"><organization identifier="course"><title>{title}</title>
    <item identifier="practice" identifierref="page"><title>{title}</title></item>
  </organization></organizations>
  <resources><resource identifier="page" type="webcontent"{sco} href="index.html">
    <file href="index.html"/>
  </resource></resources>
</manifest>"""
    page = (f'<!doctype html><html lang="en"><meta charset="utf-8"><title>{title}</title>'
            f'<main><h1>{title}</h1>{content_lesson.plain_paragraphs(item.body)}'
            f'{_SCORM_SCRIPT if scorm else ""}</main></html>')
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("imsmanifest.xml", manifest)
        archive.writestr("index.html", page)
    return output.getvalue()


def shared_files(action, documents):
    """The professor's attached files a File or Folder shares: (name, MIME type, bytes), names made unique."""
    files, taken = [], set()
    for number in action.files:
        document, blob = documents[number - 1]
        name = document["name"]
        stem, suffix = PurePosixPath(name).stem, PurePosixPath(name).suffix
        count = 2
        while name.casefold() in taken:
            name, count = f"{stem} ({count}){suffix}", count + 1
        taken.add(name.casefold())
        files.append((name, document["mime"], blob))
    return files


def _files(action, documents=()):
    if action.files:
        return shared_files(action, documents)
    if action.kind in ("resource", "folder"):
        files = []
        for number, item in enumerate(action.items, start=1):
            slug = re.sub(r"[^a-z0-9]+", "-", item.title.casefold()).strip("-")[:65] or "practice"
            files.append((f"{number}-{slug}.txt", "text/plain", f"{item.title}\n\n{item.body}\n".encode()))
        return files
    return [(f"english-practice-{action.kind}.zip", "application/zip", _package(action))]


def _picker(html, item_id, field, course_id):
    decoder = json.JSONDecoder()
    candidates = []
    for match in re.finditer(r'\{"', html):
        try:
            config, _ = decoder.raw_decode(html, match.start())
        except (ValueError, RecursionError):
            continue
        if (str(config.get("itemid")) != item_id
                or str(config.get("context", {}).get("instanceid")) != course_id):
            continue
        if config.get("env") == "filepicker":
            candidates.append((config, "filepicker"))
        elif config.get("target") == f"id_{field}" and isinstance(config.get("filepicker"), dict):
            candidates.append(({**config["filepicker"], **config}, "filemanager"))
    return candidates[0] if len(candidates) == 1 else (None, None)


def _upload(site, config, env, item_id, asset):
    name, mime, blob = asset
    repos = [key for key, value in config["repositories"].items() if value["type"] == "upload"]
    require(len(repos) == 1, "Moodle did not offer its upload repository.")
    extension = "." + name.rsplit(".", 1)[1].lower()
    accepted = config.get("accepted_types", [])
    require(not accepted or extension in accepted or "*" in accepted, "Moodle does not accept this file type.")
    limit = int(config.get("maxbytes") or 0)
    require(limit <= 0 or len(blob) <= limit, "The file is larger than this Moodle site accepts. Attach a smaller one.")
    values = {"action": "upload", "repo_id": repos[0], "ctx_id": str(config["context"]["id"]),
              "env": env, "sesskey": site.key, "client_id": config["client_id"], "itemid": item_id,
              "savepath": "/", "title": name, "accepted_types[]": extension if accepted else "*",
              "maxbytes": str(config["maxbytes"]), "areamaxbytes": str(config.get("areamaxbytes", -1)),
              "license": config["defaultlicense"], "author": "MUSAI",
              "repo_upload_file": {"name": name, "mimeType": mime, "buffer": blob}}
    result = site.request("/repository/repository_ajax.php", method="POST", multipart=values).json()
    draft_url = result.get("url") or ""
    require(not result.get("error") and draft_url.startswith(site.origin + "/draftfile.php/")
            and unquote(urlsplit(draft_url).path).endswith(f"/{item_id}/{name}")
            and site.request(draft_url).body() == blob, "Moodle could not verify the uploaded draft file.")
    return draft_url


def _settings(action):
    fields = {"name": action.name, "visible": "0", "introeditor[format]": "1",
              "introeditor[text]": content_lesson.plain_paragraphs(action.description),
              **_MODULE_SETTINGS.get(action.kind, {})}
    if action.kind == "wiki":
        fields["firstpagetitle"] = action.items[0].title
    elif action.kind == "url":
        fields["externalurl"] = action.external_url
    elif action.kind == "workshop":
        for key, item in zip(("instructauthorseditor", "instructreviewerseditor"), action.items):
            fields.update({f"{key}[text]": content_lesson.plain_paragraphs(item.body), f"{key}[format]": "1"})
    elif action.kind == "hvp":
        item = action.items[0]
        params = {"question": content_lesson.plain_paragraphs(item.title), "correct": "true",
                  "behaviour": {"feedbackOnCorrect": item.body, "feedbackOnWrong": item.body}}
        fields.update({"h5paction": "create", "h5plibrary": "H5P.TrueFalse 1.8", "h5pmaxscore": "1", "maximumgrade": "0",
                       "h5pparams": json.dumps({"params": params, "metadata": {"title": action.name}})})
    return fields


def create(site, action, *, progress, documents=()):
    """Create one activity of the extended kinds. `documents`: the attached files as (description, bytes)."""
    require((getattr(site, "authoring", False) or (site.origin == f"https://{CAPACITACION}"
                                                    and site.course_id == PILOT_COURSE))
            and action.kind in activity_catalog.EXTENDED_KINDS - {"page"},
            "Creating this Moodle activity is not available in this course.")
    module = activity_catalog.MODULES[action.kind]
    require(module in site.activity_chooser(), "Moodle no longer offers the selected activity type.")
    state = site.state()
    section = next((s for s in state["section"] if str(s["id"]) == action.section_id
                    and int(s["number"]) >= 0 and not s.get("component")), None)  # 0: the general section
    require(section is not None and clean(unescape(section.get("rawtitle") or section["title"])) == action.section,
            "Moodle did not return the approved activity tab.")
    require(not any(cm["module"] == module and str(cm["sectionid"]) == action.section_id
                    and clean(unescape(cm["name"])).casefold() == action.name.casefold() for cm in state["cm"]),
            "An activity of this type already has that name in the selected tab.")
    number = str(section["number"])
    target = {"course": site.course_id, "section": number, "modulename": module}
    path = MODULE_FORM + "?" + urlencode({"add": module, "course": site.course_id, "section": number,
                                          "return": 0, "sr": number})
    response = site.request(path)
    form = site.form(path, {**target, "update": "0"}, response=response)
    fields = _settings(action)
    for field in ("completion", "coursecontentnotification"):
        if field in form["controls"]:
            fields[field] = "0"
    for field in form["controls"]:
        if field.endswith("[enabled]") and (field.startswith("time") or field.startswith("submission")
                                             or field.startswith("assessment") or field.startswith("available")
                                             or field.startswith("deadline")):
            fields[field] = "0"
    uploads = []
    draft_field = _DRAFT_FIELDS.get(action.kind)
    if draft_field:
        draft = form["data"].get(draft_field, "")
        config, env = _picker(response.text(), draft, draft_field, site.course_id)
        require(draft.isdecimal() and int(draft) > 0 and config, "Moodle did not provide the required file picker.")
        uploads = [(asset, _upload(site, config, env, draft, asset)) for asset in _files(action, documents)]
    site.submit(MODULE_FORM, form, fields, "submitbutton2", omit=content_lesson.inactive_completion_fields(form))
    existing = {str(cm["id"]) for cm in state["cm"]}
    added = [cm for cm in site.state()["cm"] if str(cm["id"]) not in existing and cm["module"] == module
             and str(cm["sectionid"]) == action.section_id and clean(unescape(cm["name"])) == action.name]
    require(len(added) == 1 and not added[0]["visible"], "Moodle did not identify the new hidden activity.")
    cmid = str(added[0]["id"])
    site.event("activity_container_created", module=module, activity_id=cmid, section_id=action.section_id)
    progress(f"Moodle added {action.name}. Verifying its configuration and content…")
    saved_form = site.form(f"{MODULE_FORM}?update={cmid}", {**target, "update": cmid})
    saved = {**saved_form.get("disabled_values", {}), **saved_form["data"]}
    for field, expected in fields.items():
        actual = saved.get(field, "0")
        if field.endswith("[text]"):
            content_lesson.verify_description(site, expected, actual)
        elif field not in ("coursecontentnotification", "h5paction", "h5pparams", "h5pmaxscore"):
            zero_grade = field == "maximumgrade" and re.fullmatch(r"0(?:\.0+)?", actual)
            if actual != expected and not zero_grade:
                site.event("activity_setting_mismatch", activity_id=cmid, field=field)
                require(False, "Moodle could not verify a saved activity setting.")
    if action.kind == "imscp":
        verify_ims(site, cmid, uploads[0][0][2])
    elif uploads:
        saved_draft = saved.get(draft_field, "")
        require(saved_draft.isdecimal() and int(saved_draft) > 0 and saved_draft != draft,
                "Moodle did not return a fresh draft from its stored files.")
        for (_, _, blob), draft_url in uploads:
            path = draft_url.replace(f"/{draft}/", f"/{saved_draft}/", 1)
            require(site.request(path).body() == blob, "Moodle did not retain the uploaded file bytes.")
    details = content_activity_details.prepare(site, action, cmid, saved)
    return {"id": cmid, "name": action.name, "section_id": action.section_id, "hidden": True, **details}


def verify_ims(site, cmid, package):
    response = site.request(f"/mod/imscp/view.php?id={cmid}")
    content_activity_details.require_module_page(site, response, cmid)
    urls = set(re.findall(re.escape(site.origin) + r"/pluginfile\.php/\d+/mod_imscp/content/\d+/index\.html",
                          response.text()))
    require(len(urls) == 1, "Moodle did not identify the unpacked IMS teaching page.")
    with ZipFile(BytesIO(package)) as archive:
        require(site.request(urls.pop()).body() == archive.read("index.html"),
                "Moodle did not retain the unpacked IMS teaching page.")
