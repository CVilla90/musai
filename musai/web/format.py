"""Presentation helpers for the cockpit (grade colors, etc.).

Grade color scale (UACH passing mark = 7.0):
  • below 7.0  → red → orange  (failing)
  • 7.0        → yellow        (just passing)  — a deliberate jump marks the pass line
  • 7.0 → 10   → yellow → green (gradually greener toward a perfect 10)

Soft/creamy palette: muted saturation, light tints — never neon.
"""

from __future__ import annotations

import colorsys
import re
from datetime import date, datetime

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


def recovery_deadline(value: str) -> str:
    """Preserved campus-local ISO date → compact professor-facing date."""
    return datetime.fromisoformat(value).strftime("%d/%m/%Y · %H:%M")

PASS_MARK = 7.0


def _hue(g: float) -> float:
    g = max(0.0, min(10.0, g))
    if g < PASS_MARK:
        return (g / PASS_MARK) * 38.0          # 0 (red) → 38 (orange)
    return 52.0 + ((g - PASS_MARK) / 3.0) * 76.0  # 52 (yellow) → 128 (green)


def grade_colors(g: float | None) -> dict:
    """Return soft CSS colors {text, bg, border} for a 0–10 grade (gray if None)."""
    if g is None:
        return {"text": "#9a948a", "bg": "#f3efe7", "border": "#e6e0d4"}
    h = _hue(g)
    return {
        "text": f"hsl({h:.0f} 58% 38%)",
        "bg": f"hsl({h:.0f} 68% 93%)",
        "border": f"hsl({h:.0f} 48% 82%)",
    }


def grade_pill_style(g: float | None) -> str:
    """Inline CSS for a grade 'pill' (background + text + border) — used in templates."""
    c = grade_colors(g)
    return f"color:{c['text']};background:{c['bg']};border:1px solid {c['border']};"


def _hsl_hex(h: float, s: float, l: float) -> str:
    """HSL (h in degrees, s/l in 0–1) → 'RRGGBB' hex (for openpyxl)."""
    r, g, b = colorsys.hls_to_rgb(h / 360.0, l, s)
    return f"{int(r * 255):02X}{int(g * 255):02X}{int(b * 255):02X}"


def grade_hex(g: float | None) -> dict:
    """Hex {fill, font} for a 0–10 grade — for the XLSX evidence export."""
    if g is None:
        return {"fill": "F3EFE7", "font": "9A948A"}
    h = _hue(g)
    return {"fill": _hsl_hex(h, 0.55, 0.90), "font": _hsl_hex(h, 0.55, 0.30)}


def month_year(day, lang: str) -> str:
    """"August 2025", or "agosto de 2025"."""
    return f"{_MONTHS[lang][day.month - 1]}{' de ' if lang == 'es' else ' '}{day.year}"
