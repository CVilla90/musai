from pathlib import Path
from copy import deepcopy
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright

from musai.automation import sega_writer as W


def _control(matricula, *, selected="Seleccionar una opción...", disabled=False,
             options=None, row_index=1):
    return {
        "matricula": matricula,
        "selected_text": selected,
        "disabled": disabled,
        "option_labels": options or ["Seleccionar una opción...", "8.4", "9.1"],
        "row_index": row_index,
    }


def test_upload_plan_excludes_only_students_classified_as_deactivated():
    active, skipped = W._partition_computed(
        {"100001": 8.4, "100002": 9.1},
        {"100001": "dry_run_ok", "100002": "skipped_deactivated"},
    )
    assert active == {"100001": 8.4}
    assert skipped == ["100002"]


def test_upload_plan_refuses_an_unchecked_or_fully_deactivated_group():
    with pytest.raises(W.SaveRefused, match="must pass a live SEGA dry-run"):
        W._partition_computed({"100001": 8.4}, {"100001": "none"})
    with pytest.raises(W.SaveRefused, match="no active students"):
        W._partition_computed(
            {"100001": 8.4}, {"100001": "skipped_deactivated"})


def test_preflight_accepts_only_a_complete_roster_and_returns_blank_rows_to_fill():
    plan = W._preflight(
        {"100001": 8.4, "100002": 9.1},
        [_control("100001"), _control("100002", selected="9.1", row_index=2)],
    )
    assert plan == [{"matricula": "100001", "row_index": 1, "label": "8.4"}]


@pytest.mark.parametrize("controls, reason", [
    ([_control("100001")], "roster differs"),
    ([_control("100001"), _control("100002", selected="8.4")],
     "different grade"),
    ([_control("100001"), _control("100002", disabled=True)], "disabled"),
])
def test_preflight_refuses_missing_changed_or_disabled_rows(controls, reason):
    with pytest.raises(W.SaveRefused, match=reason):
        W._preflight({"100001": 8.4, "100002": 9.1}, controls)


def test_preflight_does_not_treat_np_as_a_blank_dropdown():
    with pytest.raises(W.SaveRefused, match="non-numeric value"):
        W._preflight({"100001": 8.4}, [_control("100001", selected="NP")])


def test_verification_requires_every_exact_value_and_no_extra_rows():
    computed = {"100001": 8.4, "100002": 9.1}
    assert W._verify(computed, {
        "100001": {"grade": 8.4}, "100002": {"grade": 9.1},
    })["complete"]
    assert not W._verify(computed, {
        "100001": {"grade": 8.4}, "100002": {"grade": None},
    })["complete"]
    assert not W._verify(computed, {
        "100001": {"grade": 8.4}, "100002": {"grade": 9.1},
        "100003": {"grade": 10.0},
    })["complete"]


class _Button:
    def count(self):
        return 1

    def is_disabled(self):
        return False


class _Page:
    def __init__(self):
        self.calls = []

    def get_by_role(self, role, *, name, exact):
        self.calls.append((role, name, exact))
        return _Button()


def test_the_writer_targets_only_the_exact_evaluation_save_button():
    page = _Page()
    assert W._save_control(page, "PARCIAL 1").count() == 1
    assert page.calls == [("button", "Guardar Cambios de PARCIAL 1", True)]


def test_grade_selection_resolves_each_live_row_by_matricula_not_stale_position():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("""
            <style>.ng-hide { display: none }</style>
            <table>
              <tr><td>100002</td><td><select name="calificacion">
                <option selected>Seleccionar una opción...</option><option label="10.0">10.0</option>
                <option>9.1</option></select>
                <select name="calificacion" class="ng-hide"><option>NP</option></select></td></tr>
              <tr><td>100001</td><td><select name="calificacion">
                <option selected>Seleccionar una opción...</option><option label="10.0">10.0</option>
                <option>8.4</option></select>
                <select name="calificacion" class="ng-hide"><option>NP</option></select></td></tr>
            </table>
        """)
        # Captured positions are deliberately wrong; matrícula is the stable identity.
        W._fill_controls(page, [
            {"matricula": "100001", "row_index": 0, "label": "8.4"},
            {"matricula": "100002", "row_index": 1, "label": "9.1"},
        ])
        rows = page.locator("table tr")
        assert rows.nth(0).locator("select:visible").input_value() == "9.1"
        assert rows.nth(1).locator("select:visible").input_value() == "8.4"
        browser.close()


def test_the_evaluation_date_is_set_and_verified_before_save():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content('<input name="month" value="-">')
        W._set_date(page, "13/09/2026")
        assert page.locator('input[name="month"]').input_value() == "13/09/2026"
        browser.close()


def test_the_save_module_contains_no_irreversible_control_label():
    source = Path(W.__file__).read_text(encoding="utf-8").casefold()
    assert "confirmar" not in source


@pytest.fixture
def isolated_writer(monkeypatch, engine):
    """All browser operations are fake; persistence uses the suite's in-memory engine."""
    state = {'clicks': 0, 'logins': [], 'contexts': [], 'screenshots': [],
             'staged': 8.4, 'persisted': 8.4, 'read_error': False}
    operation = dict(course_id=101, partial_id=201, professor_id=91, semester_id=92,
                     group_code='1-LED-A', sega_group='1ED-A', evaluacion='PARCIAL 2',
                     sega_date='19/10/2026', materia='INGLES I', env='prod',
                     computed={'100001': 8.4}, skipped_deactivated=[])

    class Page:
        def expect_response(self, predicate, **kw):
            response = SimpleNamespace(url='https://example.invalid/guardar_calificaciones.json',
                                       request=SimpleNamespace(method='POST'), status=204)
            assert predicate(response)
            class Pending:
                value = response
                def __enter__(self): return self
                def __exit__(self, *args): pass
            return Pending()
        def get_by_role(self, role, *, name, exact):
            assert (role, name, exact) == ('button', 'Guardar Cambios de PARCIAL 2', True)
            class Button:
                def count(self): return 1
                def is_disabled(self): return False
                def click(self, **kw): state['clicks'] += 1
            return Button()
        def wait_for_selector(self, *args, **kw): pass
        def wait_for_load_state(self, *args, **kw): pass

    class Context:
        closed = False
        def __init__(self): self.page = Page()
        def route(self, *args): pass
        def new_page(self): return self.page
        def close(self): self.closed = True

    class Browser:
        def new_context(self):
            context = Context()
            state['contexts'].append(context)
            return context

    shared = Context()
    session = Browser(), shared, shared.page
    def snapshot(page):
        if page is shared.page:
            return {'100001': {'grade': state['staged']}}
        if state['read_error']:
            raise RuntimeError('fresh verification unavailable')
        return {'100001': {'grade': state['persisted']}}

    monkeypatch.setattr(W, 'engine', engine)
    monkeypatch.setattr(W, '_operation', lambda *a: deepcopy(operation))
    monkeypatch.setattr(W.settings, 'sega_username', 'fake-user')
    monkeypatch.setattr(W.settings, 'sega_password', 'fake-password')
    monkeypatch.setattr(W, '_login', lambda page, *a: state['logins'].append(page))
    monkeypatch.setattr(W, '_go_to_group_list', lambda *a: None)
    monkeypatch.setattr(W, '_open_group', lambda *a: True)
    monkeypatch.setattr(W, '_select_evaluacion', lambda *a: True)
    monkeypatch.setattr(W, '_grade_controls', lambda *a: [_control('100001')])
    monkeypatch.setattr(W, '_fill_controls', lambda *a: None)
    monkeypatch.setattr(W, '_set_date', lambda *a: None)
    monkeypatch.setattr(W, '_shot', lambda page, name: state['screenshots'].append(name))
    monkeypatch.setattr(W, '_snapshot', snapshot)
    return state, operation, session


def _isolated_save(fixture, **kwargs):
    return W.save_grades('1-LED-A', 'Parcial 2', authorization='SAVE 1ED-A PARCIAL 2',
                         session=fixture[2], **kwargs)


def test_reused_upload_session_still_gets_a_fresh_login_for_each_verification(isolated_writer):
    state, operation, session = isolated_writer
    for _ in range(2):
        result = _isolated_save(isolated_writer)
        assert result['outcome'] == 'saved'
        assert result['verification']['complete'] and result['verification_diff']['matches'] == 1
    assert state['clicks'] == 2
    assert len(state['contexts']) == 2 and all(c.closed for c in state['contexts'])
    assert len(state['logins']) == 2 and len({id(page) for page in state['logins']}) == 2
    assert session[2] not in state['logins'] and not session[1].closed
    assert all('1ED-A_PARCIAL_2' in name for name in state['screenshots'])


def test_failed_fresh_read_returns_unknown_after_one_click_without_retry(isolated_writer):
    state, _, _ = isolated_writer
    state['read_error'] = True
    result = _isolated_save(isolated_writer)
    assert result['outcome'] == 'unknown' and not result['verification']['complete']
    assert result['verification_diff'] is None and state['clicks'] == 1


def test_fresh_grade_difference_never_returns_saved(isolated_writer):
    state, _, _ = isolated_writer
    state['persisted'] = 7.0
    result = _isolated_save(isolated_writer)
    assert result['outcome'] == 'unknown' and result['verification_diff']['differs'] == 1
    assert state['clicks'] == 1


def test_changed_staged_value_refuses_before_a_save(isolated_writer):
    state, _, _ = isolated_writer
    state['staged'] = 7.0
    with pytest.raises(W.SaveRefused, match='staged values'):
        _isolated_save(isolated_writer)
    assert state['clicks'] == 0 and state['contexts'] == []


def test_changed_local_plan_refuses_before_browser_actions(isolated_writer):
    state, operation, _ = isolated_writer
    expected = deepcopy(operation)
    expected['computed']['100001'] = 9.0
    with pytest.raises(W.SaveRefused, match='local plan changed'):
        _isolated_save(isolated_writer, expected_operation=expected)
    assert state['clicks'] == 0 and state['contexts'] == []


def test_recovery_saves_one_increase_preserves_date_and_uses_fresh_login(isolated_writer, monkeypatch):
    state, operation, session = isolated_writer
    monkeypatch.setattr(W, '_grade_controls', lambda *a: [_control('100001', selected='8.0')])
    monkeypatch.setattr(W, '_read_date', lambda *a: operation['sega_date'])
    monkeypatch.setattr(W, '_set_date', lambda *a: pytest.fail('Recovery must not edit the date'))
    result = W.save_grades('1-LED-A', 'Parcial 2', session=session,
                          authorization='SAVE INCREASES 1ED-A PARCIAL 2',
                          replacement_baseline={'100001': 8.0}, preserve_date=True)
    assert result['outcome'] == 'saved' and result['date_preserved']
    assert state['clicks'] == 1 and len(state['logins']) == 1
    assert state['logins'][0] is not session[2]


def test_recovery_requires_distinct_authorization_and_date_preservation(isolated_writer):
    state, _, session = isolated_writer
    with pytest.raises(W.SaveRefused, match='preserve'):
        W.save_grades('1-LED-A', 'Parcial 2', session=session,
                      authorization='SAVE INCREASES 1ED-A PARCIAL 2',
                      replacement_baseline={'100001': 8.0})
    with pytest.raises(W.SaveRefused, match='Exact authorization'):
        _isolated_save(isolated_writer, replacement_baseline={'100001': 8.0}, preserve_date=True)
    assert state['clicks'] == 0


def test_changed_recovery_date_refuses_before_save(isolated_writer, monkeypatch):
    state, _, session = isolated_writer
    monkeypatch.setattr(W, '_grade_controls', lambda *a: [_control('100001', selected='8.0')])
    monkeypatch.setattr(W, '_read_date', lambda *a: '01/01/2026')
    with pytest.raises(W.SaveRefused, match='live evaluation date'):
        W.save_grades('1-LED-A', 'Parcial 2', session=session,
                      authorization='SAVE INCREASES 1ED-A PARCIAL 2',
                      replacement_baseline={'100001': 8.0}, preserve_date=True)
    assert state['clicks'] == 0


def test_recovery_date_difference_in_fresh_read_returns_unknown(isolated_writer, monkeypatch):
    state, operation, session = isolated_writer
    monkeypatch.setattr(W, '_grade_controls', lambda *a: [_control('100001', selected='8.0')])
    monkeypatch.setattr(W, '_read_date', lambda page: operation['sega_date'] if page is session[2] else '01/01/2026')
    result = W.save_grades('1-LED-A', 'Parcial 2', session=session,
                          authorization='SAVE INCREASES 1ED-A PARCIAL 2',
                          replacement_baseline={'100001': 8.0}, preserve_date=True)
    assert result['outcome'] == 'unknown' and not result['date_preserved']
    assert state['clicks'] == 1


def test_shared_plan_loader_still_requires_dry_run_before_save_and_preserves_values(monkeypatch, engine):
    from sqlmodel import Session
    from musai import db
    from musai.automation.sega import _record_dry_run, diff_summary
    from musai.models import Course, Enrollment, Partial, PartialGrade, Student
    monkeypatch.setattr(W, 'engine', engine)
    monkeypatch.setattr(db, 'engine', engine)
    monkeypatch.setattr(W, 'init_db', lambda: None)
    monkeypatch.setattr(W, 'course_for', lambda sess, group: sess.get(Course, 901))
    with Session(engine) as sess:
        sess.add(Course(id=901, professor_id=91, semester_id=92, group_code='1-LED-Z',
                        subject='INGLES I', level=1))
        sess.add(Student(id=901, matricula='900001', full_name='Synthetic Student'))
        sess.add(Partial(id=901, course_id=901, name='Parcial 2',
                         sega_evaluacion='PARCIAL 2', sega_date='19/10/2026'))
        sess.add(Enrollment(course_id=901, student_id=901))
        sess.add(PartialGrade(id=901, student_id=901, partial_id=901,
                             value_0_10=8.4, extra_points=0.1))
        sess.commit()
    plan = W._load_operation('1-LED-Z', 'Parcial 2')
    assert plan['computed'] == {'900001': 8.5}
    with pytest.raises(W.SaveRefused, match='must pass a live SEGA dry-run'):
        W._operation('1-LED-Z', 'Parcial 2')
    live = {'900001': {'grade': None, 'source': 'select_blank'}}
    _record_dry_run(901, '1-LED-Z', 'PARCIAL 2', 'prod', plan['computed'], live,
                    diff_summary(plan['computed'], live))
    assert W._operation('1-LED-Z', 'Parcial 2')['computed'] == {'900001': 8.5}
    with Session(engine) as sess:
        row = sess.get(PartialGrade, 901)
        assert row.sega_status == 'dry_run_ok' and row.uploaded_at is None
        assert row.value_0_10 == 8.4 and row.extra_points == 0.1


def test_plan_excludes_withdrawn_student_but_preserves_historical_grade(monkeypatch, engine):
    from sqlmodel import Session
    from musai.models import Course, Enrollment, Partial, PartialGrade, Student
    monkeypatch.setattr(W, 'engine', engine)
    monkeypatch.setattr(W, 'init_db', lambda: None)
    monkeypatch.setattr(W, 'course_for', lambda sess, group: sess.get(Course, 911))
    with Session(engine) as sess:
        sess.add(Course(id=911, professor_id=91, semester_id=92, group_code='1-LED-Y', subject='INGLES I', level=1))
        sess.add(Partial(id=911, course_id=911, name='Parcial 1', sega_evaluacion='PARCIAL 1', sega_date='13/09/2026'))
        for sid in (911, 912):
            sess.add(Student(id=sid, matricula=str(900000+sid), full_name='Synthetic'))
            sess.add(PartialGrade(id=sid, student_id=sid, partial_id=911, value_0_10=8.0))
        sess.add(Enrollment(course_id=911, student_id=911))
        sess.commit()
    op = W._load_operation('1-LED-Y', 'Parcial 1')
    assert op['computed'] == {'900911': 8.0}
    with Session(engine) as sess:
        assert sess.get(PartialGrade, 912).value_0_10 == 8.0


# ── Task 23 step 5B-2: the chat's save and its evaluation date ────────────────

@pytest.fixture
def chat_writer(isolated_writer, monkeypatch):
    """SEGA's date lives in `state['date']` ("" = none yet); `_set_date` writes it, reads see it."""
    state, operation, session = isolated_writer
    state['date'], state['dates_set'] = '', []

    def read_date(page):
        if not state['date']:
            raise W.SaveRefused('The existing evaluation date is unreadable.')
        return state['date']

    def set_date(page, value):
        state['dates_set'].append(value)
        state['date'] = value

    monkeypatch.setattr(W, '_evaluation_date', lambda page: state['date'])
    state['opened'] = []
    monkeypatch.setattr(W, '_open_group', lambda page, *group: state['opened'].append(group) or True)
    monkeypatch.setattr(W, '_read_date', read_date)
    monkeypatch.setattr(W, '_set_date', set_date)
    return state, operation | {'origin': 'chat'}, session


def _chat_save(fixture, operation, **kwargs):
    state, _, session = fixture
    return W._save_operation(operation, 'u', 'p', actor='professor@uach.mx', headless=True, session=session,
                             replacement_baseline=None, **kwargs)


def test_chat_save_writes_the_date_when_sega_has_none(chat_writer):
    state, operation, _ = chat_writer
    result = _chat_save(chat_writer, operation | {'sega_date': '20/12/2026'}, preserve_date=False,
                        write_date=True, expected_date='')
    assert result['outcome'] == 'saved' and result['date_matches'] and result['date'] == '20/12/2026'
    assert state['dates_set'] == ['20/12/2026'] and state['clicks'] == 1
    assert len(state['opened']) == 2 and len(set(state['opened'])) == 1  # the same group for the save and the fresh read


def test_chat_save_refuses_a_sega_date_that_changed_since_the_check(chat_writer):
    state, operation, _ = chat_writer
    state['date'] = '01/12/2026'
    with pytest.raises(W.SaveRefused, match='changed since the check'):
        _chat_save(chat_writer, operation | {'sega_date': '20/12/2026'}, preserve_date=False,
                   write_date=True, expected_date='')
    assert state['clicks'] == 0 and state['dates_set'] == [] and state['contexts'] == []


def test_chat_save_keeps_segas_date_without_touching_it(chat_writer, monkeypatch):
    state, operation, _ = chat_writer
    state['date'] = '05/12/2026'
    monkeypatch.setattr(W, '_set_date', lambda *a: pytest.fail('Keeping the date must not edit it'))
    result = _chat_save(chat_writer, operation | {'sega_date': '05/12/2026'}, preserve_date=True)
    assert result['outcome'] == 'saved' and result['date_preserved'] and state['clicks'] == 1


def test_chat_save_can_change_only_the_date(chat_writer, monkeypatch):
    state, operation, _ = chat_writer
    state['date'] = '05/12/2026'
    monkeypatch.setattr(W, '_grade_controls', lambda *a: [_control('100001', selected='8.4')])
    result = _chat_save(chat_writer, operation | {'sega_date': '12/12/2026'}, preserve_date=False,
                        write_date=True, expected_date='05/12/2026')
    assert result['outcome'] == 'saved' and result['date_matches'] and state['dates_set'] == ['12/12/2026']
    assert state['clicks'] == 1


def test_chat_save_whose_date_did_not_stick_is_unknown(chat_writer, monkeypatch):
    state, operation, session = chat_writer
    monkeypatch.setattr(W, '_read_date', lambda page: '20/12/2026' if page is session[2] else '01/01/2026')
    result = _chat_save(chat_writer, operation | {'sega_date': '20/12/2026'}, preserve_date=False,
                        write_date=True, expected_date='')
    assert result['outcome'] == 'unknown' and not result['date_matches'] and state['clicks'] == 1


@pytest.mark.parametrize('keep', [True, False], ids=['date kept', 'date written'])
def test_chat_save_whose_fresh_date_cannot_be_read_is_unknown(chat_writer, monkeypatch, engine, keep):
    """Codex's reproduction: the grades match on the fresh page but its date can't be read."""
    from sqlmodel import Session, select
    from musai.models import AuditLog, Partial, PartialGrade, Student
    state, operation, session = chat_writer
    state['date'] = '05/12/2026'

    def read_date(page):
        if page is session[2]:
            return state['date']
        raise W.SaveRefused('The existing evaluation date is unreadable.')

    monkeypatch.setattr(W, '_read_date', read_date)
    n = 2301 if keep else 2302  # the engine is shared across cases
    with Session(engine) as sess:
        sess.add(Partial(id=n, course_id=101, name='Parcial 2', sega_evaluacion='PARCIAL 2'))
        student = (sess.exec(select(Student).where(Student.matricula == '100001')).first()
                   or Student(id=n, matricula='100001', full_name='Synthetic Student'))
        sess.add(student)
        sess.flush()
        sess.add(PartialGrade(id=n, student_id=student.id, partial_id=n, value_0_10=8.4))
        sess.commit()
        seen = len(sess.exec(select(AuditLog)).all())
    kwargs = (dict(preserve_date=True) if keep
              else dict(preserve_date=False, write_date=True, expected_date='05/12/2026'))
    result = _chat_save(chat_writer, operation | {'partial_id': n, 'sega_date': '05/12/2026' if keep else '20/12/2026'},
                        **kwargs)
    assert result['outcome'] == 'unknown' and not result['verification']['complete']
    assert result['verification']['matches'] == 1  # the grades did match; the date is what's unverified
    assert (result['date_preserved'] if keep else result['date_matches']) is False
    assert 'unreadable' in result['verification_error'] and state['clicks'] == 1
    with Session(engine) as sess:
        assert sess.get(PartialGrade, n).sega_status != 'saved'
        added = [a.action for a in sess.exec(select(AuditLog)).all()[seen:]]
    assert added == ['sega_save_unknown']


def test_save_from_chat_refuses_other_operations_and_a_kept_date_that_differs():
    identity = SimpleNamespace(username='u', password='p')
    with pytest.raises(W.SaveRefused, match='Not a chat operation'):
        W.save_from_chat({'sega_date': '05/12/2026'}, identity=identity, actor='a', keep_date=True,
                         current_date='05/12/2026')
    with pytest.raises(W.SaveRefused, match='live evaluation date'):
        W.save_from_chat({'origin': 'chat', 'sega_date': '20/12/2026'}, identity=identity, actor='a',
                         keep_date=True, current_date='05/12/2026')
