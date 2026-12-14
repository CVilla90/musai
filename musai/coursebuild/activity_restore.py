"""Restore one hidden quiz through Moodle's additive restore wizard."""

import hashlib
import io
import re
import tarfile
from datetime import datetime
from html import unescape
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic, time
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from musai.automation.backup import BACKUP_DIR
from musai.automation import moodle_direct
from musai.automation.moodle_direct import MoodleSourceError
from musai.automation.restore import RESTORE_TIMEOUT_MS, _upload_backup
from musai.config import settings
from musai.coursebuild.content_agent import clean
from musai.coursebuild.content_moodle import QUIZ_EDITOR, require
from musai.moodle_spaces import CAPACITACION

MAX_UPLOAD = 64 * 1024 * 1024
MAX_EXPANDED = 512 * 1024 * 1024
MAX_METADATA = 16 * 1024 * 1024
UPLOAD_TTL = 24 * 60 * 60
RESTORE = "/backup/restore.php"
RESTORE_FILE = "/backup/restorefile.php"
ROOT_EXCLUSIONS = (
    "users", "enrolments", "role_assignments", "permissions", "blocks", "filters", "comments",
    "badges", "calendarevents", "userscompletion", "logs", "grade_histories", "groups",
    "competencies", "customfield", "contentbankcontent", "xapistate", "legacyfiles",
)
UPLOAD_MESSAGES = {
    "extension": "Choose a Moodle backup (.mbz).",
    "size": "Choose an .mbz file up to 64 MB.",
    "readable": "Choose a readable Moodle quiz backup (.mbz).",
    "activity": "Choose a backup of one quiz, made from that activity's Backup menu.",
    "quiz": "Choose a backup containing a single quiz.",
    "privacy": "Choose a backup exported without participant data.",
    "expired": "The upload expired. Choose the backup again.",
}


def upload_path(professor_id, course_id, token):
    return BACKUP_DIR / "restore-upload" / str(professor_id) / str(course_id) / (token + ".mbz")


def stage_upload(source, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    for candidate in path.parent.glob("*.mbz"):
        try:
            if candidate.stat().st_mtime < time() - UPLOAD_TTL:
                candidate.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
    pending = None
    try:
        with NamedTemporaryFile(dir=path.parent, suffix=".pending", delete=False) as temp:
            pending = Path(temp.name)
            remaining = MAX_UPLOAD
            while chunk := source.read(min(1024 * 1024, remaining + 1)):
                remaining -= len(chunk)
                require(remaining >= 0, UPLOAD_MESSAGES["size"])
                temp.write(chunk)
        info = inspect_archive(pending)
        with pending.open("rb") as stream:
            info["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        pending.replace(path)
        return info
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def _members(archive):
    seen = set()
    expanded = 0
    for member in archive:
        name = member.name
        path = PurePosixPath(name)
        expanded += member.size
        require(len(seen) < 12000 and expanded <= MAX_EXPANDED,
                "The archive is too large to inspect.")
        require(name == path.as_posix() and not path.is_absolute() and ".." not in path.parts
                and not re.search(r'[\\:\x00-\x1f]', name) and name.casefold() not in seen
                and (member.isdir() or member.isreg() and not member.issparse()),
                "The file contains unsupported archive entries.")
        seen.add(name.casefold())
        yield member


def _xml(archive, member):
    require(member.isreg() and member.size <= MAX_METADATA, "The Moodle metadata is too large.")
    with archive.extractfile(member) as stream:
        data = stream.read().decode("utf-8-sig")
    require("<!DOCTYPE" not in data, "The file contains unsupported Moodle metadata.")
    return ET.fromstring(data)


def inspect_archive(path):
    try:
        with tarfile.open(path, "r:gz") as archive:
            files = {member.name: member for member in _members(archive)}
            root = _xml(archive, files["moodle_backup.xml"])
            details = root.findall("./information/details/detail")
            items = root.findall("./information/contents/activities/activity")
            require(len(details) == len(items) == 1 and details[0].findtext("type") == "activity",
                    UPLOAD_MESSAGES["activity"])
            item = items[0]
            cmid = item.findtext("moduleid", "")
            folder = f"activities/quiz_{cmid}"
            require(cmid.isascii() and cmid.isdecimal() and item.findtext("modulename") == "quiz"
                    and item.findtext("directory") == folder
                    and not any(name.startswith(("course/", "sections/")) or name == "users.xml"
                                or (name.startswith("activities/") and name != folder
                                    and not name.startswith(folder + "/")) for name in files),
                    UPLOAD_MESSAGES["quiz"])
            options = root.findall("./information/settings/setting")
            excluded = {"users", f"quiz_{cmid}_userinfo"}
            require(all([s.findtext("value") for s in options if s.findtext("name") == name] == ["0"]
                        for name in excluded), UPLOAD_MESSAGES["privacy"])
            module_path = f"{folder}/module.xml"
            module = _xml(archive, files[module_path])
            activity = _xml(archive, files[f"{folder}/quiz.xml"])
            quiz = activity.find("quiz")
            require(module.tag == "module" and module.get("id") == cmid and module.findtext("modulename") == "quiz"
                    and all(len(module.findall(key)) == 1 for key in ("sectionnumber", "visible"))
                    and activity.tag == "activity" and activity.get("moduleid") == cmid
                    and activity.get("modulename") == "quiz" and quiz is not None,
                    "The archive did not identify the same quiz in its Moodle metadata.")
            require(not quiz.findall("./attempts/attempt") and not quiz.findall("./grades/grade")
                    and not quiz.findall("./overrides/override"), "Choose a quiz backup without learner data or overrides.")
            title = clean(quiz.findtext("name", ""))
            require(title and len(title) <= 255, "The backup did not include a valid quiz title.")
            slots = len(quiz.findall("./question_instances/question_instance"))
            require(not slots or "questions.xml" in files, "The backup is missing its question bank.")
            zone = ZoneInfo(settings.timezone)
            dates = {}
            for key in ("timeopen", "timeclose"):
                stamp = int(quiz.findtext(key, "0"))
                dates[key] = datetime.fromtimestamp(stamp, zone).strftime("%Y-%m-%d %H:%M %Z") if stamp else None
            return {"module_path": module_path, "title": title, "slots": slots, **dates}
    except (ET.ParseError, EOFError, OSError, OverflowError, tarfile.TarError, UnicodeError, KeyError, ValueError) as exc:
        raise MoodleSourceError(UPLOAD_MESSAGES["readable"]) from exc


def _for_destination(source, target, metadata, section_number):
    # A Moodle activity restore resolves sectionnumber against the destination and
    # inserts the module's visibility from module.xml. Hide it before the insert.
    with tarfile.open(source, "r:gz") as original, tarfile.open(target, "w:gz", format=tarfile.USTAR_FORMAT) as copy:
        for member in _members(original):
            if member.name == ".ARCHIVE_INDEX":
                continue  # Moodle can read an unindexed tgz. The old sizes would be stale.
            if member.isdir():
                copy.addfile(member)
            elif member.name == metadata["module_path"]:
                module = _xml(original, member)
                module.find("sectionnumber").text = str(section_number)
                module.find("visible").text = "0"
                if module.find("visibleold") is not None:
                    module.find("visibleold").text = "0"
                data = ET.tostring(module, encoding="utf-8", xml_declaration=True)
                member.size = len(data)
                copy.addfile(member, io.BytesIO(data))
            else:
                with original.extractfile(member) as stream:
                    copy.addfile(member, stream)


def _page_at(site, path):
    url = urlsplit(site.page.url)
    require(site.page.url.startswith(site.origin + "/") and url.path == path,
            "Moodle did not show the expected step of the quiz restore.")


def _wizard_form(site, response, context, stage, **fields):
    require(response.ok and urlsplit(response.url).path == RESTORE
            and response.url.startswith(site.origin + "/"), "Moodle did not return the expected restore page.")
    return site.form(RESTORE, {"contextid": context, "stage": str(stage), **fields}, response=response)


def _advance(site, form, changes):
    # The first two native forms can use unnamed buttons. Later Moodle forms
    # identify their forward submit explicitly, alongside Back and Cancel.
    button = "submitbutton" if "submitbutton" in form["buttons"] else None
    require(button or form["data"]["stage"] in ("2", "4") and not form["data"].get("_qf__restore_settings_form"),
            "Moodle did not provide the expected restore button.")
    response = site.submit(RESTORE, form, changes, button, status=(200, 302, 303), timeout=RESTORE_TIMEOUT_MS)
    for _ in range(3):
        if response.ok:
            return response
        target = urljoin(response.url, response.headers.get("location", ""))
        if form["data"].get("_qf__restore_review_form") == "1" and target == (
            f"{site.origin}/course/view.php?id={site.course_id}"
        ):
            return response
        require(target.startswith(site.origin + "/") and urlsplit(target).path == RESTORE,
                "Moodle redirected outside the restore wizard.")
        response = site.request(target, timeout=RESTORE_TIMEOUT_MS)
    raise MoodleSourceError("Moodle returned too many restore redirects.")


def _prepare_wizard(site, path, metadata, progress):
    page = site.page
    page.goto(f"{site.origin}/course/view.php?id={site.course_id}", wait_until="domcontentloaded")
    ctx = page.evaluate("""id => String(window.M?.cfg?.courseId) === id && window.M?.cfg?.courseContextId""",
                        site.course_id)
    require(str(ctx).isascii() and str(ctx).isdecimal(), "Moodle did not identify the destination course.")
    context = str(ctx)
    page.goto(f"{site.origin}{RESTORE_FILE}?contextid={context}", wait_until="domcontentloaded")
    _page_at(site, RESTORE_FILE)
    page.locator("input.fp-btn-choose").wait_for(state="visible")
    with page.expect_response(lambda r: r.ok and r.request.is_navigation_request()
                              and r.url.startswith(site.origin + "/") and urlsplit(r.url).path == RESTORE,
                              timeout=RESTORE_TIMEOUT_MS) as arrived:
        _upload_backup(page, path, progress)
    confirm = _wizard_form(site, arrived.value, context, 2)
    destination = _advance(site, confirm, {})
    # The activity-only destination carries a fixed TARGET_EXISTING_ADDING (4).
    # Bind it to the current course because other forms can target other courses.
    form = _wizard_form(site, destination, context, 4, targetid=site.course_id, target="4")
    settings_page = _advance(site, form, {})
    form = _wizard_form(site, settings_page, context, 4, _qf__restore_settings_form="1")
    controller = form["data"].get("restore")
    excluded = {f"setting_root_{key}": "0" for key in ROOT_EXCLUSIONS if f"setting_root_{key}" in form["controls"]}
    require(controller and "setting_root_users" in excluded and form["data"].get("setting_root_activities") == "1",
            "Moodle did not confirm the participant and activity settings.")
    schema_page = _advance(site, form, excluded)
    form = _wizard_form(site, schema_page, context, 8, restore=controller, _qf__restore_schema_form="1")
    preserve = {"setting_course_keep_roles_and_enrolments": "1", "setting_course_keep_groups_and_groupings": "1",
                "setting_course_overwrite_conf": "0"}
    retained = {name: value for name, value in preserve.items() if name in form["controls"]}
    include = "setting_activity_" + metadata["module_path"].split("/")[1] + "_included"
    require(form["data"].get(include) == "1", "Moodle did not select the quiz from the backup.")
    review_page = _advance(site, form, retained)
    review = _wizard_form(site, review_page, context, 16, restore=controller, _qf__restore_review_form="1")
    final = review["data"]
    require(all(final.get(name) == value for name, value in {**excluded, **retained}.items())
            and final.get("setting_root_activities") == "1"
            and [name for name, value in final.items() if name.endswith("_included") and value == "1"] == [include]
            and all(value == "0" for name, value in final.items() if name.endswith("_userinfo"))
            and "submitbutton" in review["buttons"], "Moodle's final review did not match the private quiz restore.")
    return review


def _restore_wizard(site, path, metadata, progress, before_submit):
    review = _prepare_wizard(site, path, metadata, progress)
    progress("Restoring the hidden quiz in Moodle…")
    before_submit()
    result = _advance(site, review, {})
    if result.ok:
        warning = site.page.evaluate("""html => Boolean(new DOMParser().parseFromString(html, 'text/html')
          .querySelector('form input[name=substage][value="2"]'))""", result.text())
        require(not warning, "Moodle requires an additional compatibility review before restoring this archive.")


def restore(site, path, metadata, action, progress, mark_write):
    require(getattr(site, "authoring", False) or site.origin == f"https://{CAPACITACION}",
            "Restoring a quiz is not available in this course.")
    before = site.snapshot()
    sections = before["sections"]
    name = action.section or action.name
    matching = [item for item in sections if item["name"].casefold() == name.casefold()]
    if action.section_id:
        require(len(matching) == 1 and matching[0]["id"] == action.section_id, "The selected tab changed in Moodle.")
        section = matching[0]
    else:
        require(not matching, "The new tab already exists. Request a restore into that existing tab.")
        mark_write()
        added = site.section(name, hidden=True, progress=progress)
        section = next((item for item in site.snapshot()["sections"] if item["id"] == added["id"]), None)
        require(section, "Moodle did not return the new tab.")
    require(not any(quiz["section"] == section["id"] and quiz["name"].casefold() == metadata["title"].casefold()
                    for quiz in before["quizzes"]), "A quiz with that title is already in the selected tab.")
    baseline = {str(cm["id"]) for cm in site.state()["cm"]}
    try:
        with TemporaryDirectory(dir=path.parent) as workdir:
            prepared = Path(workdir) / ("quiz-" + path.name)
            _for_destination(path, prepared, metadata, section["number"])
            _restore_wizard(site, prepared, metadata, progress, mark_write)
    finally:
        # A restore can leave its own browser session with a stale view of the course
        # (restore.py, measured 2026-08-11). Later jobs on this host start a new session.
        moodle_direct.forget(host=urlsplit(site.origin).hostname)
    progress("Checking the restored quiz in Moodle…")
    deadline = monotonic() + 180
    state = site.state()
    while {str(cm["id"]) for cm in state["cm"]} == baseline and monotonic() < deadline:
        site.page.wait_for_timeout(4000)
        state = site.state()
    all_ids = {str(cm["id"]) for cm in state["cm"]}
    new = [cm for cm in state["cm"] if str(cm["id"]) not in baseline]
    require(baseline <= all_ids and len(new) == 1, "Moodle did not verify exactly one added activity.")
    quiz = new[0]
    require(quiz["module"] == "quiz" and str(quiz["sectionid"]) == section["id"]
            and not quiz["visible"] and clean(unescape(quiz["name"])) == metadata["title"],
            "Moodle did not verify the restored quiz's title, tab and visibility.")
    cmid = str(quiz["id"])
    editor = site.request(f"{QUIZ_EDITOR}?cmid={cmid}")
    slots = site.page.evaluate("""({html, cmid, course}) => {
        const doc = new DOMParser().parseFromString(html, 'text/html');
        if (!doc.body.classList.contains('cmid-' + cmid) || !doc.body.classList.contains('course-' + course)) return -1;
        return doc.querySelectorAll('li[id^="slot-"]').length;
    }""", {"html": editor.text(), "cmid": cmid, "course": site.course_id})
    require(slots == metadata["slots"], "Moodle did not verify the number of quiz slots in the backup.")
    return {"id": cmid, "name": metadata["title"], "section": name, "slots": slots, "hidden": True}
