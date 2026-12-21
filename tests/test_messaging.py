"""Tests for the Messaging Hub — which is mostly tests of its refusals.

Every other MUSAI write is a course page that can be edited again. This one reaches students
and cannot be unsent, so the interesting behaviour is not "does it send" but "what does it
decline to send, and does it say why". The browser is faked rather than mocked away, so the
real flow — read the roster, decide, cross-check, tick, dispatch, preview — actually runs.

Two of these pin findings that only exist because the live path was probed first:
`#checkallonpage` says *on page*, and Moodle's compose screen reports a COUNT and never the
names — so the count is the only thing there is to cross-check, and it has to be checked
against something outside Moodle.
"""

from datetime import date, datetime, timedelta

import pytest
from sqlmodel import Session, select

from musai.automation import messaging as M
from musai.automation.messaging import MessagingRefused
from musai.messaging import store
from musai.models import (
    Course, Enrollment, MessageBatch, MessageRecipient, Semester, Student,
)

# The roster page as it really renders: teachers have no matrícula in their email, students
# are `a<matricula>@uach.mx`, and Moodle pads the table — so rows are read from checkboxes.
#
# 🔴 THE STUDENTS BELOW ARE SYNTHETIC AND MUST STAY SYNTHETIC. This fixture was originally
# pasted straight out of a live 1-LED-A roster probe, so it carried two real students' full
# names and matrículas — and it was committed on 2026-08-09. Found 2026-08-16 while auditing
# for the first push to GitHub; scrubbed before anything left the machine.
# The shape is what makes it a trap: a fixture is *most* convincing when it is real, so the
# pressure is always to paste the live page. Nothing in this test needs a real person — it
# tests parsing, exclusion and the matrícula↔user-id join, all of which hold on invented rows.
# The owner's own row stays: he is the repo owner and `professor@uach.mx` is his published address.
RAW = {
    "me": "31033",
    "rows": [
        {"checkbox": "user31033", "user_id": "31033",
         "name": "LAURA MENDEZ TORRES", "email": "professor@uach.mx"},
        {"checkbox": "user50001", "user_id": "50001",
         "name": "MARIANA JIMENEZ OCHOA", "email": "a400000@uach.mx"},
        {"checkbox": "user50002", "user_id": "50002",
         "name": "RODRIGO SALAS MENDOZA", "email": "a400002@uach.mx"},
    ],
}
MATRICULAS = ["400000", "400002"]


@pytest.fixture(autouse=True)
def isolated_dispatches(monkeypatch, tmp_path):
    monkeypatch.setattr(M.attempts, 'PATH', tmp_path / 'attempts.sqlite3')

    def no_real_browser():
        raise AssertionError('Unit tests must never start a production browser')

    monkeypatch.setattr(M, 'sync_playwright', no_real_browser)


@pytest.fixture
def course(session: Session) -> Course:
    sem = Semester(name="2026-2", starts_on=date(2026, 8, 10), ends_on=date(2026, 12, 18),
                   is_active=True)
    session.add(sem)
    session.commit()
    session.refresh(sem)
    c = Course(semester_id=sem.id, subject="Inglés I", level=1,
               group_code=f"1-LED-{sem.id}", moodle_course_id="9023")
    session.add(c)
    session.commit()
    session.refresh(c)
    for mat, name in (("400000", "MARIANA JIMENEZ OCHOA"),
                      ("400002", "RODRIGO SALAS MENDOZA")):
        st = session.exec(select(Student).where(Student.matricula == mat)).first()
        if st is None:
            st = Student(matricula=mat, full_name=name)
            session.add(st)
            session.commit()
            session.refresh(st)
        session.add(Enrollment(student_id=st.id, course_id=c.id))
    session.commit()
    return c


# ── who gets it, and who does not ───────────────────────────────────────────────────────

def test_the_professor_is_excluded_from_his_own_message():
    r = M.build_roster(RAW, expected_matriculas=MATRICULAS)
    assert [x.full_name for x in r.included] == [
        "MARIANA JIMENEZ OCHOA", "RODRIGO SALAS MENDOZA"]
    assert r.excluded[0].excluded_reason == "es la cuenta que envía"


def test_the_matricula_is_read_off_the_course_email():
    """`a400000@uach.mx` → 400000. This is the matrícula ↔ Moodle-user-id join, and the
    roster page is the only place it appears."""
    r = M.build_roster(RAW, expected_matriculas=MATRICULAS)
    assert {x.matricula for x in r.included} == {"400000", "400002"}


def test_somebody_not_enrolled_in_MUSAI_is_excluded_with_a_reason():
    """The roster page carries NO role column, so nothing on it distinguishes a student from
    a second teacher. MUSAI's own enrolment is what does."""
    raw = {**RAW, "rows": RAW["rows"] + [
        {"checkbox": "user99", "user_id": "99", "name": "OTRA PROFESORA",
         "email": "a999999@uach.mx"}]}
    r = M.build_roster(raw, expected_matriculas=MATRICULAS)
    stray = [x for x in r.excluded if x.moodle_user_id == "99"][0]
    assert "no está inscrito" in stray.excluded_reason


def test_a_row_with_no_student_email_is_excluded():
    raw = {**RAW, "rows": RAW["rows"] + [
        {"checkbox": "user77", "user_id": "77", "name": "SOPORTE", "email": "help@uach.mx"}]}
    r = M.build_roster(raw, expected_matriculas=MATRICULAS)
    assert [x for x in r.excluded if x.moodle_user_id == "77"][0].excluded_reason \
        == "no tiene correo de estudiante"


@pytest.mark.parametrize("extra", [{"only_me": False, "expected_matriculas": ["123456"]},
                                   {"only_me": True, "as_user": "colleague"}])
def test_a_direct_sign_in_is_only_for_a_test_to_yourself(extra):
    # Students are reached only through a confirmed selection; the direct road is for the self-test.
    with pytest.raises(MessagingRefused, match="only for a test sent to yourself"):
        M.send_message(idc="9028", body="Hola", dry_run=False, direct_host="virtual3.uach.mx",
                       **{"expected_matriculas": [], **extra})


def test_only_me_selects_exactly_the_sender():
    r = M.build_roster(RAW, expected_matriculas=MATRICULAS, only_me=True)
    assert len(r.included) == 1 and r.included[0].moodle_user_id == "31033"
    assert all(x.excluded_reason == "modo sólo-a-mí" for x in r.excluded)


# ── the count cross-check (rail 3) ──────────────────────────────────────────────────────

def test_a_short_recipient_list_refuses():
    """🔴 The pagination trap, which is the whole reason this rail exists: `#checkallonpage`
    says *on page*, so on a 32-student group a naive select-all ticks 20 and nothing errors.
    MUSAI catches it only because it knows the enrolment independently."""
    r = M.build_roster(RAW, expected_matriculas=MATRICULAS)
    with pytest.raises(MessagingRefused, match="faltan 1"):
        M.check_counts(r, expected=3, only_me=False)


def test_more_recipients_than_expected_also_refuses():
    r = M.build_roster(RAW, expected_matriculas=MATRICULAS)
    with pytest.raises(MessagingRefused, match="de más"):
        M.check_counts(r, expected=1, only_me=False)


def test_an_empty_recipient_list_refuses():
    r = M.build_roster({"me": "31033", "rows": []}, expected_matriculas=MATRICULAS)
    with pytest.raises(MessagingRefused, match="vacía"):
        M.check_counts(r, expected=0, only_me=False)


def test_a_matching_count_passes():
    r = M.build_roster(RAW, expected_matriculas=MATRICULAS)
    M.check_counts(r, expected=2, only_me=False)


def test_a_STALE_musai_roster_refuses_even_though_the_counts_agree():
    """🔴 The one-sided-check bug, found by running the real dry run: MUSAI's enrolment for
    1-LED-A is last semester's (3 students) while Moodle holds the 2026-2 cohort (10). The
    intersection is 3, so counts 'agree' and seven students silently get nothing."""
    raw = {**RAW, "rows": RAW["rows"] + [
        {"checkbox": "user401", "user_id": "401", "name": "NUEVA ALUMNA",
         "email": "a409001@uach.mx"},
        {"checkbox": "user402", "user_id": "402", "name": "NUEVO ALUMNO",
         "email": "a409002@uach.mx"}]}
    r = M.build_roster(raw, expected_matriculas=MATRICULAS)
    assert len(r.included) == 2, "the counts do agree — that is the trap"
    with pytest.raises(MessagingRefused, match="sólo llegaría a 2 de 4"):
        M.check_counts(r, expected=2, only_me=False)


def test_the_stale_roster_refusal_names_who_would_be_missed():
    raw = {**RAW, "rows": RAW["rows"] + [
        {"checkbox": "user401", "user_id": "401", "name": "NUEVA ALUMNA",
         "email": "a409001@uach.mx"}]}
    r = M.build_roster(raw, expected_matriculas=MATRICULAS)
    with pytest.raises(MessagingRefused, match="NUEVA ALUMNA"):
        M.check_counts(r, expected=2, only_me=False)


def test_a_teacher_on_the_roster_is_not_mistaken_for_a_stale_enrolment():
    """Only student-shaped rows (a matrícula in the email) count as evidence of staleness;
    a colleague or an admin on the participants list is not a missing student."""
    raw = {**RAW, "rows": RAW["rows"] + [
        {"checkbox": "user77", "user_id": "77", "name": "COORDINACION",
         "email": "coord@uach.mx"}]}
    r = M.build_roster(raw, expected_matriculas=MATRICULAS)
    M.check_counts(r, expected=2, only_me=False)


def test_only_me_is_not_blocked_by_a_stale_roster():
    """The self-test exists to prove the PATH works; it must not depend on the enrolment
    being current, or it is unavailable exactly when it is most needed."""
    r = M.build_roster(RAW, expected_matriculas=[], only_me=True)
    M.check_counts(r, expected=0, only_me=True)


# ── the body ────────────────────────────────────────────────────────────────────────────

def test_plain_text_becomes_html_because_the_form_is_format_1():
    """Measured: the compose form posts `format=1`. A plain-text body would collapse to one
    run-on paragraph, which is not what the professor previewed."""
    assert M.to_html("Hola\n\nSegundo párrafo") == "<p>Hola</p><p>Segundo párrafo</p>"


def test_a_single_newline_is_a_line_break():
    assert M.to_html("Uno\nDos") == "<p>Uno<br>Dos</p>"


def test_markup_in_the_body_is_escaped_not_rendered():
    assert "&lt;script&gt;" in M.to_html("<script>alert(1)</script>")


def test_emoji_survive():
    assert "🧪" in M.to_html("prueba 🧪")


def test_the_hash_ignores_whitespace_so_a_retyped_message_still_counts_as_the_same():
    assert M.body_hash("Hola  mundo") == M.body_hash("Hola mundo\n")


# ── the record, and the guard it exists to provide ──────────────────────────────────────

def _result(**over):
    base = {"ok": True, "dry_run": False, "only_me": False, "expected": 2, "moodle_count": 2,
            "recipients": [{"moodle_user_id": "50001", "matricula": "400000",
                            "full_name": "MARIANA JIMENEZ OCHOA"},
                           {"moodle_user_id": "50002", "matricula": "400002",
                            "full_name": "RODRIGO SALAS MENDOZA"}],
            "excluded": [{"moodle_user_id": "31033", "matricula": None,
                          "full_name": "CARLOS", "excluded_reason": "es la cuenta que envía"}]}
    base.update(over)
    return base


def test_a_batch_records_the_excluded_as_well_as_the_included(session, course):
    batch = store.record(session, course=course, purpose="bienvenida",
                         body="Hola", result=_result())
    rows = store.recipients_of(session, batch.id)
    assert sorted((r.full_name, r.included) for r in rows) == sorted(
        [("MARIANA JIMENEZ OCHOA", True), ("RODRIGO SALAS MENDOZA", True),
         ("CARLOS", False)])
    assert [r.excluded_reason for r in rows if not r.included] == ["es la cuenta que envía"]


def test_recording_learns_the_moodle_user_id_for_next_time(session, course):
    """The join MUSAI did not have. It makes reading one student's messages (v2) possible."""
    store.record(session, course=course, purpose="aviso", body="Hola", result=_result())
    st = session.exec(select(Student).where(Student.matricula == "400000")).first()
    assert st.moodle_user_id == "50001"


def test_an_identical_body_sent_recently_is_detected(session, course):
    store.record(session, course=course, purpose="aviso", body="Recuerden el examen",
                 result=_result())
    assert store.recent_duplicate(session, course.id, "Recuerden el examen") is not None
    assert store.recent_duplicate(session, course.id, "Otra cosa") is None


def test_a_DRY_RUN_does_not_count_as_already_sent(session, course):
    """It said nothing to anybody. Blocking the real send afterwards would be absurd."""
    store.record(session, course=course, purpose="aviso", body="Hola",
                 result=_result(dry_run=True))
    assert store.recent_duplicate(session, course.id, "Hola") is None


def test_a_FAILED_send_does_not_block_the_retry(session, course):
    store.record(session, course=course, purpose="aviso", body="Hola",
                 result=_result(ok=False, error="boom"))
    assert store.recent_duplicate(session, course.id, "Hola") is None


def test_the_duplicate_window_expires(session, course):
    batch = store.record(session, course=course, purpose="aviso", body="Hola",
                         result=_result())
    batch.created_at = datetime.utcnow() - timedelta(hours=48)
    session.add(batch)
    session.commit()
    assert store.recent_duplicate(session, course.id, "Hola") is None


def test_the_duplicate_guard_is_per_course(session, course):
    """Seven groups get the same announcement. That is the normal case, not a mistake."""
    other = Course(semester_id=course.semester_id, subject="Inglés I", level=1,
                   group_code="1-LED-B", moodle_course_id="9026")
    session.add(other)
    session.commit()
    session.refresh(other)
    store.record(session, course=course, purpose="aviso", body="Hola", result=_result())
    assert store.recent_duplicate(session, other.id, "Hola") is None


# ── the rubric, which is why `purpose` is a column ──────────────────────────────────────

def test_the_rubric_counts_only_what_students_actually_received(session, course):
    """Criterion 6 is 'al menos dos mensajes de seguimiento' — a COUNT of a KIND."""
    store.record(session, course=course, purpose="bienvenida", body="a", result=_result())
    store.record(session, course=course, purpose="seguimiento", body="b", result=_result())
    store.record(session, course=course, purpose="seguimiento", body="c", result=_result())
    store.record(session, course=course, purpose="seguimiento", body="d",
                 result=_result(dry_run=True))       # a rehearsal is not a message
    counts = store.rubric_counts(session, course.id)
    assert counts["bienvenida"] == 1
    assert counts["seguimiento"] == 2, "the dry run must not inflate the score"
    assert counts["cierre"] == 0


def test_an_unknown_purpose_falls_back_rather_than_crashing(session, course):
    batch = store.record(session, course=course, purpose="nonsense", body="x",
                         result=_result())
    assert batch.purpose == "aviso"


# ── the gate in front of the job ────────────────────────────────────────────────────────

# 🔴 The gate that did not exist on 2026-08-08, and the incident that bought it.
#
# A test written to prove the confirmation rail worked POSTed `action=send` at the live app
# with a lowercase group code, expecting a refusal. The comparison is case-insensitive, so it
# was accepted, and "Hola prueba" reached three real students. Every other rail held and none
# of them mattered: the run should never have been able to reach Moodle at all.

def test_DRY_RUN_makes_a_real_send_structurally_impossible(session, course, monkeypatch):
    """With DRY_RUN on, no combination of correctly-typed inputs can deliver anything."""
    from musai.messaging import jobs
    monkeypatch.setattr(jobs, "engine", session.get_bind())
    monkeypatch.setattr(jobs.settings, "dry_run", True)

    with pytest.raises(MessagingRefused, match="DRY_RUN"):
        jobs.start(course.id, jobs.SEND, purpose="aviso", body="Hola",
                   confirm=course.group_code)


def test_the_dry_run_gate_is_checked_BEFORE_the_typed_code(session, course, monkeypatch):
    """Order matters for what the professor is told: 'the switch is off' is actionable,
    'you typed the code wrong' sends them to retype something that would not have worked."""
    from musai.messaging import jobs
    monkeypatch.setattr(jobs, "engine", session.get_bind())
    monkeypatch.setattr(jobs.settings, "dry_run", True)
    with pytest.raises(MessagingRefused, match="DRY_RUN"):
        jobs.start(course.id, jobs.SEND, purpose="aviso", body="Hola", confirm="basura")


def test_the_browser_layer_refuses_too_even_called_directly(monkeypatch):
    """Defence in depth: `jobs.start` guards today's callers, this guards the next entry
    point somebody adds — a CLI, a scheduled reminder — which will not re-implement it."""
    monkeypatch.setattr(M.settings, "dry_run", True)
    with pytest.raises(MessagingRefused, match="DRY_RUN"):
        M.send_message(idc="9023", body="Hola", expected_matriculas=["1"], dry_run=False)


def test_sending_as_another_professor_refuses_without_their_password(monkeypatch):
    """`as_user` fails closed. Until 2026-08-11 this function ignored the question entirely
    and always logged in as the owner — so a message to a colleague's students would have gone
    out signed by the wrong professor, and a message cannot be unsent."""
    from musai.automation.credentials import CredentialsMissing

    monkeypatch.setattr(M.settings, "dry_run", False)
    with pytest.raises(CredentialsMissing):
        M.send_message(idc="9027", body="Hola", expected_matriculas=["1"],
                       dry_run=False, as_user="nadie")


def test_the_sender_identity_is_resolved_before_a_browser_exists(monkeypatch):
    """Order is the property. Resolving after login would surface a missing delegate password
    as a half-finished session on a live course instead of a refusal on this machine."""
    from musai.automation.credentials import CredentialsMissing

    def boom(*a, **k):                       # pragma: no cover - must never run
        raise AssertionError("playwright started before the identity was resolved")

    monkeypatch.setattr(M.settings, "dry_run", False)
    monkeypatch.setattr(M, "sync_playwright", boom)
    with pytest.raises(CredentialsMissing):
        M.send_message(idc="9027", body="Hola", expected_matriculas=["1"],
                       dry_run=False, as_user="nadie")


# ── the send click, and the timeout that is NOT a failure ───────────────────────────────
#
# 🔴 These pin the most expensive lesson in this module. Moodle fans a send out synchronously
# — one message row per recipient, inside the request — so 18 recipients took over 30 s and 35
# took ~90 s. The click used to run with Playwright's default 30 s auto-wait for scheduled
# navigations, so it raised *while the server was still delivering*. The exception said
# "timeout waiting for navigation", that was read as **the host is down**, and the command was
# re-run. 35 students received the message twice.
#
# Measured 2026-08-12: the same timeout fires with the host answering in 1.5 s, and every
# recipient has the message exactly once. The send had already succeeded.

class _FakeLocator:
    def __init__(self, page, selector):
        self._page, self._selector = page, selector

    def check(self):
        self._page.checked.append(self._selector)

    @property
    def first(self):
        return self

    def wait_for(self, **kw):
        return None

    def click(self, **kw):
        self._page.clicks.append((self._selector, kw))


class _FakeNav:
    """`expect_navigation` as a context manager, so a timeout can be raised on exit — which
    is where the real one raises once the click inside has already happened."""

    def __init__(self, page, timeout):
        self._page, self.timeout = page, timeout

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self._page.fail_next_navigation:
            self._page.fail_next_navigation = False
            raise M.PWTimeout("Timeout waiting for navigation")
        return False


class _FakePage:
    def __init__(self):
        self.checked, self.clicks, self.nav_timeouts = [], [], []
        self.fail_next_navigation = False
        self.api_calls, self.contexts = [], []
        self.api_error = None
        self.api_payload = None
        self.roster = RAW
        self.config = {'userid': RAW['me'], 'sesskey': 'fake-session-key', 'wwwroot': 'https://virtual3.uach.mx'}

    def close(self):
        return None

    def goto(self, *a, **k):
        return None

    def wait_for_load_state(self, *a, **k):
        return None

    def wait_for_function(self, *a, **k):
        return None

    def wait_for_timeout(self, *a, **k):
        return None

    def screenshot(self, **k):
        return None

    def select_option(self, *a, **k):
        return None

    def locator(self, selector):
        return _FakeLocator(self, selector)

    def expect_navigation(self, **kw):
        self.nav_timeouts.append(kw.get("timeout"))
        return _FakeNav(self, kw.get("timeout"))

    def evaluate(self, js, *args):
        if js is M._ROSTER_JS:
            return self.roster.copy()
        if js is M._TICKED_JS:
            return ["user50001", "user50002"]
        if js is M._HEADING_JS:
            return {"count": 2}
        if js is M._FILL_JS:
            return "ok"
        if js is M._MESSAGE_CONFIG_JS:
            return self.config.copy()
        return {}


def _fake_browser(monkeypatch, page):
    """Wire a fake Playwright + a fake `enter_course` so the real send flow runs end to end."""
    class Response:
        ok = True

        def json(self):
            if page.api_payload is not None:
                return page.api_payload
            return [{'error': False, 'data': [
                {'msgid': i + 101, 'clientmsgid': m['clientmsgid']}
                for i, m in enumerate(page.api_calls[-1]['data'][0]['args']['messages'])]}]

        def dispose(self):
            pass

    class Request:
        def post(self, endpoint, **kw):
            page.api_calls.append({'endpoint': endpoint, **kw})
            if page.api_error:
                raise page.api_error
            return Response()

    class Ctx:
        def __init__(self):
            self.pages = [page]
            self.request = Request()
            page.contexts.append(self)

        def new_page(self):
            return page

        def close(self):
            return None

    class Browser:
        def new_context(self, **k):
            return Ctx()

        def close(self):
            return None

    class Chromium:
        def launch(self, **k):
            return Browser()

    class P:
        chromium = Chromium()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(M, "sync_playwright", lambda: P())
    monkeypatch.setattr(M, "enter_course", lambda ctx, pg, idc, as_user=None:
                        (page, "virtual3.uach.mx"))
    monkeypatch.setattr(M, "_shot", lambda page, tag: f"{tag}.png")
    monkeypatch.setattr(M, "resolve_identity",
                        lambda u: type("I", (), {"username": u or "professor", "password": "x",
                                                 "is_self": u is None,
                                                 "describe": lambda s: "carlos"})())
    monkeypatch.setattr(M.settings, "dry_run", False)


def test_a_send_whose_navigation_times_out_is_UNKNOWN_never_failed(monkeypatch):
    """🔴 The rail that would have prevented the 1MH-B double send.

    `ok` must not be False here. False means "it did not happen", and the only sensible
    response to that is to do it again — which delivers a second copy to everyone who already
    has one. The honest value is None, carrying `delivery_unknown`.
    """
    page = _FakePage()
    _fake_browser(monkeypatch, page)
    page.fail_next_navigation = False

    # Fail only the LAST navigation — the one after the send click.
    real_expect = page.expect_navigation
    seen = []

    def expect(**kw):
        seen.append(kw)
        if len(seen) == 3:            # form → preview → send
            page.fail_next_navigation = True
        return real_expect(**kw)

    monkeypatch.setattr(page, "expect_navigation", expect)

    out = M.send_message(idc="9023", body="Hola", expected_matriculas=MATRICULAS,
                         dry_run=False, transport='ui')

    assert out["ok"] is None, "a timeout must not be reported as a failed send"
    assert out["delivery_unknown"] is True
    assert "NO REINTENTAR" in out["error"]
    assert out["sent_at"], "the moment of the click is recorded even when the wait dies"


def test_the_send_click_does_not_block_on_the_navigation_it_triggers(monkeypatch):
    """`no_wait_after=True` is what makes the generous navigation timeout the one that governs.

    Without it Playwright's click auto-waits for scheduled navigations using its own default
    30 s, so the outer `expect_navigation(timeout=…)` never gets a say — which is exactly how a
    90-second server-side fan-out looked like a dead host.
    """
    page = _FakePage()
    _fake_browser(monkeypatch, page)

    M.send_message(idc="9023", body="Hola", expected_matriculas=MATRICULAS, dry_run=False, transport='ui')

    send_clicks = [kw for sel, kw in page.clicks if 'name="send"' in sel]
    assert send_clicks, "the send button was never clicked"
    assert send_clicks[0].get("no_wait_after") is True


def test_the_send_wait_scales_with_how_many_people_are_being_written(monkeypatch):
    """Moodle writes one row per recipient inside the request, so the wait cannot be a constant
    tuned to a small group. The floor is 180 s; a big cohort gets more."""
    page = _FakePage()
    _fake_browser(monkeypatch, page)

    M.send_message(idc="9023", body="Hola", expected_matriculas=MATRICULAS, dry_run=False, transport='ui')

    assert page.nav_timeouts[-1] >= 180_000


def test_a_completed_send_is_still_reported_as_ok(monkeypatch):
    """The unknown branch must not swallow the ordinary success — otherwise every send would
    need a manual drawer audit and the rail would be switched off."""
    page = _FakePage()
    _fake_browser(monkeypatch, page)

    out = M.send_message(idc="9023", body="Hola", expected_matriculas=MATRICULAS,
                         dry_run=False, transport='ui')
    assert out["ok"] is True
    assert not out.get("delivery_unknown")


def test_direct_send_names_exact_recipients_and_requires_message_ids(monkeypatch):
    page = _FakePage()
    _fake_browser(monkeypatch, page)
    out = M.send_message(idc='9023', body='Hola 👋', expected_matriculas=MATRICULAS, dry_run=False)
    messages = page.api_calls[0]['data'][0]['args']['messages']
    assert [m['touserid'] for m in messages] == [50001, 50002]
    assert all(m['text'] == '<p>Hola 👋</p>' and m['textformat'] == 1 for m in messages)
    assert page.api_calls[0]['max_redirects'] == 0
    assert page.api_calls[0]['timeout'] >= 180000
    assert page.checked == page.clicks == []
    assert out['ok'] is True and out['transport'] == 'ajax'
    assert len(out['delivery_results']) == out['moodle_count'] == 2
    assert all(r['msgid'] > 0 for r in out['delivery_results'])


def test_direct_self_test_cannot_include_any_student(monkeypatch):
    page = _FakePage()
    _fake_browser(monkeypatch, page)
    out = M.send_message(idc='9023', body='Self only', expected_matriculas=[], only_me=True, dry_run=False)
    messages = page.api_calls[0]['data'][0]['args']['messages']
    assert [m['touserid'] for m in messages] == [int(RAW['me'])]
    assert out['ok'] is True and len(out['recipients']) == 1


def test_missing_expected_student_roster_refuses_before_browser(monkeypatch):
    with pytest.raises(MessagingRefused, match='roster esperado'):
        M.send_message(idc='9023', body='Hola', expected_matriculas=[], dry_run=False)


def test_stale_roster_cannot_reach_direct_dispatch(monkeypatch):
    page = _FakePage()
    _fake_browser(monkeypatch, page)
    with pytest.raises(MessagingRefused):
        M.send_message(idc='9023', body='Hola', expected_matriculas=['400000'], dry_run=False)
    assert page.api_calls == []


@pytest.mark.parametrize('payload', [
    [{'error': True, 'exception': {'errorcode': 'servicenotavailable'}}],
    [{'error': False, 'data': []}],
    [{'error': False, 'data': [{'msgid': 1, 'clientmsgid': 'wrong-recipient'}]}],
    {'unexpected': 'shape'},
])
def test_unconfirmed_direct_response_is_unknown_without_form_fallback(monkeypatch, payload):
    page = _FakePage()
    _fake_browser(monkeypatch, page)
    page.api_payload = payload
    out = M.send_message(idc='9023', body='Hola', expected_matriculas=MATRICULAS, dry_run=False)
    assert out['ok'] is None and out['delivery_unknown'] is True
    assert len(page.api_calls) == 1 and page.clicks == []
    with pytest.raises(MessagingRefused, match='NO REINTENTAR'):
        M.send_message(idc='9023', body='Hola', expected_matriculas=MATRICULAS, dry_run=False, again=True)
    assert len(page.api_calls) == 1


def test_api_exception_does_not_expose_session_key_or_trigger_a_retry(monkeypatch):
    page = _FakePage()
    _fake_browser(monkeypatch, page)
    page.api_error = M.PWTimeout('POST failed at https://example.test/?sesskey=secret-value')
    out = M.send_message(idc='9023', body='Hola', expected_matriculas=MATRICULAS, dry_run=False)
    assert out['delivery_unknown'] is True and out['ok'] is None
    assert 'secret-value' not in out['error'] and 'sesskey=' not in out['error']
    assert len(page.api_calls) == 1


def test_partial_direct_send_is_recorded_per_recipient_and_cannot_repeat_group(monkeypatch):
    page = _FakePage()
    _fake_browser(monkeypatch, page)
    prefix = M.body_hash('Hola')
    page.api_payload = [{'error': False, 'data': [
        {'clientmsgid': f'{prefix}_50002', 'msgid': -1},
        {'clientmsgid': f'{prefix}_50001', 'msgid': 123},
    ]}]
    out = M.send_message(idc='9023', body='Hola', expected_matriculas=MATRICULAS, dry_run=False)
    assert out['ok'] is False
    assert out['moodle_count'] == 1
    assert {r['moodle_user_id']: r['ok'] for r in out['delivery_results']} == {'50001': True, '50002': False}
    with pytest.raises(MessagingRefused, match='NO REINTENTAR'):
        M.send_message(idc='9023', body='Hola', expected_matriculas=MATRICULAS, dry_run=False)


def test_successful_dispatch_is_guarded_across_transports(monkeypatch):
    page = _FakePage()
    _fake_browser(monkeypatch, page)
    M.send_message(idc='9023', body='Hola', expected_matriculas=MATRICULAS, dry_run=False)
    with pytest.raises(MessagingRefused, match='ya se envió'):
        M.send_message(idc='9023', body='Hola', expected_matriculas=MATRICULAS, dry_run=False, transport='ui')
    assert not any('name="send"' in selector for selector, _ in page.clicks)


def test_explicit_repeat_only_allows_completed_dispatch(monkeypatch):
    page = _FakePage()
    _fake_browser(monkeypatch, page)
    M.send_message(idc='9023', body='Hola', expected_matriculas=MATRICULAS, dry_run=False)
    out = M.send_message(idc='9023', body='Hola', expected_matriculas=MATRICULAS, dry_run=False, again=True)
    assert out['ok'] is True and len(page.api_calls) == 2


def test_shared_ajax_session_reuses_context_but_never_form_context(monkeypatch):
    page = _FakePage()
    _fake_browser(monkeypatch, page)
    with M.MessagingSession() as session:
        for idc in ('9023', '9026'):
            M.send_message(idc=idc, body='Hola', expected_matriculas=MATRICULAS, dry_run=False, session=session)
        assert len(page.contexts) == 1
        M.send_message(idc='9023', body='Preview', expected_matriculas=MATRICULAS, session=session)
        assert len(page.contexts) == 2
    assert len(page.api_calls) == 2


def test_unverified_host_keeps_form_in_a_fresh_context_before_dispatch(monkeypatch):
    page = _FakePage()
    _fake_browser(monkeypatch, page)
    monkeypatch.setattr(M, 'enter_course', lambda *a, **kw: (page, 'unverified.example.test'))
    out = M.send_message(idc='9023', body='Hola', expected_matriculas=MATRICULAS, dry_run=False)
    assert out['ok'] is True and out['transport'] == 'ui'
    assert len(page.contexts) == 2 and page.api_calls == []


def test_shared_session_refuses_another_account_or_simultaneous_group(monkeypatch):
    page = _FakePage()
    _fake_browser(monkeypatch, page)
    with M.MessagingSession() as session:
        with pytest.raises(MessagingRefused):
            session.context(username='another-account', reusable=True)
        ctx = session.context(username=session.identity.username, reusable=True)
        with pytest.raises(MessagingRefused, match='otro grupo'):
            session.context(username=session.identity.username, reusable=True)
        session.release(ctx)
        assert session.context(username=session.identity.username, reusable=True) is ctx
        session.release(ctx)


def test_repeated_positive_message_id_is_not_a_valid_batch_confirmation():
    messages = [{'clientmsgid': 'first', 'touserid': 1}, {'clientmsgid': 'second', 'touserid': 2}]
    payload = [{'error': False, 'data': [
        {'clientmsgid': 'first', 'msgid': 123}, {'clientmsgid': 'second', 'msgid': 123}]}]
    with pytest.raises(ValueError, match='repetidos'):
        M._ajax_results(payload, messages)


@pytest.mark.parametrize('cfg_override', [
    {'wwwroot': 'https://wrong-moodle.uach.mx'}, {'wwwroot': 'http://virtual3.uach.mx'},
    {'userid': '99999'}, {'userId': 99999}, {'sesskey': ''},
])
def test_direct_plan_rejects_wrong_host_identity_or_missing_session(cfg_override):
    roster = M.build_roster(RAW, expected_matriculas=MATRICULAS)
    cfg = {'userid': RAW['me'], 'sesskey': 'fake', 'wwwroot': 'https://virtual3.uach.mx', **cfg_override}
    with pytest.raises(MessagingRefused):
        M._ajax_plan(roster, body='Hola', cfg=cfg, host='virtual3.uach.mx', only_me=False)


def test_moodle33_without_cfg_userid_still_uses_authenticated_user_menu():
    roster = M.build_roster(RAW, expected_matriculas=[], only_me=True)
    _, messages = M._ajax_plan(roster, body='Self', cfg={'sesskey': 'fake', 'wwwroot': 'https://virtual3.uach.mx'},
                               host='virtual3.uach.mx', only_me=True)
    assert [m['touserid'] for m in messages] == [int(RAW['me'])]


def test_two_simultaneous_claims_cannot_both_dispatch():
    from concurrent.futures import ThreadPoolExecutor

    def claim():
        try:
            M.attempts.claim(username='synthetic', host='example.test', idc='1', body_hash='body', only_me=False)
            return True
        except M.attempts.AttemptRefused:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: claim(), range(2)))
    assert sorted(results) == [False, True]


def test_unknown_attempt_does_not_expire_but_confirmed_success_does(monkeypatch):
    kwargs = dict(username='synthetic', host='example.test', idc='1', body_hash='body', only_me=False)
    claimed = M.attempts.claim(**kwargs)
    future = M.attempts.time.time() + 24 * 3600
    monkeypatch.setattr(M.attempts.time, 'time', lambda: future)
    with pytest.raises(M.attempts.AttemptRefused, match='NO REINTENTAR'):
        M.attempts.claim(**kwargs, again=True)
    M.attempts.finish(claimed, {'ok': True})
    assert M.attempts.claim(**kwargs) != claimed


def test_message_progress_does_not_label_partial_or_unknown_delivery_as_success():
    from musai.web.app import templates

    template = templates.get_template('message_progress.html')
    params = {'body': 'Hello', 'recipients': [
        {'matricula': '400000', 'full_name': 'Alpha'},
        {'matricula': '400002', 'full_name': 'Beta'}]}
    job = {'status': 'failed', 'created_at': datetime.utcnow(), 'params': params,
           'result': {'receipts': {'400000': 100}}}
    html = template.render(job=job)
    assert 'Partially sent' in html and '1 of 2 confirmed by Moodle' in html
    assert html.count('Not sent') == 1
    job['result'] = {'delivery_unknown': True, 'receipts': {}}
    html = template.render(job=job)
    assert 'Delivery unconfirmed' in html and html.count('Unconfirmed') == 2


def test_course_message_form_dispatches_only_selected_students_and_reuses_receipt(
    monkeypatch, session, course, sign_in,
):
    import re
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from musai.messaging import jobs
    from musai.models import Professor
    from musai.web import routes_messages
    from musai.web.app import app

    professor = Professor(email="messaging-test@uach.mx")
    session.add(professor)
    session.flush()
    course.professor_id, course.moodle_server = professor.id, "virtual3"
    session.add(course)
    session.commit()

    class ImmediateThread:
        def __init__(self, *, target, args, **kwargs):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(routes_messages, "engine", session.get_bind())
    monkeypatch.setattr(jobs, "engine", session.get_bind())
    monkeypatch.setattr(jobs, "threading", SimpleNamespace(Thread=ImmediateThread))
    fake = _FakePage()
    # Moodle 4.5 may expose the sender only through the camel-cased config field.
    fake.roster = {**RAW, "me": None}
    fake.config["userId"] = int(fake.config.pop("userid"))
    _fake_browser(monkeypatch, fake)
    monkeypatch.setattr(M.settings, "dry_run", True)
    identity = M.resolve_identity("synthetic")
    monkeypatch.setattr(jobs, "resolve_for_professor", lambda p: identity)
    monkeypatch.setattr(M.moodle_direct, "open_course", lambda page, **kw: "https://virtual3.uach.mx")
    monkeypatch.setattr(M.moodle_direct, "open_page", lambda page, url, **kw: setattr(page, "url", url))
    client = sign_in(TestClient(app, follow_redirects=False), email=professor.email)
    url = f"/courses/{course.id}/mensajes"

    def new_token():
        page = client.get(url)
        assert page.status_code == 200
        assert page.text.count('type="checkbox" name="recipients"') == 2
        assert 'DRY-RUN' not in page.text and 'Simulacro' not in page.text
        return re.search(r'name="request_token" value="([^"]+)"', page.text)[1]

    data = {"request_token": new_token(), "body": "Synthetic send", "recipients": ["400000"]}
    assert client.post(url + "/run", data={**data, "request_token": "forged"}).status_code == 403
    assert client.post(url + "/run", data=data).status_code == 400
    data["confirmed"] = "yes"
    assert client.post(url + "/run", data={**data, "recipients": ["999999"]}).status_code == 400
    assert not fake.api_calls

    sent = client.post(url + "/run", data=data)
    assert sent.status_code == 303
    assert client.post(url + "/run", data=data).headers["location"] == sent.headers["location"]
    other = client.post(url + "/run", data={**data, "recipients": ["400002"]})
    assert other.status_code == 400
    duplicate = client.post(url + "/run", data={**data, "request_token": new_token(), "recipients": MATRICULAS})
    assert duplicate.status_code == 400
    assert "already sent" in duplicate.text
    assert len(fake.api_calls) == 1
    assert [m["touserid"] for m in fake.api_calls[0]["data"][0]["args"]["messages"]] == [50001]

    assert client.post(url + "/run", data={**data, "request_token": new_token(),
                                          "recipients": ["400002"]}).status_code == 303
    assert len(fake.api_calls) == 2
    assert [m["touserid"] for m in fake.api_calls[1]["data"][0]["args"]["messages"]] == [50002]
    history = client.get(url)
    assert history.text.count("1 of 1 confirmed by Moodle") == 2
    assert "Synthetic send" in history.text

    monkeypatch.setattr(fake, "api_error", RuntimeError("lost confirmation"))
    uncertain = {**data, "request_token": new_token(), "body": "Synthetic timeout"}
    assert client.post(url + "/run", data=uncertain).status_code == 303
    duplicate = client.post(url + "/run", data={**uncertain, "request_token": new_token()})
    assert duplicate.status_code == 400 and "Delivery unconfirmed" in duplicate.text
    assert len(fake.api_calls) == 3

    fake.roster = {**fake.roster, "rows": RAW["rows"][:2]}
    unverified = {**data, "request_token": new_token(), "body": "Roster mismatch", "recipients": ["400002"]}
    assert client.post(url + "/run", data=unverified).status_code == 303
    assert "could not verify each selected student" in client.get(url).text
    assert len(fake.api_calls) == 3


def test_recipient_claims_block_overlapping_unconfirmed_deliveries():
    kwargs = dict(username="synthetic", host="example.test", idc="1", body_hash="body", only_me=False)
    claimed = M.attempts.claim(**kwargs, recipients=["1"])
    M.attempts.finish(claimed, {"delivery_unknown": True})
    with pytest.raises(M.attempts.AttemptRefused, match="NO REINTENTAR"):
        M.attempts.claim(**kwargs, recipients=["2", "1"])
    assert M.attempts.claim(**kwargs, recipients=["2"])


@pytest.mark.parametrize('courses', [
    [{'idc': '1', 'expected_matriculas': ['400000']}, {'idc': '01', 'expected_matriculas': ['400002']}],
    [{'idc': '1', 'expected_matriculas': ['400000']}, {'idc': '2', 'expected_matriculas': []}],
    [{'idc': '1', 'expected_matriculas': ['400000', '400000']}],
])
def test_campaign_validates_all_targets_before_browser(tmp_path, courses):
    import json
    from musai.messaging.cli import main
    campaign = tmp_path / 'campaign.json'
    campaign.write_text(json.dumps({'body': 'Synthetic message', 'courses': courses}))
    with pytest.raises(MessagingRefused):
        main(['--campaign', str(campaign), '--apply'])


def test_campaign_self_test_overrides_student_rosters_and_reuses_session(monkeypatch, tmp_path):
    import json
    from musai.messaging import cli
    page = _FakePage()
    _fake_browser(monkeypatch, page)
    audits = []
    monkeypatch.setattr(cli, '_audit', lambda *args: audits.append(args))
    campaign = tmp_path / 'campaign.json'
    campaign.write_text(json.dumps({'body': 'Synthetic self test', 'courses': [
        {'idc': '1', 'expected_matriculas': MATRICULAS}, {'idc': '2', 'expected_matriculas': MATRICULAS}]}))
    assert cli.main(['--campaign', str(campaign), '--apply', '--only-me']) == 0
    assert len(page.contexts) == 1 and len(audits) == 2
    assert all([m['touserid'] for m in call['data'][0]['args']['messages']] == [int(RAW['me'])]
               for call in page.api_calls)


def test_campaign_dry_run_never_posts_messages(monkeypatch, tmp_path):
    import json
    from musai.messaging import cli
    page = _FakePage()
    _fake_browser(monkeypatch, page)
    monkeypatch.setattr(cli, '_audit', lambda *args: None)
    campaign = tmp_path / 'campaign.json'
    campaign.write_text(json.dumps({'body': 'Synthetic preview', 'courses': [
        {'idc': '1', 'expected_matriculas': MATRICULAS}]}))
    assert cli.main(['--campaign', str(campaign)]) == 0
    assert page.api_calls == [] and not any('name="send"' in sel for sel, _ in page.clicks)


def test_a_simulacro_is_unaffected_by_the_gate(monkeypatch, session, course):
    """The gate stops delivery, not rehearsal. A rail that blocks the safe action too is a
    rail people switch off and leave off."""
    from musai.messaging import jobs
    monkeypatch.setattr(jobs, "engine", session.get_bind())
    monkeypatch.setattr(jobs.settings, "dry_run", True)
    monkeypatch.setattr(jobs.threading, "Thread",
                        lambda **kw: type("T", (), {"start": lambda s: None})())
    assert jobs.start(course.id, jobs.DRYRUN, purpose="aviso", body="Hola") > 0


def test_sending_needs_the_group_code_typed_exactly(session, course, monkeypatch):
    from musai.messaging import jobs
    monkeypatch.setattr(jobs, "engine", session.get_bind())
    monkeypatch.setattr(jobs.settings, "dry_run", False)   # past rail 0, onto rail 4

    with pytest.raises(MessagingRefused, match="código del grupo"):
        jobs.start(course.id, jobs.SEND, purpose="aviso", body="Hola", confirm="")
    with pytest.raises(MessagingRefused, match="código del grupo"):
        jobs.start(course.id, jobs.SEND, purpose="aviso", body="Hola", confirm="1-LED-Z")


def test_the_typed_code_is_case_insensitive_and_that_is_deliberate(session, course,
                                                                   monkeypatch):
    """Documented rather than changed. Case-sensitivity would not have prevented the
    incident — nothing about typing invites care if the switch behind it is already open.
    The gate is DRY_RUN; this box only confirms WHICH group."""
    from musai.messaging import jobs
    monkeypatch.setattr(jobs, "engine", session.get_bind())
    monkeypatch.setattr(jobs.settings, "dry_run", False)
    monkeypatch.setattr(jobs.threading, "Thread",
                        lambda **kw: type("T", (), {"start": lambda s: None})())
    assert jobs.start(course.id, jobs.SEND, purpose="aviso", body="Hola",
                      confirm=course.group_code.lower()) > 0


@pytest.mark.parametrize("server, only_me, action, expected", [
    ("virtual3", True, "send", {"direct_host": "virtual3.uach.mx", "transport": "ajax"}),
    ("virtual3", True, "dryrun", {"direct_host": "virtual3.uach.mx", "transport": "auto"}),
    ("campusvirtual", True, "send", {}),          # no course host known: the portal, as before
    ("virtual3", False, "dryrun", {}),            # a group: never the direct test road
])
def test_the_test_to_yourself_signs_in_to_the_course_s_own_moodle(session, course, monkeypatch, server, only_me,
                                                                  action, expected):
    from musai.automation import messaging
    from musai.messaging import jobs
    monkeypatch.setattr(jobs, "engine", session.get_bind())
    monkeypatch.setattr(jobs.settings, "dry_run", False)
    monkeypatch.setattr(jobs.threading, "Thread", lambda **kw: type("T", (), {"start": lambda s: None})())
    course.moodle_server = server
    session.add(course)
    session.commit()
    seen = {}

    def fake_send(**kwargs):
        seen.update(kwargs)
        raise MessagingRefused("stop here")

    monkeypatch.setattr(messaging, "send_message", fake_send)
    action = jobs.SEND if action == "send" else jobs.DRYRUN
    job_id = jobs.start(course.id, action, purpose="prueba", body="Hola", only_me=only_me,
                        confirm=course.group_code)
    jobs._run(job_id, course.id, action, "prueba", "Hola", only_me)
    assert {key: seen[key] for key in ("direct_host", "transport") if key in seen} == expected


def test_an_empty_body_is_refused_before_a_browser_exists(session, course, monkeypatch):
    from musai.messaging import jobs
    monkeypatch.setattr(jobs, "engine", session.get_bind())
    with pytest.raises(MessagingRefused, match="vacío"):
        jobs.start(course.id, jobs.DRYRUN, purpose="aviso", body="   ")


def test_a_dry_run_does_not_need_the_confirmation(session, course, monkeypatch):
    """The gate guards the irreversible action, not the rehearsal — a rail nobody can
    practise with is a rail people learn to route around."""
    from musai.messaging import jobs
    monkeypatch.setattr(jobs, "engine", session.get_bind())
    started = {}
    monkeypatch.setattr(jobs.threading, "Thread",
                        lambda **kw: type("T", (), {"start": lambda s: started.setdefault(
                            "yes", True)})())
    assert jobs.start(course.id, jobs.DRYRUN, purpose="aviso", body="Hola") > 0
