"""One structured question to Gemini for a chat card: the limits before, what it cost after, and the answer as a dict."""

import json
import time

from sqlmodel import Session

from musai.db import engine


def ask(*, professor, lang: str, system: str, profile, schema: dict, contents: str, action: str) -> tuple[dict | None, dict]:
    """`(answer, {})`, or `(None, the failed turn)`. An answer that can't be read is an empty one: the card then asks."""
    from musai import access, metering
    from musai.ai import budget as bud
    from musai.ai.gemini import generate
    from musai.assistant import agent

    actor, is_admin = professor.email, access.is_owner(professor.email)
    with Session(engine) as sess:
        allowed, why = bud.check(sess, actor, is_admin=is_admin)
        if allowed:
            allowed, why = metering.check(sess, actor, is_admin=is_admin)
        sess.commit()
    if not allowed:
        return None, agent.refused(why, lang)
    started = time.monotonic()
    result = generate(system=system, profile=profile, response_schema=schema, contents=contents)
    with Session(engine) as sess:
        bud.record(sess, actor, result)
        metering.record(sess, actor, action, seconds=time.monotonic() - started, tokens_in=result.tokens_in,
                        tokens_out=result.tokens_out, model=result.model or "")
        sess.commit()
    if not result.ok:
        return None, agent.refused(result.reason or "error", lang)
    try:
        answer = json.loads(result.text)
    except ValueError:
        answer = {}
    return answer if isinstance(answer, dict) else {}, {}
