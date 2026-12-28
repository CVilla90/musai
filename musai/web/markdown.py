"""Safe Markdown for assistant replies.

The model's answer is untrusted text.  Raw HTML stays disabled and links go through
markdown-it's protocol checks.  Nothing in a reply is executed.

Until December 23, 2026 the model also wrote its charts here, as a small JSON block.  Answers kept from
then still have them, so the block is checked and drawn like today's (`musai/web/charts.py`).
"""

from __future__ import annotations

import json
import math
from typing import Any

from markdown_it import MarkdownIt
from markupsafe import Markup

from musai.web import charts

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
        "type": "columns",
        "title": _text(data.get("title", "Chart"), limit=120),
        "labels": labels,
        "datasets": datasets,
        "tones": ["one"] * len(labels),
        "words": {"show": "Show chart", "hide": "Hide chart", "data": "Data"},
    }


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
        # A plain string: markdown-it adds the pieces with `+=`, and a Markup there escapes everything before it.
        return str(charts.draw(_chart_spec(token.content)))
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
