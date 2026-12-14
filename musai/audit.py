import json
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from sqlmodel import Session
from musai.models import AuditLog


def log(
    session: Session,
    action: str,
    *,
    actor: str = "system",
    target: str | None = None,
    env: str | None = None,
    dry_run: bool = True,
    detail: dict | None = None,
) -> AuditLog:
    entry = AuditLog(
        actor=actor,
        action=action,
        target=target,
        env=env,
        dry_run=dry_run,
        detail_json=json.dumps(detail or {}),
        created_at=datetime.utcnow(),
    )
    session.add(entry)
    session.flush()
    return entry


# Who is acting, for audit rows written deep inside automation code that never sees the request.
# `jobs.launch` sets it to the job's owner and the web middleware to the signed-in professor, so
# a backup, restore or SEGA save is recorded under the professor who asked for it (task 07).
_acting: ContextVar[str | None] = ContextVar("musai_acting", default=None)


@contextmanager
def acting_as(actor: str | None):
    token = _acting.set(actor or None)
    try:
        yield
    finally:
        _acting.reset(token)


def current_actor(default: str = "system") -> str:
    """The professor this work is for, or `default` outside a request or job (local scripts)."""
    return _acting.get() or default

