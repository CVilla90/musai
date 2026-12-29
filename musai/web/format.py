"""Presentation helpers for the cockpit (grade colors, etc.).

Grade color scale, around the course's passing mark (`musai/grading/passing.py`: 7, or 8 in graduate courses):
  • below it      → red → orange  (failing)
  • the mark      → yellow        (just passing)  — a deliberate jump marks the pass line
  • from it to 10 → yellow → green (gradually greener toward a perfect 10)

Soft/creamy palette: muted saturation, light tints — never neon.
"""

from __future__ import annotations

import colorsys
import re
from datetime import date, datetime

from musai.grading.passing import UNDERGRADUATE

_DAYS = {"en": "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split(),
         "es": "lunes martes miércoles jueves viernes sábado domingo".split()}
_MONTHS = {"en": "January February March April May June July August September October November December".split(),
           "es": "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split()}


def long_day(day: date, lang: str = "en") -> str:
    """"Friday, January 12" or "viernes 12 de enero", with the year when it isn't this one."""
    lang = lang if lang in _DAYS else "en"
    name, month = _DAYS[lang][day.weekday()], _MONTHS[lang][day.month - 1]
    year = "" if day.year == date.today().year else f" de {day.year}" if lang == "es" else f", {day.year}"
    return f"{name} {day.day} de {month}{year}" if lang == "es" else f"{name}, {month} {day.day}{year}"


_MOMENT = re.compile(r"(\d{4}-\d\d-\d\d)(?:[ T](\d\d:\d\d))?")


def short_moment(value, lang: str = "en"):
    """`2027-02-22 00:00` as people read it: "lun 22 feb 2027, 00:00". Anything that isn't a date comes back as it was."""
    found = _MOMENT.fullmatch(str(value))
    if not found:
        return value
    day, lang = date.fromisoformat(found[1]), lang if lang in _DAYS else "en"
    text = f"{_DAYS[lang][day.weekday()][:3]} {day.day} {_MONTHS[lang][day.month - 1][:3]} {day.year}"
    return f"{text}, {found[2]}" if found[2] else text


def day_month(day, lang: str = "en") -> str:
    """"3 Aug" or "3 ago"."""
    return f"{day.day} {_MONTHS[lang if lang in _MONTHS else 'en'][day.month - 1][:3]}"


def recovery_deadline(value: str) -> str:
    """Preserved campus-local ISO date → compact professor-facing date."""
    return datetime.fromisoformat(value).strftime("%d/%m/%Y · %H:%M")


def _hue(g: float, pass_mark: float) -> float:
    g = max(0.0, min(10.0, g))
    if g < pass_mark:
        return (g / pass_mark) * 38.0          # 0 (red) → 38 (orange)
    return 52.0 + ((g - pass_mark) / (10.0 - pass_mark)) * 76.0  # 52 (yellow) → 128 (green)


def grade_colors(g: float | None, pass_mark: float = UNDERGRADUATE) -> dict:
    """Return soft CSS colors {text, bg, border} for a 0–10 grade (gray if None)."""
    if g is None:
        return {"text": "#9a948a", "bg": "#f3efe7", "border": "#e6e0d4"}
    h = _hue(g, pass_mark)
    return {
        "text": f"hsl({h:.0f} 58% 38%)",
        "bg": f"hsl({h:.0f} 68% 93%)",
        "border": f"hsl({h:.0f} 48% 82%)",
    }


def grade_pill_style(g: float | None, pass_mark: float = UNDERGRADUATE) -> str:
    """Inline CSS for a grade 'pill' (background + text + border) — used in templates."""
    c = grade_colors(g, pass_mark)
    return f"color:{c['text']};background:{c['bg']};border:1px solid {c['border']};"


def _hsl_hex(h: float, s: float, l: float) -> str:
    """HSL (h in degrees, s/l in 0–1) → 'RRGGBB' hex (for openpyxl)."""
    r, g, b = colorsys.hls_to_rgb(h / 360.0, l, s)
    return f"{int(r * 255):02X}{int(g * 255):02X}{int(b * 255):02X}"


def grade_hex(g: float | None, pass_mark: float = UNDERGRADUATE) -> dict:
    """Hex {fill, font} for a 0–10 grade — for the XLSX evidence export."""
    if g is None:
        return {"fill": "F3EFE7", "font": "9A948A"}
    h = _hue(g, pass_mark)
    return {"fill": _hsl_hex(h, 0.55, 0.90), "font": _hsl_hex(h, 0.55, 0.30)}


def month_year(day, lang: str) -> str:
    """"August 2025", or "agosto de 2025"."""
    return f"{_MONTHS[lang][day.month - 1]}{' de ' if lang == 'es' else ' '}{day.year}"
