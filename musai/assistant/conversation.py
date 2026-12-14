"""Signed, bounded conversation carried only by the open page, never persisted."""
from itsdangerous import URLSafeTimedSerializer, BadSignature
from musai.config import settings

MAX_QUESTION = 2000
MAX_CHARS = 12000
MAX_TURNS = 6


def _signer():
    return URLSafeTimedSerializer(settings.session_secret, salt="assistant-history-v1")


def read(token: str, actor: str) -> list:
    if not token:
        return []
    if len(token) > 100000:
        raise ValueError("Conversation is too large")
    try:
        data = _signer().loads(token, max_age=7200)
    except BadSignature as exc:
        raise ValueError("Conversation expired; refresh to start again") from exc
    if data["actor"] != actor:
        raise ValueError("Conversation belongs to another account")
    return data["turns"]


def append(turns: list, question: str, answer: str, actor: str) -> tuple[str, bool]:
    recent = turns + [[question, answer[:6000]]]
    trimmed = len(answer) > 6000
    while len(recent) > MAX_TURNS or sum(len(q) + len(a) for q, a in recent) > MAX_CHARS:
        recent.pop(0)
        trimmed = True
    return _signer().dumps({"actor": actor, "turns": recent}), trimmed


def contents(turns: list, question: str) -> list:
    return [
        {"role": role, "parts": [{"text": text}]}
        for pair in turns for role, text in zip(("user", "model"), pair)
    ] + [{"role": "user", "parts": [{"text": question}]}]
