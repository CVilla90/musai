"""The Gemini relay: the desktop app's AI calls, made with the owner's key.

The app's Gemini client sends its normal request here with the computer's own key in place of a
Google key. The relay checks who asks, their credit, the model and the size, forwards the request
and records what it cost. The text and the answer are never stored and never logged.
"""

import json
import logging
import re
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
    def __init__(self, status: int, reason: str, headers: dict | None = None):
        self.status, self.reason, self.headers = status, reason, headers


def _error(status: int, message: str, headers=None) -> JSONResponse:
    """Gemini's own error shape, so the app's client reads it like any other."""
    return JSONResponse({"error": {"code": status, "message": message, "status": "REFUSED"}}, status, headers=headers)


_PART = {"text", "inlineData", "functionCall", "functionResponse", "thought", "thoughtSignature"}


#: The one file taken by its address: a public YouTube video a student handed in, never longer than this.
_VIDEO = re.compile(r"https://www\.youtube\.com/watch\?v=[\w-]{11}", re.A)
MAX_VIDEO = 10 * 60


def _video(part) -> bool:
    """With its end written, because its length is what it costs. Google's library writes these two names with an
    underscore; one spelling at a time, so that both can't be sent with different lengths."""
    cut = part.get("videoMetadata") or {}
    first, last = ("start_offset", "end_offset") if "end_offset" in cut else ("startOffset", "endOffset")
    end = re.fullmatch(r"([0-9]{1,4})s", str(cut.get(last)))
    return (set(part) == {"fileData", "videoMetadata"} and set(part["fileData"]) <= {"fileUri", "mimeType"}
            and bool(_VIDEO.fullmatch(str(part["fileData"].get("fileUri")))) and set(cut) <= {first, last}
            and cut.get(first) in (None, "0s") and bool(end) and 0 < int(end[1]) <= MAX_VIDEO)


def _short(parts) -> bool:
    """All the videos of one request together: what one student may hand in."""
    ends = [part["videoMetadata"].get("end_offset") or part["videoMetadata"]["endOffset"] for part in parts]
    return len(ends) <= 10 and sum(int(end[:-1]) for end in ends) <= MAX_VIDEO


def _plain(content, *, videos=False) -> bool:
    """Only the parts the app writes. Another file by address or a result with files inside would be read with the
    owner's key."""
    return set(content) <= {"role", "parts"} and all(
        (videos and _video(part)) if "fileData" in part else
        set(part) <= _PART and set(part.get("functionResponse") or {}) <= {"id", "name", "response"}
        for part in content.get("parts") or [])


def _checked(body: bytes) -> bytes:
    """What was checked, written again: a name sent twice could be read one way here and another way by Google."""
    try:
        sent = json.loads(body)
        config = sent.get("generationConfig") or {}
        fine = (set(sent) <= _BODY and set(config) <= _CONFIG
                and type(config.get("maxOutputTokens")) is int and 0 < config["maxOutputTokens"] <= MAX_OUTPUT
                and config.get("candidateCount") in (None, 1)
                and all(set(tool) <= {"functionDeclarations"} for tool in sent.get("tools") or [])
                and all(_plain(content, videos=True) for content in sent["contents"])
                and _plain(sent.get("systemInstruction") or {})
                and _short([part for content in sent["contents"] for part in content.get("parts") or [] if "fileData" in part]))
    except (ValueError, AttributeError, KeyError, TypeError, RecursionError):
        fine = False
    if not fine:
        raise Refused(400, "INVALID_ARGUMENT")
    return json.dumps(sent, ensure_ascii=False).encode()


def _credit(sess: Session, email: str) -> dict[str, str]:
    left = metering.credit(sess, email)
    return {"X-MUSAI-Credit": f"{left['state']}:{left['pct_left']}:{left['grant_micro_usd']}"}


def _enter(request: Request, model: str) -> str:
    """Everything that can be refused without reading what was sent, and a place in the line. Returns who asks."""
    with Session(engine) as sess:
        try:
            device, professor = device_of(sess, request)
        except HTTPException:
            raise Refused(401, refusals.mark("signed_out")) from None
        email = professor.email
        if access.status_of(professor) != access.APPROVED:
            raise Refused(403, refusals.mark("not_approved"))
        told = switches.read(sess)
        if switches.AI in told["off"]:
            raise Refused(403, refusals.mark("paused"))
        if switches.too_old(device.app_version, told["minimum"]):
            raise Refused(403, refusals.mark("outdated"))
        allowed, reason = budget.check(sess, email)
        sess.commit()
        if not allowed:
            raise Refused(429, refusals.mark(reason), _credit(sess, email))
    if model not in gemini.RELAY_MODELS:
        raise Refused(403, "PERMISSION_DENIED: this model is not offered.")
    with _guard:
        if _running[email] >= AT_ONCE:
            raise Refused(503, refusals.mark("crowded"))
        _running[email] += 1
    return email


def _leave(email: str) -> None:
    with _guard:
        _running[email] -= 1
        if not _running[email]:
            del _running[email]


def _book(email: str, kind: str, result, *, status: int, seconds: float) -> dict[str, str]:
    """The answer is already paid for, so nothing here may lose it: without it the app would ask, and pay, again.
    The receipt goes first and by itself. Returns the credit left, or nothing when it can't be read."""
    awake = metering.database_seconds(seconds)

    def receipt(sess):
        detail = "ok" if result.ok else f"error:{status}" + (" estimated" if result.tokens_in else "")
        metering.record(sess, email, kind, detail=detail, seconds=seconds, database=awake,
                        tokens_in=result.tokens_in, tokens_out=result.tokens_out, model=result.model)

    for write in (receipt, lambda sess: budget.record(sess, email, result)):
        for last in (False, True):
            try:
                with Session(engine) as sess:
                    write(sess)
                    sess.commit()
                break
            except Exception as error:  # the database was waking up or busy: once more, and then the answer goes out
                _log.error("relay: an AI call could not be written down%s (%s)", " at all" if last else "", type(error).__name__)
    try:
        with Session(engine) as sess:
            return _credit(sess, email)
    except Exception:
        return {}


def _relay(request: Request, model: str, body: bytes, email: str) -> Response:
    try:
        body = _checked(body)
    except Refused as refused:
        return _error(refused.status, refused.reason)
    started = time.monotonic()
    asked = request.headers.get("x-server-timeout", "")
    wait = min(max(int(asked) - gemini.RELAY_MARGIN, 10), 120) if asked.isdecimal() else 60
    status, answer, result = gemini.forward(model, body, timeout=wait)
    credit = _book(email, identifier(request.headers.get("x-musai-feature"), "assistant"), result,
                   status=status, seconds=time.monotonic() - started)
    if status == 200:
        return Response(answer, media_type="application/json", headers=credit)
    _log.error("relay: Gemini answered %s to %s", status, model)
    if status in (401, 403, 429) or b"API key" in answer or b"API_KEY" in answer:  # the owner's to solve
        return _error(503, refusals.mark("crowded"), credit)
    return _error(status, {400: "INVALID_ARGUMENT", 404: "NOT_FOUND"}.get(status, "UNAVAILABLE"), credit)


@router.post("/v1beta/models/{model}:generateContent")
async def generate_content(request: Request, model: str):
    # Who asks, and whether they may, comes first: nobody else's 24 MB are ever read, nor more than
    # `AT_ONCE` of theirs at the same time.
    try:
        email = await run_in_threadpool(_enter, request, model)
    except Refused as refused:
        return _error(refused.status, refused.reason, refused.headers)
    try:
        body = bytearray()
        async for piece in request.stream():
            body += piece
            if len(body) > MAX_BYTES:
                return _error(413, refusals.mark("too_big"))
        return await run_in_threadpool(_relay, request, model, bytes(body), email)
    finally:
        _leave(email)
