"""Resuming a syllabus build that stopped between, or during, its steps (task 10, December 13, 2026).

A build saves a checkpoint after every verified step: how many steps are done, the course
fingerprint, and an inventory of the course's tabs and activities. Continuing compares Moodle
with that checkpoint:

* **Same fingerprint:** nothing happened after the last verified step. The next step runs.
* **One new tab that is exactly the next step** (same name, hidden as approved, empty): the
  step finished but was not recorded, because MUS+AI stopped in between. It is adopted.
* **One new activity that is the next step:** activities are made in several saves (content,
  files, questions, chapters), so a stopped one may be half made. It is never adopted: the
  professor deletes it in Moodle, and Continue then makes it again from the start.
* **Anything else** (something removed, renamed, hidden, or several new things): refused. The
  professor checks the course and requests a new proposal.

Pure functions over plain dicts, so every case is tested without a browser.
"""

from html import unescape

from musai.coursebuild import activity_catalog
from musai.coursebuild.content_agent import clean


class ResumeRefused(Exception):
    """Continuing is not safe. `keep` says whether Continue may be tried again after a fix."""

    def __init__(self, message: str, *, keep: bool = False):
        super().__init__(message)
        self.keep = keep


def inventory(state: dict) -> dict:
    """The tabs and activities of a `core_courseformat_get_state` reply, keyed by Moodle id."""
    return {
        "sections": {str(s["id"]): {"name": clean(unescape(s.get("rawtitle") or s["title"])),
                                    "visible": bool(s["visible"]), "modules": len(s.get("cmlist") or ())}
                     for s in state["section"] if not s.get("component")},
        "modules": {str(cm["id"]): {"module": cm["module"], "name": clean(unescape(cm["name"])),
                                    "section": str(cm["sectionid"]), "visible": bool(cm.get("visible"))}
                    for cm in state["cm"]},
    }


def _same(saved: dict, now: dict, *, ignore=()) -> bool:
    return {k: v for k, v in saved.items() if k not in ignore} == {k: v for k, v in now.items() if k not in ignore}


def reconcile(saved: dict, now: dict, action, *, hidden: bool) -> dict:
    """What Moodle shows after the checkpoint, as the completed entry to adopt.

    Called only when the fingerprint changed. Raises `ResumeRefused` when continuing is unsafe.
    """
    if not saved:
        raise ResumeRefused("Moodle differs from the last verified step. Check the course before "
                            "requesting a new proposal.")
    removed = (saved["sections"].keys() - now["sections"].keys()) | (saved["modules"].keys() - now["modules"].keys())
    if removed:
        raise ResumeRefused("Something MUS+AI already verified is no longer in Moodle. Check the course "
                            "before requesting a new proposal.")
    changed = [key for key in saved["sections"]
               if not _same(saved["sections"][key], now["sections"][key], ignore=("modules",))]
    changed += [key for key in saved["modules"] if not _same(saved["modules"][key], now["modules"][key])]
    if changed:
        raise ResumeRefused("A tab or activity changed in Moodle after the last verified step. Check the course "
                            "before requesting a new proposal.")
    new_sections = [key for key in now["sections"] if key not in saved["sections"]]
    new_modules = [key for key in now["modules"] if key not in saved["modules"]]
    if not new_sections and not new_modules:
        raise ResumeRefused("Moodle differs from the last verified step. Check the course before "
                            "requesting a new proposal.")
    wanted = (action.name or "").casefold()
    if len(new_sections) == 1 and not new_modules and action.kind == "section":
        key = new_sections[0]
        tab = now["sections"][key]
        if tab["name"].casefold() == wanted:
            if tab["visible"] == (not hidden) and tab["modules"] == 0:
                return {"kind": "section", "id": key, "name": action.name, "hidden": hidden, "adopted": True}
            raise ResumeRefused(f"MUS+AI stopped while adding the tab «{tab['name']}». Delete that tab in "
                                "Moodle, then press Continue.", keep=True)
    if len(new_modules) == 1 and not new_sections and action.kind in activity_catalog.MODULES:
        item = now["modules"][new_modules[0]]
        if (item["module"] == activity_catalog.MODULES[action.kind] and item["name"].casefold() == wanted
                and item["section"] == str(action.section_id or "")):
            raise ResumeRefused(f"MUS+AI stopped while creating «{item['name']}». Delete that hidden "
                                "activity in Moodle, then press Continue.", keep=True)
    raise ResumeRefused("Moodle changed in more than one place after the last verified step. Check the course "
                        "before requesting a new proposal.")
