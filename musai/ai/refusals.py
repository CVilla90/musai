"""Why an AI call was not made, in the professor's words.

These are stops, not failures: trying again at once cannot help. The cloud's relay answers with
`MUSAI:<reason>` and `gemini.classify` reads it back, so both ends share this table.
"""

import re

EXPLAINED = {
    "daily_tokens": "Today's AI token budget for this account is used up. It resets tomorrow.",
    "daily_requests": "Today's AI request budget for this account is used up. It resets "
                      "tomorrow.",
    "credit_used_up": "You have no MUS+AI usage available, so AI features are paused. "
                      "Everything else keeps working.",
    "signed_out": "Sign in to MUS+AI again to use the AI features.",
    "not_approved": "Your access to MUS+AI isn't active, so AI features are paused.",
    "offline": "MUS+AI couldn't reach the AI service. Check your internet connection and try again.",
    "crowded": "The AI service is busy right now. Try again in a few minutes.",
    "paused": "AI features are paused for everyone right now. Everything else keeps working.",
    "outdated": "Update MUS+AI to use the AI features.",
    "too_big": "This request is too big for the AI. Use fewer or smaller files.",
}
#: The same, in a few words, for the label at the top right of every page.
SHORT = {
    "daily_tokens": "AI used up for today", "daily_requests": "AI used up for today", "credit_used_up": "No usage available",
    "signed_out": "AI is off", "not_approved": "AI is off", "offline": "No connection to the AI", "crowded": "The AI is busy",
    "paused": "AI is paused", "outdated": "AI needs an update",
}
_MARK = re.compile(r"MUSAI:([a-z_]+)")


def mark(reason: str) -> str:
    return f"MUSAI:{reason}"


def read(error: str) -> str | None:
    found = _MARK.search(error)
    return found[1] if found and found[1] in EXPLAINED else None


def explain(reason: str | None, otherwise: str) -> str:
    """The sentence for a stop, or `otherwise` for an ordinary failure."""
    return EXPLAINED.get(reason or "", otherwise)
