"""Contrast checks for the shared MUS+AI themes and workspace accents."""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

TEMPLATES = Path(__file__).resolve().parent.parent / "musai" / "web" / "templates"

AA_NORMAL, AA_LARGE = 4.5, 3.0


# ── the maths ─────────────────────────────────────────────────────────────────
def _rgb(hexcolor: str) -> tuple[float, float, float]:
    h = hexcolor.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))


def _lin(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def luminance(hexcolor: str) -> float:
    r, g, b = (_lin(c) for c in _rgb(hexcolor))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def ratio(fg: str, bg: str) -> float:
    a, b = luminance(fg), luminance(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def palette(source: str, opener: str) -> dict[str, str]:
    """`--name: #hex;` declarations inside one CSS block, by brace matching.

    🔴 Brace-matched rather than regexed to the next `}`: the dark palette lives inside an
    `@media` block, so a naive scan stops at the wrong brace and silently returns half a
    palette — which would make this whole file pass by measuring nothing.
    """
    start = source.index(opener)
    depth, i = 0, start
    while True:
        if source[i] == "{":
            depth += 1
        elif source[i] == "}":
            depth -= 1
            if depth == 0:
                break
        i += 1
    return {m.group(1): m.group(2)
            for m in re.finditer(r"--([\w-]+)\s*:\s*(#[0-9A-Fa-f]{3,6})\s*;",
                                 source[start:i])}


def source(name: str) -> str:
    return (TEMPLATES / name).read_text(encoding="utf-8")


THEMES = {"light": ":root {", "dark": ':root[data-theme="dark"] {'}
FEATURES = ("activities", "content", "dates", "grades", "messages", "transfer")


def theme_palette(theme: str) -> dict[str, str]:
    return palette(source("theme_palette.css"), THEMES[theme])


def test_both_shells_share_the_explicit_theme():
    for name in ("base.html", "landing.html"):
        html = source(name)
        assert 'include "theme_palette.css"' in html
        assert "{{ load_theme() }}" in html
        assert "{{ theme_toggle() }}" in html
        assert "{{ wordmark() }}" in html
        css = re.sub(r"/\*.*?\*/", "", html, flags=re.DOTALL)
        assert "prefers-color-scheme" not in css


def test_both_themes_declare_the_same_color_roles():
    assert theme_palette("light").keys() == theme_palette("dark").keys()


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("fg,bg,minimum", [
    ("ink", "paper", AA_NORMAL),
    ("ink", "paper-sheen", AA_NORMAL),
    ("ink", "surface", AA_NORMAL),
    ("ink", "surface-sheen", AA_NORMAL),
    ("ink-soft", "paper", AA_NORMAL),
    ("ink-soft", "surface", AA_NORMAL),
    ("muted", "paper", AA_NORMAL),
    ("muted", "surface", AA_NORMAL),
    ("muted", "surface-sheen", AA_NORMAL),
    ("muted", "paper-sheen", AA_NORMAL),
    ("muted", "line-soft", AA_NORMAL),
    ("brand", "paper", AA_NORMAL),
    ("brand", "surface", AA_NORMAL),
    ("wordmark-ai-base", "paper", AA_NORMAL),
    ("wordmark-ai-gold", "paper", AA_NORMAL),
    ("wordmark-ai-base", "surface", AA_NORMAL),
    ("wordmark-ai-gold", "surface", AA_NORMAL),
    ("success", "paper", AA_NORMAL),
    ("success", "success-tint", AA_NORMAL),
    ("warning", "paper", AA_NORMAL),
    ("warning", "warning-tint", AA_NORMAL),
    ("line-strong", "paper", AA_LARGE),
    ("line-strong", "surface", AA_LARGE),
    ("danger", "danger-tint", AA_NORMAL),
    ("danger-deep", "danger-tint", AA_NORMAL),
    ("danger-on", "danger", AA_NORMAL),
    ("danger-on", "danger-deep", AA_NORMAL),
])
def test_theme_text_has_contrast(theme, fg, bg, minimum):
    colors = theme_palette(theme)
    actual = ratio(colors[fg], colors[bg])
    assert actual >= minimum, f"{theme}: {fg} on {bg} is {actual:.2f}:1"


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("feature", ("courses", *FEATURES))
def test_workspace_accents_have_contrast(theme, feature):
    colors = theme_palette(theme)
    if feature == "courses":
        accent = colors["brand"]
        ink = colors["brand-ink"]
        tint = colors["brand-tint"]
    else:
        prefix = ':root[data-theme="dark"] ' if theme == "dark" else ""
        accent_colors = palette(source("base.html"), f'{prefix}[data-feature="{feature}"]')
        accent, ink, tint = (accent_colors[key] for key in ("accent", "accent-deep", "accent-tint"))
    for fg, bg, minimum in [
        (ink, tint, AA_NORMAL),
        (colors["accent-on"], ink, AA_NORMAL),
        (ink, colors["surface"], AA_NORMAL),
        (ink, colors["surface-sheen"], AA_NORMAL),
        (accent, colors["surface"], AA_LARGE),
        (accent, colors["paper"], AA_LARGE),
    ]:
        actual = ratio(fg, bg)
        assert actual >= minimum, f"{theme} {feature}: {fg} on {bg} is {actual:.2f}:1"
    assert accent.lower() != colors["danger"].lower()


@pytest.mark.parametrize("theme", THEMES)
def test_content_button_gradient_stops_have_contrast(theme):
    prefix = ':root[data-theme="dark"] ' if theme == "dark" else ""
    buttons = palette(source("course_workspace.html"), f"{prefix}.course-content-workspace {{")
    content = palette(source("base.html"), f'{prefix}[data-feature="content"]')
    colors = theme_palette(theme)
    pairs = [
        (buttons["content-primary-text"], buttons["content-primary-start"]),
        (buttons["content-primary-text"], buttons["content-primary-hover-start"]),
        (buttons["content-primary-text"], content["accent-deep"]),
        (colors["ink-soft"], buttons["content-secondary-start"]),
        (colors["ink-soft"], buttons["content-secondary-end"]),
        (colors["ink"], buttons["content-secondary-hover-start"]),
    ]
    for foreground, background in pairs:
        actual = ratio(foreground, background)
        assert actual >= AA_NORMAL, f"{theme}: {foreground} on {background} is {actual:.2f}:1"


# ── the color of each tab and course ─────────────────────────────────────────
def _oklch(lightness: float, chroma: float, hue: float) -> tuple[float, ...]:
    """sRGB, 0 to 1, as the browser paints `oklch()`."""
    a, b = chroma * math.cos(math.radians(hue)), chroma * math.sin(math.radians(hue))
    l, m, s = ((lightness + x * a + y * b) ** 3 for x, y in
               ((.3963377774, .2158037573), (-.1055613458, -.0638541728), (-.0894841775, -1.2914855480)))
    linear = (4.0767416621 * l - 3.3077115913 * m + .2309699292 * s,
              -1.2684380046 * l + 2.6097574011 * m - .3413193965 * s,
              -.0041960863 * l - .7034186147 * m + 1.7076147010 * s)
    return tuple(min(1, max(0, 12.92 * c if c <= .0031308 else 1.055 * max(c, 0) ** (1 / 2.4) - .055)) for c in linear)


def _hex(color) -> str:
    return "#" + "".join(f"{round(c * 255):02x}" for c in color)


@pytest.mark.parametrize("theme", THEMES)
def test_every_hue_of_a_tab_or_course_can_be_read(theme):
    css = (TEMPLATES.parent / "ui_src" / "navigation.css").read_text(encoding="utf-8")
    rule = r'\[data-theme="dark"\] \.tone' if theme == "dark" else r"\n\.tone"
    lightness, chroma = re.search(rule + r" \{ --tone: oklch\((\d+)% (\.\d+) var\(--h\)\)", css).groups()
    card = int(re.search(r"\.course-card \{[^}]*?background: color-mix\(in srgb, var\(--tone\) (\d+)%", css).group(1)) / 100
    tab = int(re.search(r"\.menu-link\.tone\[aria-current\] \{ background: color-mix\(in srgb, var\(--tone\) (\d+)%", css).group(1)) / 100
    colors = theme_palette(theme)
    menu = colors["paper-sheen"] if theme == "dark" else "#faf4e8"
    for hue in range(0, 360, 5):
        tone = _oklch(int(lightness) / 100, float(chroma), hue)

        def over(share, under):
            return _hex(share * a + (1 - share) * b for a, b in zip(tone, _rgb(under)))

        for text, back in ((_hex(tone), over(card, colors["surface"])), (colors["muted"], over(card, colors["surface"])),
                           (colors["warning"], over(card, colors["surface"])),
                           (_hex(tone), over(tab, menu)), (_hex(tone), over(tab, colors["paper"]))):
            assert ratio(text, back) >= AA_NORMAL, f"{theme} hue {hue}: {text} on {back} is {ratio(text, back):.2f}:1"


def test_neighboring_courses_get_different_colors():
    formula = re.search(r"--h:\{\{ (.+?) \}\}", source("index.html")).group(1)
    hues = [eval(formula.replace("course.id", str(number))) for number in range(1, 13)]  # noqa: S307  (our own template)
    assert len(set(hues)) == 12
    for step in (1, 2, 3):  # the card beside it, and the one below it in two or three columns
        assert all(min(abs(a - b), 360 - abs(a - b)) >= 60 for a, b in zip(hues, hues[step:]))
