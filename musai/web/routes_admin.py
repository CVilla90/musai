"""Owner access and the private pilot dashboard."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from hmac import compare_digest, digest
from secrets import token_urlsafe
from time import time
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import update
from sqlmodel import Session, func, select

from musai import access, audit, diagnostics, metering, retention, scheduled_work, switches, use_counts
from musai.config import settings
from musai.db import engine
from musai.models import AuditLog, DesktopDevice, JobRequest, Professor, UsageEvent, UsageGrant
from musai.security import admin_password
from musai.semesters import day_start
from musai.web.auth import is_panel_owner
from musai.web.deps import current_professor

router = APIRouter(prefix="/admin")
_PRIVATE = {"Cache-Control": "private, no-store"}
_TTL = 15 * 60
_LONG_TTL = 24 * 3600  # "don't ask again today", on this computer only
_FAILURE_LIMIT = 5
_FAILURE_WINDOW = timedelta(minutes=10)
_FAILED_UNLOCK = "admin.unlock_failed"
UsageQuantity = Annotated[Decimal, Query(ge=0, le=100_000)]


def _owner(request):
    if not is_panel_owner(request):
        raise HTTPException(404, "No such page.")


def _binding(request):
    proof = f"admin:{settings.owner_email}:{request.session.get('admin_csrf', '')}:{settings.admin_panel_password_hash}"
    return digest(settings.session_secret.encode(), proof.encode(), "sha256").hex()


def _unlocked(request):
    grant = request.session.get("admin_unlock") or {}
    return (bool(settings.admin_panel_password_hash) and grant.get("until", 0) > time()
            and compare_digest(grant.get("binding", ""), _binding(request)))


def _page(request, *, status_code=200, **context):
    from musai.web.app import templates

    token = request.session.get("admin_csrf")
    if not token:
        token = request.session["admin_csrf"] = token_urlsafe(32)
    return templates.TemplateResponse(request=request, name="admin.html", context={
        "csrf": token, "password_ready": bool(settings.admin_panel_password_hash),
        **context,
    }, status_code=status_code, headers=_PRIVATE)


def _require_csrf(request, csrf):
    expected = request.session.get("admin_csrf")
    if not expected or not compare_digest(expected.encode(), csrf.encode()):
        raise HTTPException(403, "Reload the admin panel and try again.")


def _jobs(sess, report, professor):
    query = select(JobRequest.kind, JobRequest.status, func.count(JobRequest.id)).where(
        JobRequest.created_at < day_start(report["end"] + timedelta(days=1)))
    if report["start"]:
        query = query.where(JobRequest.created_at >= day_start(report["start"]))
    if professor:
        query = query.where(JobRequest.requested_by == professor)
    counts = {}
    for kind, status, count in sess.exec(query.group_by(JobRequest.kind, JobRequest.status)):
        row = counts.setdefault(kind, {"label": metering.label_for(kind), "total": 0, "done": 0, "failed": 0})
        row["total"] += count
        if status in ("done", "failed"):
            row[status] = count
    return sorted(counts.values(), key=lambda row: (-row["total"], row["label"]))


TABS = ("usage", "requests", "people", "settings")
_SORTS = ("name", "email", "available")
_DONE = {"approve", "decline", "ban", "unban", "granted", "scheduled_on", "scheduled_off", "switches", "not_saved"}


def _people(sess, *, q: str, status: str, sort: str, order: str):
    """Every professor with their access and this month's usage, for the People tab."""
    first, _ = metering.usage_month()
    spent = dict(sess.exec(select(UsageEvent.actor, func.sum(UsageEvent.micro_usd))
                           .where(UsageEvent.day >= first).group_by(UsageEvent.actor)).all())
    granted = dict(sess.exec(select(UsageGrant.actor, func.sum(UsageGrant.micro_usd))
                             .where(UsageGrant.created_at >= day_start(first)).group_by(UsageGrant.actor)).all())
    needle = q.strip().lower()
    computers = {}
    for device in sess.exec(select(DesktopDevice).where(DesktopDevice.revoked_at.is_(None),
                                                        DesktopDevice.secret_hash.is_not(None))
                            .order_by(DesktopDevice.last_seen_at)).all():
        computers.setdefault(device.professor_id, []).append(device)
    rows = []
    for prof in sess.exec(select(Professor)).all():
        state = access.status_of(prof)
        if status in access.STATES and state != status:
            continue
        if needle and needle not in (prof.full_name or "").lower() and needle not in prof.email:
            continue
        usage = metering.left_of(settings.usage_monthly_micro_usd + int(granted.get(prof.email) or 0),
                                 int(spent.get(prof.email) or 0))
        rows.append({"id": prof.id, "name": prof.full_name or prof.email.split("@")[0],
                     "email": prof.email, "status": state, "owner": access.is_owner(prof.email),
                     "given": usage["grant_micro_usd"] / 1e6, "used": usage["used_micro_usd"] / 1e6,
                     "left": usage["left_micro_usd"] / 1e6, "pct_left": usage["pct_left"],
                     "computers": len(computers.get(prof.id, ())),
                     "version": computers[prof.id][-1].app_version if prof.id in computers else "",
                     "last_seen": computers[prof.id][-1].last_seen_at if prof.id in computers else prof.last_seen_at})
    key = {"name": lambda r: r["name"].lower(), "email": lambda r: r["email"],
           "available": lambda r: (r["pct_left"], r["left"])}[sort if sort in _SORTS else "name"]
    rows.sort(key=key, reverse=order == "desc")
    return rows


def _requests(sess):
    rows = sess.exec(select(Professor).where(Professor.access == access.PENDING)
                     .order_by(Professor.created_at)).all()
    return [prof for prof in rows if not access.is_owner(prof.email)]


@router.get("")
def panel(request: Request, usage_window: str = "month", professor: str = "",
          start: str = "", end: str = "", tab: str = "usage", q: str = "", status: str = "",
          sort: str = "name", order: str = "asc", done: str = "",
          db_hours: UsageQuantity = Decimal(0), db_data: UsageQuantity = Decimal(0),
          db_recovery: UsageQuantity = Decimal(0), db_backups: UsageQuantity = Decimal(0)):
    _owner(request)
    tab = tab if tab in TABS else "usage"
    done = done if done in _DONE else ""
    today = metering.today_local()
    try:
        start = date.fromisoformat(start) if start else None
        end = date.fromisoformat(end) if end else None
    except ValueError:
        raise HTTPException(400, "Choose a valid report date range.") from None
    if (start and start > (end or today)) or (end and end > today):
        raise HTTPException(400, "Choose a valid report date range.")
    with Session(engine) as sess:
        current_professor(request, sess)
        if not _unlocked(request):
            return _page(request)
        retention.now_and_then(engine)
        shared = {"unlocked": True, "tab": tab, "done": done,
                  "pending_count": access.pending_count(sess),
                  "grant_choices": [(micro, micro / 1e6) for micro in access.GRANT_CHOICES]}
        if tab == "requests":
            return _page(request, requests=_requests(sess), **shared)
        if tab == "settings":
            return _page(request, scheduled=scheduled_work.status(sess), switches=switches.read(sess), **shared)
        if tab == "people":
            return _page(request, people=_people(sess, q=q, status=status, sort=sort, order=order),
                         usage_month=metering.usage_month(), tax_pct=metering.TAX_PCT, margin_pct=metering.MARGIN_PCT,
                         q=q, status=status, sort=sort if sort in _SORTS else "name",
                         order="desc" if order == "desc" else "asc", **shared)
        professors = sess.exec(select(Professor).order_by(Professor.full_name, Professor.email)).all()
        if professor and professor not in {p.email for p in professors}:
            raise HTTPException(400, "Choose a professor from the list.")
        report = metering.owner_usage_report(sess, lifetime=usage_window == "lifetime", month=usage_window == "month",
                                             professor=professor, start_date=start, end_date=end)
        workflows = _jobs(sess, report, professor)
        params = {"professor": professor} if professor else {}
        return _page(request, **shared, owner_usage=report, workflow_outcomes=workflows, professors=professors,
                     postgres=metering.postgres_estimate(db_hours, db_data, db_recovery, db_backups),
                     selected_professor=professor, start=start, end=end,
                     report_urls={window: "/admin?" + urlencode({**params, "usage_window": window})
                                  for window in ("month", "30", "lifetime")})


def _diagnostic_window(start, end):
    today = metering.today_local()
    end = end or today
    start = start or end - timedelta(days=6)
    if start > end or end > today:
        raise HTTPException(400, "Choose a valid report date range.")
    return start, end


@router.get("/diagnostics")
def diagnostics_page(request: Request, start: date | None = None, end: date | None = None):
    _owner(request)
    if not _unlocked(request):
        return RedirectResponse("/admin", status_code=303, headers=_PRIVATE)

    from musai.web.app import templates

    start, end = _diagnostic_window(start, end)
    with Session(engine) as sess:
        current_professor(request, sess)
        report = diagnostics.report(sess, start, end)
        own_ai = use_counts.own_ai(sess, start, end)  # by account, so only on this page and never in the ZIP
    return templates.TemplateResponse(request=request, name="admin_diagnostics.html", context={
        "report": report, "own_ai": own_ai, "csrf": request.session["admin_csrf"],
    }, headers=_PRIVATE)


@router.post("/diagnostics/export")
def diagnostics_export(request: Request, csrf: str = Form(""), start: date | None = Form(None),
                       end: date | None = Form(None)):
    _owner(request)
    if not _unlocked(request):
        raise HTTPException(403, "Unlock the admin panel before exporting diagnostics.")
    _require_csrf(request, csrf)
    start, end = _diagnostic_window(start, end)
    with Session(engine) as sess:
        report = diagnostics.report(sess, start, end)
    name = f"musai-diagnostics-{start.isoformat()}-to-{end.isoformat()}.zip"
    return Response(diagnostics.archive(report), media_type="application/zip",
                    headers={**_PRIVATE, "Content-Disposition": f'attachment; filename="{name}"'})


def _unlocked_owner(request, csrf):
    _owner(request)
    _require_csrf(request, csrf)
    if not _unlocked(request):
        raise HTTPException(403, "Unlock the admin panel and try again.")


@router.post("/people/{professor_id}/access")
def change_access(request: Request, professor_id: int, csrf: str = Form(""), action: str = Form(""),
                  back: str = Form("requests")):
    """Approve, decline, ban or unban one professor. Owner only, unlocked, audited."""
    _unlocked_owner(request, csrf)
    with Session(engine) as sess:
        owner = current_professor(request, sess)
        prof = sess.get(Professor, professor_id)
        if prof is None:
            raise HTTPException(404, "No such professor.")
        try:
            access.change(sess, prof, action, actor=owner.email)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        sess.commit()
    tab = back if back in TABS else "requests"
    return RedirectResponse(f"/admin?tab={tab}&done={action}", status_code=303, headers=_PRIVATE)


@router.post("/people/{professor_id}/grant")
def grant_usage(request: Request, professor_id: int, csrf: str = Form(""), amount: int = Form(0)):
    """Add usage for one professor, after the confirmation dialog. Owner only, unlocked, audited."""
    _unlocked_owner(request, csrf)
    with Session(engine) as sess:
        owner = current_professor(request, sess)
        prof = sess.get(Professor, professor_id)
        if prof is None:
            raise HTTPException(404, "No such professor.")
        try:
            access.grant(sess, prof, amount, actor=owner.email)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        sess.commit()
    return RedirectResponse("/admin?tab=people&done=granted", status_code=303, headers=_PRIVATE)


@router.post("/settings/scheduled-work")
def set_scheduled_work(request: Request, csrf: str = Form(""), enabled: str = Form(""),
                       confirmed: str = Form("")):
    """Turn scheduled work on or off for everyone. Owner only, unlocked, audited.

    Turning it on starts workflows for every professor, so it takes two clicks: the button opens
    a dialog, and only the dialog's form carries `confirmed=yes`. Turning it off is one click.
    """
    _unlocked_owner(request, csrf)
    on = enabled == "on"
    if on and confirmed != "yes":
        raise HTTPException(409, "Confirm in the dialog to turn scheduled work on.")
    with Session(engine) as sess:
        owner = current_professor(request, sess)
        scheduled_work.set_enabled(sess, on, actor=owner.email)
        sess.commit()
    return RedirectResponse(f"/admin?tab=settings&done=scheduled_{'on' if on else 'off'}",
                            status_code=303, headers=_PRIVATE)


@router.post("/settings/switches")
def set_switches(request: Request, csrf: str = Form(""), on: list[str] = Form([]), minimum: str = Form(""),
                 release: str = Form(""), own_ai: str | None = Form(None)):
    """What every desktop app may do, and the oldest version allowed. Owner only, unlocked, audited."""
    _unlocked_owner(request, csrf)
    with Session(engine) as sess:
        try:
            switches.save(sess, actor=current_professor(request, sess).email, minimum=minimum.strip(), release=release.strip(),
                          off=[name for name in switches.NAMES if name not in on], own_ai=own_ai)
        except ValueError:
            return RedirectResponse("/admin?tab=settings&done=not_saved", status_code=303, headers=_PRIVATE)
        sess.commit()
    return RedirectResponse("/admin?tab=settings&done=switches", status_code=303, headers=_PRIVATE)


@router.post("/unlock")
def unlock(request: Request, csrf: str = Form(""), password: str = Form(""), remember: str = Form("")):
    _owner(request)
    _require_csrf(request, csrf)
    value = settings.admin_panel_password_hash
    if not value:
        return _page(request, status_code=503)
    with Session(engine) as sess:
        professor = current_professor(request, sess)
        # Serialize guesses across workers using the same database.
        sess.execute(update(Professor).where(Professor.id == professor.id).values(id=Professor.id))
        now = datetime.utcnow()
        attempts = sess.exec(select(func.count(AuditLog.id)).where(
            AuditLog.actor == professor.email, AuditLog.action == _FAILED_UNLOCK,
            AuditLog.created_at > now - _FAILURE_WINDOW)).one()
        too_many = attempts >= _FAILURE_LIMIT
        ok = not too_many and admin_password.verify(password, value)
        if not too_many:
            audit.log(sess, "admin.unlocked" if ok else _FAILED_UNLOCK,
                      actor=professor.email, target="admin")
        sess.commit()
    # Only now, with the owner's row free: the page reads and writes that row on a connection of its own.
    if too_many:
        return _page(request, status_code=429, error="rate")
    if not ok:
        return _page(request, status_code=403, error="password")
    request.session["admin_unlock"] = {
        "until": int(time()) + (_LONG_TTL if remember == "yes" else _TTL), "binding": _binding(request)}
    return RedirectResponse("/admin", status_code=303, headers=_PRIVATE)


@router.post("/lock")
def lock(request: Request, csrf: str = Form("")):
    _owner(request)
    _require_csrf(request, csrf)
    request.session.pop("admin_unlock", None)
    return RedirectResponse("/admin", status_code=303, headers=_PRIVATE)
