"""Moodle sources selectable by a professor, independent of their shared login."""

import re

from sqlmodel import Session

from musai.config import settings
from musai.models import Course, Professor, ProfessorMoodleSources

PORTAL = "campusvirtual.uach.mx"
CAPACITACION = "capacitacion.uach.mx"
# The presets (owner decision, December 14, 2026): aulas1 and virtual3, ticked; the Campus Virtual
# portal, offered but never ticked by default (`settings.moodle_portal_down`). Professors add
# their own spaces; nothing else is offered until they do.
KNOWN_SOURCES = (PORTAL, "aulas1.uach.mx", "virtual3.uach.mx")
DEFAULT_SOURCES = ("aulas1.uach.mx", "virtual3.uach.mx")
# Spaces a professor may add by hand (owner decision, December 14, 2026): aulas#, virtual# and
# a numbered capacitacion#. A numbered Capacitación is an ordinary Moodle space, like aulas#;
# only the unnumbered capacitacion.uach.mx is the Capacitación space (`moodle_env="staging"`).
_DIRECT = re.compile(r"(?:virtual|aulas|capacitacion)[1-9][0-9]?\.uach\.mx")


def source_host(value: str | None) -> str:
    """Accept only the UACH portal and named UACH Moodle hosts: aulas#, virtual#,
    capacitacion and capacitacion#, each on .uach.mx."""
    host = (value or "").strip().lower().removeprefix("https://").rstrip("/")
    if host and "." not in host:
        host += ".uach.mx"
    if host in (PORTAL, CAPACITACION) or _DIRECT.fullmatch(host):
        return host
    return ""


def development_access(professor: Professor) -> bool:
    """The owner's local development workspace: Capacitación listed in Settings (not ticked)
    and its courses shown, plus the Course Assistant's authoring pilot and the recovery
    simulation there."""
    return (settings.moodle_development_space_enabled and not settings.app_base_url
            and professor.email == settings.owner_email)


def _saved_hosts(sess: Session, professor: Professor) -> list[str]:
    saved = sess.get(ProfessorMoodleSources, professor.id) if professor.id else None
    return saved.hosts.split() if saved else []


def capacitacion_testing(professor: Professor | None, course: Course) -> bool:
    """Dates and the Gradebook in a Capacitación course, for the owner's local testing.

    The owner, December 19, 2026: Capacitación is the testing ground, so the Dates page and the
    Gradebook (the Course Assistant's date and Gradebook turns included) open there in the
    development workspace, as the recovery simulation does. Other professors' Capacitación
    courses keep them closed, and so does every course still waiting for its Campus Virtual
    mapping: there is no Moodle course behind it to read.
    """
    moodle_id = str(course.moodle_course_id or "")
    return (professor is not None and course.moodle_env == "staging" and development_access(professor)
            and moodle_id.isascii() and moodle_id.isdecimal() and int(moodle_id) > 0)


def dates_and_gradebook(professor: Professor | None, course: Course) -> bool:
    """May this course use the Dates page and the Gradebook? Every mapped course, plus `capacitacion_testing`."""
    return not course.catalog_only or capacitacion_testing(professor, course)


def capacitacion_access(professor: Professor | None, sess: Session | None = None) -> bool:
    """May this professor read and use Capacitación courses?

    Capacitación is never offered by default outside the owner's development workspace, but any
    professor may add it by hand in Settings → Moodle spaces (owner decision, December 14, 2026:
    others may have courses there too). Having added it is what grants it; removing it hides
    those courses again. The authoring pilot and the recovery simulation stay
    `development_access`.
    """
    if professor is None:
        return False
    if development_access(professor):
        return True
    if sess is not None:
        return CAPACITACION in _saved_hosts(sess, professor)
    from musai.db import engine
    with Session(engine) as own:
        return CAPACITACION in _saved_hosts(own, professor)


def course_host(course: Course) -> str:
    if course.moodle_env == "staging":
        return CAPACITACION
    return source_host(course.moodle_server)


def source_preferences(sess: Session, professor: Professor) -> tuple[list[str], list[str]]:
    """`(enabled, available)`: the spaces this professor refreshes from, and the ones listed.

    Until a professor saves a choice (or after they reset it), the presets: aulas1 and virtual3.
    Spaces they added are listed while saved. Capacitación is never ticked by default, not even
    in the owner's development workspace, where it is still listed.
    """
    saved = sess.get(ProfessorMoodleSources, professor.id)
    defaults = list(DEFAULT_SOURCES)
    available = set(KNOWN_SOURCES)
    if development_access(professor):
        available.add(CAPACITACION)
    elif saved and CAPACITACION in saved.hosts.split():
        available.add(CAPACITACION)   # added by hand; never offered by default
    enabled = saved.hosts.split() if saved else defaults
    enabled = [host for host in enabled if source_host(host) == host
               and (host != CAPACITACION or CAPACITACION in available)]
    return enabled, sorted(available | set(enabled), key=lambda host: (host != PORTAL, host))
