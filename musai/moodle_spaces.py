"""Moodle sources selectable by a professor, independent of their shared login."""

import re

from sqlmodel import Session, select

from musai.config import settings
from musai.models import Course, Professor, ProfessorMoodleSources

PORTAL = "campusvirtual.uach.mx"
CAPACITACION = "capacitacion.uach.mx"
KNOWN_SOURCES = (PORTAL, "virtual3.uach.mx", "aulas1.uach.mx", "aulas2.uach.mx")
DEFAULT_SOURCES = ("aulas1.uach.mx", "virtual3.uach.mx")
_DIRECT = re.compile(r"(?:virtual|aulas)[1-9][0-9]?\.uach\.mx")


def source_host(value: str | None) -> str:
    """Accept only the UACH portal and named UACH Moodle hosts."""
    host = (value or "").strip().lower().removeprefix("https://").rstrip("/")
    if host and "." not in host:
        host += ".uach.mx"
    if host in (PORTAL, CAPACITACION) or _DIRECT.fullmatch(host):
        return host
    return ""


def development_access(professor: Professor) -> bool:
    return (settings.moodle_development_space_enabled and not settings.app_base_url
            and professor.email == settings.owner_email)


def course_host(course: Course) -> str:
    if course.moodle_env == "staging":
        return CAPACITACION
    return source_host(course.moodle_server)


def source_preferences(sess: Session, professor: Professor) -> tuple[list[str], list[str]]:
    saved = sess.get(ProfessorMoodleSources, professor.id)
    observed = sess.exec(select(Course.moodle_server).where(Course.professor_id == professor.id))
    direct_hosts = {source_host(host) for host in observed} - {"", PORTAL, CAPACITACION}
    # The most common professor spaces (owner decision, December 13, 2026); the portal is one click away.
    defaults = sorted(direct_hosts) or list(DEFAULT_SOURCES)
    available = set(KNOWN_SOURCES) | direct_hosts
    if development_access(professor):
        available.add(CAPACITACION)
        defaults.append(CAPACITACION)
    enabled = saved.hosts.split() if saved else defaults
    enabled = [host for host in enabled if source_host(host) == host
               and (host != CAPACITACION or CAPACITACION in available)]
    return enabled, sorted(available | set(enabled), key=lambda host: (host != PORTAL, host))
