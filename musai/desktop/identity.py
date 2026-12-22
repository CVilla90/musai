"""Who is using the desktop app on this computer.

Signing in happens in the professor's normal browser through the cloud (step 3 of the build plan),
which hands the app a signed pass. Until then a developer can name the professor with
MUSAI_DESKTOP_EMAIL; an installed app ignores that variable.
"""

import os
import sys

from sqlmodel import Session

from musai import professors
from musai.db import engine


def current() -> dict | None:
    """`{"email": …, "name": …}` for the signed-in professor, or None."""
    email = "" if getattr(sys, "frozen", False) else os.environ.get("MUSAI_DESKTOP_EMAIL", "").strip().lower()
    return {"email": email, "name": email.split("@")[0]} if email else None


def professor_id() -> int | None:
    who = current()
    if who is None:
        return None
    with Session(engine) as sess:
        return professors.get_or_create(sess, email=who["email"]).id
