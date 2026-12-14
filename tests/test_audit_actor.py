"""Audit rows name the professor who acted, not the owner (task 07 security review).

Until December 13, 2026, eighteen audit calls in the automation and partial-grade code wrote the
literal actor "carlos", so with more than one professor every backup, restore, SEGA save and
message batch would have been recorded under the owner's name.
"""

import threading
from pathlib import Path

from musai import audit, jobs


def test_no_audit_call_hard_codes_a_person():
    offenders = [f"{path}:{n}" for path in Path("musai").rglob("*.py")
                 for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                 if 'actor="carlos"' in line or "actor='carlos'" in line]
    assert not offenders, offenders


def test_a_job_runs_as_its_owner(monkeypatch):
    seen = {}
    done = threading.Event()
    monkeypatch.setattr(jobs, "update", lambda *a, **k: None)

    def work(job_id):
        seen["actor"] = audit.current_actor()
        done.set()
        return {"ok": True}

    jobs.launch(1, "test_kind", owner="colleague.a@uach.mx", work=work)
    assert done.wait(5)
    assert seen["actor"] == "colleague.a@uach.mx"


def test_outside_a_job_the_actor_is_not_a_person():
    assert audit.current_actor() == "system"
    with audit.acting_as("colleague.b@uach.mx"):
        assert audit.current_actor() == "colleague.b@uach.mx"
    assert audit.current_actor() == "system"
