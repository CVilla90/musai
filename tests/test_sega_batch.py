from contextlib import contextmanager
from copy import deepcopy
import json

import pytest

from musai.automation import sega_batch as B
from musai.automation.sega import diff_summary
from musai.automation.sega_writer import SaveRefused


def plan(group='1-LED-A', **changes):
    return dict(course_id=101, partial_id=201, professor_id=91, semester_id=92,
                group_code=group, sega_group=group.replace('-LED-', 'ED-'),
                evaluacion='PARCIAL 2', sega_date='19/10/2026', materia='INGLES I',
                env='prod', computed={'100001': 8.4}, **changes)


@pytest.fixture
def fake_batch(monkeypatch):
    events = {'sessions': 0, 'reads': [], 'saves': [], 'closed': False}
    plans = {group: plan(group) for group in ['1-LED-A', '1-LED-B']}
    plans['1-LED-B']['course_id'] = 102
    plans['1-LED-B']['partial_id'] = 202
    monkeypatch.setattr(B, '_load_operation', lambda group, partial, **kw: deepcopy(plans[group]))

    @contextmanager
    def session(**kw):
        events['sessions'] += 1
        resources = object(), object(), object()
        events['resources'] = resources
        try:
            yield resources
        finally:
            events['closed'] = True

    def read(page, operation):
        assert page is events['resources'][2]
        events['reads'].append(operation['group_code'])
        return diff_summary(operation['computed'], {
            '100001': {'grade': None, 'source': 'select_blank'}})

    def save(group, partial, **kw):
        assert kw['session'] is events['resources']
        assert kw['expected_operation'] == plans[group]
        events['saves'].append(group)
        diff = diff_summary(plans[group]['computed'], {'100001': {'grade': 8.4}})
        return {'outcome': 'saved', 'verification': {'complete': True},
                'verification_diff': diff}

    monkeypatch.setattr(B, 'sega_session', session)
    monkeypatch.setattr(B, '_read', read)
    monkeypatch.setattr(B, 'save_grades', save)
    return events, plans


def run(tmp_path, **kw):
    return B.run_batch(['1-LED-A', '1-LED-B'], 'Parcial 2',
                       manifest=tmp_path / 'run.json', **kw)


TOKENS = ['SAVE 1ED-A PARCIAL 2', 'SAVE 1ED-B PARCIAL 2']


def test_dry_run_is_default_and_never_calls_the_writer(tmp_path, fake_batch):
    events, _ = fake_batch
    report = run(tmp_path)
    assert all(e['stage'] == 'dry_run_complete' for e in report['groups'])
    assert events['sessions'] == 1 and events['closed']
    assert len(events['reads']) == 2 and events['saves'] == []
    assert not (tmp_path / 'run.json.lock').exists()


def test_apply_reuses_session_and_verification_diff_without_a_third_read(tmp_path, fake_batch):
    events, _ = fake_batch
    report = run(tmp_path, apply=True, authorizations=TOKENS)
    assert all(e['stage'] == 'verified' for e in report['groups'])
    assert events['sessions'] == 1 and len(events['reads']) == len(events['saves']) == 2
    # Completed checkpoints resume without creating a browser or repeating any work.
    assert run(tmp_path, apply=True, authorizations=TOKENS) == report
    assert events['sessions'] == 1 and len(events['saves']) == 2


@pytest.mark.parametrize('tokens', [[], TOKENS[:1], [TOKENS[0], TOKENS[0]],
                                    TOKENS + ['SAVE 1ED-C PARCIAL 2']])
def test_apply_requires_exact_authorization_for_every_group_before_a_browser(tmp_path, fake_batch, tokens):
    events, _ = fake_batch
    with pytest.raises(SaveRefused, match='exact SAVE'):
        run(tmp_path, apply=True, authorizations=tokens)
    assert events['sessions'] == 0


def test_cross_owner_batch_refuses_before_a_browser(tmp_path, fake_batch):
    events, plans = fake_batch
    plans['1-LED-B']['professor_id'] = 93
    with pytest.raises(SaveRefused, match='one identified owner'):
        run(tmp_path)
    assert events['sessions'] == 0


def test_changed_grade_plan_cannot_reuse_a_completed_checkpoint(tmp_path, fake_batch):
    events, plans = fake_batch
    run(tmp_path)
    plans['1-LED-A']['computed']['100001'] = 9.0
    with pytest.raises(SaveRefused, match='different plan'):
        run(tmp_path)
    assert events['sessions'] == 1


@pytest.mark.parametrize('stage', ['saving', 'unknown'])
def test_interrupted_or_unknown_save_cannot_resume_automatically(tmp_path, fake_batch, stage):
    events, _ = fake_batch
    run(tmp_path, apply=True, authorizations=TOKENS)
    path = tmp_path / 'run.json'
    report = json.loads(path.read_text())
    report['groups'][0]['stage'] = stage
    path.write_text(json.dumps(report))
    with pytest.raises(SaveRefused, match='no automatic retry'):
        run(tmp_path, apply=True, authorizations=TOKENS)
    assert events['sessions'] == 1 and len(events['saves']) == 2


def test_conflicting_live_grade_refuses_only_that_group(tmp_path, fake_batch, monkeypatch):
    events, plans = fake_batch
    original = B._read
    def read(page, operation):
        if operation['group_code'] == '1-LED-A':
            return diff_summary(operation['computed'], {'100001': {'grade': 7.0}})
        return original(page, operation)
    monkeypatch.setattr(B, '_read', read)
    report = run(tmp_path, apply=True, authorizations=TOKENS)
    assert [entry['stage'] for entry in report['groups']] == ['refused', 'verified']
    assert events['saves'] == ['1-LED-B']


def test_uncertain_result_is_checkpointed_without_retry(tmp_path, fake_batch, monkeypatch):
    events, _ = fake_batch
    def save(*args, **kw):
        events['saves'].append(args[0])
        raise RuntimeError('connection lost after click')
    monkeypatch.setattr(B, 'save_grades', save)
    report = run(tmp_path, apply=True, authorizations=TOKENS)
    assert all(e['stage'] == 'unknown' for e in report['groups'])
    assert len(events['saves']) == 2
    with pytest.raises(SaveRefused, match='no automatic retry'):
        run(tmp_path, apply=True, authorizations=TOKENS)
    assert len(events['saves']) == 2


def test_an_incomplete_verification_diff_never_marks_batch_verified(tmp_path, fake_batch, monkeypatch):
    monkeypatch.setattr(B, 'save_grades', lambda *a, **kw: {
        'outcome': 'saved', 'verification': {'complete': True},
        'verification_diff': diff_summary({'100001': 8.4}, {}),
    })
    report = run(tmp_path, apply=True, authorizations=TOKENS)
    assert all(e['stage'] == 'unknown' for e in report['groups'])


def test_same_manifest_cannot_be_used_by_two_processes(tmp_path, fake_batch):
    events, _ = fake_batch
    (tmp_path / 'run.json.lock').touch()
    with pytest.raises(FileExistsError):
        run(tmp_path)
    assert events['sessions'] == 0


def test_diff_summary_is_compact_and_classifies_blanks_missing_extra_and_unreadable(capsys):
    computed = {str(mat): 8.4 for mat in range(100001, 100006)}
    diff = diff_summary(computed, {
        '100001': {'grade': 8.4}, '100002': {'grade': 7.0},
        '100003': {'grade': None, 'source': 'select_blank'},
        '100004': {'grade': None, 'source': 'none'}, '100006': {'grade': 9.0},
    })
    assert diff == {'matches': 1, 'differs': 1, 'missing_in_sega': 1, 'extra_in_sega': 1,
                    'blank': 1, 'unreadable': 1, 'skipped_deactivated': 1,
                    'active_total': 4, 'total': 5}
    assert capsys.readouterr().out == ''


def test_cli_defaults_to_dry_run_and_keeps_details_out_of_console(tmp_path, monkeypatch, capsys):
    def fake_run(groups, partial, **kwargs):
        assert kwargs['apply'] is False and kwargs['authorizations'] == []
        print('Synthetic student details for private log only')
        kwargs['emit']({'group': '1-LED-A', 'stage': 'dry_run_complete'})
        return {'groups': [{'stage': 'dry_run_complete'}]}
    monkeypatch.setattr(B, 'run_batch', fake_run)
    monkeypatch.setattr(B.sys, 'argv', ['sega_batch', '--groups', '1-LED-A', '--partial',
                                     'Parcial 2', '--manifest', str(tmp_path / 'run.json')])
    with pytest.raises(SystemExit) as error:
        B.main()
    assert error.value.code == 0
    output = capsys.readouterr()
    assert 'student details' not in output.out and not output.err
    assert all(isinstance(json.loads(line), dict) for line in output.out.splitlines())
    assert 'student details' in (tmp_path / 'run.json.log').read_text()
