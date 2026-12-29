"""Changes to what a course already has, several in one plan: hide, show, rename and move (December 23, 2026).

Gemini only names tabs and activities. What they are, where they are and what would change comes from Moodle, so the
card lists exactly what is written. Each change is read back in Moodle; what Moodle did not take is named, never assumed.
"""
from __future__ import annotations

import re
from html import unescape

#: Order inside one plan, whatever order Gemini wrote: names first, then places, then settings, and what students see
#: last, so an activity moved out of a hidden tab can be shown in the same plan.
ORDER = ("rename", "rename_tab", "move_tab", "move", "move_quiz", "edit_quiz", "edit_label", "show", "hide")
#: Kinds that hold a list of things (`targets` or `renames`).
MANY = ("hide", "show", "move", "rename")
#: At the end of the course, for `move_tab`.
LAST = "end"
BATCH = 25

EDITING_OFF = ("Editing isn't turned on for this course, so here I can only change a quiz's dates, time limit or attempts. "
               "To create or change content, open one of your own courses, or add Capacitación in Settings.")
UNKNOWN = ("One of the things to change isn't in this course, or its name is repeated. Ask again, naming it with its tab "
           "as they appear in Moodle.")
GENERAL = "The course's general section cannot be hidden or removed."
IN_HIDDEN_TAB = "“{name}” is in “{tab}”, a tab hidden from students. Ask me to show that tab too."
ALL_VISIBLE, ALL_HIDDEN = "All of that is already visible.", "All of that is already hidden."
LABELS = "A label has no name of its own: it shows its text. Tell me what its text should say instead."
ONLY_LABELS = "I can only change the text of a label, not of other activities. Edit “{name}” in Moodle."
SUBSECTIONS = "MUS+AI can't move or rename subsections yet. Do it in Moodle."
SAME_NAMES = "Two things in “{tab}” would have the same name, “{name}”. Choose different names."
SAME_TABS = "Two tabs would have the same name, “{name}”. Choose different names."
SAME_NAME = "Those already have the names you asked for."
NO_TAB = "Choose one tab of this course to move them to."
THERE_ALREADY = "That is already the order it has."
VISIBLE, HIDDEN = "It is already visible.", "It is already hidden."
BOTH_WAYS = "The plan both hides and shows the same thing. Ask again, saying what students should see."
ALONE = ("Deleting and backups go on their own, because you confirm them in another way. Ask for the other changes first, "
         "and then for that.")
WORDS = (EDITING_OFF, UNKNOWN, GENERAL, IN_HIDDEN_TAB, ALL_VISIBLE, ALL_HIDDEN, LABELS, ONLY_LABELS, SUBSECTIONS, SAME_NAMES,
         SAME_TABS, SAME_NAME, NO_TAB, THERE_ALREADY, VISIBLE, HIDDEN, BOTH_WAYS, ALONE)


# ── What Gemini sends ───────────────────────────────────────────────────────────────────────────────────────────────

def fold(data: dict) -> dict:
    """One shape per kind: hide and show keep `target` for one thing and `targets` for several; move and rename always
    use their lists. Gemini fills fields it doesn't need, and nothing else of those is read."""
    kind = data.get("kind")
    targets = [target for target in data.get("targets") or [] if target]
    named = list(dict.fromkeys([*targets, *([data["target"]] if data.get("target") else [])]))
    keep = {key: data[key] for key in ("kind", "affected", "kept") if key in data}
    if kind in ("hide", "show"):
        if len(named) == 1 and named[0] != "course":
            return {**{key: value for key, value in data.items() if key != "targets"}, "target": named[0]}
        return {**keep, "targets": named}
    if kind == "move":
        return {**keep, "targets": named,
                **{key: data[key] for key in ("section", "section_id", "before", "before_name") if data.get(key)}}
    renames = [pair for pair in data.get("renames") or [] if isinstance(pair, dict) and pair.get("target")]
    if not renames and data.get("target") and data.get("name"):
        renames = [{"target": data["target"], "name": data["name"]}]
    return {**keep, "renames": renames}


def gather(actions: list[dict]) -> list[dict]:
    """The same change asked in several actions is one change: one line on the card, one step in Moodle."""
    result, at = [], {}
    # Each label is read and written on its own: one action each, whatever way they were listed.
    actions = [one for action in actions for one in (
        [action] if action.get("kind") != "edit_label" or action.get("edits") else
        [{"kind": "edit_label", "target": target, "section": action.get("section")}
         for target in dict.fromkeys([*(action.get("targets") or []), *([action["target"]] if action.get("target") else [])])]
        or [action])]
    seen = set()
    actions = [action for action in actions if action.get("kind") != "edit_label" or not (
        action.get("target") in seen or seen.add(action.get("target")))]
    # "Create a tab before Week 2" comes as one action (Gemini, December 23, 2026): a new tab, and then its place.
    placed = [action for action in actions if action.get("kind") == "section" and action.get("before")]
    actions = [{key: value for key, value in action.items() if key != "before"} if action in placed else action
               for action in actions]
    new = {action.get("name") for action in actions if action.get("kind") == "section"}
    actions = [action for action in actions if not (  # a new tab is already the last one
        action.get("kind") == "move_tab" and action.get("target") in new and action.get("before") == LAST)]
    asked = {action.get("target") for action in actions if action.get("kind") == "move_tab"}
    actions += [{"kind": "move_tab", "target": action.get("name"), "before": action["before"]} for action in placed
                if action.get("name") not in asked and action["before"] != LAST]
    for action in actions:
        kind = action.get("kind")
        if kind == "rename_tab" and sum(other.get("kind") in ("rename_tab", "rename") for other in actions) > 1:
            action, kind = {"kind": "rename", "target": action.get("target"), "name": action.get("name")}, "rename"
        if kind not in MANY:
            result.append(action)
            continue
        action = fold(action)
        key = (kind, action.get("section"), action.get("before")) if kind == "move" else kind
        if key not in at:
            at[key] = len(result)
            result.append(action)
            continue
        first = result[at[key]]
        field = "renames" if kind == "rename" else "targets"
        both = [*(first.get(field) or ([first["target"]] if first.get("target") else [])),
                *(action.get(field) or ([action["target"]] if action.get("target") else []))]
        result[at[key]] = {"kind": kind, **({name: first[name] for name in ("section", "before") if first.get(name)}),
                           field: both}
    return result


# ── What it means in this course ────────────────────────────────────────────────────────────────────────────────────

class Course:
    """The course as it will be while the plan is resolved: new tabs, new names and new places included."""

    def __init__(self, snapshot, sections=None):
        from musai.coursebuild.content_agent import ReviewError, clean, refuse_above_tabs

        self.refuse, self.clean = ReviewError, clean
        #: Refuses the general section of a course that shows it above its tabs.
        self.inside_tabs = lambda tab: refuse_above_tabs(tab, snapshot)
        # A tab this plan creates has no id in Moodle yet: "new:" stands for it here only.
        # `was` is the name in Moodle now: a plan that renames a tab may still call it that.
        self.tabs = [{"number": None, "modules": [], **tab, "id": tab["id"] or f"new:{tab['name']}", "was": tab["name"]}
                     for tab in (sections or snapshot["sections"])]
        self.items = [{**item, "was": item["name"]} for item in snapshot.get("activities", [])]
        if not snapshot.get("introduction_authoring"):
            raise ReviewError(EDITING_OFF)

    def _find(self, records, prefix, reference, why):
        if reference.startswith(prefix):
            found = [record for record in records if prefix + record["id"] == reference]
        else:
            found = next((same for key in ("was", "name")
                          if (same := [record for record in records if record[key].casefold() == reference.casefold()])), [])
        if len(found) != 1:
            raise self.refuse(why)
        return found[0]

    def tab(self, reference, why=UNKNOWN):
        return self._find(self.tabs, "section:", reference, why)

    def item(self, reference):
        return self._find(self.items, "activity:", re.sub(r"^quiz:", "activity:", reference), UNKNOWN)

    def names_tab(self, reference):
        return reference.startswith("section:") or (not reference.startswith(("activity:", "quiz:")) and any(
            reference.casefold() in (tab["was"].casefold(), tab["name"].casefold()) for tab in self.tabs))

    def home(self, item):
        return next((tab for tab in self.tabs if tab["id"] == item["section"]), None)

    def inside(self, tab):
        """A tab's activities, in the order students see them."""
        order = {cmid: place for place, cmid in enumerate(tab.get("modules") or [])}
        return sorted((item for item in self.items if item["section"] == tab["id"]),
                      key=lambda item: order.get(item["id"], len(order)))

    def entry(self, record, kind):
        if kind == "section":
            return {"type": "section", "id": record["id"], "name": record["name"]}
        tab = self.home(record)
        return {"type": "activity", "id": record["id"], "name": record["name"], "module": record["module"],
                "tab_id": tab["id"] if tab else "", "tab": tab["name"] if tab else ""}

    def in_order(self, items):
        places = {item["id"]: place for place, item in enumerate(
            item for tab in self.tabs for item in self.inside(tab))}
        return sorted(items, key=lambda item: places.get(item["id"], len(places)))


def is_new(tab) -> bool:
    return tab["id"].startswith("new:")


def resolve(action, course: Course) -> None:
    """Fill in what one action changes, or say why it can't be done."""
    {"hide": _visibility, "show": _visibility, "rename": _rename, "move": _move, "move_tab": _move_tab,
     "edit_label": _edit_label}[action.kind](action, course)


def _edit_label(action, course):
    """Which label it is. Its text is read in Moodle afterwards (`routes_content._label_edits`)."""
    from musai.coursebuild.content_agent import _show_real_tab

    if course.names_tab(action.target):
        raise course.refuse(UNKNOWN)
    item = course.item(action.target)
    if item["module"] != "label":
        raise course.refuse(ONLY_LABELS.format(name=item["name"]))
    action.affected, action.name = [course.entry(item, "activity")], None
    _show_real_tab(action, item, {"sections": course.tabs})


def _visibility(action, course):
    from musai.coursebuild.content_agent import _show_real_tab

    showing = action.kind == "show"
    tabs, items = {}, {}
    for target in action.targets or [action.target]:
        if target.casefold() == "course":
            tabs.update({tab["id"]: tab for tab in course.tabs if tab["number"] != 0 and not is_new(tab)})
        elif course.names_tab(target):
            tab = course.tab(target)
            if tab["number"] == 0:  # among others it stays as it is, and the card says so
                if len(action.targets) < 2:
                    raise course.refuse(GENERAL)
                action.kept = [{**course.entry(tab, "section"), "why": "general"}]
                continue
            tabs[tab["id"]] = tab
        else:
            item = course.item(target)
            items[item["id"]] = item
    changing = [tab for tab in course.tabs if tab["id"] in tabs and bool(tab["visible"]) != showing]
    moving = []
    for item in course.in_order(items.values()):
        home = course.home(item)
        if home and home["id"] in tabs and not showing:
            continue  # hidden with its tab
        if showing and home and not home["visible"] and home["id"] not in tabs:
            raise course.refuse(IN_HIDDEN_TAB.format(name=item["name"], tab=home["name"]))
        if bool(item["visible"]) != showing:
            moving.append(item)
    if not changing and not moving:
        raise course.refuse((ALL_VISIBLE if showing else ALL_HIDDEN) if action.targets else
                            (VISIBLE if showing else HIDDEN))
    action.affected = [*(course.entry(tab, "section") for tab in changing), *(course.entry(item, "activity") for item in moving)]
    if moving and not action.targets:
        _show_real_tab(action, moving[0], {"sections": course.tabs})
    else:
        action.section = action.section_id = None
    action.name = None
    for tab in changing:
        tab["visible"] = showing
    for item in moving:
        item["visible"] = showing


def _rename(action, course):
    changes = {}
    for pair in action.renames:
        wanted = course.clean(pair.name)
        if course.names_tab(pair.target):
            record, kind = course.tab(pair.target), "section"
        else:
            record, kind = course.item(pair.target), "activity"
            if record["module"] in ("label", "subsection"):
                raise course.refuse(LABELS if record["module"] == "label" else SUBSECTIONS)
        if record["name"] != wanted:
            changes[kind, record["id"]] = (record, wanted, course.entry(record, kind))
    if not changes:
        raise course.refuse(SAME_NAME)
    for record, wanted, _ in changes.values():
        record["name"] = wanted
    for (kind, _), (record, wanted, _entry) in changes.items():
        if kind == "section":
            if sum(tab["name"].casefold() == wanted.casefold() for tab in course.tabs) > 1:
                raise course.refuse(SAME_TABS.format(name=wanted))
        elif sum(other["section"] == record["section"] and other["module"] == record["module"]
                 and other["name"].casefold() == wanted.casefold() for other in course.items) > 1:
            home = course.home(record)
            raise course.refuse(SAME_NAMES.format(tab=home["name"] if home else "", name=wanted))
    action.affected = [{**entry, "to": wanted} for _, wanted, entry in changes.values()]


def _move(action, course):
    reference = f"section:{action.section_id}" if action.section_id else action.section or ""
    if not reference and action.before:
        reference = f"section:{course.item(action.before)['section']}"
    tab = course.tab(reference, NO_TAB)
    course.inside_tabs(tab)
    items = course.in_order({item["id"]: item for item in map(course.item, action.targets)}.values())
    if any(item["module"] == "subsection" for item in items):
        raise course.refuse(SUBSECTIONS)
    moving = {item["id"] for item in items}
    before = course.item(action.before) if action.before else None
    if before and (before["section"] != tab["id"] or before["id"] in moving):
        raise course.refuse(UNKNOWN)
    was = [item["id"] for item in course.inside(tab)]
    now = [cmid for cmid in was if cmid not in moving]
    place = now.index(before["id"]) if before else len(now)
    now[place:place] = [item["id"] for item in items]
    if now == was:
        raise course.refuse(THERE_ALREADY)
    action.affected = [{**course.entry(item, "activity"), **({"hides": "yes"} if item["visible"] and not tab["visible"] else {})}
                       for item in items]
    action.section, action.section_id = tab["name"], None if is_new(tab) else tab["id"]
    action.before = f"activity:{before['id']}" if before else None
    action.before_name = before["name"] if before else None
    for item in items:
        home = course.home(item)
        if home and home is not tab:
            home["modules"] = [cmid for cmid in home.get("modules") or [] if cmid != item["id"]]
        item["section"], item["visible"] = tab["id"], item["visible"] and tab["visible"]
    tab["modules"] = now


def _move_tab(action, course):
    """A tab goes right before another one, or to the end. `first` is the place after the general section."""
    tab = course.tab(action.target)
    if tab["number"] == 0:
        raise course.refuse(NO_TAB)
    others = [other for other in course.tabs if other["number"] != 0 and other is not tab and not is_new(other)]
    if action.first:
        before = others[0] if others else None
    elif action.before == LAST:
        before = None
    else:
        before = course.tab(action.before or "")
        if before["number"] == 0:
            before = others[0] if others else None
    now = [other for other in course.tabs if other is not tab]
    now.insert(next((n for n, other in enumerate(now) if other is before), len(now)), tab)
    if before is tab or [other["id"] for other in now] == [other["id"] for other in course.tabs]:
        raise course.refuse(THERE_ALREADY)
    action.affected = [{**course.entry(tab, "section"), **({"id": ""} if is_new(tab) else {})}]  # its id comes when it exists
    action.before = f"section:{before['id']}" if before else LAST
    action.before_name = before["name"] if before else None
    action.first, action.section, action.section_id, action.name = False, None, None, None
    course.tabs = now


def check(actions, refuse) -> None:
    """What one plan can't say at the same time."""
    seen = {kind: {target for action in actions if action.kind == kind for target in action.targets or [action.target]}
            for kind in ("hide", "show")}
    if seen["hide"] & seen["show"]:
        raise refuse(BOTH_WAYS)


# ── In Moodle ───────────────────────────────────────────────────────────────────────────────────────────────────────

def _groups(ids):
    return [ids[start:start + BATCH] for start in range(0, len(ids), BATCH)]


def _seen(state):
    """What Moodle lists now, by id."""
    from musai.coursebuild.content_agent import clean

    tabs = {str(s["id"]): {"name": clean(unescape(s.get("rawtitle") or s.get("title") or "")), "visible": bool(s.get("visible")),
                           "items": [str(cmid) for cmid in s.get("cmlist") or []]} for s in state["section"]}
    items = {str(cm["id"]): {"name": clean(unescape(cm["name"])), "visible": bool(cm.get("visible")),
                             "tab": str(cm["sectionid"])} for cm in state["cm"]}
    return tabs, items


def _allowed(site):
    from musai.coursebuild.content_agent import PILOT_COURSE
    from musai.coursebuild.content_moodle import require

    require(site.authoring or site.course_id == PILOT_COURSE, "Changing content is not available in this course.")
    return require


def _result(site, event, affected, done, **more):
    """`left` names what Moodle did not take; a plan that changed nothing is an error."""
    from musai.coursebuild.content_moodle import MoodleSourceError

    left = [entry["name"] for entry in affected if entry["id"] not in done]
    if len(left) == len(affected):
        raise MoodleSourceError("Moodle could not verify the change.")
    first = next(entry for entry in affected if entry["id"] in done)
    site.event(event, count=len(done), left=len(left))
    return {"count": len(done), "left": left, "name": first.get("to") or first["name"],
            **({"id": first["id"]} if len(affected) == 1 else {}), **more}


def set_visibility(site, action, *, progress) -> dict:
    require = _allowed(site)
    showing = action.kind == "show"
    tabs, items = _seen(site.state())
    here = {**tabs, **items}
    require(all(entry["id"] in here and here[entry["id"]]["name"] == entry["name"] for entry in action.affected),
            "The Moodle course changed. Request a new proposal.")
    ids = {kind: [entry["id"] for entry in action.affected if entry["type"] == kind] for kind in ("section", "activity")}
    # Tabs first: showing one also brings back what was visible in it, and hiding one hides all of it.
    for kind, name in (("section", "section"), ("activity", "cm")):
        for batch in _groups(ids[kind]):
            progress("Showing it to students…" if showing else "Hiding it from students…")
            site.ajax("core_courseformat_update_course", action=f"{name}_{'show' if showing else 'hide'}", ids=[int(i) for i in batch])
    tabs, items = _seen(site.state())
    here = {**tabs, **items}
    done = {entry["id"] for entry in action.affected if here.get(entry["id"], {}).get("visible") is showing}
    # Showing a tab brings back only what students saw in it before: the rest is named.
    still = [items[cmid]["name"] for tab in ids["section"] if showing and tab in tabs for cmid in tabs[tab]["items"]
             if cmid in items and not items[cmid]["visible"]]
    return _result(site, "visibility_verified", action.affected, done, visible=showing, **({"still_hidden": still} if still else {}))


def rename(site, action, *, progress) -> dict:
    """Tabs through their form, activities through the pencil Moodle shows next to each name."""
    from musai.coursebuild.content_moodle import SECTION_FORM

    require = _allowed(site)
    tabs, items = _seen(site.state())
    total = len(action.affected)
    for number, entry in enumerate(action.affected):
        progress(f"Changing the names: {number} of {total} done…")
        here = (tabs if entry["type"] == "section" else items).get(entry["id"])
        require(here is not None and here["name"] == entry["name"], "The Moodle course changed. Request a new proposal.")
        if entry["type"] == "section":
            target = {"id": entry["id"], "course": site.course_id}
            site.submit(SECTION_FORM, site.form(f"{SECTION_FORM}?id={entry['id']}", target), {"name": entry["to"]}, "submitbutton")
        else:
            site.call("core_update_inplace_editable", component="core_course", itemtype="activityname",
                      itemid=entry["id"], value=entry["to"])
    tabs, items = _seen(site.state())
    here = {**tabs, **items}
    done = {entry["id"] for entry in action.affected if here.get(entry["id"], {}).get("name") == entry["to"]}
    return _result(site, "rename_verified", action.affected, done,
                   **({"was": action.affected[0]["name"]} if len(action.affected) == 1 else {}))


def move(site, action, *, progress) -> dict:
    """All together first, in one request. Moodle can sort a group its own way (seen in the English courses, December
    24, 2026): then they go again one by one, the last one first. In a visible tab Moodle can bring back what a hidden
    tab hid: whatever students could not see before stays hidden."""
    require = _allowed(site)
    tabs, items = _seen(site.state())
    ids = [entry["id"] for entry in action.affected]
    before = (action.before or "").removeprefix("activity:")
    require(action.section_id in tabs and all(cmid in items for cmid in ids) and (not before or before in items),
            "The Moodle course changed. Request a new proposal.")
    wanted = [cmid for cmid in tabs[action.section_id]["items"] if cmid not in ids]
    place = wanted.index(before) if before else len(wanted)
    wanted[place:place] = ids
    unseen = [cmid for cmid in ids if not items[cmid]["visible"] or not tabs[items[cmid]["tab"]]["visible"]]
    progress("Moving the activities…")
    site.ajax("core_courseformat_update_course", action="cm_move", ids=[int(cmid) for cmid in ids],
              targetsectionid=int(action.section_id), **({"targetcmid": int(before)} if before else {}))
    tabs, items = _seen(site.state())
    if len(ids) > 1 and all(items.get(cmid, {}).get("tab") == action.section_id for cmid in ids) and tabs[action.section_id]["items"] != wanted:
        after = before
        for cmid in reversed(ids):
            site.ajax("core_courseformat_update_course", action="cm_move", ids=[int(cmid)],
                      targetsectionid=int(action.section_id), **({"targetcmid": int(after)} if after else {}))
            after = cmid
        tabs, items = _seen(site.state())
    if revealed := [cmid for cmid in unseen if cmid in items and items[cmid]["visible"] and tabs[items[cmid]["tab"]]["visible"]]:
        site.ajax("core_courseformat_update_course", action="cm_hide", ids=[int(cmid) for cmid in revealed])
        tabs, items = _seen(site.state())
        require(not any(items[cmid]["visible"] for cmid in revealed), "Moodle could not verify the new visibility.")
    done = {cmid for cmid in ids if items.get(cmid, {}).get("tab") == action.section_id}
    if len(done) == len(ids):
        require(tabs[action.section_id]["items"] == wanted, "Moodle could not verify the new order.")
    return _result(site, "move_verified", action.affected, done, tab=action.section, tab_id=action.section_id)


def move_tab(site, action) -> dict:
    require = _allowed(site)
    order = [str(s["id"]) for s in sorted(site.state()["section"], key=lambda s: int(s["number"]))]
    tab = action.affected[0]["id"]
    before = None if action.before == LAST else (action.before or "").removeprefix("section:")
    require(tab in order and (before is None or before in order), "The Moodle course changed. Request a new proposal.")
    wanted = [other for other in order if other != tab]
    place = wanted.index(before) if before else len(wanted)
    require(place > 0, "The Moodle course changed. Request a new proposal.")
    wanted.insert(place, tab)
    if wanted != order:
        site.ajax("core_courseformat_update_course", action="section_move_after", ids=[int(tab)], targetsectionid=int(wanted[place - 1]))
    now = [str(s["id"]) for s in sorted(site.state()["section"], key=lambda s: int(s["number"]))]
    require(now == wanted, "Moodle could not verify the new tab order.")
    site.event("tab_move_verified", section_id=tab)
    return {"id": tab, "name": action.affected[0]["name"]}
