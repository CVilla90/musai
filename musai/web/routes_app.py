"""What the desktop app asks the cloud: who is using it, and whether they may.

Google only signs people in from a normal browser. The app opens one here, Google answers, and this
page sends a one-time code back to a port the app opened on the professor's own computer. The app
trades it, with a secret that never passed through the browser (PKCE), for that computer's own key.
Only the key's hash is kept, and every call looks it up, so a ban or a sign-out counts at once.
"""

import base64
import hashlib
import json
import logging
import re
import secrets
import time
from datetime import date, datetime, timedelta
from typing import Literal
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlmodel import Session, select, update

from musai import access, audit, i18n, metering, observability, switches, use_counts
from musai.config import settings
from musai.db import engine
from musai.models import AuditLog, DesktopDevice, JobRequest, Professor
from musai.professors import get_or_create
from musai.web import auth, language

_log = logging.getLogger("uvicorn.error")
router = APIRouter(prefix="/app", tags=["desktop app"], include_in_schema=False)
CODE_LIFE = timedelta(minutes=2)
#: Seconds to choose the account in the browser. The app waits a little longer (`account.WAIT_FOR_BROWSER`).
SIGN_IN_LIMIT = 10 * 60
#: A computer unused this long signs in again.
IDLE = timedelta(days=90)
_WORD = re.compile(r"[A-Za-z0-9_-]{43,128}")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def challenge_of(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


@router.get("/signin")
def sign_in(request: Request, port: int = 0, state: str = "", challenge: str = "", lang: str = ""):
    """Opened by the app in the professor's normal browser. Google always asks which account."""
    if not (1024 <= port <= 65535 and _WORD.fullmatch(state) and _WORD.fullmatch(challenge)):
        raise HTTPException(400, "Open MUS+AI on your computer and sign in from there.")
    request.session["app_signin"] = {"port": port, "state": state, "challenge": challenge, "at": int(time.time())}
    answer = RedirectResponse("/auth/login?next=/app/signin/finish", status_code=303)
    if spoken := i18n.normalize(lang):  # what the browser may have to explain, in the app's language
        language.set_cookie(answer, spoken)
    return answer


@router.get("/signin/finish")
def finish(request: Request):
    asked = request.session.pop("app_signin", None)
    user = auth.current_user(request)
    if not asked or not user or time.time() - asked["at"] > SIGN_IN_LIMIT:
        if not auth.is_panel_owner(request):
            request.session.pop("user", None)
        return RedirectResponse(f"/?auth_error={'late' if asked and user else 'oauth'}", status_code=303)
    code = secrets.token_urlsafe(32)
    with Session(engine) as sess:
        professor = get_or_create(sess, email=user["email"], full_name=user.get("name") or "",
                                  picture=user.get("picture") or None)
        sess.add(DesktopDevice(professor_id=professor.id, code_hash=digest(code), challenge=asked["challenge"],
                               code_expires_at=datetime.utcnow() + CODE_LIFE))
        sess.commit()
    if not auth.is_panel_owner(request):  # professors have nothing to do on this site
        request.session.pop("user", None)
    back = urlencode({"code": code, "state": asked["state"]})
    return RedirectResponse(f"http://127.0.0.1:{asked['port']}/signed-in?{back}", status_code=303,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


class Trade(BaseModel):
    code: str = Field(max_length=200)
    verifier: str = Field(max_length=200)
    version: str = Field(default="", max_length=40)


class Job(BaseModel):
    kind: str = Field(max_length=80)
    status: Literal["done", "failed"]
    created: datetime
    finished: datetime
    code: str = Field(default="", max_length=80)
    release: str = Field(default="", max_length=80)
    check_moodle: bool = False


class Event(BaseModel):
    action: Literal[observability.HTTP_ERROR, observability.AI_TURN]
    at: datetime
    detail: dict


class CheckIn(BaseModel):
    version: str = Field(default="", max_length=40)
    jobs: list[Job] = Field(default=[], max_length=200)
    jobs_to: int = Field(default=0, ge=0, lt=2**31)
    events: list[Event] = Field(default=[], max_length=200)
    events_to: int = Field(default=0, ge=0, lt=2**31)
    use: dict[date, dict[str, int]] = Field(default={}, max_length=31)


def _card(sess: Session, professor: Professor, device: DesktopDevice) -> dict:
    left = metering.credit(sess, professor.email)
    return {"email": professor.email, "name": professor.full_name or "", "picture": professor.picture or "",
            "access": access.status_of(professor),
            "credit": [left["state"], left["pct_left"], left["grant_micro_usd"]],
            **switches.read(sess), "owner": access.is_owner(professor.email),
            "read": [device.jobs_read, device.events_read]}


@router.post("/token")
def trade(body: Trade):
    """The one-time code for this computer's key. A code works once, right or wrong."""
    now, key = datetime.utcnow(), secrets.token_urlsafe(32)
    with Session(engine) as sess:
        device = sess.exec(select(DesktopDevice).where(DesktopDevice.code_hash == digest(body.code),
                                                         DesktopDevice.challenge.is_not(None))).first()
        good = (device is not None and device.code_expires_at > now
                and secrets.compare_digest(device.challenge or "", challenge_of(body.verifier)))
        if device is not None:
            used = sess.execute(update(DesktopDevice).where(
                DesktopDevice.id == device.id, DesktopDevice.code_hash == digest(body.code),
            ).values(code_hash=None, challenge=None, code_expires_at=None, last_seen_at=now, app_version=body.version,
                     secret_hash=digest(key) if good else None, revoked_at=None if good else now)).rowcount
            sess.commit()
            good = good and used == 1
        if not good:
            raise HTTPException(401, "This sign-in expired.")
        professor = sess.get(Professor, device.professor_id)
        audit.log(sess, "app.signed_in", actor=professor.email, target=f"device:{device.id}", dry_run=False,
                  detail={"version": body.version})
        sess.commit()
        return {"key": key, **_card(sess, professor, device)}


def device_of(sess: Session, request: Request) -> tuple[DesktopDevice, Professor]:
    """The computer and professor behind this call, or 401."""
    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    device = sess.exec(select(DesktopDevice).where(
        DesktopDevice.secret_hash == digest(key))).first() if scheme == "Bearer" and _WORD.fullmatch(key) else None
    if device is None or device.revoked_at is not None or device.last_seen_at < datetime.utcnow() - IDLE:
        raise HTTPException(401, "Sign in again.")
    return device, sess.get(Professor, device.professor_id)


def _write_down(sess: Session, professor: Professor, device: DesktopDevice, body: CheckIn) -> None:
    """What this computer did, into the tables Admin reads. Codes and counts, checked again here."""
    now = datetime.utcnow()
    moment = lambda value: min(value.replace(tzinfo=None), now)
    if body.jobs_to > device.jobs_read:
        for job in body.jobs:
            sess.add(JobRequest(
                kind=observability.identifier(job.kind), status=job.status, requested_by=professor.email,
                created_at=moment(job.created), finished_at=moment(job.finished), result_json=json.dumps({
                    "release": observability.identifier(job.release), "check_moodle": job.check_moodle,
                    **({"diagnostics_error_code": observability.identifier(job.code)} if job.code else {})})))
        device.jobs_read = body.jobs_to
    if body.events_to > device.events_read:
        for event in body.events:
            sess.add(AuditLog(actor=professor.email, action=event.action, target=f"device:{device.id}", dry_run=False,
                              created_at=moment(event.at), detail_json=json.dumps(observability.shareable(event.detail))))
        device.events_read = body.events_to
    use_counts.write_down(sess, professor.email, device.id, body.use)


@router.post("/checkin")
def check_in(request: Request, body: CheckIn):
    with Session(engine) as sess:
        device, professor = device_of(sess, request)
        if access.status_of(professor) == access.APPROVED:
            try:
                with sess.begin_nested():
                    _write_down(sess, professor, device, body)
            except Exception as error:  # a report is never worth a professor's access: skip it and answer
                _log.error("check-in: a report could not be saved (%s)", type(error).__name__)
                sess.refresh(device)
                device.jobs_read = max(device.jobs_read, body.jobs_to)
                device.events_read = max(device.events_read, body.events_to)
        device.last_seen_at, device.app_version = datetime.utcnow(), body.version
        sess.add(device)
        metering.record(sess, metering.SHARED, "check_in", database=metering.database_seconds())
        sess.commit()
        return _card(sess, professor, device)


@router.post("/signout")
def sign_out(request: Request):
    with Session(engine) as sess:
        device, _ = device_of(sess, request)
        device.revoked_at = datetime.utcnow()
        sess.add(device)
        sess.commit()
    return {"ok": True}


@router.post("/signout-others")
def sign_out_others(request: Request):
    """For a lost, sold or shared computer: every key of this professor stops working, except the one that asks."""
    with Session(engine) as sess:
        device, professor = device_of(sess, request)
        count = sess.execute(update(DesktopDevice).where(
            DesktopDevice.professor_id == professor.id, DesktopDevice.id != device.id,
            DesktopDevice.revoked_at.is_(None), DesktopDevice.secret_hash.is_not(None),
        ).values(revoked_at=datetime.utcnow())).rowcount
        audit.log(sess, "app.signed_out_others", actor=professor.email, target=f"device:{device.id}", dry_run=False,
                  detail={"computers": count})
        sess.commit()
    return {"computers": count}


@router.post("/admin-link")
def admin_link(request: Request):
    """One use, one minute: opens Admin in the owner's app. Admin still asks for its password."""
    with Session(engine) as sess:
        device, professor = device_of(sess, request)
        if professor.email != settings.owner_email or "admin_email" not in settings.model_fields_set:
            raise HTTPException(403, "Admin is only for the owner.")
        ticket = secrets.token_urlsafe(32)
        device.code_hash, device.code_expires_at = digest(ticket), datetime.utcnow() + timedelta(minutes=1)
        sess.add(device)
        sess.commit()
    return {"ticket": ticket}


@router.get("/admin")
def open_admin(request: Request, ticket: str = ""):
    with Session(engine) as sess:
        device = sess.exec(select(DesktopDevice).where(
            DesktopDevice.code_hash == digest(ticket), DesktopDevice.challenge.is_(None),
            DesktopDevice.revoked_at.is_(None), DesktopDevice.code_expires_at > datetime.utcnow())).first()
        if device is None:
            return RedirectResponse("/", status_code=303)
        professor = sess.get(Professor, device.professor_id)
        used = sess.execute(update(DesktopDevice).where(
            DesktopDevice.id == device.id, DesktopDevice.code_hash == digest(ticket),
        ).values(code_hash=None, code_expires_at=None)).rowcount
        if used != 1 or professor.email != settings.owner_email:
            return RedirectResponse("/", status_code=303)
        audit.log(sess, "app.admin_opened", actor=professor.email, target=f"device:{device.id}", dry_run=False)
        sess.commit()
        request.session["user"] = auth._session_user(professor.email, {"name": professor.full_name, "picture": professor.picture})
    return RedirectResponse("/admin", status_code=303, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
