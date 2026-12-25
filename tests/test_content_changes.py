"""Several changes in one request, and moving any activity: hide, show, rename and move, each read back in Moodle
(December 23, 2026)."""
import html
import json
import re
from contextlib import contextmanager

import pytest
from sqlmodel import Session, select

from musai.ai import gemini
from musai.assistant import course_history
from musai.config import settings
from musai.coursebuild import content_agent, content_changes, content_history, content_moodle
from musai.models import AuditLog
from musai.web import routes_content
from tests.test_content_assistant import authoring_snapshot, pilot, wait  # noqa: F401  (fixture)

TABS = [("9000", "General", True), ("9001", "Week 1", True), ("9002", "Week 2", True), ("9003", "Drafts", False)]
ITEMS = [("30", "Avisos", "forum", "9000", True), ("31", "Tarea 1", "assign", "9001", True),
         ("32", "Quiz 1", "quiz", "9001", True), ("33", "Tarea 2", "assign", "9002", True),
         ("34", "Notas", "page", "9002", False), ("35", "Bienvenida", "label", "9002", True),
         ("36", "Quiz 2", "quiz", "9003", False), ("37", "Quiz 3", "quiz", "9003", False)]


class FakeMoodle(content_moodle.ContentMoodle):
    """What Moodle did in the test course: a hidden tab hides its activities and gives back what was visible, and an
    activity that leaves a hidden tab for a visible one recovers what it was."""

    def __init__(self, *, ignores=(), sorts=False):
        super().__init__(None, "https://capacitacion.uach.mx", 162, "key")
        self.authoring, self.calls, self.ignores, self.sorts = True, [], set(ignores), sorts
        self.tabs = [{"id": i, "name": n, "visible": v} for i, n, v in TABS]
        self.items = [{"id": i, "name": n, "module": m, "tab": s, "visible": v, "old": True if i == "36" else v}
                      for i, n, m, s, v in ITEMS]

    def inside(self, tab):
        return [item["id"] for item in self.items if item["tab"] == tab]

    def snapshot(self):
        return {**authoring_snapshot(), "backup_activities": [], "pilot": False,
                "sections": [{"id": t["id"], "name": t["name"], "number": n, "visible": t["visible"], "modules": self.inside(t["id"])}
                             for n, t in enumerate(self.tabs)],
                "quizzes": [{"id": i["id"], "name": i["name"], "section": i["tab"]} for i in self.items if i["module"] == "quiz"],
                "activities": [{"id": i["id"], "name": i["name"], "module": i["module"], "section": i["tab"],
                                "visible": i["visible"]} for i in self.items]}

    def state(self):
        return {"section": [{"id": int(t["id"]), "number": n, "title": t["name"], "visible": t["visible"],
                             "cmlist": self.inside(t["id"])} for n, t in enumerate(self.tabs)],
                "cm": [{"id": int(i["id"]), "name": html.escape(i["name"]), "module": i["module"], "sectionid": i["tab"],
                        "visible": i["visible"]} for i in self.items]}

    def ajax(self, method, **args):
        action, ids = args["action"], [str(i) for i in args["ids"] if str(i) not in self.ignores]
        self.calls.append((action, args["ids"], *([args.get("targetcmid")] if action == "cm_move" else [])))
        tab_of = {t["id"]: t for t in self.tabs}
        if action in ("cm_hide", "cm_show"):
            for item in self.items:
                if item["id"] in ids:
                    item["visible"] = item["old"] = action == "cm_show"
        elif action in ("section_hide", "section_show"):
            for tab in ids:
                tab_of[tab]["visible"] = action == "section_show"
                for item in self.items:
                    if item["tab"] == tab:
                        if action == "section_hide":
                            item["old"], item["visible"] = item["visible"], False
                        else:
                            item["visible"] = item["old"]
        elif action == "cm_move":
            to = str(args["targetsectionid"])
            moving = [item for item in self.items if item["id"] in ids][::-1 if self.sorts else 1]
            self.items = [item for item in self.items if item["id"] not in ids]
            place = next((n for n, item in enumerate(self.items) if item["id"] == str(args.get("targetcmid"))), len(self.items))
            for item in moving:
                if item["tab"] != to:
                    if not tab_of[to]["visible"] and item["visible"]:
                        item["old"], item["visible"] = True, False
                    elif tab_of[to]["visible"] and not item["visible"]:
                        item["visible"] = item["old"]
                item["tab"] = to
            self.items[place:place] = moving
        elif action == "section_move_after":
            tab = tab_of[ids[0]]
            self.tabs.remove(tab)
            self.tabs.insert(self.tabs.index(tab_of[str(args["targetsectionid"])]) + 1, tab)

    def call(self, method, **args):
        assert method == "core_update_inplace_editable" and args["itemtype"] == "activityname"
        self.calls.append(("name", args["itemid"], args["value"]))
        next(item for item in self.items if item["id"] == args["itemid"])["name"] = args["value"]

    def form(self, path, target, **_):
        return {"data": {}, "controls": {}, "id": target["id"]}

    def submit(self, path, form, changes, button, **_):
        self.calls.append(("tab name", form["id"], changes["name"]))
        next(t for t in self.tabs if t["id"] == form["id"])["name"] = changes["name"]

    def section(self, name, *, hidden, progress):
        self.tabs.append({"id": "9100", "name": name, "visible": not hidden})
        self.calls.append(("new tab", name))
        return {"id": "9100", "name": name, "hidden": hidden}

    def see(self, cmid):
        return next(item for item in self.items if item["id"] == cmid)["visible"]


def _plan(*actions, site=None):
    text = json.dumps({"message": "Ready", "actions": list(actions)})
    return content_agent.validated(text, (site or FakeMoodle()).snapshot(), hidden=True).actions


def _ids(action):
    return [entry["id"] for entry in action.affected]


def _refused(why, *actions):
    with pytest.raises(content_agent.ReviewError, match=re.escape(why) if isinstance(why, str) else why):
        _plan(*actions)


# ── The plan ────────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("actions, kinds, ids", [
    # One action with a list, or one action each: the same plan.
    ([{"kind": "hide", "targets": ["activity:32", "activity:33"]}], ["hide"], [["32", "33"]]),
    ([{"kind": "hide", "target": "quiz:32"}, {"kind": "hide", "target": "activity:33", "name": "Tarea 2"}], ["hide"], [["32", "33"]]),
    # A tab hides all of it, so its activities aren't listed twice; what is already hidden isn't listed at all.
    ([{"kind": "hide", "targets": ["section:9002", "activity:33", "activity:34", "activity:31"]}], ["hide"], [["9002", "31"]]),
    ([{"kind": "hide", "targets": ["course"]}], ["hide"], [["9001", "9002"]]),
    ([{"kind": "show", "targets": ["course"]}], ["show"], [["9003"]]),
    ([{"kind": "show", "targets": ["section:9003", "activity:36", "activity:37", "activity:34"]}], ["show"], [["9003", "34", "36", "37"]]),
    # The plan's own order: names, places, and what students see last.
    ([{"kind": "show", "target": "activity:36"}, {"kind": "move", "target": "activity:36", "section": "section:9001"},
      {"kind": "rename", "renames": [{"target": "activity:36", "name": "Repaso"}]}], ["rename", "move", "show"], [["36"]] * 3),
    ([{"kind": "move", "target": "activity:31", "section": "section:9002"},
      {"kind": "move", "target": "activity:32", "section": "section:9002"}], ["move"], [["31", "32"]]),
])
def test_one_plan_holds_every_change(actions, kinds, ids):
    plan = _plan(*actions)
    assert [action.kind for action in plan] == kinds and [_ids(action) for action in plan] == ids


def test_a_saved_plan_checks_out_the_same_when_it_is_approved():
    site = FakeMoodle()
    actions = [{"kind": "hide", "targets": ["section:9002", "activity:31"]},
               {"kind": "move", "targets": ["activity:37", "activity:36"], "section": "Week 1", "before": "activity:32"},
               {"kind": "rename", "renames": [{"target": "section:9001", "name": "Semana 1"}, {"target": "quiz:32", "name": "Examen"}]},
               {"kind": "move_tab", "target": "section:9003", "first": True}]
    first = _plan(*actions, site=site)
    again = _plan(*[action.model_dump(mode="json") for action in first], site=site)
    assert [action.model_dump() for action in again] == [action.model_dump() for action in first]
    rename, tab, move, hide = first
    assert [(entry["name"], entry["to"]) for entry in rename.affected] == [("Week 1", "Semana 1"), ("Quiz 1", "Examen")]
    assert (tab.before, tab.before_name) == ("section:9001", "Semana 1")
    assert (move.section, move.before_name, _ids(move)) == ("Semana 1", "Examen", ["36", "37"])


@pytest.mark.parametrize("why, actions", [
    (content_changes.ALL_HIDDEN, [{"kind": "hide", "targets": ["activity:34", "section:9003"]}]),
    (content_changes.ALL_VISIBLE, [{"kind": "show", "targets": ["activity:31", "activity:33"]}]),
    (content_changes.GENERAL, [{"kind": "hide", "targets": ["section:9000"]}]),
    (content_changes.UNKNOWN, [{"kind": "hide", "targets": ["activity:31", "activity:999"]}]),
    ("“Quiz 2” is in “Drafts”, a tab hidden from students.", [{"kind": "show", "target": "activity:36"}]),
    (content_changes.LABELS, [{"kind": "rename", "target": "activity:35", "name": "Hola"}]),
    (content_changes.SAME_NAME, [{"kind": "rename", "target": "activity:31", "name": "Tarea 1"}]),
    ("would have the same name, “Quiz 3”", [{"kind": "rename", "target": "quiz:36", "name": "Quiz 3"}]),
    ("would have the same name, “Week 2”", [{"kind": "rename", "target": "section:9001", "name": "Week 2"}]),
    (content_changes.THERE_ALREADY, [{"kind": "move", "target": "activity:35", "section": "section:9002"}]),
    (content_changes.NO_TAB, [{"kind": "move", "target": "activity:35", "section": "Week 9"}]),
    (content_changes.THERE_ALREADY, [{"kind": "move_tab", "target": "section:9001", "first": True}]),
    (content_changes.NO_TAB, [{"kind": "move_tab", "target": "section:9000", "before": "end"}]),
    (content_changes.BOTH_WAYS, [{"kind": "hide", "target": "activity:31"}, {"kind": "show", "targets": ["activity:31", "activity:34"]}]),
    (content_changes.ALONE, [{"kind": "remove", "target": "activity:31"}, {"kind": "hide", "target": "activity:32"}]),
    (content_changes.ALONE, [{"kind": "backup_activity", "target": "activity:31"}, {"kind": "hide", "target": "activity:32"}]),
])
def test_what_cannot_be_done_is_said_before_the_card(why, actions):
    _refused(why, *actions)


def test_everything_but_one_tab_leaves_the_general_section():
    action = _plan({"kind": "hide", "targets": ["section:9000", "section:9001", "section:9003"]})[0]
    assert _ids(action) == ["9001"] and action.kept[0]["why"] == "general"


@pytest.mark.parametrize("tab, before", [({"before": "section:9002"}, "Week 2"), ({"first": True}, "Week 1"), ({"before": "end"}, None)])
def test_a_new_tab_can_say_its_place(tab, before):
    """What Gemini sent for "create a tab called Review, put it before Week 2" (live, December 23, 2026)."""
    plan = _plan({"kind": "section", "name": "Review", **tab}, {"kind": "move", "targets": ["activity:32"], "section": "Review"})
    if before is None:  # a new tab is already the last one
        assert [action.kind for action in plan] == ["section", "move"]
        return
    assert [action.kind for action in plan] == ["section", "move_tab", "move"] and plan[1].before_name == before


def test_names_can_be_swapped_and_a_course_without_editing_changes_nothing():
    swap = _plan({"kind": "rename", "renames": [{"target": "section:9001", "name": "Week 2"}, {"target": "section:9002", "name": "Week 1"}]})
    assert [entry["to"] for entry in swap[0].affected] == ["Week 2", "Week 1"]
    snapshot = {**FakeMoodle().snapshot(), "introduction_authoring": False}
    with pytest.raises(content_agent.ReviewError, match="Editing isn't turned on"):
        content_agent.validated(json.dumps({"message": "", "actions": [{"kind": "move", "target": "activity:31", "section": "section:9002"}]}),
                                snapshot, hidden=True)


@pytest.mark.parametrize("action", [{"kind": "rename", "renames": []}, {"kind": "move", "targets": ["activity:31"]},
                                    {"kind": "move", "section": "section:9001"}, {"kind": "hide"},
                                    {"kind": "rename", "renames": [{"target": "activity:31", "name": "  "}]}])
def test_an_incomplete_change_goes_back_to_gemini(action):
    with pytest.raises(content_agent.InvalidProposal):
        _plan(action)


def test_eight_new_things_at_most_but_many_changes():
    tabs = [{"kind": "section", "name": f"Unit {n}"} for n in range(9)]
    with pytest.raises(content_agent.InvalidProposal):
        _plan(*tabs)
    many = _plan(*tabs[:8], *({"kind": "rename_tab", "target": f"section:900{n}", "name": f"Semana {n}"} for n in (1, 2, 3)))
    assert [action.kind for action in many] == ["section"] * 8 + ["rename"] and len(many[-1].affected) == 3


def test_changes_are_never_approved_on_their_own_and_read_well_in_the_memory():
    text = json.dumps({"message": "Ready", "actions": [{"kind": "move", "targets": ["activity:31"], "section": "section:9002"},
                                                       {"kind": "rename", "target": "section:9001", "name": "Semana 1"}]})
    proposal = content_agent.validated(text, FakeMoodle().snapshot(), hidden=True)
    assert not content_agent.eligible_for_auto_approval(proposal, hidden=True)
    said = content_history.outcome({"result": {"proposal": proposal.model_dump(mode="json")}})
    assert 'rename "Week 1" to "Semana 1"' in said and 'move Tarea 1 to tab "Week 2"' in said


# ── Moodle ──────────────────────────────────────────────────────────────────────────────────────────────────────────

def _apply(site, *actions):
    saved = []
    for action in _plan(*actions, site=site):
        if action.kind == "move_tab":
            saved.append(content_changes.move_tab(site, action))
        else:
            write = {"hide": content_changes.set_visibility, "show": content_changes.set_visibility}.get(
                action.kind) or getattr(content_changes, action.kind)
            saved.append(write(site, action, progress=lambda message: None))
    return saved


def test_moving_never_shows_what_students_could_not_see():
    """Moodle gives back an activity's old visibility when it leaves a hidden tab. Nobody asked to show it."""
    site = FakeMoodle()
    saved = _apply(site, {"kind": "move", "targets": ["activity:36", "activity:37", "activity:33"], "section": "section:9001",
                          "before": "activity:32"})[0]
    assert site.inside("9001") == ["31", "33", "36", "37", "32"] and (saved["count"], saved["tab"]) == (3, "Week 1")
    assert not site.see("36") and not site.see("37") and site.see("33")
    assert site.calls == [("cm_move", [33, 36, 37], 32), ("cm_hide", [36])]


def test_a_moodle_that_sorts_a_group_its_own_way_still_ends_in_order():
    for before, end in (("activity:32", ["31", "33", "36", "37", "32"]), (None, ["31", "32", "33", "36", "37"])):
        site = FakeMoodle(sorts=True)
        saved = _apply(site, {"kind": "move", "targets": ["activity:33", "activity:36", "activity:37"], "section": "section:9001",
                              **({"before": before} if before else {})})[0]
        assert site.inside("9001") == end and saved["count"] == 3
        assert not site.see("36") and not site.see("37") and site.see("33")
        assert [call[1] for call in site.calls if call[0] == "cm_move"] == [[33, 36, 37], [37], [36], [33]]


def test_moving_into_a_hidden_tab_says_it_hides():
    site = FakeMoodle()
    action = _plan({"kind": "move", "target": "activity:33", "section": "section:9003"}, site=site)[0]
    assert action.affected[0]["hides"] == "yes"
    _apply(site, {"kind": "move", "target": "activity:33", "section": "section:9003"})
    assert site.inside("9003") == ["36", "37", "33"] and not site.see("33")


def test_showing_a_tab_names_what_stays_hidden_in_it():
    site = FakeMoodle()
    assert _apply(site, {"kind": "show", "target": "section:9003"})[0]["still_hidden"] == ["Quiz 3"]
    site = FakeMoodle()
    saved = _apply(site, {"kind": "show", "targets": ["section:9003", "activity:36", "activity:37"]})[0]
    assert "still_hidden" not in saved and saved["count"] == 3 and site.see("37")


def test_many_are_written_in_groups_and_what_moodle_skips_is_named(monkeypatch):
    monkeypatch.setattr(content_changes, "BATCH", 2)
    site = FakeMoodle(ignores=("33",))
    saved = _apply(site, {"kind": "hide", "targets": ["activity:31", "activity:32", "activity:33"]})[0]
    assert site.calls == [("cm_hide", [31, 32]), ("cm_hide", [33])]
    assert (saved["count"], saved["left"], saved["name"]) == (2, ["Tarea 2"], "Tarea 1")
    with pytest.raises(content_moodle.MoodleSourceError, match="could not verify"):
        _apply(FakeMoodle(ignores=("31",)), {"kind": "hide", "target": "activity:31"})


def test_names_and_places_of_tabs():
    site = FakeMoodle()
    saved = _apply(site, {"kind": "rename", "renames": [{"target": "section:9002", "name": "Semana 2 & más"},
                                                        {"target": "activity:33", "name": "Ensayo «final»"}]},
                   {"kind": "move_tab", "target": "section:9003", "before": "section:9001"})
    assert saved[0]["count"] == 2 and [tab["name"] for tab in site.tabs] == ["General", "Drafts", "Week 1", "Semana 2 & más"]
    assert site.calls[1] == ("name", "33", "Ensayo «final»")
    assert _apply(site, {"kind": "move_tab", "target": "section:9003", "before": "end"})[0]["name"] == "Drafts"
    assert [tab["id"] for tab in site.tabs] == ["9000", "9001", "9002", "9003"]


def test_a_course_that_changed_is_not_touched():
    site = FakeMoodle()
    plans = [_plan(action, site=site)[0] for action in (
        {"kind": "hide", "target": "activity:31"}, {"kind": "rename", "target": "activity:31", "name": "Otra"},
        {"kind": "move", "target": "activity:31", "section": "section:9002"})]
    site.items = [item for item in site.items if item["id"] != "31"]
    for action, write in zip(plans, (content_changes.set_visibility, content_changes.rename, content_changes.move)):
        with pytest.raises(content_moodle.MoodleSourceError, match="changed"):
            write(site, action, progress=lambda message: None)
    assert not site.calls


# ── The chat ────────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def chat(pilot, monkeypatch):  # noqa: F811
    client, engine, (professor_id, course_id, _), _, _ = pilot
    site, synced = FakeMoodle(), []

    @contextmanager
    def connect(*_, **__):
        yield site

    monkeypatch.setattr(routes_content.content_moodle, "connect", connect)
    monkeypatch.setattr(routes_content.activitysync, "after_write", lambda *args, **_: synced.append(args[3].id) or {"status": "synced"})
    csrf, base = routes_content._csrf(professor_id, course_id), f"/courses/{course_id}/content-assistant"

    def ask(*actions, prompt="Mueve los quizzes a otra pestaña"):
        monkeypatch.setattr(routes_content.gemini, "generate", lambda **_: gemini.AiResult(ok=True, text=json.dumps(
            {"message": "Here is the plan.", "actions": list(actions)})))
        client.post(base + "/propose", data={"csrf": csrf, "hidden": True, "prompt": prompt})
        return wait(settings.owner_email)

    def approve(job):
        client.post(f"{base}/{job['id']}/review", data={"csrf": csrf, "decision": "approve"})
        return wait(settings.owner_email)

    def card(job):
        page = client.get(f"{base}/{job['id']}").text
        return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page[page.find('id="content-proposal"'):])).split())

    return ask, approve, card, site, synced, engine, course_id


@pytest.mark.parametrize("action, short", [
    ({"kind": "hide", "target": "activity:33"}, True),
    ({"kind": "rename", "renames": [{"target": "activity:31", "name": "Ensayo"}]}, True),
    ({"kind": "hide", "targets": ["activity:33", "activity:32"]}, False),  # each one is listed
    ({"kind": "show", "targets": ["section:9003"]}, False)])  # with its note about what stays hidden
def test_one_plain_change_shares_its_line_with_the_buttons(chat, pilot, action, short):  # noqa: F811
    ask, _, card, _, _, _, course_id = chat
    job = ask(action)
    page = pilot[0].get(f"/courses/{course_id}/content-assistant/{job['id']}").text
    assert ("data-short" in page) is short and "Approve and apply to Moodle" in card(job) and "See details" in page


def test_a_new_tab_the_move_into_it_and_its_place_in_one_request(chat):
    ask, approve, card, site, synced, engine, course_id = chat
    job = ask({"kind": "move", "targets": ["activity:32", "activity:36"], "section": "Repaso"},
              {"kind": "section", "name": "Repaso"},
              {"kind": "move_tab", "target": "Repaso", "name": "Repaso", "before": "section:9002"},
              {"kind": "hide", "target": "activity:33"})
    shown = card(job)
    assert "To the end of “Repaso”: Quiz 1 · Tab “Week 1” Quiz 2 · Tab “Drafts”" in shown
    assert "Repaso → before “Week 2”" in shown and "Tarea 2 · Tab “Week 2”" in shown
    assert "“Repaso” is hidden from students, so what you move there is hidden too." in shown and not site.calls
    job = approve(job)
    assert job["result"]["ok"], job["result"]
    assert site.calls == [("new tab", "Repaso"), ("section_move_after", [9100], ), ("cm_move", [32, 36], None), ("cm_hide", [33])]
    assert [tab["name"] for tab in site.tabs] == ["General", "Week 1", "Repaso", "Week 2", "Drafts"] and site.inside("9100") == ["32", "36"]
    assert synced == [course_id]  # MUS+AI's own list follows the new places and names
    done = card(job)
    assert "2 changes → Repaso" in done and "Changes verified in Moodle" in done
    with Session(engine) as sess:
        operations = [json.loads(row.detail_json)["operation"] for row in sess.exec(select(AuditLog)) if row.action == "content_apply_verified"]
    assert operations == ["section", "move_tab", "move", "hide"]


def test_what_moodle_did_not_change_is_on_the_card(chat):
    ask, approve, card, site, _, _, _ = chat
    site.ignores = {"33"}
    job = approve(ask({"kind": "hide", "targets": ["activity:31", "activity:32", "activity:33"]}))
    assert "Moodle did not change these: Tarea 2." in card(job)


def test_history_says_each_change_in_one_line():
    say = lambda operation, **verified: course_history.SAY[(event := course_history._content(  # noqa: E731
        AuditLog(action="content_apply_verified", actor="x"), {"operation": operation, "verified": verified})).say].format(**event.values)
    assert say("hide", name="Quiz 1", count=1) == "Hid “Quiz 1”" and say("hide", name="Quiz 1") == "Hid “Quiz 1”"
    assert say("show", name="Quiz 1", count=12) == "Showed 12 tabs and activities to students"
    assert say("rename", name="Semana 1", was="Week 1", count=1) == "Renamed “Week 1” to “Semana 1”"
    assert say("move", name="Quiz 1", count=3, tab="Repaso") == "Moved 3 activities to “Repaso”"
