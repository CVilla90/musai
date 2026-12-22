"""The desktop app's secrets, kept in Windows Credential Manager.

The professor's Moodle and SEGA passwords stay in the database, encrypted by the vault as always.
What moves here is the key that opens them, so the database file alone is useless to whoever copies
it. Credential Manager ties these entries to the professor's own Windows account.
"""

import logging
import secrets

from musai.config import settings

SERVICE = "MUS+AI"
VAULT, GEMINI, ACCOUNT = "vault-key", "gemini-key", "account"
_log = logging.getLogger("uvicorn.error")


def read(name: str) -> str:
    import keyring

    try:
        return keyring.get_password(SERVICE, name) or ""
    except Exception as error:  # Windows can refuse (a policy, a damaged profile)
        _log.warning("Credential Manager could not read %s (%s)", name, type(error).__name__)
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
    a key that could not be saved would lock the professor out of their passwords at the next start.
    """
    from musai.security.vault import generate_key

    key = read(VAULT)
    if not key:
        key = generate_key()
        if not write(VAULT, key):
            key = ""
    settings.credential_key = key
    settings.gemini_api_key = read(GEMINI)
    settings.session_secret = secrets.token_urlsafe(32)  # sessions last as long as the program


def save_gemini(value: str) -> bool:
    saved = write(GEMINI, value)
    if saved:
        settings.gemini_api_key = value
    return saved


def forget_all() -> None:
    for name in (VAULT, GEMINI, ACCOUNT):
        write(name, "")
