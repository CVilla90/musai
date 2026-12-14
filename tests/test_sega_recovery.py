"""Recovery replacements retain ordinary writer refusals and require exact reviewed state."""
import pytest
from musai.automation.sega_writer import _preflight_increases, SaveRefused


def control(mat='100001', selected='6.0', disabled=False):
    return dict(matricula=mat, selected_text=selected, disabled=disabled,
                option_labels=['6.0', '7.0', '8.0'], row_index=1)


def test_increase_and_unchanged_are_allowed():
    assert _preflight_increases({'100001': 7.0}, [control()], {'100001': 6.0}) == [
        dict(matricula='100001', row_index=1, label='7.0')]
    assert _preflight_increases({'100001': 6.0}, [control()], {'100001': 6.0}) == []


@pytest.mark.parametrize('target,baseline,controls', [
    (5.0, {'100001': 6.0}, [control()]),
    (7.0, {'100001': 5.0}, [control()]),
    (7.0, {}, [control()]),
    (7.0, {'100001': 6.0}, []),
    (7.0, {'100001': 6.0}, [control(), control()]),
    (7.0, {'100001': 6.0}, [control(selected='NP')]),
    (7.0, {'100001': 6.0}, [control(selected='')]),
    (7.0, {'100001': 6.0}, [control(disabled=True)]),
    (9.0, {'100001': 6.0}, [control()]),
    (float('nan'), {'100001': 6.0}, [control()]),
    (7.01, {'100001': 6.0}, [control()]),
])
def test_unsafe_replacements_refused(target, baseline, controls):
    with pytest.raises(SaveRefused):
        _preflight_increases({'100001': target}, controls, baseline)
