"""In-app AI assistant routes — a read-only cockpit chat over the gradebook."""

from fastapi import APIRouter, Request, Form, HTTPException
from musai.assistant import conversation
from fastapi.responses import HTMLResponse
from sqlmodel import Session

from musai import metering
from musai.config import settings
from musai.assistant.agent import ask
from musai.db import engine
from musai.web.app import templates
from musai.web.deps import current_professor

router = APIRouter()


def _me(request: Request) -> tuple[str, bool, str]:
    """(email, is_admin, language) for the signed-in professor.

    🔴 Resolved here rather than inside `ask()` so the agent stays importable from a script
    with no request. Before 2026-08-16 every call in the app billed the literal `web:carlos`,
    so two professors shared one daily budget and one bill.

    The language rides along for the same reason the email does: the agent must not have to go
    looking for a request it may not have. `current_professor` has already pinned it.
    """
    from musai.web import language as lang_mod

    with Session(engine) as sess:
        prof = current_professor(request, sess)
        return prof.email, bool(prof.is_admin), lang_mod.current(request)


@router.get("/assistant", response_class=HTMLResponse)
def assistant_page(request: Request):
    actor, is_admin, _lang = _me(request)
    with Session(engine) as sess:
        spend = metering.month_to_date(sess, actor, is_admin=is_admin)
    return templates.TemplateResponse("assistant.html", {
        "request": request,
        "has_key": bool(settings.gemini_api_key),
        "model": settings.gemini_model,
        "spend": spend,
        "question_cost": metering.price_micro_usd(
            requests=1, seconds=3.0, tokens_in=1400, tokens_out=200),
    }, headers={"Cache-Control": "no-store"})


@router.post("/assistant/ask", response_class=HTMLResponse)
def assistant_ask(request: Request, q: str = Form(..., max_length=2000), history: str = Form("", max_length=100000)):
    actor, is_admin, lang = _me(request)
    try:
        turns = conversation.read(history, actor)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    result = (ask(q.strip(), actor=actor, is_admin=is_admin, lang=lang, history=turns) if q.strip()
              else {"answer": "", "tools": [], "ok": False})
    token, trimmed = (conversation.append(turns, q.strip(), result["answer"], actor)
                      if result["ok"] else (history, False))
    return templates.TemplateResponse("assistant_reply.html", {
        "request": request, "q": q.strip(), "result": result,
        "history_token": token, "history_trimmed": trimmed,
    }, headers={"Cache-Control": "no-store"})
