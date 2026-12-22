"""What the desktop app asks the cloud: who is using it, and whether they may.

Google only signs people in from a normal browser. The app opens one here, Google answers, and this
page sends a one-time code back to a port the app opened on the professor's own computer. The app
trades it, with a secret that never passed through the browser (PKCE), for that computer's own key.
Only the key's hash is kept, and every call looks it up, so a ban or a sign-out counts at once.
"""

import base64
import hashlib
import re
import secrets
import time
from datetime import datetime, timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlmodel import Session, select, update

from musai import access, audit, metering
from musai.db import engine
from musai.models import DesktopDevice, Professor
from musai.professors import get_or_create
from musai.web import auth

router = APIRouter(prefix="/app", tags=["desktop app"], include_in_schema=False)
CODE_LIFE = timedelta(minutes=2)
#: A computer unused this long signs in again.
IDLE = timedelta(days=90)
_WORD = re.compile(r"[A-Za-z0-9_-]{43,128}")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def challenge_of(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


@router.get("/signin")
def sign_in(request: Request, port: int = 0, state: str = "", challenge: str = ""):
    """Opened by the app in the professor's normal browser. Google always asks which account."""
    if not (1024 <= port <= 65535 and _WORD.fullmatch(state) and _WORD.fullmatch(challenge)):
        raise HTTPException(400, "Open MUS+AI on your computer and sign in from there.")
    request.session["app_signin"] = {"port": port, "state": state, "challenge": challenge, "at": int(time.time())}
    return RedirectResponse("/auth/login?next=/app/signin/finish", status_code=303)


@router.get("/signin/finish")
def finish(request: Request):
    asked = request.session.pop("app_signin", None)
    user = auth.current_user(request)
    if not asked or not user or time.time() - asked["at"] > 900:
        return RedirectResponse("/?auth_error=oauth", status_code=303)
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


class CheckIn(BaseModel):
    version: str = Field(default="", max_length=40)


def _card(sess: Session, professor: Professor) -> dict:
    left = metering.credit(sess, professor.email, is_admin=access.is_owner(professor.email))
    return {"email": professor.email, "name": professor.full_name or "", "picture": professor.picture or "",
            "access": access.status_of(professor),
            "credit": [left["state"], left["pct_left"], left["grant_micro_usd"]]}


@router.post("/token")
def trade(body: Trade):
    """The one-time code for this computer's key. A code works once, right or wrong."""
    now, key = datetime.utcnow(), secrets.token_urlsafe(32)
    with Session(engine) as sess:
        device = sess.exec(select(DesktopDevice).where(DesktopDevice.code_hash == digest(body.code))).first()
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
        return {"key": key, **_card(sess, professor)}


def device_of(sess: Session, request: Request) -> tuple[DesktopDevice, Professor]:
    """The computer and professor behind this call, or 401."""
    scheme, _, key = request.headers.get("authorization", "").partition(" ")
    device = sess.exec(select(DesktopDevice).where(
        DesktopDevice.secret_hash == digest(key))).first() if scheme == "Bearer" and _WORD.fullmatch(key) else None
    if device is None or device.revoked_at is not None or device.last_seen_at < datetime.utcnow() - IDLE:
        raise HTTPException(401, "Sign in again.")
    return device, sess.get(Professor, device.professor_id)


@router.post("/checkin")
def check_in(request: Request, body: CheckIn):
    with Session(engine) as sess:
        device, professor = device_of(sess, request)
        device.last_seen_at, device.app_version = datetime.utcnow(), body.version
        sess.add(device)
        sess.commit()
        return _card(sess, professor)


@router.post("/signout")
def sign_out(request: Request):
    with Session(engine) as sess:
        device, _ = device_of(sess, request)
        device.revoked_at = datetime.utcnow()
        sess.add(device)
        sess.commit()
    return {"ok": True}
