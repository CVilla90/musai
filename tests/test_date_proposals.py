"""A date card in the chat: its typed comparison, and which card may still be confirmed (Codex's requests,
December 28, 2026). An old Confirm in another tab must not undo a correction."""

import threading
from datetime import datetime

import pytest
from sqlmodel import Session

from musai import i18n, jobs
from musai.assistant import course_dates
from musai.coursedates import current as moodle_dates
from musai.coursedates import editor, store
from musai.db import engine
import musai.web.app  # noqa: F401  (register routes before importing their modules)
from musai.web import routes_content
from tests.test_content_assistant import wait
from tests.test_course_dates_chat import DEFINITIONS, _dated_chat, _fake, _plan
from tests.test_course_dates_chat import course_already_read  # noqa: F401  (pytest fixture)
from tests.test_dates_from_moodle import _readings

HTMX = {"HX-Request": "true"}
ESSAY = {"activities": [{"activity": "11", "extend_days": 2}]}
EXAM = {"activities": [{"activity": "12", "extend_days": 1}]}
PERIOD = {"periods": [{"period": "PARCIAL 1", "extend_days": 3}]}


@pytest.fixture
def cards(my_course, sign_in, monkeypatch):
    """`ask(edits)` proposes a date change in one course with Moodle's dates read, and gives back its card."""
    def refresh(professor, course, *, on_step):
        with Session(engine, expire_on_commit=False) as sess:
            moodle_dates.save(sess, course, _readings())

    monkeypatch.setattr(moodle_dates, "refresh", refresh)
    launch = jobs.launch
    client, professor, course, first, csrf, launched = _dated_chat(my_course, sign_in, monkeypatch, ESSAY, saved_plan=False)

    class Cards:
        base = f"/courses/{course.id}/content-assistant"

        def ask(self, edits, prompt="Otra fecha para Parcial 1"):
            _fake(monkeypatch, edits)
            return self.send("propose", {"prompt": prompt})

        def send(self, path, data):
            with monkeypatch.context() as real:
                real.setattr(jobs, "launch", launch)  # the chat's own job does run; the Moodle one never
                client.post(f"{self.base}/{path}", data={**data, "csrf": csrf})
                return wait(professor.email)

        def now(self, job):
            return jobs.get(job["id"], owner=professor.email)["result"]

        def confirm(self, job):
            return client.post(f"{self.base}/{job['id']}/dates/apply", data={"csrf": csrf}, headers=HTMX)

        def cancel(self, job, token=None, headers=HTMX):
            return client.post(f"{self.base}/{job['id']}/dates/decline", data={"csrf": token or csrf}, headers=headers)

        def closes(self):
            with Session(engine) as sess:
                terms, keys = editor.definitions(sess, course)
                plan = editor.load(sess, course, terms)
                return course_dates.own_dates(plan, "11", editor.dated_activities(sess, course, keys)["11"])[1]

    made = Cards()
    made.client, made.course, made.owner, made.csrf, made.first, made.launched = (
        client, course, professor.email, csrf, first, launched)
    return made


# ── the typed comparison ─────────────────────────────────────────────────────

def test_one_activitys_change_comes_typed_and_with_its_relative_days_resolved(cards):
    result = cards.first["result"]
    row = result["dates"]["comparison"]
    before, after = datetime(2026, 9, 13, 23, 59), datetime(2026, 9, 15, 23, 59)
    assert {key: row[key] for key in ("version", "scope", "activity", "name", "source", "language")} == {
        "version": 1, "scope": "activity", "activity": "11", "name": "Short essay", "source": "moodle", "language": "en"}
    assert row["changes"] == [{"field": "closes", "before": {"at": "2026-09-13T23:59", "label": "Sun 13 Sep 2026, 23:59"},
                               "after": {"at": "2026-09-15T23:59", "label": "Tue 15 Sep 2026, 23:59"}}]
    assert datetime.fromisoformat(row["changes"][0]["before"]["at"]) == before and cards.closes() == before
    assert datetime.fromisoformat(row["changes"][0]["after"]["at"]) == after
    # The card's text says the same: the labels and every note are the ones it already shows.
    text = result["answer"]["text"]
    assert "Sun 13 Sep 2026, 23:59 → Tue 15 Sep 2026, 23:59" in text
    assert [note["code"] for note in row["notes"]] == ["writable", "moodle_read"]
    assert all(note["text"] in text and not note["warning"] for note in row["notes"])


@pytest.mark.parametrize("edits", [PERIOD, {"periods": [], "course_move_days": 7}, {**ESSAY, **PERIOD},
                                   {"activities": [*ESSAY["activities"], *EXAM["activities"]]}])
def test_a_wider_change_has_no_single_comparison(cards, edits):
    dates = cards.ask(edits)["result"]["dates"]
    assert dates["edits"] == edits and "comparison" not in dates


def test_a_comparison_in_spanish_with_an_opening_a_missing_date_and_its_warnings():
    row = {"cmid": "11", "name": "Ensayo <b>", "opens": ["—", "2027-01-18 08:00"], "closes": ["2027-02-01 23:59", "2027-02-03 23:59"]}  # "—": no date
    notes = course_dates.card_notes(1, "es", others=2, saved=False, read_error="No such course.")
    made = course_dates.comparison(row, source="suggested", lang="es", notes=notes)
    assert [change["field"] for change in made["changes"]] == ["opens", "closes"]
    assert made["changes"][0]["before"] == {"at": None, "label": "sin fecha"}
    assert made["changes"][1]["after"] == {"at": "2027-02-03T23:59", "label": "mié 3 feb 2027, 23:59"}
    assert made["name"] == "Ensayo <b>"  # as stored: the page escapes it
    assert [note["code"] for note in made["notes"] if note["warning"]] == ["others", "suggested_plan", "moodle_unread"]
    assert [note["code"] for note in made["notes"]][-1] == "review_page"
    assert course_dates.card_notes(0, "en", applicable=True)[0][0] == "nothing_writable"
    assert course_dates.card_notes(None, "en", applicable=True)[0][0] == "unread_course"


def test_the_text_still_ends_with_the_same_notes():
    current = _plan()
    draft = course_dates.plan_date_change(current, {"periods": [{"period": "PARCIAL 2", "move_days": 7}]}, DEFINITIONS)
    rows = course_dates.changed_periods(current, draft, DEFINITIONS)
    text = course_dates.describe(current, draft, rows, 1, "en", others=1, moodle_read="2026-12-28 10:00")
    assert text.endswith("\n\n1 Moodle activity would get new dates.\nApplying the plan also sets 1 activity in another period to "
                         "the plan's dates.\nThese dates start from the ones Moodle holds now (read Mon 28 Dec 2026, 10:00).\n"
                         "Open the Dates page to review the plan, then save and apply it there.")


# ── a newer card about the same dates ────────────────────────────────────────

def test_a_correction_replaces_the_card_in_every_tab(cards):
    newer = cards.ask({"activities": [{"activity": "11", "closes": "2026-09-20 18:00"}]})
    old = cards.now(cards.first)
    assert old["dates"]["replaced"] == newer["id"] and old["dates"]["approval"] == ""
    assert "review_url" not in old["answer"] and old["answer"]["text"] == cards.first["result"]["answer"]["text"]
    assert old["proposal"]["memo"].startswith("Date changes replaced by a newer proposal, nothing saved:")
    # The tab still open on the old card, its reload, the history and the Dates page.
    refused = cards.confirm(cards.first)
    assert "data-dates-refused" in refused.text and "A newer date proposal replaced this one" in refused.text
    assert not cards.launched and cards.closes() == datetime(2026, 9, 13, 23, 59)
    card = cards.client.get(f"{cards.base}/{cards.first['id']}").text
    assert "data-dates-apply" not in card and "data-deadline-adjust" not in card and "data-answer-review" not in card
    history = cards.client.get(f"{cards.base}/history?before={newer['id']}").text
    assert "Short essay" in history and f"draft={cards.first['id']}" not in history
    page = cards.client.get(f"/courses/{cards.course.id}/cronograma?draft={cards.first['id']}").text
    assert "A newer date proposal replaced this one" in page and "2026-09-15T23:59" not in page
    # The new one is confirmed as always.
    assert cards.confirm(newer).status_code == 200 and len(cards.launched) == 1
    assert cards.closes() == datetime(2026, 9, 20, 18, 0)


def test_the_dates_form_is_a_correction_too(cards):
    newer = cards.send("form/dates", {"scope": "activity", "activity": "11", "day": "2026-09-18", "time": "20:00"})
    assert newer["result"]["dates"]["comparison"]["changes"][0]["after"]["at"] == "2026-09-18T20:00"
    assert cards.now(cards.first)["dates"]["replaced"] == newer["id"]


def test_a_period_replaces_its_activities_and_other_dates_stay(cards):
    exam = cards.ask(EXAM)
    assert not cards.now(cards.first)["dates"].get("replaced")  # another activity: both may still be confirmed
    period = cards.ask(PERIOD)
    assert cards.now(cards.first)["dates"]["replaced"] == cards.now(exam)["dates"]["replaced"] == period["id"]


@pytest.mark.parametrize("answer", [{"periods": [], "unclear": "Which one?"},                      # it asks back
                                    {"activities": [{"activity": "11", "move_days": 500}]},          # refused
                                    {"activities": [{"activity": "11", "closes": "2026-09-13 23:59"}]}])  # no change
def test_a_revision_that_makes_no_card_leaves_the_old_one_working(cards, answer):
    assert "dates" not in cards.ask(answer)["result"]
    assert cards.confirm(cards.first).status_code == 200 and len(cards.launched) == 1


def test_a_revision_that_fails_leaves_the_old_one_working(cards, monkeypatch):
    monkeypatch.setattr(course_dates, "describe", lambda *a, **k: 1 / 0)
    _fake(monkeypatch, ESSAY)
    with pytest.raises(ZeroDivisionError):
        routes_content._dates(10**9, *_people(cards), {"prompt": "x", "language": "en"}, [])
    assert not cards.now(cards.first)["dates"].get("replaced")
    assert cards.confirm(cards.first).status_code == 200 and len(cards.launched) == 1


def _people(cards):
    from musai.models import Course, Professor

    with Session(engine, expire_on_commit=False) as sess:
        course = sess.get(Course, cards.course.id)
        return sess.get(Professor, course.professor_id), course


def test_an_applied_card_is_never_marked_replaced(cards):
    cards.confirm(cards.first)
    assert course_dates.replace_older(cards.owner, cards.course.id, 10**9, ["11"]) == []
    dates = cards.now(cards.first)["dates"]
    assert dates["applied"] == cards.launched[0] and "replaced" not in dates


def test_a_card_from_before_this_version_still_works(cards):
    old = cards.now(cards.first)
    jobs.update(cards.first["id"], result={"dates": {key: value for key, value in old["dates"].items()
                                                     if key not in ("touches", "comparison")}})
    assert course_dates.replace_older(cards.owner, cards.course.id, 10**9, ["11"]) == []
    assert cards.confirm(cards.first).status_code == 200 and len(cards.launched) == 1


def test_only_this_professors_cards_in_this_course_are_replaced(cards):
    assert course_dates.replace_older("other@uach.mx", cards.course.id, 10**9, ["11"]) == []
    assert course_dates.replace_older(cards.owner, cards.course.id + 999, 10**9, ["11"]) == []
    assert course_dates.replace_older(cards.owner, cards.course.id, 10**9, ["11"]) == [cards.first["id"]]


# ── cancelling a card ────────────────────────────────────────────────────────

def test_a_cancelled_card_is_dead_everywhere_and_nothing_was_written(cards):
    assert cards.cancel(cards.first, token="nope").status_code == 403
    assert cards.now(cards.first)["dates"]["approval"]
    done = cards.cancel(cards.first)
    assert done.status_code == 200 and "Short essay" in done.text and "data-dates-apply" not in done.text
    result = cards.now(cards.first)
    assert result["dates"]["declined"] is True and result["proposal"]["memo"].startswith("Date changes cancelled by the professor")
    assert "You cancelled this date proposal" in cards.confirm(cards.first).text and not cards.launched
    page = cards.client.get(f"/courses/{cards.course.id}/cronograma?draft={cards.first['id']}").text
    assert "You cancelled this date proposal" in page and "2026-09-15T23:59" not in page
    assert cards.cancel(cards.first).status_code == 200  # twice is only a double click
    assert cards.cancel(cards.first, headers={}).status_code == 303
    from musai import use_counts
    assert use_counts.outcome("done", result) == ("dates", "declined")
    with Session(engine) as sess:
        assert not store.load(sess, cards.course).get("date_editor")


def test_an_applied_or_replaced_card_cant_be_cancelled(cards):
    newer = cards.ask(ESSAY)
    assert "A newer date proposal replaced this one" in cards.cancel(cards.first).text
    cards.confirm(newer)
    assert "be applied any more" in cards.cancel(newer).text
    dates = cards.now(newer)["dates"]
    assert dates["applied"] == cards.launched[0] and "declined" not in dates


def test_a_card_is_cancelled_only_by_its_owner_in_its_course(cards, sign_in):
    other = f"/courses/{cards.course.id + 999}/content-assistant/{cards.first['id']}/dates/decline"
    assert cards.client.post(other, data={"csrf": cards.csrf}, headers=HTMX).status_code == 404
    assert cards.client.post(f"{cards.base}/{10**9}/dates/decline", data={"csrf": cards.csrf}, headers=HTMX).status_code == 404
    sign_in(cards.client, "someone.else@uach.mx")
    assert cards.cancel(cards.first).status_code == 404 and cards.now(cards.first)["dates"]["approval"]


def test_a_confirm_reads_the_card_again_after_waiting_for_a_cancel(cards):
    """Two tabs at once: whoever decides first wins, and the other one hears it."""
    answers = []
    with course_dates.DECIDING:
        waiting = threading.Thread(target=lambda: answers.append(cards.confirm(cards.first)))
        waiting.start()
        waiting.join(.4)
        assert waiting.is_alive() and not cards.launched
        result = cards.now(cards.first)
        course_dates._retire(cards.first["id"], result, "Cancelled:", declined=True)
    waiting.join(10)
    assert "You cancelled this date proposal" in answers[0].text and not cards.launched


def test_the_new_sentences_are_in_spanish():
    for text in (course_dates.REPLACED, course_dates.CANCELLED):
        assert i18n.translate(text, "es") != text
