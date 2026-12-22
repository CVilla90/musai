"""Where activities count, changed from the Course Assistant chat (task 23 step 3, turn A).

"Count the Unit 3 forum in Parcial 2", "Quiz 3 no cuenta", "pon el foro en Tareas": the router
sorts the request as "mapping", `mapping_prompt` maps it onto this course's own activity list
with one Gemini call, and the application checks every id, period and category and drops changes
that change nothing. The chat card shows each from → to; **Approve** saves it with the same
function as the Activities page's proposal (`routes_course.apply_mapping`). Only MUS+AI changes:
Moodle and SEGA are not touched, so one confirmation is enough (capability map, section 3).

The proposal is a `GradebookProposal` row (kind "mapping", two hours), as before; the card and
the review page are two doors to the same row, and whichever saves it first wins. The row keeps
the chat turn that made it (`chat_job`), so a decision taken on the review page also retires the
card's Approve and review link (`settle`).
"""

from __future__ import annotations

import time

from musai.db import engine

#: The chat card, when Approve can't save. Shown with `msg()`, so each has a Spanish entry.
GONE = "This proposal expired or was already saved. Ask again in the chat."
SAVED = "Saved in MUS+AI. Moodle and SEGA stay as they are."
CHANGED = "An activity changed since this proposal. Ask the Course Assistant again."
DECLINED = "Declined. Nothing was saved."

#: The memo the next turn reads, before and after the decision.
_PENDING_MEMO = "Proposed mapping changes, not saved:"
_SETTLED_MEMO = {True: "Mapping changes saved:", False: "Mapping changes declined, nothing saved:"}

#: Sentences built here, for the i18n audit (`musai/i18n/audit.py`).
WORDS = (
    GONE, SAVED, CHANGED, DECLINED,
    "**Proposed changes to where activities count.** Nothing is saved yet.",
    "Approve to save them in MUS+AI. Moodle and SEGA stay as they are.",
    "Nothing would change: those activities already count there.",
    "Import this course's activities first.",
    "Does not count", "No period yet", "Unassigned", "- **{name}**: {before} → {after}",
)


def place(row: dict, periods: dict, categories: dict, lang: str) -> str:
    """"Parcial 2 · Exam", "Does not count" or "No period yet", as the review page writes it."""
    from musai import i18n
    from musai.grading.mapping_changes import UNASSIGNED

    if row.get("period") == UNASSIGNED:
        return i18n.translate("Does not count", lang)
    if not row.get("period"):
        return i18n.translate("No period yet", lang)
    period = periods.get(row["period"], row["period"])
    category = categories.get(row.get("category"), row.get("category") or "")
    return f"{i18n.translate(period, lang)} · {i18n.translate(category, lang)}"


def describe(changes: list[dict], periods: dict, categories: dict, lang: str) -> str:
    from musai import i18n

    lines = [i18n.translate("**Proposed changes to where activities count.** Nothing is saved yet.", lang), ""]
    lines += [i18n.translate("- **{name}**: {before} → {after}", lang, name=change["name"],
                             before=place(change["from"], periods, categories, lang),
                             after=place(change["to"], periods, categories, lang)) for change in changes]
    lines += ["", i18n.translate("Approve to save them in MUS+AI. Moodle and SEGA stay as they are.", lang)]
    return "\n".join(lines)


def settle(job_id, *, owner: str, token: str, saved: bool) -> None:
    """Retire a chat mapping card once its proposal is saved or declined, through either door."""
    settle_turn(job_id, owner=owner, key="mapping", token=token, saved=saved,
                pending=_PENDING_MEMO, settled=_SETTLED_MEMO[saved])


def settle_turn(job_id, *, owner: str, key: str, token: str, saved: bool, pending: str, settled: str) -> None:
    """Retire the card a chat turn keeps under `result[key]` (mapping, Gradebook).

    The turn keeps its text; Approve and the review link go, the card says what happened, and the
    memo tells the next turn. Only the turn that made this proposal (same owner, same token) is
    touched, so a stale or foreign job id changes nothing.
    """
    from musai import jobs

    job = jobs.get(job_id, owner=owner) if job_id else None
    result = (job or {}).get("result") or {}
    card = result.get(key) or {}
    if not token or card.get("token") != token or card.get("saved") or card.get("declined"):
        return
    answer = {name: value for name, value in (result.get("answer") or {}).items()
              if name not in ("review_url", "review_label", "applicable")}
    proposal = result.get("proposal") or {}
    proposal = {**proposal, "memo": str(proposal.get("memo") or "").replace(pending, settled, 1)}
    jobs.update(job_id, result={key: {**card, "saved": saved, "declined": not saved},
                                "answer": answer, "proposal": proposal})


def propose(*, professor, course, prompt: str, lang: str, conversation: list[dict],
            chat_job: int | None = None, on_step=None) -> dict:
    """One mapping turn for the chat: the answer-turn shape, plus `mapping` when there is a card.

    `mapping` is `{"token", "count", "saved"}` (and `declined` once settled); `answer.review_url`
    opens the same proposal on the Activities page. Nothing is saved here.
    """
    from secrets import token_hex

    from sqlmodel import Session

    from musai import access, i18n, metering
    from musai.ai import budget as bud
    from musai.ai.gemini import generate
    from musai.assistant import agent
    from musai.grading import mapping_prompt
    from musai.grading.mapping_changes import MappingError
    from musai.models import GradebookProposal

    def turn(text: str, memo: str, *, mapping: dict | None = None, review_url: str = "") -> dict:
        answer = {"text": text, "sources": [], "tools": []}
        if review_url:
            answer |= {"review_url": review_url, "applicable": True,
                       "review_label": i18n.translate("Review on the Activities page", lang)}
        return {"ok": True, "route": "mapping", "answer": answer, **({"mapping": mapping} if mapping else {}),
                "proposal": {"message": _clip(text, 500), "actions": [], "notes": [], "memo": _clip(memo, 300)}}

    if on_step:
        from musai.assistant import course_start

        read_now, error = course_start.ensure_read(professor, course, on_step)
        if error:
            return {"ok": False, "error": error}
        first = course_start.assign_first(professor=professor, course=course, prompt=prompt, lang=lang,
                                          chat_job=chat_job, read_now=read_now, only_if_none=True)
        if first:
            return first
    actor, is_admin = professor.email, access.is_owner(professor.email)
    with Session(engine) as sess:
        state = mapping_prompt.course_state(sess, course.id)
        allowed, why = bud.check(sess, actor, is_admin=is_admin)
        if allowed:
            allowed, why = metering.check(sess, actor, is_admin=is_admin)
        sess.commit()
    if not state["activities"]:
        return turn(i18n.translate("Import this course's activities first.", lang),
                    "Could not map activities, none imported yet: " + prompt)
    if not allowed:
        return {"ok": False, "error": agent._say(why, lang) if why in agent._MESSAGES else agent.i18n_error(why, lang)}

    started = time.monotonic()
    result = generate(system=mapping_prompt.SYSTEM, profile=mapping_prompt.PROFILE,
                      response_schema=mapping_prompt.SCHEMA,
                      contents=mapping_prompt.context(state, course_name=f"{course.subject} · {course.group_code}",
                                                      prompt=prompt, conversation=conversation,
                                                      language="Spanish" if lang == "es" else "English"))
    with Session(engine) as sess:
        bud.record(sess, actor, result)
        metering.record(sess, actor, "activity_mapping", seconds=time.monotonic() - started,
                        tokens_in=result.tokens_in, tokens_out=result.tokens_out, model=result.model or "")
        sess.commit()
    if not result.ok:
        reason = result.reason or "error"
        return {"ok": False, "error": agent._say(reason, lang) if reason in agent._MESSAGES
                else agent.i18n_error(reason, lang)}
    try:
        proposal = mapping_prompt.validated(result.text, state)
    except MappingError as exc:
        return turn(i18n.translate(str(exc), lang), "Could not map the activities asked: " + prompt)
    if not proposal["changes"]:
        # Gemini's question back ("which quiz?") in the professor's language, or nothing to do.
        text = proposal["message"] or i18n.translate("Nothing would change: those activities already count there.",
                                                     lang)
        return turn(text, "No mapping change made for: " + prompt)

    token = token_hex(16)
    with Session(engine) as sess:
        sess.add(GradebookProposal(token=token, course_id=course.id,
                                   payload={"kind": "mapping", "prompt": prompt, "chat_job": chat_job, **proposal}))
        sess.commit()
    summary = "; ".join(f"{change['name']} → {place(change['to'], state['periods'], state['categories'], 'en')}"
                        for change in proposal["changes"])
    return turn(describe(proposal["changes"], state["periods"], state["categories"], lang),
                f"{_PENDING_MEMO} {summary}",
                mapping={"token": token, "count": len(proposal["changes"]), "saved": False},
                review_url=f"/courses/{course.id}/activities/proposal/{token}")


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
