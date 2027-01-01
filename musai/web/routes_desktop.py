"""Pages only the desktop app has: the "ask first" window, the checkup and this computer's settings."""

import threading

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlmodel import Session

from musai import jobs, releases
from musai.db import engine
from musai.config import settings
from musai.desktop import account, checkup, control, keys, preferences, updates, win
from musai.moodle_spaces import PORTAL, source_preferences
from musai.own_ai import door
from musai.version import VERSION
from musai.web import language
from musai.web.deps import current_professor

router = APIRouter(prefix="/desktop", tags=["desktop"])
CHECKS = ("browser", "internet", "disk")


def _render(request: Request, template: str, /, **context):
    from musai.web.app import templates

    return templates.TemplateResponse(request, template, context)


def _professor(request: Request):
    with Session(engine, expire_on_commit=False) as sess:
        return current_professor(request, sess)


def computer_settings(email: str = "") -> dict:
    """What the "This computer" tab shows."""
    return {**preferences.read(), "own_ai": door.card(email) if email else None, "startup": win.starts_with_windows(),
            "startup_available": win.startup_command() is not None, "version": VERSION, "own_key": bool(settings.gemini_api_key)}


# ── signing in ───────────────────────────────────────────────────────────────

def sign_in_page(request: Request):
    """The first page while nobody is signed in on this computer. Shown at `/`."""
    now = account.progress()
    if account.status() == "outdated" and updates.now()["step"] == "":
        updates.begin()
    return _render(request, "desktop_signin.html", status=account.status(), email=account.email(), next="/",
                   allowed_domain=settings.allowed_email_domain, download=releases.installer(account.told().get("release")),
                   checking=account.checking(), trouble=account.trouble(), **now)


@router.post("/signin")
def sign_in(request: Request):
    account.begin(finished=lambda: control.show(), lang=language.current(request))
    return RedirectResponse("/", status_code=303)


@router.get("/signin/progress")
def sign_in_progress():
    return {"step": account.progress()["step"]}


@router.get("/signin/status")
def access_now():
    """The page of someone waiting to get in looks here, and moves by itself."""
    return {"status": account.status(), "checking": account.checking(), "trouble": account.trouble()}


@router.get("/signin/update")
def update_progress():
    return updates.now()


@router.post("/signin/update")
def install_update(request: Request):
    """Close, install the version that is ready and open again. Works signed out too: an app that is
    too old lets nobody in. The local server's lock is what guards it."""
    if control.working():
        return _settings(error="MUS+AI is working on something now. Wait for it to finish, then update.")
    if updates.restart():
        control.quit_app()
    return RedirectResponse("/", status_code=303)


@router.post("/signin/check")
def check_access():
    """The page comes back at once and says "Checking…" while the server wakes up."""
    asking = threading.Thread(target=account.check_in, name="musai-recheck", daemon=True)
    asking.start()
    asking.join(1.5)
    updates.begin()
    return RedirectResponse("/", status_code=303)


@router.post("/admin")
def open_admin(request: Request, theme: str = Form("")):
    """The owner's Admin lives in the cloud; the app opens it in a window of its own, in the theme of the page
    that asked. Never ask the page from here: it waits for this answer, and both would wait forever."""
    _professor(request)
    try:
        address = account.admin_address()
    except account.Unreachable:
        address = ""
    if not address:
        return _settings(error="Admin could not be opened. Check your internet connection and try again.")
    control.open_admin(address, theme)
    return Response(status_code=204)  # the app stays on the page it was on


# ── scheduled work ───────────────────────────────────────────────────────────

@router.get("/ask", response_class=HTMLResponse)
def ask(request: Request):
    _professor(request)
    return _render(request, "desktop_ask.html", tasks=control.waiting())


@router.post("/ask")
def answer(request: Request, intent: str = Form(""), task: list[str] = Form([]), back: str = Form("")):
    """`start` approves the tasks that were on the page; anything else means later."""
    _professor(request)
    if control.scheduler is not None:
        if intent == "start":
            control.scheduler.start_now(task)
        else:
            control.scheduler.later()
    # The small window closes itself; from the home page the professor stays there.
    return RedirectResponse("/" if back == "home" else "/desktop/ask/done", status_code=303)


@router.get("/ask/done", response_class=HTMLResponse)
def answered(request: Request):
    _professor(request)
    return _render(request, "desktop_ask.html", tasks=[], done=True)


# ── the checkup ──────────────────────────────────────────────────────────────

@router.get("/checkup", response_class=HTMLResponse)
def checkup_page(request: Request):
    _professor(request)
    preferences.save(checked=True)
    return _render(request, "desktop_checkup.html", checks=CHECKS)


@router.get("/checkup/{name}", response_class=HTMLResponse)
def check(request: Request, name: str):
    if name not in CHECKS:
        return Response(status_code=404)
    with Session(engine, expire_on_commit=False) as sess:
        sources, _ = source_preferences(sess, current_professor(request, sess))
    if name == "internet":
        result = checkup.internet([host for host in sources if host != PORTAL])
    else:
        result = getattr(checkup, name)()
    return _render(request, "desktop_check.html", name=name, result=result, job=None)


@router.post("/browser", response_class=HTMLResponse)
def download_browser(request: Request):
    professor = _professor(request)
    running = jobs.running_for(professor.email, checkup.BROWSER_DOWNLOAD)
    job_id = running["id"] if running else jobs.start(
        checkup.BROWSER_DOWNLOAD, owner=professor.email, work=checkup.download_browser)
    return _browser_job(request, professor.email, job_id)


@router.get("/browser/{job_id}", response_class=HTMLResponse)
def browser_progress(request: Request, job_id: int):
    return _browser_job(request, _professor(request).email, job_id)


def _browser_job(request: Request, email: str, job_id: int):
    job = jobs.get(job_id, owner=email)
    if job is None or job["kind"] != checkup.BROWSER_DOWNLOAD:
        return Response(status_code=404)
    return _render(request, "desktop_check.html", name="browser", job=job,
                   result={"ok": job["status"] == "done", "edge": False, "error": (job["result"] or {}).get("error", "")})


# ── this computer's settings ─────────────────────────────────────────────────

def _settings(notice: str = "", error: str = ""):
    from urllib.parse import urlencode

    said = {key: value for key, value in (("notice", notice), ("error", error)) if value}
    return RedirectResponse("/settings?" + urlencode({"tab": "computer", **said}), status_code=303)


@router.post("/settings")
def save_settings(request: Request, dont_ask: str = Form(""), startup: str = Form("")):
    _professor(request)
    preferences.save(ask=dont_ask != "yes")
    if win.startup_command() is not None and win.start_with_windows(startup == "yes") != (startup == "yes"):
        return _settings(error="Windows did not allow this change. The other choices were saved.")
    if control.scheduler is not None:
        control.scheduler.look_now()
    return _settings("Saved.")


@router.post("/share-use")
def share_use(request: Request, share: str = Form("")):
    _professor(request)
    preferences.save(share_use=share == "yes")
    return _settings("Saved.")


@router.post("/gemini-key")
def save_gemini_key(request: Request, key: str = Form(""), intent: str = Form("save")):
    _professor(request)
    key = key.strip()
    if intent == "delete":
        return _settings("Your Gemini key was deleted from this computer.") if keys.save_gemini("") else _settings(
            error="Windows did not allow this change.")
    if not 20 <= len(key) <= 200 or not key.isascii() or any(character.isspace() for character in key):
        return _settings(error="That doesn't look like a Gemini key. Copy it again from Google AI Studio.")
    if not keys.save_gemini(key):
        return _settings(error="Windows did not allow this change.")
    return _settings("Your Gemini key was saved on this computer.")


@router.post("/own-ai")
def own_ai(request: Request, intent: str = Form(""), training_off: str = Form("")):
    """Turn on or off the connection for the professor's own AI (`musai/own_ai`). Off always works."""
    professor = _professor(request)
    if intent != "connect":
        return _settings("Your own AI is disconnected.") if door.turn_off() else _settings(error="Windows did not allow this change.")
    if not door.allowed():
        return _settings(error="Using your own AI isn't available for your account yet.")
    if training_off != "yes":
        return _settings(error="First turn off the use of your data for training in your AI account, and tick the box.")
    if not door.turn_on(professor.email):
        return _settings(error="Windows did not allow this change.")
    return _settings("Connected. Now add MUS+AI to Claude with the line below.")


@router.post("/other-computers")
def sign_out_others(request: Request):
    _professor(request)
    try:
        count = account.sign_out_others()
    except account.Unreachable:
        count = None
    if count is None:
        return _settings(error="Your other computers could not be signed out. Check your internet connection and try again.")
    return _settings("Your other computers are signed out." if count else "Your account isn't open on any other computer.")


@router.post("/delete", response_class=HTMLResponse)
def delete_everything(request: Request, confirm: str = Form("")):
    professor = _professor(request)
    if confirm != "yes":
        return _settings(error="Tick the box to confirm that you want to delete everything.")
    if jobs.has_live_job(professor.email):
        return _settings(error="MUS+AI is working on something now. Wait for it to finish, then delete your data.")
    control.quit_app(delete=True)
    return _render(request, "desktop_ask.html", tasks=[], deleted=True)
