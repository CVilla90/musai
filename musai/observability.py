"""Small, structured diagnostic events from professor requests and jobs."""

import json
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from secrets import token_hex

from sqlmodel import Session

from musai import audit
from musai.ai.refusals import EXPLAINED
from musai.config import settings
from musai.db import engine

HTTP_ERROR = "diagnostics.http_error"
AI_TURN = "diagnostics.ai_turn"
AI_REASONS = frozenset(EXPLAINED) | frozenset({"auth", "bad_request", "empty", "error", "no_key", "not_found", "quota", "transient"})
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
_logger = logging.getLogger("uvicorn.error")
_scope = ContextVar("diagnostics_scope", default=None)


def identifier(value, default="unknown"):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", value):
        return value
    return default


def route_pattern(value):
    if isinstance(value, str) and re.fullmatch(r"/[A-Za-z0-9_/{}/.-]{0,159}", value):
        return value
    return "unmatched"


def model_name(value):
    if isinstance(value, str):
        value = value.removeprefix("models/")
        if value.startswith(("gemini-", "gemma-")):
            return identifier(value)
    return "unknown"


#: What may leave a professor's computer about an error: codes, counts and patterns, never text.
_SHAREABLE = frozenset({
    "request_id", "release", "route", "method", "status_code", "elapsed_ms", "error_code", "workflow",
    "requested_model", "model", "outcome", "input_characters", "input_tokens", "output_tokens", "thinking_tokens",
    "cached_input_tokens", "tool_input_tokens", "provider_attempts", "distinct_tools"})


def shareable(detail) -> dict:
    """The part of a diagnostic record that may be sent. Used by the app before and the cloud after."""
    return {key: value for key, value in (detail.items() if isinstance(detail, dict) else ())
            if key in _SHAREABLE and (type(value) is int and 0 <= value <= 10**12
                                      or isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_{}/.-]{1,160}", value))}


def current_request_id():
    return (_scope.get() or {}).get("request_id")


@contextmanager
def trace_scope(*, request_id=None, job_id=None):
    reference = request_id or current_request_id() or token_hex(12)
    token = _scope.set({"request_id": reference, "job_id": job_id})
    try:
        yield reference
    finally:
        _scope.reset(token)


def _record(action, data, *, problem=False):
    scope = _scope.get()
    if scope is None:
        return
    detail = {**scope, "release": identifier(settings.diagnostics_release, "unlabeled"), **data}
    if problem:
        _logger.error("MUSAI %s %s", action, json.dumps(detail, sort_keys=True))
    try:
        with Session(engine) as sess:
            audit.log(sess, action, dry_run=False, detail=detail)
            sess.commit()
    except Exception:
        _logger.warning("MUSAI could not persist %s", action)


def http_error(*, route, method, status, elapsed_ms, exception_type=None):
    _record(HTTP_ERROR, {
        "route": route_pattern(route),
        "method": method if method in _METHODS else "OTHER",
        "status_code": status,
        "elapsed_ms": elapsed_ms,
        "error_code": identifier(exception_type, "http_error"),
    }, problem=True)


def ai_turn(*, profile, requested_model, result, elapsed_ms, input_characters):
    reason = result.reason if result.reason in AI_REASONS else "error"
    _record(AI_TURN, {
        "workflow": identifier(profile),
        "requested_model": model_name(requested_model),
        "model": model_name(result.model or requested_model),
        "outcome": "done" if result.ok else "failed",
        "error_code": None if result.ok else reason,
        "elapsed_ms": elapsed_ms,
        "input_characters": input_characters,
        "input_tokens": result.tokens_in,
        "output_tokens": result.tokens_out,
        "thinking_tokens": result.thinking_tokens,
        "cached_input_tokens": result.cached_input_tokens,
        "tool_input_tokens": result.tool_input_tokens,
        "provider_attempts": result.calls,
        "distinct_tools": len(result.tools),
    }, problem=not result.ok)


def job_failed(job_id, kind):
    # JobRequest already has the durable outcome. Also surface a safe line to hosting alerts.
    _logger.error("MUSAI workflow failed: %s", json.dumps({
        "job_id": job_id, "workflow": identifier(kind), "request_id": current_request_id(),
        "release": identifier(settings.diagnostics_release, "unlabeled"),
    }, sort_keys=True))
