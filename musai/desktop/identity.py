"""Who is using the desktop app on this computer.

Signing in happens in the professor's normal browser through the cloud (`musai/desktop/account.py`).
For tests, a developer can name the professor with MUSAI_DESKTOP_EMAIL; an installed app ignores it.
"""

import os
import sys

from sqlmodel import Session

from musai import professors
from musai.db import engine


def current() -> dict | None:
    """`{"email": …, "name": …}` for the signed-in professor, or None."""
    email = "" if getattr(sys, "frozen", False) else os.environ.get("MUSAI_DESKTOP_EMAIL", "").strip().lower()
    if email:
        return {"email": email, "name": email.split("@")[0]}
    from musai.desktop import account

    return account.signed_in()


def session_user(who: dict) -> dict:
    """What the web app keeps in its session after Google's sign-in."""
    return {"email": who["email"], "name": who.get("name") or "", "picture": who.get("picture") or "",
            "is_admin": False, "via": "desktop", "signed_in_as": who["email"]}


def professor_id() -> int | None:
    who = current()
    if who is None:
        return None
    with Session(engine) as sess:
        return professors.get_or_create(sess, email=who["email"]).id
