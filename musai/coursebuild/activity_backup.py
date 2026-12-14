"""Verified, single-activity Moodle archives for the Capacitación Content assistant."""

import hashlib
import re
import tarfile
from html import unescape
from pathlib import Path
from secrets import token_hex
from tempfile import NamedTemporaryFile
from time import monotonic, sleep
from urllib.parse import unquote, urljoin, urlsplit
from xml.etree import ElementTree as ET

from musai.automation.backup import BACKUP_DIR, BUILD_TIMEOUT_MS, inspect_mbz
from musai.automation.moodle_direct import MoodleSourceError
from musai.coursebuild.content_agent import PILOT_COURSE, clean
from musai.coursebuild.content_moodle import _LINKS, require
from musai.moodle_spaces import CAPACITACION

WIZARD = "/backup/backup.php"
OFF_SETTINGS = (
    "users", "role_assignments", "blocks", "comments", "badges", "calendarevents",
    "userscompletion", "logs", "grade_histories", "groups", "competencies", "customfield",
    "contentbankcontent", "xapistate", "legacyfiles",
)


def archive_path(professor_id: int, course_id: int, job_id: int) -> Path:
    return BACKUP_DIR / "activity" / str(professor_id) / str(course_id) / f"{job_id}.mbz"


def _xml(tar, path):
    entry = tar.extractfile(path)
    require(entry is not None, "The archive did not contain the expected Moodle metadata.")
    with entry:
        return ET.fromstring(entry.read())


def verify_archive(path, *, course_id, activity):
    cmid, module = activity["id"], activity["module"]
    directory = f"activities/{module}_{cmid}"
    questions = None
    try:
        manifest = inspect_mbz(path)
        require(manifest.get("ok") and manifest["course_id"] == course_id and manifest.get("backup_type") == "activity"
                and manifest.get("activity_items") == [{"id": cmid, "module": module, "directory": directory}],
                "The downloaded file did not match the selected Moodle activity.")
        require(manifest.get("includes_users") is False, "The backup did not verify that participant data was excluded.")
        with tarfile.open(path, "r:*") as tar:
            # The standalone activity must have both its metadata and its module settings.
            _xml(tar, f"{directory}/module.xml")
            module_xml = _xml(tar, f"{directory}/{module}.xml")
            if module == "quiz":
                quiz = module_xml.find("quiz")
                require(quiz is not None, "The archive did not contain quiz settings.")
                questions = len(quiz.findall("question_instances/question_instance"))
                require(not quiz.findall("attempts/attempt") and not quiz.findall("grades/grade"),
                        "The backup contained quiz attempts or grades.")
                if questions:
                    bank = _xml(tar, "questions.xml")
                    require(bank.find(".//question") is not None, "The archive did not contain the quiz question bank.")
    except (OSError, tarfile.TarError, ET.ParseError, KeyError) as error:
        raise MoodleSourceError("Moodle did not return a readable activity backup.") from error
    return {"questions": questions, "bytes": manifest["bytes"]}


def prepare_wizard(site, activity):
    cmid, module = activity["id"], activity["module"]
    require((getattr(site, "authoring", False)
             or (site.origin == f"https://{CAPACITACION}" and site.course_id == PILOT_COURSE))
            and cmid.isdecimal() and re.fullmatch(r"[a-z][a-z0-9_]*", module),
            "Backing up activities is not available in this course.")
    current = next((cm for cm in site.state()["cm"] if str(cm["id"]) == cmid), {})
    require(current.get("module") == module and clean(unescape(current.get("name", ""))) == activity["name"],
            "The selected activity changed. Request a new backup proposal.")
    target = {"id": site.course_id, "cm": cmid}
    url = f"{WIZARD}?id={site.course_id}&cm={cmid}"
    response = site.request(url)
    dom = site.page.evaluate(_LINKS, response.text())
    contexts = [value.removeprefix("context-") for value in dom["classes"] if re.fullmatch(r"context-\d+", value)]
    require(len(contexts) == 1, "Moodle did not identify the backup file area.")
    initial = site.form(url, {**target, "stage": "1"}, response=response)
    off = {f"setting_root_{key}": "0" for key in OFF_SETTINGS if f"setting_root_{key}" in initial["controls"]}
    require("setting_root_users" in off, "Moodle did not provide a verified participant-data setting.")
    on = {"setting_root_activities": "1", "setting_root_files": "1"}
    if module == "quiz":
        on["setting_root_questionbank"] = "1"
    response = site.submit(WIZARD, initial, {**off, **on}, "submitbutton", status=(200,))
    selection = site.form(WIZARD, {**target, "stage": "2"}, response=response)
    selected = f"setting_activity_{module}_{cmid}_included"
    userinfo = f"setting_activity_{module}_{cmid}_userinfo"
    require([name for name in selection["controls"] if name.startswith("setting_activity_")
             and name.endswith("_included")] == [selected] and userinfo in selection["controls"],
            "Moodle's backup selection was not limited to the requested activity.")
    response = site.submit(WIZARD, selection, {selected: "1", userinfo: "0"}, "submitbutton", status=(200,))
    final = site.form(WIZARD, {**target, "stage": "4"}, response=response)
    expected = {**off, **on, selected: "1", userinfo: "0"}
    require(all(final["data"].get(key) == value for key, value in expected.items())
            and final["data"].get("backup") and final["data"]["backup"] == selection["data"].get("backup"),
            "Moodle did not verify the selected activity and privacy settings.")
    return final, f"/backup/restorefile.php?contextid={contexts[0]}"


def _backup_link(site, response, filename):
    if not response.ok:
        return None
    links = site.page.evaluate(_LINKS, response.text())["links"]
    for raw in links:
        url = urljoin(response.url, raw)
        path = unquote(urlsplit(url).path)
        if url.startswith(site.origin + "/") and re.fullmatch(
            r"/pluginfile\.php/\d+/(?:user/backup|backup/activity)/" + re.escape(filename), path
        ):
            return url
    return None


def _download_after_backup(site, response, listing, filename, progress):
    link = _backup_link(site, response, filename)
    if not link:
        progress("Waiting for the verified file in Moodle…")
        deadline = monotonic() + BUILD_TIMEOUT_MS / 1000
        while monotonic() < deadline:
            link = _backup_link(site, site.request(listing), filename)
            if link:
                break
            sleep(2)
    require(link, "Moodle has not returned the requested backup file. Check the private backup area before retrying.")
    download = site.request(link, timeout=BUILD_TIMEOUT_MS)
    require(download.ok, "Moodle could not deliver the completed backup file.")
    return download.body()


def create(site, activity, *, professor_id, course_id, job_id, progress):
    progress("Checking the selected activity and backup privacy settings…")
    form, listing = prepare_wizard(site, activity)
    site.event("activity_backup_review_verified", activity_id=activity["id"], module=activity["module"])
    filename = f"musai-activity-{activity['id']}-{job_id}-{token_hex(4)}.mbz"
    progress("Moodle is building the activity backup…")
    response = site.submit(WIZARD, form, {"setting_root_filename": filename}, "submitbutton",
                           status=(200, 302, 303), timeout=BUILD_TIMEOUT_MS)
    if response.ok:
        refused = site.page.evaluate("""html => [...new DOMParser().parseFromString(html, 'text/html').forms]
            .some(form => form.elements.stage?.value === '4' && form.elements.setting_root_filename)""", response.text())
        require(not refused, "Moodle refused to create the backup. Check the activity log for the last verified step.")
    data = _download_after_backup(site, response, listing, filename, progress)
    progress("Verifying the archive contents before download…")
    path = archive_path(professor_id, course_id, job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".pending", delete=False) as temporary:
        pending = Path(temporary.name)
    try:
        pending.write_bytes(data)
        manifest = verify_archive(pending, course_id=site.course_id, activity=activity)
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
    digest = hashlib.sha256(data).hexdigest()
    site.event("activity_backup_verified", activity_id=activity["id"], sha256=digest, **manifest)
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", activity["name"])[:150].strip(" .") or "activity"
    return {"id": activity["id"], "name": activity["name"], "filename": f"{title}.mbz",
            "sha256": digest, **manifest}
