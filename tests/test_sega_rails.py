"""SEGA's rails, on the local simulator: nothing can confirm, a check can't save, and one exact group is opened."""
import pytest

import devtools.sega_sim as sim
from devtools.sega_sim import Sega, running
from musai.automation import sega, sega_writer
from musai.config import settings
from tests.test_sega_sim import PLAN, REAL_READ, STUDENTS, _operation, _write

#: A pop-up whose first button confirms the grades, as SEGA could show one day.
ASKS_TO_CONFIRM = """
setTimeout(() => {
  const box = document.createElement('div'); box.setAttribute('role', 'dialog');
  box.innerHTML = '<h2>Recuerde confirmar</h2><button type="button">%s</button><button type="button">Ahora no</button>';
  const [yes, no] = box.querySelectorAll('button');
  yes.onclick = () => { send('/confirmar_calificaciones.json'); box.remove(); };
  no.onclick = () => box.remove();
  document.body.appendChild(box);
}, 0);
"""


@pytest.fixture
def quiet(monkeypatch, engine):
    monkeypatch.setattr(sega, "_shot", lambda *a, **k: None)
    monkeypatch.setattr(sega_writer, "_shot", lambda *a, **k: None)
    monkeypatch.setattr(sega_writer, "engine", engine)


def _read(monkeypatch, fake, plan=PLAN):
    with running(fake) as url:
        monkeypatch.setattr(settings, "sega_base_url", url)
        return REAL_READ(plan, "u", "p", headless=True, with_state=True)


@pytest.mark.parametrize("label", ["Confirmar PARCIAL 1", "Aceptar"])
def test_a_pop_up_that_asks_something_is_never_answered(quiet, monkeypatch, label):
    monkeypatch.setattr(sim, "SCRIPT", sim.SCRIPT + ASKS_TO_CONFIRM % label)
    fake = Sega.of([("INGLES I", "1ED-A", STUDENTS)])
    snapshot, _state = _read(monkeypatch, fake)
    assert not fake.confirms and set(snapshot) == {number for number, _name in STUDENTS}


def test_a_confirm_or_a_save_never_leaves_the_computer_during_a_check(quiet, monkeypatch):
    """Even if the page itself sent them, the browser context stops both."""
    monkeypatch.setattr(sim, "SCRIPT", sim.SCRIPT + """
setTimeout(() => { for (const path of ['/confirmar_calificaciones.json', '/guardar_calificaciones.json'])
  fetch(path, {method: 'POST', body: '{}', headers: {'Content-Type': 'application/json'}}).catch(() => {}); }, 0);""")
    fake = Sega.of([("INGLES I", "1ED-A", STUDENTS)])
    _read(monkeypatch, fake)
    assert not fake.confirms and not fake.saves


def test_a_save_still_saves_and_still_cannot_confirm(quiet, monkeypatch):
    monkeypatch.setattr(sim, "SCRIPT", sim.SCRIPT + """
setTimeout(() => fetch('/confirmar_calificaciones.json', {method: 'POST', body: '{}'}).catch(() => {}), 0);""")
    fake = Sega.of([("INGLES I", "1ED-A", STUDENTS)])
    with running(fake) as url:
        monkeypatch.setattr(settings, "sega_base_url", url)
        assert _write(_operation())["outcome"] == "saved"
    assert len(fake.saves) == 1 and not fake.confirms


def test_the_group_opens_with_its_own_subject_accents_aside(quiet, monkeypatch):
    fake = Sega.of([("ESTADISTICA", "3A", STUDENTS), ("MATEMATICAS BASICAS", "3A", STUDENTS)])
    first, second = fake.groups.values()
    first.evaluations[1].grades, second.evaluations[1].grades = {STUDENTS[0][0]: "8.4"}, {STUDENTS[0][0]: "9.1"}
    plan = PLAN | {"materia": "Matemáticas Básicas", "sega_group": "3A"}
    snapshot, _state = _read(monkeypatch, fake, plan)
    assert snapshot[STUDENTS[0][0]]["grade"] == 9.1


def test_a_group_listed_with_another_subject_is_never_opened(quiet, monkeypatch):
    monkeypatch.setattr(sega, "_open_group", lambda page, materia, grupo, real=sega._open_group: real(
        page, materia, grupo, timeout=1.0))
    fake = Sega.of([("ESTADISTICA", "3A", STUDENTS)])
    with pytest.raises(RuntimeError, match="Could not open group"):
        _read(monkeypatch, fake, PLAN | {"materia": "QUIMICA", "sega_group": "3A"})
