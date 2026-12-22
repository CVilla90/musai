"""The Gemini relay: the desktop app's AI calls, made with the owner's key.

The app's Gemini client sends its normal request here with the computer's own key in place of a
Google key. The relay checks who asks, their credit, the model and the size, forwards the request
and records what it cost. The text and the answer are never stored and never logged.
"""

import json
import logging
import threading
import time
from collections import Counter

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from sqlmodel import Session

from musai import access, metering, switches
from musai.ai import budget, gemini, refusals
from musai.config import settings
from musai.db import engine
from musai.observability import identifier
from musai.web.routes_app import device_of

router = APIRouter(prefix="/app/gemini", include_in_schema=False)
_log = logging.getLogger("uvicorn.error")
MAX_BYTES = 24 * 1024 * 1024
MAX_OUTPUT = 12_000
#: Calls one professor may have running at once.
AT_ONCE = 6
#: Only what MUS+AI itself sends. Google's paid extras (search, code, audio, caches) stay out.
_BODY = {"contents", "systemInstruction", "generationConfig", "tools", "toolConfig", "safetySettings"}
_CONFIG = {"temperature", "topP", "topK", "maxOutputTokens", "responseMimeType", "responseSchema",
           "responseJsonSchema", "thinkingConfig", "stopSequences", "seed", "candidateCount"}
_running: Counter = Counter()
_guard = threading.Lock()


class Refused(Exception):
    def __init__(self, status: int, reason: str):
        self.status, self.reason = status, reason


def _error(status: int, message: str, headers=None) -> JSONResponse:
    """Gemini's own error shape, so the app's client reads it like any other."""
    return JSONResponse({"error": {"code": status, "message": message, "status": "REFUSED"}}, status, headers=headers)


def _checked(body: bytes) -> None:
    try:
        sent = json.loads(body)
        config = sent.get("generationConfig") or {}
        fine = (set(sent) <= _BODY and set(config) <= _CONFIG
                and type(config.get("maxOutputTokens")) is int and 0 < config["maxOutputTokens"] <= MAX_OUTPUT
                and config.get("candidateCount") in (None, 1)
                and all(set(tool) <= {"functionDeclarations"} for tool in sent.get("tools") or [])
                and not any("fileData" in part for turn in sent["contents"] for part in turn.get("parts") or []))
    except (ValueError, AttributeError, KeyError, TypeError, RecursionError):
        fine = False
    if not fine:
        raise Refused(400, "INVALID_ARGUMENT")


def _credit(sess: Session, email: str) -> dict[str, str]:
    left = metering.credit(sess, email, is_admin=access.is_owner(email))
    return {"X-MUSAI-Credit": f"{left['state']}:{left['pct_left']}:{left['grant_micro_usd']}"}


def _relay(request: Request, model: str, body: bytes) -> Response:
    with Session(engine) as sess:
        try:
            device, professor = device_of(sess, request)
        except HTTPException:
            return _error(401, refusals.mark("signed_out"))
        email = professor.email
        if access.status_of(professor) != access.APPROVED:
            return _error(403, refusals.mark("not_approved"))
        told = switches.read(sess)
        if switches.AI in told["off"]:
            return _error(403, refusals.mark("paused"))
        if switches.too_old(device.app_version, told["minimum"]):
            return _error(403, refusals.mark("outdated"))
        allowed, reason = budget.check(sess, email, is_admin=access.is_owner(email),
                                       max_requests=settings.ai_daily_relay_calls)
        sess.commit()
        if not allowed:
            return _error(429, refusals.mark(reason), _credit(sess, email))
    try:
        if model not in gemini.RELAY_MODELS:
            raise Refused(403, "PERMISSION_DENIED: this model is not offered.")
        _checked(body)
        with _guard:
            if _running[email] >= AT_ONCE:
                raise Refused(503, refusals.mark("crowded"))
            _running[email] += 1
    except Refused as refused:
        return _error(refused.status, refused.reason)

    started = time.monotonic()
    try:
        asked = request.headers.get("x-server-timeout", "")
        wait = min(max(int(asked) - gemini.RELAY_MARGIN, 10), 120) if asked.isdecimal() else 60
        status, answer, result = gemini.forward(model, body, timeout=wait)
    finally:
        with _guard:
            _running[email] -= 1
            if not _running[email]:
                del _running[email]
    with Session(engine) as sess:
        budget.record(sess, email, result)
        metering.record(sess, email, identifier(request.headers.get("x-musai-feature"), "assistant"),
                        detail="ok" if result.ok else f"error:{status}", seconds=time.monotonic() - started,
                        tokens_in=result.tokens_in, tokens_out=result.tokens_out, model=result.model)
        sess.commit()
        credit = _credit(sess, email)
    if status == 200:
        return Response(answer, media_type="application/json", headers=credit)
    _log.error("relay: Gemini answered %s to %s", status, model)
    if status in (401, 403, 429) or b"API key" in answer or b"API_KEY" in answer:  # the owner's to solve
        return _error(503, refusals.mark("crowded"), credit)
    return _error(status, {400: "INVALID_ARGUMENT", 404: "NOT_FOUND"}.get(status, "UNAVAILABLE"), credit)


@router.post("/v1beta/models/{model}:generateContent")
async def generate_content(request: Request, model: str):
    # Who asks comes first: a stranger's 24 MB are never read.
    def known():
        with Session(engine) as sess:
            device_of(sess, request)

    try:
        await run_in_threadpool(known)
    except HTTPException:
        return _error(401, refusals.mark("signed_out"))
    body = bytearray()
    async for piece in request.stream():
        body += piece
        if len(body) > MAX_BYTES:
            return _error(413, refusals.mark("too_big"))
    return await run_in_threadpool(_relay, request, model, bytes(body))
