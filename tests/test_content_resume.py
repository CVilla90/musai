"""Task 10 (December 13, 2026): what Continue does after a build stopped mid-way."""

from types import SimpleNamespace

import pytest

from musai.coursebuild.content_resume import ResumeRefused, inventory, reconcile
from musai.web import routes_content

STATE = {"section": [{"id": 10, "title": "Introduction", "visible": True, "cmlist": [500]},
                     {"id": 11, "title": "Week 1", "visible": False, "cmlist": []}],
         "cm": [{"id": 500, "module": "forum", "name": "Announcements", "sectionid": 10, "visible": True}]}


def _with(*, sections=(), modules=()):
    state = {"section": [dict(item) for item in STATE["section"]] + list(sections),
             "cm": [dict(item) for item in STATE["cm"]] + list(modules)}
    return inventory(state)


def _refusal(now, action, *, hidden=True):
    with pytest.raises(ResumeRefused) as caught:
        reconcile(inventory(STATE), now, action, hidden=hidden)
    return caught.value


def test_a_finished_tab_is_adopted():
    now = _with(sections=[{"id": 12, "title": "Week 2", "visible": False, "cmlist": []}])
    adopted = reconcile(inventory(STATE), now, SimpleNamespace(kind="section", name="Week 2"), hidden=True)
    assert adopted == {"kind": "section", "id": "12", "name": "Week 2", "hidden": True, "adopted": True}


def test_a_tab_stopped_before_it_was_hidden_must_be_deleted_first():
    now = _with(sections=[{"id": 12, "title": "Week 2", "visible": True, "cmlist": []}])
    refusal = _refusal(now, SimpleNamespace(kind="section", name="Week 2"))
    assert refusal.keep and "Delete that tab" in str(refusal)


def test_a_half_made_activity_is_never_adopted():
    now = _with(modules=[{"id": 501, "module": "quiz", "name": "Greetings", "sectionid": 11, "visible": False}])
    refusal = _refusal(now, SimpleNamespace(kind="quiz", name="Greetings", section_id="11"))
    assert refusal.keep and "Delete that hidden activity" in str(refusal)


@pytest.mark.parametrize("change", ["removed", "renamed", "nothing new", "two new", "other name"])
def test_any_other_change_stops_the_build_for_good(change):
    if change == "removed":
        now = inventory({"section": STATE["section"], "cm": []})
    elif change == "renamed":
        now = _with()
        now["sections"]["11"]["name"] = "Week one"
    elif change == "nothing new":
        now = _with()
    elif change == "two new":
        now = _with(sections=[{"id": 12, "title": "Week 2", "visible": False, "cmlist": []},
                              {"id": 13, "title": "Week 3", "visible": False, "cmlist": []}])
    else:
        now = _with(sections=[{"id": 12, "title": "Something else", "visible": False, "cmlist": []}])
    assert not _refusal(now, SimpleNamespace(kind="section", name="Week 2")).keep


def _job(**changes):
    job = {"id": 77, "status": "running", "running": True, "stale": False, "created_at": None,
           "result": {"decision": "approve", "checkpoint": {"count": 1}, "completed": [{}],
                      "proposal": {"actions": [{}, {}]}, "last_progress_at": "2999-01-01T00:00:00Z"}}
    job.update(changes)
    return job


def test_only_a_running_batch_with_a_checkpoint_offers_pause(monkeypatch):
    monkeypatch.setattr(routes_content.jobs, "interrupted", lambda job: False)
    assert routes_content._present(_job())["can_pause"]
    without = _job()
    del without["result"]["checkpoint"]
    assert not routes_content._present(without)["can_pause"]
    assert not routes_content._present(_job(running=False, status="done"))["can_pause"]
    routes_content._pausing.add(77)
    try:
        shown = routes_content._present(_job())
        assert shown["pausing"] and not shown["can_pause"]
    finally:
        routes_content._pausing.discard(77)


def test_signing_out_pauses_running_batch_builds(monkeypatch):
    monkeypatch.setattr(routes_content.jobs, "recent", lambda **kwargs: [
        _job(), _job(id=78, running=False, status="done"), _job(id=79, result={"decision": "approve"})])
    try:
        assert routes_content.request_pause("professor@uach.mx") == 1
        assert routes_content._pausing == {77}
    finally:
        routes_content._pausing.clear()
