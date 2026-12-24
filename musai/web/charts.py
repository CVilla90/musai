"""Draws the charts under a chat answer. Closed until the professor opens them, and no script is needed.

The numbers arrive ready (`musai/assistant/charts.py`). Colors are the `--chart-*` variables of each theme
(`content_chat.css`), checked for color-blind readers. Every bar has its number beside it, and "Data" has them all in a
table, so nothing depends on seeing a color.
"""

from html import escape

from markupsafe import Markup

_ICON = ('<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" '
         'stroke-linejoin="round" aria-hidden="true"><path d="M12 3a9 9 0 1 0 9 9h-9z"/><path d="M16 3.5A9 9 0 0 1 20.5 8H16z"/></svg>')
_ORDER = ("one", "two", "three", "four")
_TONES = {*_ORDER, "none"}
#: Space left between two parts of the circle, in hundredths of it.
_GAP = 1.2


def _number(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _tone(name: str) -> str:
    return name if name in _TONES else "one"


def _legend(items) -> str:
    return '<ul class="chart-legend">' + "".join(
        f'<li><i class="chart-key" data-tone="{_tone(tone)}"></i>{escape(label)}</li>' for tone, label in items) + "</ul>" if items else ""


def _pie(spec: dict) -> str:
    """The circle is the students with a grade; the ones without are counted beside it, or its shares would not add up."""
    values, tones = spec["datasets"][0]["data"], spec["tones"]
    counted = [value for value, tone in zip(values, tones) if tone != "none"]
    total, start, arcs, rows = sum(counted) or 1, 0.0, [], []
    gap = _GAP if sum(value > 0 for value in counted) > 1 else 0
    for label, value, tone in zip(spec["labels"], values, tones):
        share = 0 if tone == "none" else 100 * value / total
        if share:
            arcs.append(f'<circle data-tone="{_tone(tone)}" cx="50" cy="50" r="38" pathLength="100" '
                        f'stroke-dasharray="{max(share - gap, .4):.2f} 100" stroke-dashoffset="{-start:.2f}">'
                        f'<title>{escape(label)}: {_number(value)} ({round(share)}%)</title></circle>')
        start += share
        rows.append(f'<li><i class="chart-key" data-tone="{_tone(tone)}"></i><span>{escape(label)}</span>'
                    f'<strong>{_number(value)}</strong><small>{"" if tone == "none" else f"{round(share)}%"}</small></li>')
    return ('<div class="chart-pie"><svg viewBox="0 0 100 100" aria-hidden="true"><g transform="rotate(-90 50 50)">' + "".join(arcs)
            + f'</g><text x="50" y="50">{escape(spec.get("center", ""))}</text></svg><ul class="chart-parts">{"".join(rows)}</ul></div>')


def _columns(spec: dict) -> str:
    datasets, many = spec["datasets"], len(spec["datasets"]) > 1
    top = spec.get("top") or max([value for data in datasets for value in data["data"]] + [1])
    slots = []
    for index, label in enumerate(spec["labels"]):
        bars = "".join(
            f'<span class="chart-bar" data-tone="{_ORDER[place % 4] if many else _tone(spec["tones"][index])}" '
            f'style="--v:{100 * data["data"][index] / top:.1f}%"><b>{_number(data["data"][index])}</b></span>'
            for place, data in enumerate(datasets))
        slots.append(f'<div class="chart-slot"><div class="chart-bars">{bars}</div><span>{escape(label)}</span></div>')
    mark = f'<i class="chart-mark" style="--v:{100 * spec["mark"][0] / top:.1f}%"></i>' if spec.get("mark") else ""
    legend = [[tone, data["label"]] for tone, data in zip(_ORDER, datasets)] if many else spec.get("legend")
    note = f'<p class="chart-note"><i></i>{escape(spec["mark"][1])}</p>' if spec.get("mark") else ""
    return f'<div class="chart-columns" aria-hidden="true"><div class="chart-plot">{mark}</div>{"".join(slots)}</div>{_legend(legend)}{note}'


def _rows(spec: dict) -> str:
    unit = escape(spec.get("unit", ""))
    return '<div class="chart-rows" aria-hidden="true">' + "".join(
        f'<div><span>{escape(label)}</span><span class="chart-track"><i style="--v:{100 * value / spec["top"]:.1f}%"></i></span>'
        f'<b>{_number(value)}{unit}</b></div>' for label, value in zip(spec["labels"], spec["datasets"][0]["data"])) + "</div>"


def _table(spec: dict) -> str:
    unit = escape(spec.get("unit", ""))
    head = "<td></td>" + "".join(f'<th scope="col">{escape(data["label"])}</th>' for data in spec["datasets"])
    body = "".join(f'<tr><th scope="row">{escape(label)}</th>'
                   + "".join(f'<td>{_number(data["data"][index])}{unit}</td>' for data in spec["datasets"]) + "</tr>"
                   for index, label in enumerate(spec["labels"]))
    return (f'<details class="chart-data"><summary>{escape(spec["words"]["data"])}</summary>'
            f'<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></details>')


def draw(spec: dict) -> Markup:
    """One closed line with the chart's name and main number; opening it shows the drawing and its data."""
    title, words = escape(spec["title"], quote=True), spec["words"]
    body = {"pie": _pie, "rows": _rows}.get(spec["type"], _columns)(spec)
    return Markup(
        f'<details class="assistant-chart"><summary>{_ICON}<span class="chart-title">{title}</span>'
        f'<span class="chart-headline">{escape(spec.get("headline", ""))}</span>'
        f'<span class="chart-open">{escape(words["show"])}</span><span class="chart-close">{escape(words["hide"])}</span></summary>'
        f'<figure role="group" aria-label="{title}">{body}{_table(spec)}</figure></details>')
