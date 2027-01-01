"""The desktop app's secrets, kept in Windows Credential Manager.

The professor's Moodle and SEGA passwords stay in the database, encrypted by the vault as always.
What moves here is the key that opens them, so the database file alone is useless to whoever copies
it. Credential Manager ties these entries to the professor's own Windows account.
"""

import json
import logging
import secrets
import time

from musai.config import settings

SERVICE = "MUS+AI"
VAULT, GEMINI, ACCOUNT, OWN_AI = "vault-key", "gemini-key", "account", "own-ai"
_log = logging.getLogger("uvicorn.error")


class Refused(RuntimeError):
    """Windows did not answer. That is not "nothing is saved": writing now could replace what is there."""


def ask(name: str) -> str:
    """What is saved, "" when nothing is, or `Refused`."""
    import keyring

    for pause in (0.2, 0.6, None):
        try:
            return keyring.get_password(SERVICE, name) or ""
        except Exception as error:  # a policy, a damaged profile, or a service that is still starting
            if pause is None:
                _log.warning("Credential Manager could not read %s (%s)", name, type(error).__name__)
                raise Refused(name) from None
            time.sleep(pause)
    return ""


def read(name: str) -> str:
    try:
        return ask(name)
    except Refused:
        return ""


def write(name: str, value: str) -> bool:
    """Save, or remove with an empty value. True once it reads back."""
    import keyring

    try:
        if value:
            keyring.set_password(SERVICE, name, value)
        elif keyring.get_password(SERVICE, name) is not None:
            keyring.delete_password(SERVICE, name)
    except Exception as error:
        _log.warning("Credential Manager could not save %s (%s)", name, type(error).__name__)
        return False
    return read(name) == value


def load() -> None:
    """Fill in what the rest of MUS+AI reads from `settings`. Called once, before the web app loads.

    Without a usable vault key the app still opens, and Settings says password storage is unavailable:
    a key that could not be saved would lock the professor out of their passwords at the next start. A key
    Windows refused to read is never replaced, because the saved passwords open only with it.
    """
    from musai.desktop import account
    from musai.security.vault import generate_key

    try:
        key = ask(VAULT)
        if not key:
            key = generate_key()
            if not write(VAULT, key):
                key = ""
    except Refused:
        key = ""
    settings.credential_key = key
    email = account.email()
    kept = _gemini_keys()
    if email and "" in kept:  # saved before keys had an owner: it belongs to whoever is signed in
        kept.setdefault(email, kept.pop(""))
        write(GEMINI, json.dumps(kept))
    use_gemini_of(email)
    settings.session_secret = secrets.token_urlsafe(32)  # sessions last as long as the program


# ── the professor's own Gemini key ───────────────────────────────────────────
# One entry for the computer, `{email: key}`: two professors can share one Windows account, and Google bills
# the key's owner.

def _gemini_keys() -> dict:
    raw = read(GEMINI)
    try:
        kept = json.loads(raw) if raw else {}
    except ValueError:
        return {"": raw}
    return kept if isinstance(kept, dict) else {"": raw}


def use_gemini_of(email: str) -> None:
    settings.gemini_api_key = _gemini_keys().get(email, "") if email else ""


def save_gemini(value: str) -> bool:
    from musai.desktop import account

    email = account.email()
    kept = {who: key for who, key in _gemini_keys().items() if who != email} | ({email: value} if value else {})
    saved = write(GEMINI, json.dumps(kept) if kept else "")
    if saved:
        settings.gemini_api_key = value
    return saved


def forget_all() -> None:
    for name in (VAULT, GEMINI, ACCOUNT, OWN_AI):
        write(name, "")
