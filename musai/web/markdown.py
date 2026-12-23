"""Safe Markdown and small, accessible charts for assistant replies.

The model's answer is untrusted text.  Raw HTML stays disabled, links go through
markdown-it's protocol checks, and charts accept only a deliberately tiny JSON
schema before they become server-rendered SVG.  Nothing in a reply is executed.
"""

from __future__ import annotations

import json
import math
from html import escape
from typing import Any

from markdown_it import MarkdownIt
from markupsafe import Markup


_PALETTE = ("#4F46E5", "#0F766E", "#B45309", "#9D4E6C")
_MAX_LABELS = 12
_MAX_DATASETS = 4


def _text(value: Any, *, limit: int) -> str:
    value = " ".join(str(value).split())
    if not value or len(value) > limit:
        raise ValueError("invalid chart text")
    return value


def _chart_spec(raw: str) -> dict[str, Any]:
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("type") not in {"bar", "line"}:
        raise ValueError("chart type must be bar or line")

    labels_raw = data.get("labels")
    datasets_raw = data.get("datasets")
    if not isinstance(labels_raw, list) or not 1 <= len(labels_raw) <= _MAX_LABELS:
        raise ValueError("invalid chart labels")
    if not isinstance(datasets_raw, list) or not 1 <= len(datasets_raw) <= _MAX_DATASETS:
        raise ValueError("invalid chart datasets")

    labels = [_text(label, limit=48) for label in labels_raw]
    datasets = []
    for item in datasets_raw:
        if not isinstance(item, dict) or not isinstance(item.get("data"), list):
            raise ValueError("invalid chart dataset")
        values = item["data"]
        if len(values) != len(labels):
            raise ValueError("chart data must match labels")
        clean_values = []
        for value in values:
            # bool is an int in Python, but it is not a useful chart value.
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("chart values must be numbers")
            number = float(value)
            if not math.isfinite(number) or number < 0 or number > 1_000_000:
                raise ValueError("chart value is out of range")
            clean_values.append(number)
        datasets.append({
            "label": _text(item.get("label", "Value"), limit=60),
            "data": clean_values,
        })

    return {
        "type": data["type"],
        "title": _text(data.get("title", "Chart"), limit=120),
        "y_label": _text(data.get("y_label", "Value"), limit=40),
        "labels": labels,
        "datasets": datasets,
    }


def _number(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _nice_max(value: float) -> float:
    if value <= 0:
        return 1.0
    exponent = 10 ** math.floor(math.log10(value))
    normalized = value / exponent
    step = 1 if normalized <= 1 else 2 if normalized <= 2 else 5 if normalized <= 5 else 10
    return step * exponent


def _render_chart(spec: dict[str, Any]) -> str:
    width, height = 640, 300
    left, right, top, bottom = 58, 18, 24, 64
    plot_w, plot_h = width - left - right, height - top - bottom
    labels = spec["labels"]
    datasets = spec["datasets"]
    maximum = _nice_max(max(value for dataset in datasets for value in dataset["data"]))
    x_step = plot_w / len(labels)

    title = escape(spec["title"], quote=True)
    y_label = escape(spec["y_label"], quote=True)
    svg: list[str] = [
        f'<figure class="assistant-chart" role="group" aria-label="{title}">',
        f'<figcaption>{title}</figcaption>',
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{title}">',
        f'<title>{title}</title>',
    ]

    for tick in range(5):
        value = maximum * tick / 4
        y = top + plot_h - (plot_h * tick / 4)
        svg.append(
            f'<line class="chart-grid" x1="{left}" y1="{y:.1f}" '
            f'x2="{width - right}" y2="{y:.1f}" />'
        )
        svg.append(
            f'<text class="chart-tick" x="{left - 9}" y="{y + 4:.1f}" '
            f'text-anchor="end">{_number(value)}</text>'
        )

    svg.append(
        f'<text class="chart-axis-label" transform="translate(15 {top + plot_h / 2:.1f}) '
        f'rotate(-90)" text-anchor="middle">{y_label}</text>'
    )

    rotate_labels = len(labels) > 6
    for index, label in enumerate(labels):
        x = left + x_step * (index + 0.5)
        shown = label if len(label) <= 18 else label[:17] + "…"
        transform = f' transform="rotate(-28 {x:.1f} {top + plot_h + 22})"' if rotate_labels else ""
        anchor = "end" if rotate_labels else "middle"
        svg.append(
            f'<text class="chart-x-label" x="{x:.1f}" y="{top + plot_h + 22}" '
            f'text-anchor="{anchor}"{transform}>{escape(shown)}</text>'
        )

    if spec["type"] == "bar":
        group_w = x_step * 0.72
        bar_w = group_w / len(datasets)
        for data_index, dataset in enumerate(datasets):
            color = _PALETTE[data_index]
            for label_index, value in enumerate(dataset["data"]):
                bar_h = plot_h * value / maximum
                x = left + x_step * label_index + (x_step - group_w) / 2 + data_index * bar_w
                y = top + plot_h - bar_h
                detail = escape(
                    f'{dataset["label"]}, {labels[label_index]}: {_number(value)}', quote=True
                )
                svg.append(
                    f'<rect class="chart-bar" x="{x:.1f}" y="{y:.1f}" '
                    f'width="{max(bar_w - 3, 2):.1f}" height="{bar_h:.1f}" '
                    f'rx="3" fill="{color}"><title>{detail}</title></rect>'
                )
    else:
        for data_index, dataset in enumerate(datasets):
            color = _PALETTE[data_index]
            points = []
            for label_index, value in enumerate(dataset["data"]):
                x = left + x_step * (label_index + 0.5)
                y = top + plot_h - plot_h * value / maximum
                points.append((x, y, value, labels[label_index]))
            svg.append(
                f'<polyline class="chart-line" stroke="{color}" points="'
                + " ".join(f"{x:.1f},{y:.1f}" for x, y, _, _ in points)
                + '" />'
            )
            for x, y, value, label in points:
                detail = escape(f'{dataset["label"]}, {label}: {_number(value)}', quote=True)
                svg.append(
                    f'<circle class="chart-point" cx="{x:.1f}" cy="{y:.1f}" r="4" '
                    f'fill="{color}"><title>{detail}</title></circle>'
                )

    svg.append("</svg>")
    svg.append('<ul class="chart-legend" aria-label="Chart legend">')
    for index, dataset in enumerate(datasets):
        svg.append(
            f'<li><span style="background:{_PALETTE[index]}"></span>'
            f'{escape(dataset["label"])}</li>'
        )
    svg.append("</ul>")

    # The source numbers stay available without requiring vision or pointer hover.
    svg.append('<details class="chart-data"><summary>View chart data</summary><div>')
    svg.append(f'<table><thead><tr><th>Category</th>')
    for dataset in datasets:
        svg.append(f'<th>{escape(dataset["label"])}</th>')
    svg.append("</tr></thead><tbody>")
    for label_index, label in enumerate(labels):
        svg.append(f'<tr><th>{escape(label)}</th>')
        for dataset in datasets:
            svg.append(f'<td>{_number(dataset["data"][label_index])}</td>')
        svg.append("</tr>")
    svg.append("</tbody></table></div></details></figure>")
    return "".join(svg)


_MARKDOWN = MarkdownIt(
    "commonmark",
    {"html": False, "linkify": False, "typographer": False},
).enable(["table", "strikethrough"]).disable("image")
# No pictures: the browser would fetch the address by itself, and a student's message the model read
# could have asked it to put something private in that address. It becomes a link, which needs a click.
_DEFAULT_FENCE = _MARKDOWN.renderer.rules["fence"]


def _fence(tokens, index, options, env) -> str:
    token = tokens[index]
    language = token.info.strip().split(maxsplit=1)[0].lower() if token.info.strip() else ""
    if language != "chart":
        return _DEFAULT_FENCE(tokens, index, options, env)
    try:
        return _render_chart(_chart_spec(token.content))
    except (TypeError, ValueError, json.JSONDecodeError):
        # Preserve the answer when a model makes a malformed chart.  The JSON remains escaped
        # by markdown-it's ordinary fence renderer and no partially trusted SVG is emitted.
        return (
            '<p class="chart-error" role="note">This chart could not be displayed. '
            "Its source data is shown below.</p>"
            + _DEFAULT_FENCE(tokens, index, options, env)
        )


_MARKDOWN.renderer.rules["fence"] = _fence


def render_markdown(value: Any) -> Markup:
    """Render one untrusted assistant answer to safe HTML for Jinja."""
    return Markup(_MARKDOWN.render(str(value or "")))
